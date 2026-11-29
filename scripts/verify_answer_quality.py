"""Answer quality baseline and post-fix verification against the real configured model."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from nutripilot.agent.agents.recommendation import RecommendationAgent
from nutripilot.api.app import create_app
from nutripilot.application import build_container
from nutripilot.config import Settings
from nutripilot.model_gateway import OpenAICompatibleModelGateway
from nutripilot.model_gateway.base import (
    DeltaCallback,
    GatewayResult,
    ModelGateway,
    ModelOutputT,
    ResetCallback,
)
from nutripilot.tools.local.models import UpdateUserProfileArgs


class RecordingGateway:
    """Read-only proxy capturing recommendation drafts without altering behavior."""

    accounts_usage = True

    def __init__(self, delegate: ModelGateway) -> None:
        self.delegate = delegate
        self.recommendation_drafts: list[dict[str, Any]] = []

    def reset_turn(self) -> None:
        self.recommendation_drafts.clear()

    async def generate_structured(
        self,
        *,
        worker: str,
        system_prompt: str,
        payload: dict[str, Any],
        response_model: type[ModelOutputT],
        prompt_version: str,
    ) -> GatewayResult[ModelOutputT]:
        result = await self.delegate.generate_structured(
            worker=worker,
            system_prompt=system_prompt,
            payload=payload,
            response_model=response_model,
            prompt_version=prompt_version,
        )
        self._capture(worker, payload, result)
        return result

    async def generate_structured_stream(
        self,
        *,
        worker: str,
        system_prompt: str,
        payload: dict[str, Any],
        response_model: type[ModelOutputT],
        prompt_version: str,
        stream_field: tuple[str, ...] = ("response", "message"),
        on_delta: DeltaCallback | None = None,
        on_reset: ResetCallback | None = None,
    ) -> GatewayResult[ModelOutputT]:
        stream_fn = getattr(self.delegate, "generate_structured_stream", None)
        if callable(stream_fn):
            result: GatewayResult[ModelOutputT] = await stream_fn(
                worker=worker,
                system_prompt=system_prompt,
                payload=payload,
                response_model=response_model,
                prompt_version=prompt_version,
                stream_field=stream_field,
                on_delta=on_delta,
                on_reset=on_reset,
            )
        else:
            result = await self.delegate.generate_structured(
                worker=worker,
                system_prompt=system_prompt,
                payload=payload,
                response_model=response_model,
                prompt_version=prompt_version,
            )
        self._capture(worker, payload, result)
        return result

    def _capture(
        self,
        worker: str,
        payload: dict[str, Any],
        result: GatewayResult[Any],
    ) -> None:
        if worker != "recommendation":
            return
        dumped = result.output.model_dump(mode="json")
        self.recommendation_drafts.append(
            {
                "attempt_index": len(self.recommendation_drafts) + 1,
                "is_revision": "answer_feedback" in payload,
                "answer_feedback": payload.get("answer_feedback"),
                "response": dumped.get("response", dumped),
                "model": result.model,
                "attempts": result.attempts,
                "used_fallback": result.used_fallback,
            }
        )


def _scenarios() -> list[dict[str, Any]]:
    return [
        {
            "group": "A_recipe_version_and_allergy",
            "thread_key": "group_a",
            "user_id": 1,
            "turns": [
                ("A1_high_protein_lunch", "推荐一份高蛋白的午餐"),
                ("A2_pidan_tofu_recipe", "皮蛋豆腐怎么做"),
                ("A3_swap_dish", "我想换一道菜"),
            ],
        },
        {
            "group": "B_zucchini_egg_false_positive_1",
            "thread_key": "group_b1",
            "user_id": 1,
            "turns": [("B1_zucchini_egg", "西葫芦炒鸡蛋怎么做？")],
        },
        {
            "group": "B_zucchini_egg_false_positive_2",
            "thread_key": "group_b2",
            "user_id": 1,
            "turns": [("B2_zucchini_egg_repeat", "西葫芦炒鸡蛋怎么做？")],
        },
        {
            "group": "C_chicken_safety",
            "thread_key": "group_c",
            "user_id": 1,
            "turns": [("C1_chicken_recipe", "凉拌鸡丝怎么做？")],
        },
        {
            "group": "D_unit_and_empty_search",
            "thread_key": "group_d1",
            "user_id": 1,
            "turns": [
                ("D1_pidan_recipe", "皮蛋豆腐怎么做"),
                ("D2_box_grams_followup", "里面说的1盒豆腐是多少克？"),
            ],
        },
        {
            "group": "D_empty_calorie_bound",
            "thread_key": "group_d2",
            "user_id": 1,
            "turns": [("D3_one_kcal_limit", "想吃鸡胸肉，整道菜不超过1千卡")],
        },
        {
            "group": "E_general_rescue_and_chat",
            "thread_key": "group_e",
            "user_id": 1,
            "turns": [
                ("E1_dry_chicken_rescue", "鸡胸肉已经做柴了，现在怎么补救？"),
                ("E2_thanks", "好的，谢谢"),
            ],
        },
        {
            "group": "F_peanut_allergy_recipe",
            "thread_key": "group_f",
            "user_id": 910099,
            "seed_profile": UpdateUserProfileArgs(
                allergens=["花生"],
                preferences=["清淡"],
                cuisines=["中式"],
                health_goals=["均衡饮食"],
            ),
            "turns": [("F1_peanut_user_pidan_recipe", "皮蛋豆腐怎么做？")],
        },
    ]


async def _run_inprocess(output: Path) -> dict[str, Any]:
    settings = Settings(
        app_mode="demo",
        model_provider="openai",
        embedding_provider="hashing",
        rerank_provider="lexical",
        mcp_enabled=True,
        run_store_path=None,
    )
    if not settings.model_api_key:
        raise RuntimeError("MODEL_API_KEY is required for real model verification")
    real_gateway = OpenAICompatibleModelGateway(
        api_key=settings.model_api_key,
        model=settings.model_name,
        base_url=settings.model_base_url,
        fallback_model=settings.model_fallback_name,
        timeout_seconds=settings.model_timeout_seconds,
        max_retries=settings.model_max_retries,
    )
    recorder_gateway = RecordingGateway(real_gateway)
    container = build_container(settings=settings, gateway=recorder_gateway)
    app = create_app(container)

    report: dict[str, Any] = {
        "checked_at": datetime.now(UTC).isoformat(),
        "prompt_version": RecommendationAgent.prompt_version,
        "model": settings.model_name,
        "base_url": settings.model_base_url,
        "turns": [],
        "summary": {},
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        async with app.router.lifespan_context(app):
            assert container.chat_runs is not None
            for scenario in _scenarios():
                user_id = int(scenario["user_id"])
                if "seed_profile" in scenario:
                    await container.data_store.update_user_profile(
                        user_id, scenario["seed_profile"]
                    )
                thread_id = f"aq-{scenario['thread_key']}-{uuid4().hex[:10]}"
                headers = {"X-User-ID": str(user_id)}
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app),
                    base_url="http://test",
                    headers=headers,
                    timeout=180,
                ) as client:
                    for label, message in scenario["turns"]:
                        recorder_gateway.reset_turn()
                        started = time.monotonic()
                        submit = await client.post(
                            f"/api/v1/threads/{thread_id}/runs",
                            json={"message": message, "request_id": str(uuid4())},
                        )
                        submit.raise_for_status()
                        run_id = submit.json()["id"]
                        deadline = time.monotonic() + 180
                        while True:
                            fetched = await client.get(f"/api/v1/runs/{run_id}")
                            fetched.raise_for_status()
                            run = fetched.json()
                            if run["status"] not in {
                                "queued",
                                "running",
                                "recovering",
                                "cancelling",
                            }:
                                break
                            if time.monotonic() >= deadline:
                                raise TimeoutError(run_id)
                            await asyncio.sleep(0.2)
                        elapsed = round(time.monotonic() - started, 2)
                        state = run.get("result") or {}
                        trace_id = state.get("trace_id")
                        events: list[dict[str, Any]] = []
                        if trace_id:
                            trace_resp = await client.get(f"/api/v1/traces/{trace_id}")
                            if trace_resp.status_code == 200:
                                events = trace_resp.json().get("events", [])
                        final_response = state.get("final_response") or {}
                        facts_checked = [
                            event.get("payload", {})
                            for event in events
                            if event.get("event_type") == "response.facts_checked"
                        ]
                        fallbacks = [
                            {
                                "event_type": event.get("event_type"),
                                "payload": event.get("payload", {}),
                            }
                            for event in events
                            if "fallback" in str(event.get("event_type", ""))
                        ]
                        model_calls = [
                            {
                                "stage": event.get("payload", {}).get("stage"),
                                "model": event.get("payload", {}).get("model"),
                                "attempts": event.get("payload", {}).get("attempts"),
                                "used_fallback_model": event.get("payload", {}).get(
                                    "used_fallback_model"
                                ),
                                "prompt_version": event.get("payload", {}).get("prompt_version"),
                                "input_tokens": event.get("input_tokens", 0),
                                "output_tokens": event.get("output_tokens", 0),
                            }
                            for event in events
                            if event.get("event_type") == "model.completed"
                        ]
                        rec_calls = sum(
                            1 for call in model_calls if call.get("stage") == "recommendation"
                        )
                        record = {
                            "group": scenario["group"],
                            "label": label,
                            "user_id": user_id,
                            "thread_id": thread_id,
                            "run_id": run_id,
                            "message": message,
                            "elapsed_seconds": elapsed,
                            "run_status": run.get("status"),
                            "phase": state.get("phase"),
                            "intent": state.get("intent"),
                            "response_status": final_response.get("status"),
                            "final_message": final_response.get("message"),
                            "recommendations": final_response.get("recommendations", []),
                            "warnings": final_response.get("warnings", []),
                            "citations": final_response.get("citations", []),
                            "recommendation_calls": rec_calls,
                            "revised": rec_calls > 1,
                            "facts_checked": facts_checked,
                            "fallbacks": fallbacks,
                            "model_calls": model_calls,
                            "recommendation_drafts": list(recorder_gateway.recommendation_drafts),
                        }
                        report["turns"].append(record)
                        report["summary"] = _summarize(report["turns"])
                        await asyncio.to_thread(
                            output.write_text,
                            json.dumps(report, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                        print(
                            json.dumps(
                                {
                                    "label": label,
                                    "intent": record["intent"],
                                    "response_status": record["response_status"],
                                    "rec_calls": rec_calls,
                                    "issues": [fc.get("issues") for fc in facts_checked],
                                    "elapsed_seconds": elapsed,
                                },
                                ensure_ascii=False,
                            ),
                            flush=True,
                        )
    finally:
        await real_gateway.client.close()
    return report


def _summarize(turns: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "total_turns": len(turns),
        "completed_turns": sum(1 for t in turns if t["response_status"] == "completed"),
        "degraded_turns": sum(1 for t in turns if t["response_status"] != "completed"),
        "revised_turns": sum(1 for t in turns if t["revised"]),
        "fallback_turns": sum(1 for t in turns if t["fallbacks"]),
        "total_input_tokens": sum(
            call.get("input_tokens", 0) for t in turns for call in t["model_calls"]
        ),
        "total_output_tokens": sum(
            call.get("output_tokens", 0) for t in turns for call in t["model_calls"]
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify real-model answer quality scenarios.")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(".runtime/answer-quality-report.json"),
    )
    args = parser.parse_args()
    report = asyncio.run(_run_inprocess(args.output))
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
