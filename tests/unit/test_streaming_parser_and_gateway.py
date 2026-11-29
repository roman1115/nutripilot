from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from openai import APIConnectionError

from nutripilot.agent.contracts import RecommendationOutput
from nutripilot.model_gateway import OpenAICompatibleModelGateway
from nutripilot.model_gateway.budget import ExecutionLimitExceeded, execution_budget
from nutripilot.model_gateway.stream_parser import JsonStringFieldExtractor


def _valid_recommendation_json(message: str = "推荐这道清淡菜。") -> str:
    return json.dumps(
        {
            "response": {
                "message": message,
                "status": "completed",
                "recommendations": [],
                "source_ids": [],
                "calculations": [],
            }
        },
        ensure_ascii=False,
    )


def test_extractor_handles_single_char_chunks_escapes_and_surrogate_pairs() -> None:
    payload = {
        "response": {
            "message": '第一行\n第二行 "引号" \\反斜杠/ 😀',
            "status": "completed",
            "recommendations": [],
        }
    }
    raw = json.dumps(payload, ensure_ascii=True)
    assert "\\ud83d\\ude00" in raw.lower()
    extractor = JsonStringFieldExtractor(("response", "message"))
    chunks = [extractor.feed(ch) for ch in raw]
    assert "".join(chunks) == payload["response"]["message"]
    assert extractor.emitted is True


def test_extractor_supports_arbitrary_key_order_and_ignores_nested_same_name() -> None:
    raw = json.dumps(
        {
            "meta": {"response": {"message": "不应泄露的内部字段"}},
            "response": {
                "status": "completed",
                "recommendations": [{"meal_id": 1, "name": "清蒸鱼", "message": "嵌套无关"}],
                "message": "最终展示给用户的正文",
                "source_ids": ["meal:1"],
            },
        },
        ensure_ascii=False,
    )
    extractor = JsonStringFieldExtractor(("response", "message"))
    out = []
    for start in range(0, len(raw), 5):
        out.append(extractor.feed(raw[start : start + 5]))
    assert "".join(out) == "最终展示给用户的正文"


def test_extractor_emits_nothing_for_invalid_json() -> None:
    extractor = JsonStringFieldExtractor(("response", "message"))
    assert extractor.feed("not json at all {\"response\":{\"message\":\"oops\"") == ""
    assert extractor.emitted is False
    assert extractor.failed is True


class _FakeStream:
    def __init__(self, chunks: list[Any], *, fail_after: int | None = None) -> None:
        self._chunks = list(chunks)
        self._fail_after = fail_after
        self._index = 0
        self.closed = False

    def __aiter__(self) -> _FakeStream:
        return self

    async def __anext__(self) -> Any:
        if self._fail_after is not None and self._index >= self._fail_after:
            raise APIConnectionError(request=SimpleNamespace())  # type: ignore[arg-type]
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        item = self._chunks[self._index]
        self._index += 1
        await asyncio.sleep(0)
        return item

    async def close(self) -> None:
        self.closed = True


def _make_chunks(text: str, *, include_usage: bool = True, step: int = 7) -> list[Any]:
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=text[i : i + step]))],
            usage=None,
        )
        for i in range(0, len(text), step)
    ]
    if include_usage:
        chunks.append(
            SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45),
            )
        )
    return chunks


@pytest.mark.asyncio
async def test_gateway_stream_emits_deltas_and_accounts_usage() -> None:
    valid = _valid_recommendation_json("清炒时蔬比较清爽，适合晚餐。")
    stream = _FakeStream(_make_chunks(valid, include_usage=True))
    captured_requests: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> Any:
        captured_requests.append(kwargs)
        return stream

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    gateway = OpenAICompatibleModelGateway(api_key="test", model="qwen-plus", client=client)
    deltas: list[str] = []
    resets: list[str] = []

    with execution_budget(seconds=10, tokens=5000) as budget:
        result = await gateway.generate_structured_stream(
            worker="recommendation",
            system_prompt="test",
            payload={"user_message": "推荐晚餐"},
            response_model=RecommendationOutput,
            prompt_version="recommendation-v60",
            on_delta=deltas.append,
            on_reset=resets.append,
        )
        assert budget.input_tokens == 120
        assert budget.output_tokens == 45

    assert captured_requests[0]["stream"] is True
    assert captured_requests[0]["stream_options"] == {"include_usage": True}
    assert "".join(deltas) == "清炒时蔬比较清爽，适合晚餐。"
    assert resets == []
    assert stream.closed is True
    assert result.usage.total_tokens == 165


@pytest.mark.asyncio
async def test_gateway_stream_resets_before_retry_and_fallback() -> None:
    broken_json = '{"response":{"message":"半截错误草稿'
    valid = _valid_recommendation_json("重试后的完整回答。")
    streams = [
        _FakeStream(_make_chunks(broken_json, include_usage=False), fail_after=4),
        _FakeStream(_make_chunks(valid, include_usage=True)),
    ]

    async def create(**kwargs: Any) -> Any:
        return streams.pop(0)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    gateway = OpenAICompatibleModelGateway(
        api_key="test", model="primary", fallback_model="fallback", max_retries=0, client=client
    )
    deltas: list[str] = []
    resets: list[str] = []

    result = await gateway.generate_structured_stream(
        worker="recommendation",
        system_prompt="test",
        payload={"user_message": "推荐"},
        response_model=RecommendationOutput,
        prompt_version="recommendation-v60",
        on_delta=deltas.append,
        on_reset=resets.append,
    )

    assert resets == ["retry"]
    assert result.model == "fallback"
    assert result.used_fallback is True
    assert result.output.response.message == "重试后的完整回答。"
    assert "".join(deltas).endswith("重试后的完整回答。")


@pytest.mark.asyncio
async def test_gateway_stream_closes_upstream_on_cancellation_and_deadline() -> None:
    valid = _valid_recommendation_json("这是一段较长的流式响应内容，用来测试取消时及时关闭连接。")
    stream = _FakeStream(_make_chunks(valid, step=4))

    async def create(**kwargs: Any) -> Any:
        return stream

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    gateway = OpenAICompatibleModelGateway(api_key="test", model="primary", client=client)

    seen = 0

    def on_delta(_chunk: str) -> None:
        nonlocal seen
        seen += 1
        if seen >= 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await gateway.generate_structured_stream(
            worker="recommendation",
            system_prompt="test",
            payload={"user_message": "推荐"},
            response_model=RecommendationOutput,
            prompt_version="recommendation-v60",
            on_delta=on_delta,
        )
    assert stream.closed is True

    expired_stream = _FakeStream(_make_chunks(valid, step=4))

    async def expired_create(**_kw: Any) -> Any:
        return expired_stream

    client2 = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=expired_create))
    )
    gateway2 = OpenAICompatibleModelGateway(api_key="test", model="primary", client=client2)
    with execution_budget(seconds=0.001, tokens=5000):
        await asyncio.sleep(0.01)
        with pytest.raises(ExecutionLimitExceeded):
            await gateway2.generate_structured_stream(
                worker="recommendation",
                system_prompt="test",
                payload={"user_message": "推荐"},
                response_model=RecommendationOutput,
                prompt_version="recommendation-v60",
            )
