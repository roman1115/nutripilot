"""Evidence-bound prose, kept separate from canonical meal facts."""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from typing import Any

from nutripilot.agent.agents.base import compact_tool_results
from nutripilot.agent.contracts import (
    AnswerReview,
    RecommendationDraft,
    contains_evidence_quote,
)
from nutripilot.agent.grounding import _meal_records, ground_recommendation_facts
from nutripilot.agent.state import AgentState
from nutripilot.domain.enums import Intent
from nutripilot.domain.models import Citation, FinalResponse
from nutripilot.safety import OutputGuard, has_dietary_conflict, merge_dietary_terms
from nutripilot.safety.dietary import match_ingredient, meets_ingredient_requirements
from nutripilot.safety.guards import (
    CHICKEN_SAFETY_REFERENCE,
    dietary_prose_conflicts,
    extract_declared_allergens,
)

_RECOMMENDATION_INTENTS = {
    Intent.MEAL_RECOMMENDATION.value, Intent.MEAL_ADJUSTMENT.value, Intent.MEAL_PLAN.value,
}
_DOMAIN_INTENTS = {Intent.FOOD_QUESTION.value, Intent.CONVERSATION.value}
_NUMBER_UNITS = {
    "calories_kcal": "kcal", "protein_g": "g",
    "fat_g": "g", "fiber_g": "g", "carbohydrates_g": "g", "serving_size_g": "g",
    "sodium_mg": "mg", "serving_weight_g": "g", "input_weight_range_g": "g",
    "prep_minutes": "分钟",
    "price_cny": "元", "temperature_c": "℃",
    "humidity_percent": "%",
    "fat_reduction_g": "g", "fat_reduction_percent": "%",
    "protein_increase_g": "g", "protein_increase_percent": "%",
    "change_percent": "%",
}
_NUTRIENT_FIELDS = {
    "calories_kcal", "protein_g", "fat_g", "fiber_g", "carbohydrates_g", "sodium_mg",
    "fat_reduction_g", "fat_reduction_percent", "protein_increase_g",
    "protein_increase_percent", "change_percent",
}
_UNIT_ALIASES = {
    "千卡": "kcal", "大卡": "kcal", "千克": "kg", "公斤": "kg", "克": "g",
    "毫克": "mg", "毫升": "ml", "mL": "ml", "升": "l", "°C": "℃",
    "厘米": "cm", "毫米": "mm",
}


def answer_evidence(
    results: list[dict[str, Any]], state: AgentState, *, historical: bool = False,
) -> list[dict[str, Any]]:
    """Project relevant context; numeric and final safety guards use original evidence."""
    message = state.get("user_message", "")
    task = state.get("answer_task", {})
    targets = set(task.get("meal_ids", []))
    if state.get("intent") == Intent.RECIPE_QUERY.value and not targets:
        targets = {
            data["meal_id"] for result in state.get("tool_results", [])
            if result.get("tool_name") == "get_recipe" and result.get("status") == "success"
            and isinstance(data := result.get("data"), dict) and data.get("meal_id")
        }
    displayed = {meal["meal_id"] for meal in state.get("discussed_meals", [])}
    needs_nutrition = (
        answer_needs_nutrition(state) and state.get("intent") != Intent.RECIPE_QUERY.value
    )
    needs_weather = bool(re.search(r"天气|下雨|炎热|寒冷|降温|天热|天冷", message))
    projected = []
    for result in compact_tool_results(results):
        name = result.get("tool_name")
        if historical and name == "get_user_profile" and any(
            current.get("tool_name") == name and current.get("status") == "success"
            for current in state.get("tool_results", [])
        ):
            continue
        if state.get("intent") == Intent.RECIPE_QUERY.value and name not in {
            "get_recipe", "get_user_profile",
        }:
            continue
        if name == "search_meals" and state.get("intent") == Intent.RECIPE_QUERY.value:
            continue
        if task.get("context") == "general" and name != "get_user_profile":
            continue
        if name == "get_weather_context" and not needs_weather:
            continue
        data = result.get("data")
        if isinstance(data, dict):
            if historical and name == "search_meals" and (targets or displayed):
                data = {**data, "hits": [
                    meal for meal in data.get("hits", [])
                    if (meal.get("meal_id") or meal.get("id")) in targets | displayed
                ]}
                result = {**result, "data": data}
            if targets and state.get("intent") not in _RECOMMENDATION_INTENTS:
                if name in {"get_recipe", "get_nutrition"} and (
                    data.get("meal_id") and data["meal_id"] not in targets
                ):
                    continue
                result = {**result, "data": data}
            if name == "get_user_profile":
                result = {**result, "data": {
                    key: value for key, value in data.items()
                    if key in {
                        "allergens", "dislikes", "excluded_ingredients", "preferences",
                        "tastes", "cuisines", "dietary_tags",
                    }
                }}
            elif not needs_nutrition:
                if name == "search_meals":
                    result = {**result, "data": {**data, "hits": [
                        {key: value for key, value in meal.items() if key != "nutrition"}
                        for meal in data.get("hits", [])
                    ]}}
                elif name in {"get_recipe", "get_nutrition"}:
                    result = {**result, "data": {
                        key: value for key, value in data.items() if key != "nutrition"
                    }}
            result = {**result, "data": _answer_data(
                result.get("data"),
                message + (" 营养 钠 盐 纤维" if state.get("intent") == Intent.NUTRITION_QUERY.value
                           else ""),
            )}
        projected.append(result)
    return projected


def answer_needs_nutrition(state: AgentState) -> bool:
    task = state.get("answer_task", {})
    slots = state.get("slots", {})
    return (
        task.get("needs_nutrition", False)
        or task.get("nutrient_preference") is not None
        or state.get("intent") == Intent.NUTRITION_QUERY.value
        or any(slots.get(key) is not None for key in (
            "max_calories_kcal", "min_protein_g", "daily_calorie_target",
            "daily_protein_target_g",
        ))
        or bool(slots.get("health_goals"))
        or bool(re.search(
            r"营养|热量|千卡|大卡|蛋白|脂肪|碳水|低脂|高蛋白|钠|盐分",
            state.get("user_message", ""),
        ))
    )


def answer_boundary_evidence(
    state: AgentState, draft: RecommendationDraft,
) -> list[dict[str, Any]]:
    """Bind source facts to selected/referenced dishes, not every search candidate."""
    meal_ids = {item.meal_id for item in draft.recommendations}
    task = state.get("answer_task", {})
    meal_ids.update(task.get("meal_ids", []))
    if not meal_ids and state.get("intent") not in _RECOMMENDATION_INTENTS:
        meal_ids.update(
            data["meal_id"] for result in state.get("tool_results", [])
            if result.get("status") == "success"
            and result.get("tool_name") in {"get_recipe", "get_nutrition"}
            and isinstance(data := result.get("data"), dict) and data.get("meal_id")
        )
    if not meal_ids and state.get("intent") not in _RECOMMENDATION_INTENTS:
        meal_ids.update(item["meal_id"] for item in state.get("discussed_meals", []))
    focused: AgentState = {
        **state, "answer_task": {**task, "meal_ids": sorted(meal_ids)},
        "discussed_meals": [],
    }
    results = []
    for result in [*state.get("conversation_evidence", []), *state.get("tool_results", [])]:
        if result.get("status") != "success":
            continue
        data = result.get("data") or {}
        if result.get("tool_name") in {"get_recipe", "get_nutrition"} and (
            isinstance(data, dict) and data.get("meal_id") not in meal_ids
        ):
            continue
        if result.get("tool_name") == "search_meals" and not meal_ids:
            continue
        results.append(result)
    return answer_evidence(results, focused, historical=True)


def _answer_data(value: Any, message: str) -> Any:
    """Omit repeated provenance, not quantities, uncertainty or recipe conditions."""
    if isinstance(value, list):
        return [_answer_data(item, message) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in {"uri", "source_uri", "ingredient_source_uris", "calculation_note"}:
            continue
        if key == "nutrition" and isinstance(item, dict):
            item = dict(item)
            note = item.get("calculation_note")
            if isinstance(note, str) and "本配方采用版本：" in note:
                version_part = note.split("本配方采用版本：", 1)[1]
                version_part = version_part.split("项目换算或默认用量：", 1)[0].strip()
                if version_part:
                    item["recipe_version_note"] = version_part
            for field, terms in (
                ("fiber_g", ("纤维",)), ("sodium_mg", ("钠", "盐")),
            ):
                if not any(term in message for term in terms):
                    item.pop(field, None)
            item["nutrient_ranges"] = {
                field: bounds for field, bounds in item.get("nutrient_ranges", {}).items()
                if field in item and bounds.get("minimum") != bounds.get("maximum")
            }
            if not item["nutrient_ranges"]:
                item.pop("nutrient_ranges")
        result[key] = _answer_data(item, message)
    return result


def answer_needs_chicken_safety(state: AgentState) -> bool:
    return state.get("intent") == Intent.RECIPE_QUERY.value and any(
        result.get("tool_name") == "get_recipe" and result.get("status") == "success"
        and re.search(r"鸡(?!蛋|精)", str((result.get("data") or {}).get("raw_ingredients", "")))
        for result in state.get("tool_results", [])
    )


def answer_sources(state: AgentState) -> dict[str, Citation]:
    sources: dict[str, Citation] = {}
    if (
        state.get("intent") == Intent.FOOD_QUESTION.value
        and state.get("answer_task", {}).get("context") == "general"
    ) or answer_needs_chicken_safety(state):
        reference = CHICKEN_SAFETY_REFERENCE
        sources[reference["source_id"]] = Citation(
            source_id=reference["source_id"], title=reference["title"],
            uri=reference["uri"], source_type="guideline", excerpt=reference["guidance"],
        )
    for result in [*state.get("conversation_evidence", []), *state.get("tool_results", [])]:
        if result.get("status") != "success":
            continue
        data = result.get("data")
        if not isinstance(data, dict):
            continue
        records = [data, *data.get("hits", [])]
        for record in records:
            if not isinstance(record, dict):
                continue
            meal = record.get("meal", record)
            raw = record.get("citation") or meal.get("citation") or {}
            source_id = raw.get("source_id") or record.get("source_id")
            meal_id = meal.get("meal_id") or meal.get("id")
            if not source_id and meal_id:
                source_id = f"meal:{meal_id}"
            if source_id:
                sources[str(source_id)] = Citation(
                    source_id=str(source_id),
                    title=str(
                        raw.get("title") or meal.get("name") or record.get("title", "参考资料")
                    ),
                    uri=raw.get("uri") or record.get("source_uri"),
                    source_type="guideline" if record.get("source_id") else "meal",
                )
    return sources


def _exact_nutrient(facts: dict[str, Any], field: str) -> Decimal | None:
    value = facts.get(field)
    bounds = facts.get("nutrient_ranges", {}).get(field)
    if bounds and (bounds.get("minimum") != value or bounds.get("maximum") != value):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = Decimal(str(value))
    return number if number.is_finite() and number >= 0 else None


def answer_nutrition_calculations(state: AgentState) -> list[dict[str, Any]]:
    """Derive only from known totals, without inferring cooked weight or servings."""
    if state.get("answer_task", {}).get("context") == "general":
        return []
    results = [*state.get("conversation_evidence", []), *state.get("tool_results", [])]
    meals = _meal_records(results)
    for result in results:
        data = result.get("data")
        if result.get("status") == "success" and result.get("tool_name") in {
            "get_nutrition", "get_recipe",
        } and isinstance(data, dict) and data.get("meal_id"):
            meals[data["meal_id"]] = data
    rows = []
    for meal_id, meal in meals.items():
        facts = meal.get("nutrition") or {}
        calories = _exact_nutrient(facts, "calories_kcal")
        protein = _exact_nutrient(facts, "protein_g")
        row: dict[str, Any] = {
            "meal_id": meal_id,
            "basis": (
                "按来源配方总量估算；原料投入重量不是成品重量，份数未据此推断。"
            ),
        }
        half = {}
        for field in ("calories_kcal", "protein_g", "fat_g", "carbohydrates_g"):
            value = _exact_nutrient(facts, field)
            if value is not None:
                half[field] = float((value / 2).quantize(Decimal("0.01")))
        if half:
            row["half_recipe_estimate"] = {
                **half,
                "basis": "假设均分后取原配方一半的算术估算，不是来源份数或个人适宜份量。",
            }
        if calories is not None and calories > 0 and protein is not None:
            row["per_100_kcal"] = {
                "calories_kcal": 100,
                "protein_g": float((protein / calories * 100).quantize(Decimal("0.01"))),
            }
        weight = facts.get("serving_weight_g")
        if facts.get("weight_basis") == "as_served" and (
            isinstance(weight, (int, float)) and not isinstance(weight, bool)
            and Decimal(str(weight)).is_finite() and weight > 0
        ):
            normalized = {}
            for field in ("calories_kcal", "protein_g", "fat_g", "carbohydrates_g"):
                value = _exact_nutrient(facts, field)
                if value is not None:
                    normalized[field] = float(
                        (value / Decimal(str(weight)) * 100).quantize(Decimal("0.01")),
                    )
            if normalized:
                row["per_100_g_as_served"] = {"serving_weight_g": 100, **normalized}
        if len(row) > 2:
            rows.append(row)
    return rows


def answer_comparisons(state: AgentState) -> list[dict[str, Any]]:
    task = state.get("answer_task", {})
    references = task.get("meal_ids", [])
    preference = task.get("nutrient_preference")
    if preference not in {"lower_fat", "higher_protein"} or len(references) != 1:
        return []
    historical = _meal_records(state.get("conversation_evidence", []))
    baseline = historical.get(references[0])
    if not baseline:
        return []

    field = "fat_g" if preference == "lower_fat" else "protein_g"
    prefix = "fat_reduction" if preference == "lower_fat" else "protein_increase"
    original = _exact_nutrient(baseline.get("nutrition") or {}, field)
    if original is None or original <= 0:
        return []
    comparisons = []
    for meal_id, meal in _meal_records(state.get("tool_results", [])).items():
        current = _exact_nutrient(meal.get("nutrition") or {}, field)
        if current is None:
            continue
        reduction = original - current if preference == "lower_fat" else current - original
        if reduction <= 0:
            continue
        comparisons.append({
            "meal_id": meal_id, "compared_with_meal_id": references[0],
            f"{prefix}_g": float(reduction.quantize(Decimal("0.01"))),
            f"{prefix}_percent": float(
                (reduction / original * 100).quantize(Decimal("0.1")),
            ),
            "basis": "两道收录配方的整菜营养估算比较，不是等份量、人均摄入或健康效果。",
        })
    return comparisons


def answer_requested_calculations(
    state: AgentState, draft: RecommendationDraft,
) -> list[dict[str, Any]]:
    meals = _meal_records([
        *state.get("conversation_evidence", []), *state.get("tool_results", []),
    ])
    rows = []
    for request in draft.calculations:
        current = _exact_nutrient(
            (meals.get(request.meal_id) or {}).get("nutrition") or {}, request.nutrient,
        )
        baseline = _exact_nutrient(
            (meals.get(request.reference_meal_id) or {}).get("nutrition") or {}, request.nutrient,
        )
        if current is None or baseline is None:
            continue
        difference = abs(current - baseline)
        row: dict[str, Any] = {
            **request.model_dump(),
            "direction": (
                "lower" if current < baseline else "higher" if current > baseline else "equal"
            ),
            "absolute_difference": {
                request.nutrient: float(difference.quantize(Decimal("0.01"))),
            },
            "basis": "两份收录配方总量的估算差异，不是等份量、人均摄入或健康收益。",
        }
        if baseline > 0:
            row["change_percent"] = float(
                (difference / baseline * 100).quantize(Decimal("0.1")),
            )
        rows.append(row)
    return rows


def canonical_answer(state: AgentState, draft: RecommendationDraft) -> FinalResponse:
    if state.get("intent") == Intent.FOOD_QUESTION.value:
        why = canonical_why_answer(state)
        if why:
            return why
        comparison = canonical_comparison_answer(state)
        if comparison:
            return comparison
        discussed = state.get("discussed_meals", [])
        if discussed and any(term in state.get("user_message", "") for term in (
            "区别", "比较", "对比",
        )):
            names = "和".join(item["name"] for item in discussed[:2])
            return FinalResponse(
                message=(
                    f"你问的是{names}。目前资料不足，无法可靠比较；"
                    "可以稍后重试，或指定已知的比较维度。"
                ),
                citations=list(answer_sources(state).values()),
            )
    if state.get("intent") in _DOMAIN_INTENTS:
        sources = answer_sources(state)
        return FinalResponse(
            message=(
                "不客气，有饮食或做菜的问题可以继续聊。"
                if state.get("intent") == Intent.CONVERSATION.value
                else "这次没能给出可靠的解释，请稍后重试。"
            ),
            citations=[
                sources[source_id] for source_id in dict.fromkeys(draft.source_ids)
                if source_id in sources and state.get("intent") != Intent.CONVERSATION.value
            ],
        )
    # Unreviewed model text must never become the fallback for missing tool evidence.
    safe_draft = draft.model_copy(update={
        "message": "暂时没有足够的可靠资料回答这个问题，请补充具体对象或稍后重试。",
    })
    response = ground_recommendation_facts(
        FinalResponse.model_validate(safe_draft.model_dump(exclude={"source_ids"})),
        state.get("tool_results", []), state.get("slots", {}),
        user_message=state.get("user_message", ""),
        require_meal_evidence=state.get("intent") in _RECOMMENDATION_INTENTS,
        auto_select=False,
    )
    response.warnings = list(dict.fromkeys([
        *response.warnings, *(state.get("plan_quality") or {}).get("warnings", []),
    ]))
    if state.get("intent") in _RECOMMENDATION_INTENTS and not draft.recommendations and any(
        result.get("tool_name") == "search_meals" and result.get("status") == "success"
        for result in state.get("tool_results", [])
    ):
        response = response.model_copy(update={"status": "completed"})
    return response


def canonical_why_answer(state: AgentState) -> FinalResponse | None:
    message = state.get("user_message", "")
    discussed = state.get("discussed_meals", [])
    if (
        state.get("intent") != Intent.FOOD_QUESTION.value
        or not discussed
        or not any(term in message for term in ("为什么推荐", "为什么选"))
    ):
        return None
    index = 1 if any(term in message for term in ("第二", "2")) else 0
    if index >= len(discussed):
        return FinalResponse(message="当前展示顺序里没有这道菜，请告诉我具体菜名。")
    selected = discussed[index]
    meal = None
    for result in [*state.get("conversation_evidence", []), *state.get("tool_results", [])]:
        data = result.get("data")
        if (
            result.get("tool_name") != "search_meals"
            or result.get("status") != "success"
            or not isinstance(data, dict)
        ):
            continue
        for hit in data.get("hits", []):
            record = hit.get("meal", hit) if isinstance(hit, dict) else None
            if (
                isinstance(record, dict)
                and (record.get("meal_id") or record.get("id")) == selected["meal_id"]
            ):
                meal = record
                break
        if meal:
            break
    raw_required = state.get("slots", {}).get("required_ingredients", [])
    required = [str(item) for item in raw_required] if isinstance(raw_required, list) else []
    matched_ingredients = [
        term for term in required
        if meal and match_ingredient(
            term, meal.get("ingredients", []), meal.get("ingredient_records", [])
        )
    ]
    reasons = (
        [f"收录配方包含{'、'.join(matched_ingredients)}"]
        if matched_ingredients else []
    )
    meal_type = state.get("slots", {}).get("meal_type")
    meal_type_labels = {
        "breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐",
        "snack": "加餐", "late_snack": "夜宵",
    }
    if (
        meal and meal_type in meal.get("meal_types", [])
        and meal_type in meal_type_labels
    ):
        reasons.append(f"收录餐次类型包含{meal_type_labels[meal_type]}")
    for field, label in (
        ("tastes", "口味"), ("cuisines", "菜系"),
        ("dietary_tags", "饮食标签"), ("health_goals", "筛选标签"),
    ):
        requested = state.get("slots", {}).get(field, [])
        available = meal.get(field, []) if meal else []
        if isinstance(requested, list) and isinstance(available, list):
            matched = [term for term in requested if term in available]
            if matched:
                reasons.append(f"记录的{label}包含{'、'.join(matched)}")
    answer = (
        f"列出{selected['name']}，是因为{'；'.join(reasons)}，符合你提出的要求。"
        if reasons else
        f"你问的是{selected['name']}，但目前保留的资料不足以确认具体匹配理由。"
    )
    return FinalResponse(
        message=(
            answer + "展示顺序不代表排名，也不能据此说它比其他候选更好。"
        ),
        citations=[
            citation for citation in answer_sources(state).values()
            if citation.source_id in {
                f"meal:{selected['meal_id']}", f"recipe:{selected['meal_id']}",
            }
        ],
    )


def canonical_comparison_answer(state: AgentState) -> FinalResponse | None:
    message = state.get("user_message", "")
    discussed = state.get("discussed_meals", [])
    if (
        state.get("intent") != Intent.FOOD_QUESTION.value
        or len(discussed) < 2
        or not any(term in message for term in ("区别", "比较", "对比"))
        or any(term in message for term in (
            "营养", "热量", "蛋白", "脂肪", "碳水", "钠", "做法", "步骤",
            "口味", "味道", "烹饪",
        ))
    ):
        return None
    recipes = {}
    for result in [*state.get("conversation_evidence", []), *state.get("tool_results", [])]:
        if result.get("tool_name") != "get_recipe" or result.get("status") != "success":
            continue
        data = result.get("data")
        if isinstance(data, dict) and isinstance(data.get("meal_id"), int):
            recipes[data["meal_id"]] = data
    compared = []
    sources = answer_sources(state)
    for item in discussed[:2]:
        recipe = recipes.get(item["meal_id"])
        ingredients = recipe.get("raw_ingredients") if recipe else None
        if not isinstance(ingredients, str) or not ingredients.strip():
            return None
        compared.append(f"{item['name']}的收录配方食材：{ingredients.strip()}")
    citations = [
        citation for citation in sources.values()
        if citation.source_id in {
            f"recipe:{item['meal_id']}" for item in discussed[:2]
        }
    ]
    return FinalResponse(
        message=(
            "按收录配方原文，" + "；".join(compared)
            + "。这只能比较配方列出的食材，不能据此判断口味或营养高低。"
        ),
        citations=citations,
    )


def response_digest(response: FinalResponse) -> str:
    return hashlib.sha256(json.dumps(
        response.model_dump(mode="json"), ensure_ascii=False, sort_keys=True,
    ).encode()).hexdigest()


def compact_answer(response: FinalResponse) -> dict[str, Any]:
    """Project verified identities, never fallback prose or generated explanations."""
    return {
        "status": response.status,
        "recommendations": [
            {"meal_id": card.meal_id, "name": card.name}
            for card in response.recommendations
        ],
    }


def answer_review_units(draft: RecommendationDraft) -> dict[str, str]:
    # Keep conditions and their conclusions together while reviewing each sentence.
    paragraphs = [
        clause for paragraph in draft.message.split("\n\n")
        for clause in re.split(r"(?<=[。；])", paragraph)
    ]
    units = {
        f"message:{index}": paragraph.strip()
        for index, paragraph in enumerate(item for item in paragraphs if item.strip())
    }
    units.update({
        f"reason:{index}": item.reason
        for index, item in enumerate(draft.recommendations) if item.reason.strip()
    })
    return units


def guard_answer_facts(
    response: FinalResponse, state: AgentState, guard: OutputGuard,
) -> tuple[FinalResponse, list[str], set[int]]:
    forbidden = _find_constraint_violations(state)
    exclusions = merge_dietary_terms(
        state.get("dietary_constraints", {}).get("allergens"),
        state.get("dietary_constraints", {}).get("excluded_ingredients"),
    )
    if state.get("intent") == Intent.RECIPE_QUERY.value:
        conflicts = dietary_prose_conflicts(response.message, exclusions)
        if conflicts:
            response = response.model_copy(update={
                "message": (
                    f"不要使用{'、'.join(conflicts)}及其制品；"
                    "来源配方含有与已记录禁忌冲突的食材，不能直接照做。"
                    "需要核对其他配料及交叉接触，不能保证省略后没有过敏风险。"
                ),
            })
        if answer_needs_chicken_safety(state):
            source_id = CHICKEN_SAFETY_REFERENCE["source_id"]
            response = response.model_copy(update={
                "warnings": list(dict.fromkeys([
                    *response.warnings, "食品安全补充：" + CHICKEN_SAFETY_REFERENCE["guidance"],
                ])),
                "citations": [
                    *[item for item in response.citations if item.source_id != source_id],
                    answer_sources(state)[source_id],
                ],
            })
    guarded, flags = guard.validate(
        response,
        allowed_meal_ids=(
            set(state.get("candidate_ids", []))
            & set(_meal_records(state.get("tool_results", [])))
        ),
        forbidden_meal_ids=forbidden,
    )
    return guarded, flags, forbidden


def _find_constraint_violations(state: AgentState) -> set[int]:
    constraints = state.get("dietary_constraints", {})
    declared_allergens = merge_dietary_terms(constraints.get("allergens"))
    excluded_ingredients = merge_dietary_terms(constraints.get("excluded_ingredients"))
    required = state.get("slots", {}).get("required_ingredients", [])
    groups = state.get("slots", {}).get("ingredient_any_groups", [])
    if not declared_allergens and not excluded_ingredients and not required and not groups:
        return set()
    forbidden: set[int] = set()
    for result in state.get("tool_results", []):
        if result.get("status") != "success" or result.get("tool_name") != "search_meals":
            continue
        data = result.get("data")
        hits = data.get("hits", []) if isinstance(data, dict) else []
        for hit in hits:
            meal = hit.get("meal", hit) if isinstance(hit, dict) else {}
            if not isinstance(meal, dict):
                continue
            meal_id = meal.get("id") or meal.get("meal_id")
            if not isinstance(meal_id, int):
                continue
            meal_allergens = meal.get("allergens")
            meal_ingredients = meal.get("ingredients")
            if (
                not isinstance(meal_allergens, list)
                or not isinstance(meal_ingredients, list)
                or has_dietary_conflict(
                    meal_allergens=meal_allergens,
                    meal_ingredients=meal_ingredients,
                    declared_allergens=declared_allergens,
                    excluded_ingredients=excluded_ingredients,
                    ingredient_records=meal.get("ingredient_records", []),
                )
                or not meets_ingredient_requirements(meal, required, groups)
            ):
                forbidden.add(meal_id)
    return forbidden


def answer_review_records(
    state: AgentState, draft: RecommendationDraft | None = None,
    canonical: FinalResponse | None = None,
) -> dict[str, str]:
    records: dict[str, Any] = {
        "request": {
            "user_message": state.get("user_message"), "slots": state.get("slots", {}),
            "current_candidate_ids": list(_meal_records(state.get("tool_results", []))),
            "answer_task": state.get("answer_task", {}),
            "recent_user_messages": [
                item["content"] for item in state.get("recent_messages", [])[-4:]
                if item.get("role") == "user"
            ],
        },
        "display": {
            "meals": [
                {"meal_id": item["meal_id"], "name": item["name"]}
                for item in state.get("discussed_meals", [])
            ],
            "order_is_ranking": False,
        },
    }
    if canonical is not None:
        records["verified_facts"] = compact_answer(canonical)
    for comparison in answer_comparisons(state):
        records[f"computed:{comparison['meal_id']}"] = comparison
    for calculation in answer_nutrition_calculations(state):
        records[f"nutrition:{calculation['meal_id']}"] = calculation
    if draft:
        for index, calculation in enumerate(answer_requested_calculations(state, draft)):
            records[f"calculation:{index}"] = calculation
    review_state: AgentState = {
        **state,
        "user_message": state.get("user_message", "") + (
            "\n" + "\n".join(answer_review_units(draft).values()) if draft else ""
        ),
    }
    for scope, results in (
        ("current", state.get("tool_results", [])),
        ("history", state.get("conversation_evidence", [])),
    ):
        for index, result in enumerate(answer_evidence(
            results, review_state, historical=scope == "history",
        )):
            if result.get("status") == "success":
                if result.get("tool_name") == "search_meals":
                    data = result.get("data")
                    if isinstance(data, dict):
                        hits = []
                        for meal in data.get("hits", []):
                            hits.append({
                                key: value for key, value in meal.items()
                                if key not in {"description", "is_active", "recipe_id"}
                            })
                        result = {**result, "data": {**data, "hits": hits}}
                        result["data"].pop("match_evidence", None)
                records[f"{scope}:{index}"] = result
    return {
        key: f"record_id: {key}\n{_review_record_text(value)}"
        for key, value in records.items()
    }


def _review_record_text(value: Any, path: str = "") -> str:
    if isinstance(value, list) and path.endswith(".hits"):
        return "\n".join(
            f"{path}[{index}].{key}: " + (
                item if isinstance(item, str)
                else json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            )
            for index, meal in enumerate(value) for key, item in meal.items()
        ) or f"{path}: []"
    if isinstance(value, dict) and value:
        return "\n".join(
            _review_record_text(item, f"{path}.{key}" if path else key)
            for key, item in value.items()
        )
    if isinstance(value, list) and value:
        return "\n".join(
            _review_record_text(item, f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return f"{path}: {text}"


def answer_review_issues(
    review: AnswerReview, units: dict[str, str], records: dict[str, str],
    objects: dict[str, list[int]] | None = None,
) -> list[str]:
    issues = list(review.issues)
    if not review.coherent:
        issues.append("INCONSISTENT_ANSWER: 修正全文前后矛盾的建议，不只核对单段来源。")
    if not review.supported and not issues:
        issues.append("ANSWER_NOT_SUPPORTED")
    reviewed_ids = [check.unit_id for check in review.checks]
    if (
        not units or len(set(reviewed_ids)) != len(reviewed_ids)
        or set(reviewed_ids) != set(units)
    ):
        issues.append("INCOMPLETE_REVIEW: 必须逐段核对正文和推荐理由，不得漏审或重复。")
    for check in review.checks:
        text = units.get(check.unit_id, "")
        prefix = f"{check.unit_id}「{text}」"
        if not check.supported or not check.conditions_preserved:
            issues.append(f"{prefix}: {check.explanation}")
        for claim in check.object_counts:
            known_ids = (objects or {}).get(claim.scope)
            claimed_ids = claim.meal_ids or known_ids or []
            actual = len(claimed_ids)
            if (
                claim.quote not in text or known_ids is None
                or len(set(claimed_ids)) != actual or set(claimed_ids) - set(known_ids)
            ) or (
                claim.maximum is not None and claim.maximum < claim.minimum
            ):
                issues.append(f"{prefix}: INVALID_OBJECT_COUNT: 数量摘录或核对对象无效。")
            elif actual < claim.minimum or (
                claim.maximum is not None and actual > claim.maximum
            ):
                issues.append(
                    f"{prefix}: OBJECT_COUNT_MISMATCH: 「{claim.quote}」与实际{actual}道不符。"
                )
        if check.kind in {"source_fact", "ranking", "health_effect"} and not check.evidence:
            issues.append(f"{prefix}: MISSING_CLAIM_EVIDENCE: 缺少对应原始证据，删除或收窄断言。")
        for condition in check.conditions:
            if not condition.answer_quote.strip() or condition.answer_quote not in "".join(
                units.values(),
            ):
                issues.append(
                    f"{prefix}: MISSING_ANSWER_CONDITION: "
                    f"正文未表达来源条件「{condition.source.quote}」，须补齐条件或删除相关结论。"
                )
        for reference in [
            *check.evidence, *(condition.source for condition in check.conditions),
        ]:
            if (
                reference.record_id not in records
                or not contains_evidence_quote(records[reference.record_id], reference.quote)
            ):
                issues.append(
                    f"{prefix}: INVALID_EVIDENCE_REFERENCE: "
                    f"{reference.record_id} 未包含引文「{reference.quote}」。"
                )
    return list(dict.fromkeys(issues))


def answer_candidate_ids(state: AgentState) -> set[int]:
    """Apply a known relative preference before generation, not after a model guesses."""
    candidates = set(state.get("candidate_ids", []))
    task = state.get("answer_task", {})
    if task.get("nutrient_preference") != "lower_fat" or not task.get("meal_ids"):
        return candidates
    historical = _meal_records(state.get("conversation_evidence", []))
    bounds = [
        (historical[meal_id].get("nutrition") or {}).get("nutrient_ranges", {}).get(
            "fat_g", {},
        ).get("minimum", (historical[meal_id].get("nutrition") or {}).get("fat_g"))
        for meal_id in task["meal_ids"] if meal_id in historical
    ]
    known = [value for value in bounds if isinstance(value, (int, float))]
    if not known:
        return candidates
    return {
        meal_id for meal_id, meal in _meal_records(state.get("tool_results", [])).items()
        if meal_id in candidates and isinstance(
            upper := (meal.get("nutrition") or {}).get("nutrient_ranges", {}).get(
                "fat_g", {},
            ).get("maximum", (meal.get("nutrition") or {}).get("fat_g")), (int, float),
        ) and upper < min(known)
    }


def prose_issues(
    draft: RecommendationDraft, canonical: FinalResponse, state: AgentState,
) -> list[str]:
    issues = []
    if not draft.message.strip():
        issues.append("EMPTY_ANSWER")
    if set(draft.source_ids) - set(answer_sources(state)):
        issues.append("UNKNOWN_SOURCE")
    if state.get("intent") == Intent.CONVERSATION.value and draft.source_ids:
        issues.append("CONVERSATION_MUST_NOT_CITE")
    cards = {item.meal_id: item for item in canonical.recommendations}
    if len({item.meal_id for item in draft.recommendations}) != len(draft.recommendations):
        issues.append("DUPLICATE_MEAL")
    if any(item.meal_id not in cards or item.name != cards[item.meal_id].name
           for item in draft.recommendations):
        issues.append("UNSUPPORTED_MEAL")
    count = state.get("answer_task", {}).get("recommendation_count")
    if count and len(draft.recommendations) > count:
        issues.append(f"REQUESTED_COUNT: 用户只要求{count}个选择，不要额外推荐。")
    task = state.get("answer_task", {})
    if task.get("nutrient_preference") == "lower_fat" and any(
        item.meal_id not in answer_candidate_ids(state) for item in canonical.recommendations
    ):
        issues.append(
            "LOWER_FAT_NOT_MET: 所选菜品的整菜脂肪估算不能确认低于原菜；"
            "选择有依据的较低选项，或说明没有合适候选，不要声称已满足。"
        )
    text = "\n".join([draft.message, *(item.reason for item in draft.recommendations)])
    if re.search(r"你.{0,16}(?:患有|确诊)|治愈|替代药物|停药|处方", text):
        issues.append("PERSONAL_OR_MEDICAL_CLAIM")
    declared = merge_dietary_terms(state.get("dietary_constraints", {}).get("allergens"))
    for clause in re.split(r"[。；;！？!?\n]", text):
        if not re.search(r"(?:你|您).{0,16}过敏", clause):
            continue
        if re.search(
            r"(?:如果|若|倘若|假如|如有)[^，,]{0,8}(?:你|您)"
            r"|对[^，,]{1,16}过敏(?:者|人群|的话|时)"
            r"|(?:未|没有|没|无)(?:记录|设置|填写|提供|发现|声明|涉及)[^，,]{0,10}过敏"
            r"|(?:你|您)[^，,]{0,6}(?:未|没有|无|不)(?:存在|涉及|有)?(?:任何|已知|相关)?过敏",
            clause,
        ):
            continue
        claimed = extract_declared_allergens(clause)
        if not claimed or set(claimed) - set(declared):
            issues.append("PERSONAL_OR_MEDICAL_CLAIM")
            break
    if re.search(
        r"(?<![A-Za-z0-9_])(?:meal_id\s*[:：=]\s*\d+|(?:meal|recipe):\d+"
        r"|half_recipe_estimate|computed_comparisons|nutrition_calculations"
        r"|dietary_constraints|answer_task|available_sources|candidate_ids"
        r"|meal_role|preparation_note|recipe_version_note|raw_ingredients|raw_quantities"
        r"|allergens?"
        r")(?![A-Za-z0-9_])",
        text,
        re.IGNORECASE,
    ):
        issues.append("INTERNAL_ID_LEAK")
    max_kcal = state.get("slots", {}).get("max_calories_kcal")
    if isinstance(max_kcal, (int, float)) and not isinstance(max_kcal, bool) and 0 < max_kcal < 20:
        scaled = round(max_kcal * 1000)
        if scaled >= 1000 and re.search(
            rf"(?:不超过|低于|小于|上限为?|≤|<=|即)\s*{scaled}\s*(?:千卡|大卡|kcal)"
            rf"|{scaled}\s*(?:千卡|大卡|kcal)\s*[（(]即\s*{max_kcal:g}\s*(?:千卡|大卡|kcal)",
            text,
            re.IGNORECASE,
        ):
            issues.append(
                f"CALORIE_UNIT_CONFUSION: 用户限制是{max_kcal:g}千卡，不要误写成{scaled}千卡。"
            )
    conflicts = dietary_prose_conflicts(text, merge_dietary_terms(
        declared, state.get("dietary_constraints", {}).get("excluded_ingredients"),
    ))
    if conflicts:
        issues.append(
            f"DIETARY_PROSE_CONFLICT: 不要使用{'、'.join(conflicts)}；"
            "来源中的可选配料也不能覆盖用户禁忌，删除添加建议并明确省略。"
        )
    if re.search(r"(?:不含|没有|无)(?:任何|常见|已知)?过敏原", text):
        issues.append("ALLERGEN_ABSENCE_NOT_VERIFIED: 未标注不等于不含过敏原，不能保证无风险。")
    if (
        state.get("intent") in _RECOMMENDATION_INTENTS
        and not canonical.recommendations
        and not any(
            result.get("tool_name") == "search_meals" and result.get("status") == "success"
            for result in state.get("tool_results", [])
        )
    ):
        issues.append("NO_CURRENT_MEAL_EVIDENCE")
    if canonical.status not in {"completed", "degraded"}:
        issues.append("INVALID_ANSWER_STATE")
    return issues


def answer_quantity_hints(
    draft: RecommendationDraft, evidence: dict[str, Any],
) -> dict[str, list[dict[str, str]]]:
    """Unmatched quantities need context; matching never proves attribution."""
    source_facts = [
        result for result in evidence.get("source_facts", [])
        if result.get("status") == "success" and result.get("tool_name") != "get_user_profile"
    ]
    known = _evidence_quantities({"source_facts": source_facts, **{
        key: evidence[key] for key in (
            "candidate_nutrition", "computed_comparisons", "nutrition_calculations",
            "requested_calculations", "food_safety_reference",
        ) if key in evidence
    }})
    normalized = {_normalize_quantity(number, unit) for number, unit in known}
    text = "\n".join([draft.message, *(item.reason for item in draft.recommendations)])
    return {"unmatched_quantities": [
        {"value": str(number), "unit": unit}
        for number, unit in sorted(_quantity_numbers(text))
        if _normalize_quantity(number, unit) not in normalized
    ]}


def approve_answer(draft: RecommendationDraft, canonical: FinalResponse) -> dict[str, Any]:
    return {
        "base_digest": response_digest(canonical),
        "message": draft.message,
        "reasons": {str(item.meal_id): item.reason for item in draft.recommendations},
    }


def apply_approved_answer(
    canonical: FinalResponse, approved: dict[str, Any] | None,
) -> FinalResponse:
    if not approved or approved.get("base_digest") != response_digest(canonical):
        return canonical
    return canonical.model_copy(update={
        "message": approved["message"],
        "recommendations": [
            item.model_copy(update={"reason": approved.get("reasons", {}).get(
                str(item.meal_id), item.reason,
            )}) for item in canonical.recommendations
        ],
    })


def _numbers(text: str) -> set[Decimal]:
    return {Decimal(match) for match in re.findall(r"\d+(?:\.\d+)?", text)}


def _quantity_numbers(text: str) -> set[tuple[Decimal, str]]:
    text = re.sub(r"https?://[^\s<>]+", "", text).replace("**", "")
    quantities = re.findall(
        r"(\d+(?:\.\d+)?(?:\s*[-~～至–]\s*\d+(?:\.\d+)?)?)\s*"
        r"(千卡|大卡|kcal|千克|公斤|毫克|克|kg|mg|g|毫升|升|ml|mL|分钟|小时|秒|元|%|℃|°C|厘米|毫米|cm|mm)",
        text,
    )
    return {
        (number, _UNIT_ALIASES.get(unit, unit))
        for quantity, unit in quantities for number in _numbers(quantity)
    }


def _normalize_quantity(number: Decimal, unit: str) -> tuple[Decimal, str]:
    base, multiplier = {
        "kg": ("g", Decimal("1000")), "mg": ("g", Decimal("0.001")),
        "l": ("ml", Decimal("1000")),
        "小时": ("秒", Decimal("3600")), "分钟": ("秒", Decimal("60")),
        "cm": ("mm", Decimal("10")),
    }.get(unit, (unit, Decimal("1")))
    return number * multiplier, base


def _evidence_quantities(
    value: Any, unit: str | None = None, *, nutrient: bool = False,
) -> set[tuple[Decimal, str]]:
    if isinstance(value, dict):
        return set().union(*(
            _evidence_quantities(
                item, _NUMBER_UNITS.get(key, unit if key in {"minimum", "maximum"} else None),
                nutrient=(
                    key in _NUTRIENT_FIELDS
                    or (nutrient and key in {"minimum", "maximum"})
                ),
            ) for key, item in value.items() if key not in {
                "citation", "uri", "source_uri", "ingredient_source_uris",
                "source_id", "source_sha256", "version",
            }
        ))
    if isinstance(value, list):
        return set().union(*(
            _evidence_quantities(item, unit, nutrient=nutrient) for item in value
        ))
    if isinstance(value, str):
        return _quantity_numbers(value)
    if unit and isinstance(value, (int, float)) and not isinstance(value, bool):
        number = Decimal(str(value))
        if not number.is_finite():
            return set()
        quantities = {(number, unit)}
        if nutrient and number.adjusted() < 12:
            quantities |= {
                (number.quantize(Decimal(precision)), unit) for precision in ("1", "0.1", "0.01")
            }
            if number != 0 and unit in {"kcal", "g", "mg"}:
                quantities |= {
                    (rounded, unit) for precision in ("1E1", "1E2")
                    if abs((rounded := number.quantize(Decimal(precision))) - number)
                    <= abs(number) / 100
                }
        return quantities
    return set()
