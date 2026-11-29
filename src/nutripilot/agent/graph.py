"""The single LangGraph Supervisor for the online Agent workflow."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from anyio import CancelScope
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from nutripilot.agent.agents import IntentAgent, PlannerAgent, RecommendationAgent
from nutripilot.agent.nodes import (
    BlockedResponseNode,
    BudgetExceededNode,
    ClarifyNode,
    ConfirmationNode,
    OutputGuardNode,
    RiskNode,
    ScopeResponseNode,
    ToolExecutionNode,
)
from nutripilot.agent.nodes.diet import DietCommitNode
from nutripilot.agent.nodes.diet_tools import DietToolsNode
from nutripilot.agent.personal_meals import PersonalMealRecommendation
from nutripilot.agent.routing import (
    route_after_confirmation,
    route_after_intent,
    route_after_planner,
    route_after_risk,
    route_after_tool,
    route_entry,
)
from nutripilot.agent.state import AgentState, state_identity
from nutripilot.agent.streaming import stream_tracking
from nutripilot.domain.enums import Intent, Phase
from nutripilot.domain.execution import current_execution
from nutripilot.domain.models import DietMemoryReference, FinalResponse
from nutripilot.infrastructure.checkpointer import FencedCheckpointer
from nutripilot.memory.nodes import MemoryNodes, finalized_update
from nutripilot.model_gateway import ModelGateway
from nutripilot.model_gateway.budget import (
    BudgetedModelGateway,
    ExecutionLimitExceeded,
    execution_budget,
)
from nutripilot.safety import OutputGuard, RiskGuard, merge_dietary_terms
from nutripilot.safety.guards import extract_declared_allergens
from nutripilot.tools import ToolExecutor
from nutripilot.tracing import TraceRecorder

if TYPE_CHECKING:
    from nutripilot.application.diet_management import DietManagement


class AgentGraph:
    """Typed facade around LangGraph's compiled runnable."""

    def __init__(
        self,
        compiled: Any,
        recorder: TraceRecorder,
        deadline_seconds: float,
        token_budget: int,
        memory: MemoryNodes,
        recursion_limit: int,
        diet: DietManagement | None = None,
    ) -> None:
        self.compiled = compiled
        self.recorder = recorder
        self.deadline_seconds = deadline_seconds
        self.token_budget = token_budget
        self.memory = memory
        self.recursion_limit = recursion_limit
        self.diet_commit = DietCommitNode(diet) if diet else None

    async def ainvoke(self, state: AgentState, config: dict[str, Any]) -> AgentState:
        config = {"recursion_limit": self.recursion_limit, **config}
        with execution_budget(
            seconds=self.deadline_seconds, tokens=self.token_budget,
            context_window=self.memory.context_window,
        ):
            try:
                async with asyncio.timeout(self.deadline_seconds):
                    result = await self.compiled.ainvoke(state, config=config, durability="sync")
                return cast("AgentState", result)
            except (TimeoutError, ExecutionLimitExceeded) as exc:
                code = exc.code if isinstance(exc, ExecutionLimitExceeded) else "DEADLINE_EXCEEDED"
                return await self._terminate(state, config, code)
            except asyncio.CancelledError:
                with CancelScope(shield=True):
                    await self._terminate(state, config, "CANCELLED")
                raise

    async def aget_state(self, config: dict[str, Any]) -> AgentState | None:
        snapshot = await self.compiled.aget_state(config)
        values = getattr(snapshot, "values", None)
        return cast("AgentState", values) if values else None

    async def astream_durable(
        self,
        state: AgentState,
        config: dict[str, Any],
        *,
        seconds: float,
        tokens: int,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Resume a checkpoint without creating another turn or treating shutdown as stop."""
        config = {"recursion_limit": self.recursion_limit, **config}
        snapshot = await self.compiled.aget_state(config)
        previous = getattr(snapshot, "values", {}) or {}
        same_run = previous.get("run_id") == state["run_id"]
        if same_run and not snapshot.next:
            return
        graph_input = None if same_run else state
        with (
            stream_tracking() as tracker,
            execution_budget(
                seconds=seconds, tokens=tokens, context_window=self.memory.context_window,
            ),
        ):
            try:
                async with asyncio.timeout(seconds):
                    async for chunk in self.compiled.astream(
                        graph_input,
                        config=config,
                        stream_mode=["updates", "custom"],
                        durability="sync",
                    ):
                        for event_type, payload in _iter_stream_events(chunk, state):
                            yield event_type, payload
            except (TimeoutError, ExecutionLimitExceeded) as exc:
                code = exc.code if isinstance(exc, ExecutionLimitExceeded) else "DEADLINE_EXCEEDED"
                await self._terminate(state, config, code)
            except asyncio.CancelledError:
                execution = current_execution.get()
                if execution is None or not execution.suspend:
                    with CancelScope(shield=True):
                        await self._terminate(
                            state, config, "CANCELLED", partial_text=tracker.text()
                        )
                raise

    async def astream_updates(
        self,
        state: AgentState,
        config: dict[str, Any],
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        config = {"recursion_limit": self.recursion_limit, **config}
        with (
            stream_tracking() as tracker,
            execution_budget(
                seconds=self.deadline_seconds, tokens=self.token_budget,
                context_window=self.memory.context_window,
            ),
        ):
            try:
                async with asyncio.timeout(self.deadline_seconds):
                    async for chunk in self.compiled.astream(
                        state,
                        config=config,
                        stream_mode=["updates", "custom"],
                        durability="sync",
                    ):
                        for event_type, payload in _iter_stream_events(chunk, state):
                            yield event_type, payload
            except (TimeoutError, ExecutionLimitExceeded) as exc:
                code = exc.code if isinstance(exc, ExecutionLimitExceeded) else "DEADLINE_EXCEEDED"
                terminated = await self._terminate(state, config, code)
                yield "progress", _node_progress_payload(
                    state, "budget", cast("dict[str, Any]", terminated)
                )
            except asyncio.CancelledError:
                with CancelScope(shield=True):
                    await self._terminate(
                        state, config, "CANCELLED", partial_text=tracker.text()
                    )
                raise

    def _record_termination(self, state: AgentState, code: str) -> None:
        self.recorder.record(
            trace_id=state["trace_id"],
            thread_id=state["thread_id"],
            turn_id=state["turn_id"],
            user_id=state["user_id"],
            event_type=f"execution.{code.lower()}",
            component="Supervisor",
            phase_after=Phase.FAILED.value,
            payload={"code": code},
        )

    async def _terminate(
        self,
        state: AgentState,
        config: dict[str, Any],
        code: str,
        *,
        partial_text: str | None = None,
    ) -> AgentState:
        current = await self.aget_state(config)
        if current and current.get("run_id") == state.get("run_id") and (
            current.get("turn_id") == state.get("turn_id")
        ):
            state = current
        elif current:
            state = cast("AgentState", {**current, **state})
        self._record_termination(state, code)
        response = (
            _partial_cancelled_response(state, partial_text.strip())
            if code == "CANCELLED" and partial_text and partial_text.strip()
            else _termination_response(state, code)
        )
        update: dict[str, Any] = {
            **state_identity(state),
            "phase": Phase.FAILED.value,
            "pending_tool_calls": [],
            "requires_confirmation": False,
            "error": {"code": code, "retryable": False},
            "final_response": response.model_dump(mode="json"),
        }
        if state.get("run_id"):
            update["run_id"] = state["run_id"]
        final_state = cast("AgentState", {**state, **update})
        memory_update = finalized_update(final_state)
        await self.compiled.aupdate_state(
            config,
            {
                **state, **update, **memory_update,
                "messages": [*state.get("messages", []), *memory_update["messages"]],
            },
            as_node="memory_finalize",
        )
        final = await self.aget_state(config)
        assert final is not None
        return final


def create_agent_graph(
    *,
    gateway: ModelGateway,
    tool_executor: ToolExecutor,
    recorder: TraceRecorder,
    checkpointer: Any | None = None,
    max_tool_steps: int = 8,
    deadline_seconds: float = 90,
    token_budget: int = 24000,
    context_window: int = 32768,
    diet: DietManagement | None = None,
) -> AgentGraph:
    """Build the deterministic graph with three online LLM Worker Agents."""

    gateway = BudgetedModelGateway(gateway)
    intent = IntentAgent(gateway, recorder)
    planner = PlannerAgent(gateway, recorder, tool_executor.registry)
    personal = PersonalMealRecommendation(diet, tool_executor, gateway, recorder) if diet else None
    recommendation = RecommendationAgent(gateway, recorder, personal)
    risk = RiskNode(RiskGuard(), recorder)
    blocked = BlockedResponseNode(recorder)
    scope = ScopeResponseNode(recorder)
    clarify = ClarifyNode(recorder)
    tool = ToolExecutionNode(tool_executor, recorder, diet)
    confirmation = ConfirmationNode(recorder, diet)
    output = OutputGuardNode(OutputGuard(), recorder)
    budget = BudgetExceededNode(recorder)
    memory = MemoryNodes(gateway, recorder, context_window=context_window)

    graph = StateGraph(AgentState)
    graph.add_node("memory_load", memory.load)
    graph.add_node("context_prepare", memory.prepare)
    graph.add_node("summarize", memory.summarize)
    graph.add_node("context_freeze", memory.freeze)
    graph.add_node("memory_finalize", memory.finalize)
    graph.add_node("history_recall", memory.recall)
    graph.add_node("risk", risk.run)
    graph.add_node("blocked", blocked.run)
    graph.add_node("intent", intent.run)
    graph.add_node("scope", scope.run)
    graph.add_node("clarify", clarify.run)
    graph.add_node("planner", planner.run)
    graph.add_node("tool", tool.run)
    graph.add_node("confirmation", confirmation.run)
    graph.add_node("recommendation", recommendation.run)
    graph.add_node("output_guard", output.run)
    graph.add_node("budget", budget.run)
    graph.add_node("tool_failure", tool_failure)
    if diet is not None:
        graph.add_node("diet_commit", DietCommitNode(diet).run)
        graph.add_edge("diet_commit", "memory_finalize")
        graph.add_node("diet_tools", DietToolsNode(diet, tool_executor, gateway).run)
        graph.add_edge("diet_tools", "memory_finalize")

    graph.add_edge(START, "memory_load")
    graph.add_conditional_edges(
        "memory_load", route_entry, {"risk": "risk", "confirmation": "confirmation"}
    )
    graph.add_conditional_edges(
        "risk", route_after_risk,
        {"blocked": "blocked", "intent": "context_prepare", "explicit_intent": "intent"},
    )
    graph.add_conditional_edges(
        "context_prepare",
        lambda state: "summarize" if state.get("compression_requested") else "context_freeze",
        {"summarize": "summarize", "context_freeze": "context_freeze"},
    )
    graph.add_edge("summarize", "context_freeze")
    graph.add_edge("context_freeze", "intent")
    graph.add_conditional_edges(
        "intent",
        lambda state: "history_recall"
        if state.get("history_query") and not state.get("history_recalled")
        else route_after_intent(state),
        {"scope": "scope", "clarify": "clarify", "planner": "planner",
         "recommendation": "recommendation", "history_recall": "history_recall",
         "diet_tools": "diet_tools" if diet is not None else "scope"},
    )
    graph.add_edge("history_recall", "intent")
    graph.add_conditional_edges(
        "planner",
        partial(route_after_planner, max_tool_steps=max_tool_steps),
        {
            "tool": "tool",
            "recommendation": "recommendation",
            "budget": "budget",
            "tool_failure": "tool_failure",
        },
    )
    graph.add_conditional_edges(
        "tool",
        partial(route_after_tool, max_tool_steps=max_tool_steps),
        {
            "confirmation": "confirmation",
            "planner": "planner",
            "recommendation": "recommendation",
            "budget": "budget",
            "tool_failure": "tool_failure",
        },
    )
    graph.add_conditional_edges(
        "confirmation",
        route_after_confirmation,
        {"tool": "tool", "end": "memory_finalize", **(
            {"diet_commit": "diet_commit"} if diet is not None else {}
        )},
    )
    graph.add_edge("recommendation", "output_guard")
    for node in ("blocked", "scope", "clarify", "output_guard", "budget", "tool_failure"):
        graph.add_edge(node, "memory_finalize")
    graph.add_edge("memory_finalize", END)

    return AgentGraph(
        graph.compile(checkpointer=FencedCheckpointer(checkpointer or InMemorySaver())),
        recorder,
        deadline_seconds,
        token_budget,
        memory,
        3 * max_tool_steps + 16,
        diet,
    )


async def tool_failure(state: AgentState) -> dict[str, Any]:
    results = state.get("tool_results", [])
    error = state.get("error") or (results[-1].get("error") if results else None) or {}
    code = error.get("code")
    candidates = error.get("details", {}).get("candidates", [])
    clarification = code in {"MEAL_NAME_AMBIGUOUS", "MEAL_NOT_FOUND"}
    if code == "MEAL_NAME_AMBIGUOUS":
        names = [item["name"] for item in candidates if isinstance(item, dict) and "name" in item]
        message = f"请确认你要查询的是哪一道餐食：{'、'.join(names)}。"
    elif code == "MEAL_NOT_FOUND":
        label = "做法" if state.get("intent") == Intent.RECIPE_QUERY.value else "营养"
        message = f"没有找到该菜品的可靠{label}记录，请提供完整菜名后再试。"
    elif code == "RECIPE_NOT_FOUND":
        message = "这道菜尚未收录有来源的做法，暂时无法提供可靠步骤。"
    elif code == "MEAL_RETIRED":
        message = "餐单中有菜品已退役，本次没有保存新餐单，请重新生成菜品安排。"
    elif code == "PLAN_CANDIDATES_INSUFFICIENT":
        message = str(error.get("message") or "符合当前条件的来源菜谱不足，无法生成餐单。")
    else:
        message = "本次工具调用未能完成，已停止重复尝试，请调整需求后重试。"
    response = FinalResponse(
        status="needs_clarification" if clarification else "degraded",
        message=message,
        suggested_actions=[
            item["name"] for item in candidates if isinstance(item, dict) and "name" in item
        ],
    )
    return {
        "phase": Phase.CLARIFY.value if clarification else Phase.FAILED.value,
        "pending_tool_calls": [],
        "requires_confirmation": False,
        "error": error,
        "final_response": response.model_dump(mode="json"),
    }


def _node_progress_payload(
    state: AgentState, node: str, update: dict[str, Any]
) -> dict[str, Any]:
    return {
        "node": node,
        "component": node,
        "phase": update.get("phase"),
        "status": "completed",
        "thread_id": state["thread_id"],
        "turn_id": state["turn_id"],
        "trace_id": state["trace_id"],
    }


def _iter_stream_events(chunk: Any, state: AgentState) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    if isinstance(chunk, tuple) and len(chunk) == 2:
        mode, data = chunk
        if mode == "custom" and isinstance(data, tuple) and len(data) == 2:
            event_type, payload = data
            if isinstance(event_type, str) and isinstance(payload, dict):
                events.append((event_type, cast("dict[str, Any]", payload)))
        elif mode == "updates" and isinstance(data, dict):
            for node, update in data.items():
                if isinstance(node, str) and isinstance(update, dict):
                    payload = _node_progress_payload(
                        state, node, cast("dict[str, Any]", update)
                    )
                    events.append(("progress", payload))
    elif isinstance(chunk, dict):
        for node, update in chunk.items():
            if isinstance(node, str) and isinstance(update, dict):
                payload = _node_progress_payload(
                    state, node, cast("dict[str, Any]", update)
                )
                events.append(("progress", payload))
    return events


def _termination_diet_context(state: AgentState, code: str) -> DietMemoryReference | None:
    if (
        state.get("intent") == Intent.DIET_MANAGEMENT.value
        or state.get("diet_operation")
        or state.get("pending_diet_preview_ref")
    ):
        return DietMemoryReference(state="cancelled" if code == "CANCELLED" else "failed")
    return None


def _termination_response(state: AgentState, code: str) -> FinalResponse:
    return FinalResponse(
        status="degraded",
        message=(
            "已停止本轮请求。已经完成的数据写入不会因停止而撤销，请核对已保存计划。"
            if code == "CANCELLED"
            else "本次请求达到总时限，已停止继续调用。"
            if code == "DEADLINE_EXCEEDED"
            else "本次请求达到 Token 预算，已停止继续调用。"
            if code == "TOKEN_BUDGET_EXCEEDED"
            else "本次资料超出模型上下文容量，请缩小问题范围后重试。"
            if code == "CONTEXT_WINDOW_EXCEEDED"
            else "历史资料尚未完整载入，本次未继续生成，请缩小历史范围后重试。"
            if code == "CONTEXT_HISTORY_INCOMPLETE"
            else "本次任务恢复次数已达上限，请重试。"
            if code == "RECOVERY_LIMIT_EXCEEDED"
            else "本次任务执行失败，请重试；已完成的数据写入仍保留。"
        ),
        suggested_actions=["缩小需求范围后重试"],
        diet_context=_termination_diet_context(state, code),
    )


def _partial_cancelled_response(state: AgentState, partial: str) -> FinalResponse:
    declared = merge_dietary_terms(state.get("dietary_constraints", {}).get("allergens"))
    exclusions = merge_dietary_terms(
        declared,
        state.get("dietary_constraints", {}).get("excluded_ingredients"),
        state.get("slots", {}).get("allergens"),
        state.get("slots", {}).get("dislikes"),
        state.get("slots", {}).get("excluded_ingredients"),
    )
    candidate = FinalResponse(
        status="degraded",
        message=partial,
        unverified_partial=True,
        warnings=[
            "已停止生成；以上为中断前输出的部分内容，未经完整核对。"
            "已经完成的数据写入不会因停止而撤销，请核对已保存计划。"
        ],
        suggested_actions=["缩小需求范围后重试"],
        diet_context=_termination_diet_context(state, "CANCELLED"),
    )
    guarded, _ = OutputGuard().validate(
        candidate,
        allowed_meal_ids=set(),
        dietary_exclusions=exclusions,
    )
    has_unverified_allergy_claim = bool(re.search(r"你.{0,16}过敏", partial)) and (
        not (claimed := extract_declared_allergens(partial)) or bool(set(claimed) - set(declared))
    )
    has_false_safety_claim = bool(
        re.search(r"(?:不含|没有|无)(?:任何|常见|已知)?过敏原", partial)
        or re.search(r"你.{0,16}(?:患有|确诊)|治愈|替代药物|停药|处方", partial)
    )
    if guarded.status == "blocked" or has_unverified_allergy_claim or has_false_safety_claim:
        return _termination_response(state, "CANCELLED")
    return guarded
