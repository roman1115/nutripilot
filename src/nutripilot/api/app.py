"""FastAPI factory used by local execution, Docker, and tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from nutripilot.agent.state import AgentState
from nutripilot.api.access import AccessMiddleware
from nutripilot.api.diet import DietHTTPMiddleware, register_diet_errors
from nutripilot.api.diet import router as diet_router
from nutripilot.api.schemas import (
    ChatRequest,
    ChatResponse,
    ConfirmationRequest,
    EvaluationRequest,
    ProfileUpdateRequest,
    RunConfirmationRequest,
    RunRequest,
)
from nutripilot.application import (
    ApplicationContainer,
    EvaluationNotFoundError,
    build_container,
)
from nutripilot.application.chat_runs import ChatRunService
from nutripilot.application.chat_service import (
    InvalidConfirmationStateError,
    ThreadBusyError,
    ThreadNotFoundError,
)
from nutripilot.application.evaluation_service import EvaluationBusyError
from nutripilot.application.runtime import start_container, stop_container
from nutripilot.evaluation import EvalReport, load_dataset
from nutripilot.infrastructure.chat_tasks import QueueFullError, RequestConflictError
from nutripilot.paths import project_root
from nutripilot.retrieval.catalog import calculate_recipe
from nutripilot.tools.errors import ToolRuntimeError
from nutripilot.tools.local.models import FeedbackRecord, RecordFeedbackArgs, UserProfile


def create_app(container: ApplicationContainer | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active = cast("ApplicationContainer", app.state.container)
        await start_container(active)
        try:
            yield
        finally:
            await stop_container(active)

    app = FastAPI(
        title="NutriPilot API",
        version="1.0.0",
        description="Observable multi-agent nutrition decision API",
        lifespan=lifespan,
    )
    app.state.container = container or build_container()
    app.include_router(diet_router)
    register_diet_errors(app)
    app.add_middleware(AccessMiddleware, settings=app.state.container.settings)
    app.add_middleware(DietHTTPMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=app.state.container.settings.web_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def get_container(request: Request) -> ApplicationContainer:
        return cast("ApplicationContainer", request.app.state.container)

    def get_user_id(
        request: Request, x_user_id: int = Header(default=1, alias="X-User-ID", gt=0)
    ) -> int:
        return cast("int", getattr(request.state, "user_id", x_user_id))

    def ensure_owner(request: Request, user_id: int) -> None:
        identity = getattr(request.state, "user_id", None)
        if identity is not None and identity != user_id:
            raise HTTPException(status_code=403, detail="User identity mismatch")

    def runs(container: ApplicationContainer = Depends(get_container)) -> ChatRunService:
        if container.chat_runs is None:
            raise HTTPException(status_code=503, detail="对话任务服务尚未就绪。")
        return container.chat_runs

    @app.exception_handler(RequestConflictError)
    async def request_conflict(request: Request, exc: RequestConflictError) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(QueueFullError)
    async def queue_full(request: Request, exc: QueueFullError) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=429, content={"detail": str(exc)})

    @app.post("/api/v1/threads/{thread_id}/runs", status_code=202, tags=["chat"])
    async def submit_run(
        thread_id: str,
        payload: RunRequest,
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
    ) -> dict[str, Any]:
        try:
            return await service.submit(
                user_id=user_id,
                thread_id=thread_id,
                message=payload.message,
                request_key=payload.request_id,
            )
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        except ThreadBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/threads/{thread_id}/confirm", status_code=202, tags=["chat"])
    async def submit_confirmation(
        thread_id: str,
        payload: RunConfirmationRequest,
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
    ) -> dict[str, Any]:
        try:
            return await service.submit(
                user_id=user_id,
                thread_id=thread_id,
                approved=payload.approved,
                confirmation_id=payload.confirmation_id,
                request_key=payload.request_id,
                preview_version=payload.preview_version,
                content_hash=payload.content_hash,
            )
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        except (ThreadBusyError, InvalidConfirmationStateError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/runs/{run_id}", tags=["chat"])
    async def get_run(
        run_id: str,
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(service.store.get, run_id, user_id)
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc

    @app.post("/api/v1/runs/{run_id}/cancel", tags=["chat"])
    async def cancel_run(
        run_id: str,
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(service.store.cancel, run_id, user_id)
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc

    @app.get("/api/v1/runs/{run_id}/events", tags=["chat"])
    async def run_events(
        run_id: str,
        after: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
    ) -> StreamingResponse:
        try:
            await asyncio.to_thread(service.store.get, run_id, user_id)
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        if last_event_id is not None:
            try:
                after = max(after, int(last_event_id))
                if after < 0:
                    raise ValueError
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Invalid event cursor") from exc

        async def events() -> AsyncIterator[str]:
            async for event in service.subscribe(run_id, user_id, after):
                if event["type"] == "heartbeat":
                    yield ": heartbeat\n\n"
                else:
                    yield f"id: {event['id']}\n" + _sse(event["type"], event["data"])

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/health/live", tags=["health"])
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"])
    async def ready() -> dict[str, Any]:
        container = app.state.container
        active = container.settings
        worker_ready = (
            await asyncio.to_thread(container.chat_runs.store.worker_ready)
            if container.chat_runs
            else False
        )
        return {
            "status": "ready" if worker_ready else "worker_unavailable",
            "chat_worker_ready": worker_ready,
            "chat_concurrency": active.chat_concurrency,
            "chat_user_concurrency": active.chat_user_concurrency,
            "auth_required": bool(active.api_access_tokens),
            "app_mode": active.app_mode,
            "model_provider": active.model_provider,
            "model_name": active.model_name if not active.uses_fake_model else "fake-nutripilot-v1",
            "embedding_provider": active.embedding_provider,
            "embedding_model": active.embedding_model,
            "rerank_provider": active.rerank_provider,
            "rerank_model": active.rerank_model,
            "storage": "postgresql" if active.uses_external_infrastructure else "memory",
            "mcp_transport": (
                "streamable-http"
                if active.uses_external_infrastructure and active.mcp_enabled
                else "in-process"
            ),
        }

    @app.post("/api/v1/chat", response_model=ChatResponse, tags=["chat"])
    async def chat(
        payload: ChatRequest,
        request: Request,
        container: ApplicationContainer = Depends(get_container),
    ) -> ChatResponse:
        ensure_owner(request, payload.user_id)
        try:
            if container.chat_runs:
                run = await container.chat_runs.submit(
                    user_id=payload.user_id,
                    message=payload.message,
                    thread_id=payload.thread_id or str(uuid4()),
                    request_key=payload.request_id or str(uuid4()),
                )
                state = await container.chat_runs.wait(run, payload.user_id)
            else:
                state = await container.chat_service.chat(
                    user_id=payload.user_id,
                    message=payload.message,
                    thread_id=payload.thread_id,
                )
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        except ThreadBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return ChatResponse.from_state(state)

    @app.get("/api/v1/catalog", tags=["catalog"])
    async def catalog_summary(
        container: ApplicationContainer = Depends(get_container),
    ) -> dict[str, Any]:
        catalog = container.food_catalog
        ready_count = sum(recipe.status == "calculation_ready" for recipe in catalog.recipes)
        return {
            "ingredients": len(catalog.ingredients),
            "ingredients_with_mapping_notes": sum(
                bool(item.mapping_note) for item in catalog.ingredients
            ),
            "recipes": len(catalog.recipes),
            "calculation_ready_recipes": ready_count,
            "pending_recipes": len(catalog.recipes) - ready_count,
            "recipes_with_ranges": sum(
                recipe.status == "calculation_ready"
                and any(part.grams_range is not None for part in recipe.ingredients)
                for recipe in catalog.recipes
            ),
            "sources": [source.model_dump(mode="json") for source in catalog.sources],
            "note": "源数据库食品条目不等于已完成中文映射；计算估算不等于成菜检测。",
        }

    @app.get("/api/v1/ingredients", tags=["catalog"])
    async def ingredients(
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=30, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        container: ApplicationContainer = Depends(get_container),
    ) -> dict[str, Any]:
        query = q.strip().casefold()
        items = [
            ingredient
            for ingredient in container.food_catalog.ingredients
            if query
            in " ".join(
                [ingredient.name, ingredient.source_description, *ingredient.aliases]
            ).casefold()
        ]
        return {
            "items": [item.model_dump(mode="json") for item in items[offset : offset + limit]],
            "total": len(items),
            "limit": limit,
            "offset": offset,
        }

    @app.get("/api/v1/ingredients/{ingredient_id}", tags=["catalog"])
    async def ingredient_detail(
        ingredient_id: str,
        container: ApplicationContainer = Depends(get_container),
    ) -> dict[str, Any]:
        ingredient = next(
            (item for item in container.food_catalog.ingredients if item.id == ingredient_id),
            None,
        )
        if ingredient is None:
            raise HTTPException(status_code=404, detail="Ingredient not found")
        return ingredient.model_dump(mode="json")

    @app.get("/api/v1/recipes", tags=["catalog"])
    async def recipes(
        q: str = Query(default="", max_length=200),
        status: Literal["pending", "calculation_ready"] | None = None,
        limit: int = Query(default=30, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        container: ApplicationContainer = Depends(get_container),
    ) -> dict[str, Any]:
        items = [
            recipe
            for recipe in container.food_catalog.recipes
            if q.strip().casefold() in recipe.name.casefold()
            and (status is None or recipe.status == status)
        ]
        return {
            "items": [item.model_dump(mode="json") for item in items[offset : offset + limit]],
            "total": len(items),
            "limit": limit,
            "offset": offset,
        }

    @app.get("/api/v1/recipes/{recipe_id}", tags=["catalog"])
    async def recipe_detail(
        recipe_id: int,
        container: ApplicationContainer = Depends(get_container),
    ) -> dict[str, Any]:
        catalog = container.food_catalog
        recipe = next((item for item in catalog.recipes if item.id == recipe_id), None)
        if recipe is None:
            raise HTTPException(status_code=404, detail="Recipe not found")
        nutrition = (
            calculate_recipe(recipe, {item.id: item for item in catalog.ingredients})
            if recipe.status == "calculation_ready"
            else None
        )
        return {
            **recipe.model_dump(mode="json"),
            "source": next(
                item.model_dump(mode="json")
                for item in catalog.sources
                if item.id == recipe.source_id
            ),
            "nutrition": nutrition.model_dump(mode="json") if nutrition else None,
        }

    @app.post("/api/v1/chat/stream", tags=["chat"])
    async def chat_stream(
        payload: ChatRequest,
        request: Request,
        container: ApplicationContainer = Depends(get_container),
    ) -> StreamingResponse:
        ensure_owner(request, payload.user_id)

        if container.chat_runs:
            try:
                run = await container.chat_runs.submit(
                    user_id=payload.user_id,
                    message=payload.message,
                    thread_id=payload.thread_id or str(uuid4()),
                    request_key=payload.request_id or str(uuid4()),
                )
            except ThreadNotFoundError as exc:
                raise HTTPException(status_code=404, detail="Thread not found") from exc
            except ThreadBusyError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

            async def durable_events() -> AsyncIterator[str]:
                assert container.chat_runs is not None
                async for event in container.chat_runs.subscribe(run["id"], payload.user_id):
                    if event["type"] == "heartbeat":
                        yield ": heartbeat\n\n"
                    else:
                        yield f"id: {event['id']}\n" + _sse(event["type"], event["data"])

            return StreamingResponse(
                durable_events(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        async def events() -> AsyncIterator[str]:
            try:
                async for event_type, data in container.chat_service.stream(
                    user_id=payload.user_id,
                    message=payload.message,
                    thread_id=payload.thread_id,
                ):
                    if event_type == "completed":
                        state = cast("AgentState", data)
                        yield _sse(
                            "completed",
                            ChatResponse.from_state(state).model_dump(mode="json"),
                        )
                    else:
                        yield _sse("status" if event_type == "started" else event_type, data)
            except ThreadNotFoundError:
                yield _sse("error", {"message": "Thread not found"})
            except ThreadBusyError:
                yield _sse("error", {"message": "该会话已有请求正在执行，请等待或停止。"})

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/chat/{thread_id}/confirm", response_model=ChatResponse, tags=["chat"])
    async def confirm(
        thread_id: str,
        payload: ConfirmationRequest,
        request: Request,
        container: ApplicationContainer = Depends(get_container),
    ) -> ChatResponse:
        ensure_owner(request, payload.user_id)
        try:
            if container.chat_runs:
                previous = await container.chat_service.get_thread(
                    user_id=payload.user_id, thread_id=thread_id
                )
                calls = previous.get("pending_tool_calls", [])
                confirmation_id = payload.confirmation_id or (
                    str(calls[0]["call_id"]) if calls else None
                )
                run = await container.chat_runs.submit(
                    user_id=payload.user_id,
                    thread_id=thread_id,
                    approved=payload.approved,
                    confirmation_id=confirmation_id,
                    request_key=str(uuid4()),
                    preview_version=payload.preview_version,
                    content_hash=payload.content_hash,
                )
                state = await container.chat_runs.wait(run, payload.user_id)
            else:
                state = await container.chat_service.confirm(
                    thread_id=thread_id,
                    user_id=payload.user_id,
                    approved=payload.approved,
                    confirmation_id=payload.confirmation_id,
                    preview_version=payload.preview_version,
                    content_hash=payload.content_hash,
                )
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        except InvalidConfirmationStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ThreadBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return ChatResponse.from_state(state)

    @app.post("/api/v1/chat/{thread_id}/cancel", tags=["chat"])
    async def cancel(
        thread_id: str,
        user_id: int = Depends(get_user_id),
        container: ApplicationContainer = Depends(get_container),
    ) -> dict[str, bool]:
        if container.chat_runs:
            try:
                run = await asyncio.to_thread(
                    container.chat_runs.store.thread_run, thread_id, user_id
                )
                if run and run["status"] in ("queued", "running", "cancelling"):
                    await asyncio.to_thread(container.chat_runs.store.cancel, run["id"], user_id)
                    return {"cancelled": True}
            except ThreadNotFoundError:
                return {"cancelled": False}
        return {"cancelled": container.chat_service.cancel(thread_id=thread_id, user_id=user_id)}

    @app.get("/api/v1/threads", tags=["chat"])
    async def threads(
        user_id: int = Depends(get_user_id),
        container: ApplicationContainer = Depends(get_container),
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=30, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = await container.chat_service.list_threads(
            user_id=user_id, query=q.strip(), limit=limit, offset=offset
        )
        return {"items": [item.model_dump(mode="json") for item in items]}

    @app.get("/api/v1/threads/trash", tags=["chat"])
    async def trashed_threads(
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=30, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = await asyncio.to_thread(
            service.store.list_threads, user_id, q.strip(), limit, offset, trashed=True
        )
        return {"items": [item.model_dump(mode="json") for item in items]}

    @app.delete("/api/v1/threads/{thread_id}", status_code=204, tags=["chat"])
    async def delete_thread(
        thread_id: str,
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
    ) -> None:
        try:
            await service.delete_thread(user_id, thread_id)
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        except ThreadBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/threads/{thread_id}/restore", status_code=204, tags=["chat"])
    async def restore_thread(
        thread_id: str,
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
    ) -> None:
        try:
            await asyncio.to_thread(service.store.restore_thread, user_id, thread_id)
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="会话不存在或已超过回收站保留期。") from exc

    @app.get("/api/v1/threads/{thread_id}/messages", tags=["chat"])
    async def thread_messages(
        thread_id: str,
        user_id: int = Depends(get_user_id),
        container: ApplicationContainer = Depends(get_container),
        limit: int = Query(default=100, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        try:
            if container.chat_runs:
                items = await asyncio.to_thread(
                    container.chat_runs.store.messages, user_id, thread_id, limit, offset
                )
            else:
                items = await container.chat_service.messages(
                    user_id=user_id, thread_id=thread_id, limit=limit, offset=offset
                )
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        return {"items": [item.model_dump(mode="json") for item in items]}

    @app.get("/api/v1/threads/{thread_id}/snapshot", tags=["chat"])
    async def thread_snapshot(
        thread_id: str,
        user_id: int = Depends(get_user_id),
        service: ChatRunService = Depends(runs),
    ) -> dict[str, Any]:
        try:
            bundle = await asyncio.to_thread(service.store.bundle, thread_id, user_id)
            result = bundle["result"]
            if result is None and bundle["run"] is None:
                try:
                    state = await service.chat.get_thread(thread_id=thread_id, user_id=user_id)
                    result = ChatResponse.from_state(state).model_dump(mode="json")
                except ThreadNotFoundError:
                    pass
            return {
                **(result or {}),
                "run": bundle["run"],
                "messages": bundle["messages"],
            }
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc

    @app.get("/api/v1/threads/{thread_id}", response_model=ChatResponse, tags=["chat"])
    async def thread(
        thread_id: str,
        request: Request,
        container: ApplicationContainer = Depends(get_container),
        user_id: int = Query(default=1, gt=0),
    ) -> ChatResponse:
        ensure_owner(request, user_id)
        if container.chat_runs:
            try:
                run = await asyncio.to_thread(
                    container.chat_runs.store.thread_run, thread_id, user_id
                )
                snapshot = await asyncio.to_thread(
                    container.chat_runs.store.snapshot, thread_id, user_id
                )
                if snapshot is not None:
                    return ChatResponse.model_validate(snapshot | {"run": run})
                if run:
                    return ChatResponse(
                        thread_id=thread_id,
                        turn_id=run["turn_id"],
                        trace_id=run["trace_id"],
                        phase="RECEIVED",
                        run=run,
                    )
            except ThreadNotFoundError as exc:
                raise HTTPException(status_code=404, detail="Thread not found") from exc
        try:
            state = await container.chat_service.get_thread(thread_id=thread_id, user_id=user_id)
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc
        return ChatResponse.from_state(state)

    @app.get("/api/v1/traces/{trace_id}", tags=["traces"])
    async def trace(
        trace_id: str,
        request: Request,
        container: ApplicationContainer = Depends(get_container),
    ) -> dict[str, object]:
        events = container.recorder.get_trace(trace_id)
        identity = getattr(request.state, "user_id", None)
        if identity is not None and (
            not events or any(event.user_id != identity for event in events)
        ):
            raise HTTPException(status_code=404, detail="Trace not found")
        return {
            "trace_id": trace_id,
            "events": [event.model_dump(mode="json") for event in events],
        }

    @app.get("/api/v1/profile", response_model=UserProfile, tags=["profile"])
    async def get_profile(
        container: ApplicationContainer = Depends(get_container),
        user_id: int = Depends(get_user_id),
    ) -> UserProfile:
        from nutripilot.application.diet_compatibility import DietCompatibility

        profile = UserProfile.model_validate(await container.data_store.get_user_profile(user_id))
        return await DietCompatibility(container.diet).profile(user_id, profile)

    @app.put("/api/v1/profile", response_model=None, tags=["profile"])
    async def update_profile(
        payload: ProfileUpdateRequest,
        container: ApplicationContainer = Depends(get_container),
        user_id: int = Depends(get_user_id),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> Any:
        from fastapi.responses import JSONResponse

        from nutripilot.application.diet_compatibility import GOAL_FIELDS, DietCompatibility

        if GOAL_FIELDS & payload.model_fields_set:
            if payload.model_fields_set - GOAL_FIELDS:
                raise HTTPException(
                    409,
                    detail={
                        "code": "MIXED_PROFILE_UPDATE",
                        "message": "偏好与营养目标请分别提交，本次未保存任何修改。",
                    },
                )
            if not idempotency_key or not 1 <= len(idempotency_key) <= 100:
                raise HTTPException(422, detail="目标预览需要1至100字符的Idempotency-Key。")
            preview = await DietCompatibility(container.diet).prepare_profile_target(
                user_id,
                payload.to_domain(),
                key=idempotency_key,
            )
            return JSONResponse(
                status_code=202,
                content=preview.model_dump(mode="json"),
                headers={"Cache-Control": "no-store", "ETag": f'"{preview.version}"'},
            )
        profile = UserProfile.model_validate(
            await container.data_store.update_user_profile(user_id, payload.to_domain())
        )
        return await DietCompatibility(container.diet).profile(user_id, profile)

    @app.get("/api/v1/meal-plans", tags=["meal-plans"])
    async def get_meal_plans(
        container: ApplicationContainer = Depends(get_container),
        user_id: int = Depends(get_user_id),
    ) -> list[dict[str, Any]]:
        from nutripilot.application.diet_compatibility import DietCompatibility

        return await DietCompatibility(container.diet).plans(user_id)

    @app.post("/api/v1/feedback", response_model=FeedbackRecord, tags=["feedback"])
    async def record_feedback(
        payload: RecordFeedbackArgs,
        container: ApplicationContainer = Depends(get_container),
        user_id: int = Depends(get_user_id),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> FeedbackRecord:
        try:
            return FeedbackRecord.model_validate(
                await container.data_store.record_feedback(
                    user_id,
                    payload,
                    idempotency_key or str(uuid4()),
                )
            )
        except ToolRuntimeError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code, "message": exc.safe_message},
            ) from exc

    @app.post("/api/v1/evaluations/run", response_model=EvalReport, tags=["evaluation"])
    async def run_evaluation(
        payload: EvaluationRequest,
        user_id: int = Depends(get_user_id),
        container: ApplicationContainer = Depends(get_container),
    ) -> EvalReport:
        if payload.cases is None:
            file_version, cases = load_dataset(_default_eval_dataset())
            dataset_version = payload.dataset_version or file_version
        else:
            cases = payload.cases
            dataset_version = payload.dataset_version or "api-v1"
        if container.settings.api_access_tokens and any(case.user_id != user_id for case in cases):
            cases = [case.model_copy(update={"user_id": user_id}) for case in cases]
        try:
            return container.evaluation_service.start(
                cases,
                dataset_version=dataset_version,
                user_id=user_id,
            )
        except EvaluationBusyError as exc:
            raise HTTPException(status_code=409, detail="已有评测在运行，请等待完成") from exc

    @app.get(
        "/api/v1/evaluations/{run_id}",
        response_model=EvalReport,
        tags=["evaluation"],
    )
    async def get_evaluation(
        run_id: str,
        request: Request,
        container: ApplicationContainer = Depends(get_container),
    ) -> EvalReport:
        try:
            return container.evaluation_service.get(
                run_id, user_id=getattr(request.state, "user_id", None)
            )
        except EvaluationNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Evaluation run not found") from exc

    return app


def _sse(event: str, data: object) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _default_eval_dataset() -> Path:
    return project_root() / "evals" / "datasets" / "core.json"
