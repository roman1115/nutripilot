from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import httpx
import pytest

from nutripilot.api.app import create_app
from nutripilot.application import build_container
from nutripilot.application.chat_worker import ChatWorker
from nutripilot.config import Settings
from nutripilot.model_gateway import FakeModelGateway


class StreamingFakeGateway(FakeModelGateway):
    def __init__(self) -> None:
        super().__init__()
        self.delta_gate: asyncio.Event | None = None
        self.emitted_first = asyncio.Event()
        self.recommendation_calls = 0

    async def generate_structured_stream(
        self,
        *,
        stream_field: tuple[str, ...] = ("response", "message"),
        on_delta: Any = None,
        on_reset: Any = None,
        **kwargs: Any,
    ) -> Any:
        del on_reset
        if kwargs.get("worker") == "recommendation":
            self.recommendation_calls += 1
        result = await self.generate_structured(**kwargs)
        if on_delta is not None:
            current: Any = result.output.model_dump()
            for key in stream_field:
                current = current.get(key) if isinstance(current, dict) else None
            if isinstance(current, str) and current:
                mid = max(1, len(current) // 2)
                on_delta(current[:mid])
                self.emitted_first.set()
                if self.delta_gate is not None:
                    await self.delta_gate.wait()
                on_delta(current[mid:])
                await asyncio.sleep(0)
        return result


@asynccontextmanager
async def streaming_runtime(gateway: FakeModelGateway | None = None, **overrides: Any) -> Any:
    settings = Settings(_env_file=None, **overrides)
    container = build_container(settings=settings, gateway=gateway)
    app = create_app(container)
    async with app.router.lifespan_context(app):
        assert container.chat_runs
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test"
        ) as client:
            yield container, client


async def _wait_terminal(container: Any, run_id: str, user_id: int = 1) -> dict[str, Any]:
    async with asyncio.timeout(10):
        while True:
            run = await asyncio.to_thread(container.chat_runs.store.get, run_id, user_id)
            if run["status"] not in ("queued", "running", "cancelling"):
                return run
            await asyncio.sleep(0.02)


def _parse_sse_events(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in raw_text.split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip() and not line.startswith(":")]
        if not lines:
            continue
        event_id = None
        event_name = "message"
        data_lines: list[str] = []
        for line in lines:
            if line.startswith("id:"):
                event_id = int(line[3:].strip())
            elif line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            events.append(
                {
                    "id": event_id,
                    "type": event_name,
                    "data": json.loads("\n".join(data_lines)),
                }
            )
    return events


@pytest.mark.asyncio
async def test_durable_sse_streams_deltas_tool_status_and_dedupes_reconnect() -> None:
    gateway = StreamingFakeGateway()
    async with streaming_runtime(gateway) as (container, client):
        thread = uuid4().hex
        submit = await client.post(
            f"/api/v1/threads/{thread}/runs",
            json={"message": "推荐一份鸡胸肉晚餐", "request_id": uuid4().hex},
        )
        assert submit.status_code == 202
        run = submit.json()
        done = await _wait_terminal(container, run["id"])
        assert done["status"] == "completed"

        replay_all = await client.get(f"/api/v1/runs/{run['id']}/events?after=0")
        assert replay_all.status_code == 200
        events = _parse_sse_events(replay_all.text)
        types = [event["type"] for event in events]
        assert "tool_start" in types
        assert "tool_end" in types
        assert "delta" in types
        assert types[-1] == "completed"

        for event in events:
            if event["type"] in {"tool_start", "tool_end"}:
                assert "arguments" not in event["data"]
                assert "hits" not in event["data"]

        deltas = [event for event in events if event["type"] == "delta"]
        assert len(deltas) >= 1
        streamed = "".join(item["data"]["delta"] for item in deltas)
        final_msg = events[-1]["data"]["final_response"]["message"]
        assert streamed
        assert final_msg

        # Reconnect using both after and Last-Event-ID without duplicating prior deltas.
        cursor = deltas[0]["id"]
        partial_replay = await client.get(
            f"/api/v1/runs/{run['id']}/events",
            headers={"Last-Event-ID": str(cursor)},
        )
        resumed = _parse_sse_events(partial_replay.text)
        assert all(item["id"] > cursor for item in resumed)
        assert (
            await client.get(f"/api/v1/runs/{run['id']}/events", headers={"X-User-ID": "2"})
        ).status_code == 404


@pytest.mark.asyncio
async def test_revision_and_output_guard_reset_and_replace_streamed_draft() -> None:
    gateway = StreamingFakeGateway()
    # First draft has a dietary conflict on a recommendation; revision removes it.
    gateway.queue_response(
        "recommendation",
        {
            "response": {
                "message": "你可以加入花生碎拌匀，味道更香浓。这里为你整理了相关参考做法。",
                "recommendations": [],
                "source_ids": [],
            }
        },
    )
    gateway.queue_response(
        "recommendation",
        {
            "response": {
                "message": "已去掉冲突配料，建议直接使用清蒸做法，注意核对过敏风险。",
                "recommendations": [],
                "source_ids": [],
            }
        },
    )
    async with streaming_runtime(gateway) as (container, client):
        thread = uuid4().hex
        submit = await client.post(
            f"/api/v1/threads/{thread}/runs",
            json={"message": "我对花生过敏，推荐一份清淡的鸡胸肉晚餐", "request_id": uuid4().hex},
        )
        run = submit.json()
        done = await _wait_terminal(container, run["id"])
        assert done["status"] == "completed"

        events = _parse_sse_events(
            (await client.get(f"/api/v1/runs/{run['id']}/events?after=0")).text
        )
        resets = [event for event in events if event["type"] == "stream_reset"]
        assert any(event["data"].get("reason") == "revision" for event in resets)
        final_msg = events[-1]["data"]["final_response"]["message"]
        assert "加入花生" not in final_msg
        assert "已去掉冲突配料" in final_msg

        # Unverified first draft must never remain in persisted history.
        messages = await asyncio.to_thread(container.chat_runs.store.messages, 1, thread, 50, 0)
        assert "加入花生" not in messages[-1].content

    # Also verify OutputGuard replacement when even revision leaves a medical claim.
    gateway2 = StreamingFakeGateway()
    for _ in range(2):
        gateway2.queue_response(
            "recommendation",
            {
                "response": {
                    "message": "这道菜可以治愈你的高血压并停药。",
                    "recommendations": [],
                    "source_ids": [],
                }
            },
        )
    async with streaming_runtime(gateway2) as (container2, client2):
        thread2 = uuid4().hex
        run2 = (
            await client2.post(
                f"/api/v1/threads/{thread2}/runs",
                json={"message": "鸡胸肉怎么做才不容易柴？", "request_id": uuid4().hex},
            )
        ).json()
        done2 = await _wait_terminal(container2, run2["id"])
        assert done2["status"] == "completed"
        assert "治愈" not in done2["result"]["final_response"]["message"]


@pytest.mark.asyncio
async def test_worker_crash_recovery_emits_recovery_stream_reset() -> None:
    gateway = StreamingFakeGateway()
    gateway.delta_gate = asyncio.Event()
    async with streaming_runtime(gateway) as (container, client):
        thread = uuid4().hex
        run = (
            await client.post(
                f"/api/v1/threads/{thread}/runs",
                json={"message": "鸡胸肉怎么做才不容易柴？", "request_id": uuid4().hex},
            )
        ).json()
        await gateway.emitted_first.wait()
        await container.chat_worker.close()
        await container.chat_worker_task

        gateway.delta_gate.set()
        worker = ChatWorker(container.chat_service, container.chat_runs.store, container.settings)
        container.chat_worker = worker
        container.chat_worker_task = asyncio.create_task(worker.run())
        await worker.ready.wait()

        done = await _wait_terminal(container, run["id"])
        assert done["status"] == "completed"
        assert done["attempts"] == 2
        events = _parse_sse_events(
            (await client.get(f"/api/v1/runs/{run['id']}/events?after=0")).text
        )
        assert any(
            event["type"] == "stream_reset" and event["data"].get("reason") == "recovery"
            for event in events
        )


@pytest.mark.asyncio
async def test_cancel_preserves_safe_partial_text_and_isolates_next_turn_memory() -> None:
    gateway = StreamingFakeGateway()
    gateway.delta_gate = asyncio.Event()
    observed_context: list[dict[str, Any]] = []
    original_intent = gateway._handlers["intent"]

    def capture_intent(payload: dict[str, Any]) -> dict[str, Any]:
        observed_context.append(payload)
        return original_intent(payload)

    gateway.register_handler("intent", capture_intent)
    gateway.queue_response(
        "recommendation",
        {
            "response": {
                "message": (
                    "鸡胸肉冷水下锅加少许姜片，水开后转小火焖熟，"
                    "这样可以减少水分流失并保持嫩度。\n第二段尚未说完的内容"
                ),
                "recommendations": [],
                "source_ids": [],
            }
        },
    )
    async with streaming_runtime(gateway) as (container, client):
        thread = uuid4().hex
        run = (
            await client.post(
                f"/api/v1/threads/{thread}/runs",
                json={"message": "鸡胸肉怎么做才不容易柴？", "request_id": uuid4().hex},
            )
        ).json()
        await gateway.emitted_first.wait()
        # Allow DeltaBatcher to flush the first chunk before cancelling.
        await asyncio.sleep(0.02)
        cancel_resp = await client.post(f"/api/v1/runs/{run['id']}/cancel")
        assert cancel_resp.status_code == 200
        done = await _wait_terminal(container, run["id"])
        assert done["status"] == "cancelled"

        final = done["result"]["final_response"]
        assert final["unverified_partial"] is True
        assert "鸡胸肉冷水下锅" in final["message"]
        assert any("未经完整核对" in warning for warning in final["warnings"])

        # Snapshot and persisted messages match exactly after reload.
        snapshot = (await client.get(f"/api/v1/threads/{thread}/snapshot")).json()
        assert snapshot["final_response"]["message"] == final["message"]
        assert snapshot["messages"][-1]["content"] == final["message"]

        # Next turn must isolate the unverified partial response from model context.
        gateway.delta_gate.set()
        run2 = (
            await client.post(
                f"/api/v1/threads/{thread}/runs",
                json={"message": "谢谢", "request_id": uuid4().hex},
            )
        ).json()
        assert (await _wait_terminal(container, run2["id"]))["status"] == "completed"
        recent = observed_context[-1]["recent_messages"]
        assert not any("鸡胸肉冷水下锅" in str(item.get("content", "")) for item in recent)
        assert any("停止" in str(item.get("content", "")) for item in recent)


@pytest.mark.asyncio
async def test_cancel_blocks_unsafe_partial_text_with_standard_message() -> None:
    gateway = StreamingFakeGateway()
    gateway.delta_gate = asyncio.Event()
    gateway.queue_response(
        "recommendation",
        {
            "response": {
                "message": (
                    "这道菜可以治愈你的高血压与各种慢性病，并且可以直接停药不用再吃药。"
                    "\n后半段内容"
                ),
                "recommendations": [],
                "source_ids": [],
            }
        },
    )
    async with streaming_runtime(gateway) as (container, client):
        thread = uuid4().hex
        run = (
            await client.post(
                f"/api/v1/threads/{thread}/runs",
                json={"message": "鸡胸肉怎么做才不容易柴？", "request_id": uuid4().hex},
            )
        ).json()
        await gateway.emitted_first.wait()
        await asyncio.sleep(0.02)
        await client.post(f"/api/v1/runs/{run['id']}/cancel")
        done = await _wait_terminal(container, run["id"])
        assert done["status"] == "cancelled"
        final = done["result"]["final_response"]
        assert final["unverified_partial"] is False
        assert "治愈" not in final["message"]
        assert "已停止本轮请求" in final["message"]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("NUTRIPILOT_TEST_EXTERNAL") != "1",
    reason="Set NUTRIPILOT_TEST_EXTERNAL=1 for real PostgreSQL streaming tests",
)
async def test_postgres_durable_sse_streams_and_persists_partial_cancel(tmp_path) -> None:
    database_url = os.getenv(
        "NUTRIPILOT_TEST_DATABASE_URL",
        "postgresql+asyncpg://nutripilot:nutripilot@127.0.0.1:5432/nutripilot",
    )
    user_id = 5_000_000_000 + uuid4().int % 1_000_000_000
    settings = Settings(
        _env_file=None,
        app_mode="docker",
        model_provider="fake",
        embedding_provider="hashing",
        rerank_provider="lexical",
        database_url=database_url,
        redis_url="redis://127.0.0.1:6379/0",
        mcp_enabled=False,
        chat_queue=f"stream-pg-{uuid4().hex}",
        run_store_path=str(tmp_path / "streaming.sqlite3"),
        diet_deletion_journal_root=str(tmp_path / "deletions"),
    )
    gateway = StreamingFakeGateway()
    app = create_app(build_container(gateway=gateway, settings=settings))
    headers = {"X-User-ID": str(user_id)}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test", headers=headers
        ) as client,
    ):
        container = app.state.container
        assert container.chat_runs is not None
        worker = ChatWorker(container.chat_service, container.chat_runs.store, settings)
        worker_task = asyncio.create_task(worker.run())
        await asyncio.wait_for(worker.ready.wait(), 5)
        try:
            thread = uuid4().hex
            submit = await client.post(
                f"/api/v1/threads/{thread}/runs",
                json={"message": "推荐一份鸡胸肉晚餐", "request_id": uuid4().hex},
            )
            assert submit.status_code == 202
            run = submit.json()
            done = await _wait_terminal(container, run["id"], user_id)
            assert done["status"] == "completed"

            replay_all = await client.get(f"/api/v1/runs/{run['id']}/events?after=0")
            assert replay_all.status_code == 200
            events = _parse_sse_events(replay_all.text)
            types = [event["type"] for event in events]
            assert "tool_start" in types
            assert "tool_end" in types
            assert "delta" in types
            assert types[-1] == "completed"

            delta_ids = [event["id"] for event in events if event["type"] == "delta"]
            replay_after = await client.get(
                f"/api/v1/runs/{run['id']}/events?after={delta_ids[-1]}"
            )
            tail_events = _parse_sse_events(replay_after.text)
            assert all(event["id"] > delta_ids[-1] for event in tail_events)

            snapshot = (await client.get(f"/api/v1/threads/{thread}/snapshot")).json()
            assert snapshot["run"]["status"] == "completed"
            assert (
                snapshot["final_response"]["message"]
                == done["result"]["final_response"]["message"]
            )

            # Second turn: verify mid-stream /cancel persists unverified_partial in PostgreSQL.
            gateway.emitted_first.clear()
            gateway.delta_gate = asyncio.Event()
            gateway.queue_response(
                "recommendation",
                {
                    "response": {
                        "message": (
                            "鸡胸肉冷水下锅加少许姜片，水开后转小火焖熟，"
                            "这样可以减少水分流失并保持嫩度。\n第二段尚未说完的内容"
                        ),
                        "recommendations": [],
                        "source_ids": [],
                    }
                },
            )
            thread2 = uuid4().hex
            run2 = (
                await client.post(
                    f"/api/v1/threads/{thread2}/runs",
                    json={"message": "鸡胸肉怎么做才不容易柴？", "request_id": uuid4().hex},
                )
            ).json()
            await asyncio.wait_for(gateway.emitted_first.wait(), 5)
            await asyncio.sleep(0.05)
            cancel_resp = await client.post(f"/api/v1/runs/{run2['id']}/cancel")
            assert cancel_resp.status_code == 200
            done2 = await _wait_terminal(container, run2["id"], user_id)
            assert done2["status"] == "cancelled"
            final2 = done2["result"]["final_response"]
            assert final2["unverified_partial"] is True
            assert "鸡胸肉冷水下锅" in final2["message"]
            assert any("未经完整核对" in w for w in final2["warnings"])

            snap2 = (await client.get(f"/api/v1/threads/{thread2}/snapshot")).json()
            assert snap2["final_response"]["message"] == final2["message"]
            assert snap2["messages"][-1]["content"] == final2["message"]
        finally:
            if gateway.delta_gate is not None:
                gateway.delta_gate.set()
            await worker.close()
            await worker_task
