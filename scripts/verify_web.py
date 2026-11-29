"""Repeatable browser regression against an already-running local stack."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import Page, Request, Route, expect, sync_playwright


def navigate_view(page: Page, label: str) -> None:
    page.get_by_role("button", name="功能导航", exact=True).click()
    page.get_by_role("navigation", name="主导航", exact=True).get_by_role(
        "button", name=label, exact=True,
    ).click()


def verify_chat_navigation(page: Page) -> list[str]:
    """Hold the stream open so navigation cannot pass by finishing too quickly."""
    streams: list[Route] = []
    runs: list[dict[str, str]] = []
    cancellations: list[Request] = []
    composer = page.get_by_role("textbox", name="发送给 NutriPilot 的消息")

    def hold_stream(route: Route) -> None:
        streams.append(route)

    def submit_run(route: Route) -> None:
        thread_id = route.request.url.split("/threads/")[1].split("/")[0]
        run = {
            "id": uuid4().hex,
            "thread_id": thread_id,
            "turn_id": uuid4().hex,
            "trace_id": "",
            "status": "queued",
            "kind": "chat",
        }
        runs.append(run)
        route.fulfill(status=202, json=run, headers={"Access-Control-Allow-Origin": "*"})

    def cancel_run(route: Route) -> None:
        route.fulfill(
            status=200, json={"status": "cancelling"}, headers={"Access-Control-Allow-Origin": "*"}
        )
        completed = {
            "thread_id": runs[-1]["thread_id"],
            "run_status": "cancelled",
            "final_response": {"message": "已停止本轮请求。"},
        }
        streams[-1].fulfill(
            status=200,
            headers={"Content-Type": "text/event-stream", "Access-Control-Allow-Origin": "*"},
            body=f"id: 1\nevent: completed\ndata: {json.dumps(completed, ensure_ascii=False)}\n\n",
        )

    def record_cancellation(request: Request) -> None:
        if request.url.endswith("/cancel"):
            cancellations.append(request)

    page.route("**/api/v1/threads/*/runs", submit_run)
    page.route("**/api/v1/runs/*/events?after=*", hold_stream)
    page.route("**/api/v1/runs/*/cancel", cancel_run)
    page.on("request", record_cancellation)
    try:
        navigate_view(page, "对话")
        page.get_by_role("button", name="新对话", exact=True).click()
        expect(composer).to_be_enabled()
        composer.fill("页面切换回归")
        page.get_by_role("button", name="发送消息", exact=True).click()
        expect(page.get_by_role("button", name="停止生成")).to_be_visible()
        composer.fill("保留未发送的草稿")
        for view, label in (
            ("profile", "饮食偏好"),
            ("plans", "饮食计划"),
            ("traces", "执行记录"),
            ("evaluations", "质量评估"),
        ):
            navigate_view(page, label)
            expect(page.locator(f".main-content.view-{view}")).to_be_visible()
            expect(page.locator(".chat-layout")).not_to_be_visible()
        navigate_view(page, "对话")
        expect(page.get_by_role("button", name="停止生成")).to_be_visible()
        expect(composer).to_have_value("保留未发送的草稿")
        expect(page.locator(".message-user")).to_have_count(1)
        assert len(streams) == 1
        assert not cancellations
        navigate_view(page, "饮食偏好")
        thread_id = runs[0]["thread_id"]
        completed = {
            "thread_id": thread_id,
            "phase": "COMPLETED",
            "final_response": {"message": "切页后仍然完成的回答"},
        }
        streams[0].fulfill(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Access-Control-Allow-Origin": "*",
            },
            body=f"id: 1\nevent: completed\ndata: {json.dumps(completed, ensure_ascii=False)}\n\n",
        )
        expect(page.locator(".message-assistant")).to_contain_text("切页后仍然完成的回答")
        expect(page.locator(".chat-layout")).not_to_be_visible()
        navigate_view(page, "对话")
        expect(page.get_by_text("切页后仍然完成的回答", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="停止生成")).not_to_be_visible()
        expect(composer).to_have_value("保留未发送的草稿")
        assert not cancellations
        composer.fill("验证主动停止")
        page.get_by_role("button", name="发送消息", exact=True).click()
        expect(page.get_by_role("button", name="停止生成")).to_be_visible()
        page.get_by_role("button", name="停止生成").click()
        expect(page.get_by_role("button", name="停止生成")).not_to_be_visible()
        expect(page.get_by_text("已停止本轮请求。", exact=True)).to_be_visible()
        assert len(cancellations) == 1
        assert len(streams) == 2
        return [
            "running chat and draft survive navigation through all four other views",
            "hidden chat finishes and displays its answer on return without cancellation",
            "explicit stop still calls cancellation and stops the stream",
        ]
    finally:
        page.unroute("**/api/v1/threads/*/runs", submit_run)
        page.unroute("**/api/v1/runs/*/events?after=*", hold_stream)
        page.unroute("**/api/v1/runs/*/cancel", cancel_run)
        page.remove_listener("request", record_cancellation)


def verify_streaming_markdown(page: Page, output_dir: Path) -> list[str]:
    """Verify incremental deltas, stream_reset, safe Markdown rendering, and final replacement."""
    run_id = uuid4().hex
    thread_id_box: list[str] = []

    def submit_run(route: Route) -> None:
        thread_id = route.request.url.split("/threads/")[1].split("/")[0]
        thread_id_box.append(thread_id)
        route.fulfill(
            status=202,
            json={
                "id": run_id,
                "thread_id": thread_id,
                "turn_id": uuid4().hex,
                "trace_id": "",
                "status": "queued",
                "kind": "chat",
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    def stream_events(route: Route) -> None:
        thread_id = thread_id_box[-1]
        final_md = (
            "### 烹饪要点\n\n"
            "- **冷水下锅**：受热更均匀\n"
            "- **控制火候**：水开后转小火\n\n"
            "参考 [CDC 安全指南](https://www.cdc.gov/food-safety/foods/chicken.html) "
            "与 [忽略非法脚本](javascript:alert(1))。"
        )
        events = [
            (
                1,
                "tool_start",
                {
                    "tool_name": "get_recipe",
                    "call_id": "c1",
                    "status": "running",
                    "thread_id": thread_id,
                },
            ),
            (
                2,
                "delta",
                {
                    "delta": "旧草稿第一段，稍后会被重置。",
                    "generation_id": "g1",
                    "offset": 0,
                    "thread_id": thread_id,
                },
            ),
            (
                3,
                "stream_reset",
                {"reason": "revision", "generation_id": "g2", "thread_id": thread_id},
            ),
            (
                4,
                "delta",
                {
                    "delta": "### 烹饪要点\n\n- **冷水下锅**：",
                    "generation_id": "g2",
                    "offset": 0,
                    "thread_id": thread_id,
                },
            ),
            (
                5,
                "delta",
                {
                    "delta": "- **冷水下锅**：受热更均匀",
                    "generation_id": "g2",
                    "offset": 9,
                    "thread_id": thread_id,
                },
            ),
            (
                6,
                "tool_end",
                {
                    "tool_name": "get_recipe",
                    "call_id": "c1",
                    "status": "success",
                    "duration_ms": 12.5,
                    "thread_id": thread_id,
                },
            ),
            (
                7,
                "completed",
                {
                    "thread_id": thread_id,
                    "phase": "COMPLETED",
                    "run_status": "completed",
                    "final_response": {"message": final_md},
                },
            ),
        ]
        body = "".join(
            f"id: {seq}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            for seq, name, data in events
        )
        route.fulfill(
            status=200,
            headers={"Content-Type": "text/event-stream", "Access-Control-Allow-Origin": "*"},
            body=body,
        )

    page.route("**/api/v1/threads/*/runs", submit_run)
    page.route(f"**/api/v1/runs/{run_id}/events?after=*", stream_events)
    try:
        navigate_view(page, "对话")
        page.get_by_role("button", name="新对话", exact=True).click()
        composer = page.get_by_role("textbox", name="发送给 NutriPilot 的消息")
        composer.fill("流式与Markdown回归")
        page.get_by_role("button", name="发送消息", exact=True).click()
        prose = page.locator(".message-assistant .markdown-body").last
        expect(prose.locator("h4")).to_have_text("烹饪要点")
        expect(prose.locator("li")).to_have_count(2)
        expect(prose.locator("strong").first).to_have_text("冷水下锅")
        expect(prose).not_to_contain_text("旧草稿第一段")
        expect(prose).not_to_contain_text("冷水下锅：- **冷水下锅**")
        expect(prose.locator("a")).to_have_count(1)
        expect(prose.locator("a").first).to_have_attribute(
            "href", "https://www.cdc.gov/food-safety/foods/chicken.html"
        )
        for width, height in ((1440, 1000), (390, 844), (320, 740)):
            page.set_viewport_size({"width": width, "height": height})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=str(output_dir / "streaming-markdown.png"), full_page=True)
        return [
            "streaming reset clears old draft and deduplicates overlapping offsets",
            "markdown renders headings, bold items, lists, and only safe http(s) links",
        ]
    finally:
        page.unroute("**/api/v1/threads/*/runs", submit_run)
        page.unroute(f"**/api/v1/runs/{run_id}/events?after=*", stream_events)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5173")
    parser.add_argument("--executable", type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path(".runtime/web-regression"))
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--navigation-only", action="store_true")
    parser.add_argument("--user-id", type=int, default=910024)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    checks: list[str] = []
    run_tag = f"browser-{uuid4().hex[:8]}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            executable_path=str(args.executable) if args.executable else None,
        )
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        if not os.getenv("NUTRIPILOT_ACCESS_TOKEN"):
            page.add_init_script(f"sessionStorage.setItem('nutripilot.userId', '{args.user_id}');")
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            page.goto(args.base_url)
            page.wait_for_load_state("networkidle")
            page.get_by_role("button", name="功能导航", exact=True).click()
            expect(page.get_by_text("服务已就绪", exact=True)).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator("#chat-activity")).not_to_be_visible()
            expect(page.get_by_role("region", name="历史会话列表")).to_be_visible()
            checks.append("desktop history is visible and execution details start collapsed")
            token = os.getenv("NUTRIPILOT_ACCESS_TOKEN")
            if token:
                page.screenshot(path=str(args.output_dir / "access.png"), full_page=True)
                page.get_by_label("访问令牌").fill(token)
                page.get_by_role("button", name="连接", exact=True).click()
                expect(
                    page.get_by_role(
                        "textbox",
                        name="发送给 NutriPilot 的消息",
                    )
                ).to_be_visible()
                checks.append("authenticated browser identity accepted")
            if args.navigation_only:
                for width, height in ((1440, 1000), (390, 844)):
                    page.set_viewport_size({"width": width, "height": height})
                    checks.extend(f"{width}px: {check}" for check in verify_chat_navigation(page))
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= window.innerWidth"
                    )
                    page.screenshot(
                        path=str(args.output_dir / f"navigation-{width}.png"), full_page=True
                    )
                assert not errors, errors
                result = {"checks": checks, "page_errors": errors, "stream": "mocked"}
                (args.output_dir / "result.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return
            page.get_by_role("textbox", name="发送给 NutriPilot 的消息").fill(
                f"推荐一份清淡、高蛋白、不超过600千卡的午餐（验收编号 {run_tag}）"
            )
            page.get_by_role("button", name="发送消息", exact=True).click()
            expect(page.locator(".meal-result").first).to_be_visible(
                timeout=120000 if args.real else 15000
            )
            expect(page.locator(".meal-result p")).to_have_count(0)
            expect(page.locator(".meal-result .tag-row")).to_have_count(0)
            expect(page.locator(".meal-result-basis").first).to_have_text("整道菜 · 营养估算")
            for nutrient in ("蛋白质", "碳水", "脂肪"):
                expect(page.locator(".meal-result .nutrition-row").first).to_contain_text(nutrient)
            expect(page.get_by_text(
                "餐食过敏原标注不涵盖制作过程中的交叉接触，请核对实际食材。", exact=True
            )).to_be_visible()
            expect(page.get_by_text(re.compile(
                r"餐食记录标注的过敏原：|未标注过敏原，不代表实际制作时无过敏风险"
            )).first).to_be_visible()
            page.screenshot(path=str(args.output_dir / "recommendation.png"), full_page=True)
            checks.append("recommendation includes authoritative nutrition/allergen explanations")
            checks.append("cards contain objective nutrients without recommendation reasons")
            page.get_by_role("button", name="查看执行记录", exact=True).first.click()
            expect(page.get_by_role("heading", name="调用链回放")).to_be_visible()
            checks.append("trace can be opened")
            navigate_view(page, "对话")
            page.get_by_role("button", name="新对话", exact=True).click()
            page.get_by_role("textbox", name="发送给 NutriPilot 的消息").fill(
                "糖拌西红柿有多少热量？"
            )
            page.get_by_role("button", name="发送消息", exact=True).click()
            expect(page.get_by_text("糖拌西红柿：", exact=False)).to_be_visible(
                timeout=120000 if args.real else 15000
            )
            checks.append("source recipe nutrition resolves in the browser")
            page.get_by_role("textbox", name="发送给 NutriPilot 的消息").fill(
                "糖拌西红柿有多少蛋白质？"
            )
            page.get_by_role("button", name="发送消息", exact=True).click()
            expect(page.locator(".message-assistant")).to_have_count(2, timeout=120000)
            expect(page.get_by_role("button", name="停止生成")).not_to_be_visible(
                timeout=120000 if args.real else 15000
            )
            page.reload()
            page.wait_for_load_state("networkidle")
            expect(page.locator(".message-user")).to_have_count(2)
            expect(page.locator(".message-assistant")).to_have_count(2)
            checks.append("all messages restore after reload")
            history_toggle = page.get_by_role("button", name="历史会话", exact=True)
            if history_toggle.get_attribute("aria-expanded") != "true":
                history_toggle.click()
            page.get_by_label("搜索会话").fill(run_tag)
            history = page.get_by_role("region", name="历史会话列表")
            expect(history.locator(".conversation-item")).to_have_count(1)
            history.locator(".conversation-item").click()
            expect(page.locator(".meal-result").first).to_be_visible()
            checks.append("history search and conversation switching restore recommendations")
            page.get_by_role("button", name="新对话", exact=True).click()
            page.get_by_role("textbox", name="发送给 NutriPilot 的消息").fill(
                "制定一日三餐饮食计划，每日1500千卡，每天蛋白质至少80克。没有口味菜系和食材限制。"
            )
            with page.expect_response(
                re.compile(r"/api/v1/diet/previews/[^/]+$"),
                timeout=120000 if args.real else 15000,
            ) as prepared:
                page.get_by_role("button", name="发送消息", exact=True).click()
            preview_response = prepared.value
            assert preview_response.ok, preview_response.text()
            plans_url = preview_response.url.split("/api/v1/")[0] + "/api/v1/meal-plans"
            headers = {"X-User-ID": str(args.user_id)}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            existing = page.request.get(plans_url, headers=headers)
            assert existing.ok, existing.text()
            existing_ids = {plan["id"] for plan in existing.json()}
            confirm = page.get_by_role("button", name="确认执行", exact=True)
            meals = page.locator(".confirmation-meals")
            expect(confirm).to_be_enabled(timeout=120000 if args.real else 15000)
            expect(meals.locator("li")).to_have_count(3)
            expect(meals).to_contain_text("份量未知：未提供个人份量")
            original_names = meals.locator("li strong").all_text_contents()
            page.get_by_role("button", name="换一批菜品", exact=True).click()
            expect(meals.locator("li strong").first).not_to_have_text(
                original_names[0], timeout=120000 if args.real else 15000
            )
            expect(confirm).to_be_enabled(timeout=120000 if args.real else 15000)
            expect(meals.locator("li")).to_have_count(3)
            replacement_names = meals.locator("li strong").all_text_contents()
            assert not set(original_names) & set(replacement_names)
            before_confirmation = page.request.get(plans_url, headers=headers)
            assert before_confirmation.ok, before_confirmation.text()
            assert {plan["id"] for plan in before_confirmation.json()} == existing_ids
            checks.append("preparing and replacing a plan never saves formal data")
            checks.append("pending plan can replace recipes before confirmation")
            page.reload()
            page.wait_for_load_state("networkidle")
            expect(confirm).to_be_enabled()
            assert meals.locator("li strong").all_text_contents() == replacement_names
            checks.append("authoritative diet preview restores after reload")
            page.screenshot(path=str(args.output_dir / "plan-preview.png"), full_page=True)
            for width, height in ((390, 844), (320, 740)):
                page.set_viewport_size({"width": width, "height": height})
                assert page.locator(".confirmation-panel").evaluate(
                    "node => node.scrollWidth <= node.clientWidth"
                )
                assert page.locator(".confirmation-actions .button").evaluate_all(
                    "nodes => nodes.every(node => node.scrollWidth <= node.clientWidth)"
                )
                page.screenshot(
                    path=str(args.output_dir / f"plan-preview-{width}.png"),
                    full_page=True,
                    animations="disabled",
                )
            page.set_viewport_size({"width": 1440, "height": 1000})
            confirm.click()
            expect(page.locator(".confirmation-panel")).not_to_be_visible(
                timeout=120000 if args.real else 15000
            )
            expect(page.get_by_role("button", name="发送消息", exact=True)).to_be_visible(
                timeout=120000 if args.real else 15000
            )
            checks.append("plan preview preserves unknown personal portions and nutrition")
            navigate_view(page, "饮食计划")
            expect(page.get_by_role("heading", name="周餐单", exact=True)).to_be_visible()
            expect(page.locator(".diet-plan-slot li")).to_have_count(3, timeout=10000)
            saved_names = page.locator(".diet-plan-slot li > span").all_text_contents()
            assert saved_names == replacement_names
            expect(page.locator(".diet-plan-slot li small").first).to_have_text("未知")
            page.reload()
            page.wait_for_load_state("networkidle")
            expect(page.locator(".diet-plan-slot li")).to_have_count(3)
            assert (
                page.locator(".diet-plan-slot li > span").all_text_contents() == replacement_names
            )
            saved = page.request.get(plans_url, headers=headers)
            assert saved.ok, saved.text()
            assert len({plan["id"] for plan in saved.json()} - existing_ids) == 1
            page.screenshot(path=str(args.output_dir / "saved-plan.png"), full_page=True)
            checks.append("approved week plan persists without duplicate meals on reload")
            for width, height in ((1440, 1000), (390, 844), (320, 740)):
                page.set_viewport_size({"width": width, "height": height})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                expect(page.locator(".diet-plan-slot li")).to_have_count(3)
                page.screenshot(
                    path=str(args.output_dir / f"saved-plan-{width}.png"),
                    full_page=True,
                    animations="disabled",
                )
            checks.append("saved week plan fits desktop and mobile layouts")
            page.set_viewport_size({"width": 1440, "height": 1000})
            navigate_view(page, "对话")
            close_activity = page.get_by_role("button", name="关闭执行过程", exact=True)
            if close_activity.is_visible():
                close_activity.click()
            page.get_by_role("button", name="新对话", exact=True).click()
            page.screenshot(path=str(args.output_dir / "welcome.png"), full_page=True)
            for size in ((1440, 1000), (1024, 768), (768, 1024), (390, 844), (320, 740)):
                page.set_viewport_size({"width": size[0], "height": size[1]})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                assert page.locator(".prompt-suggestions img").evaluate_all(
                    "images => images.every(image => image.complete && image.naturalWidth > 0)"
                )
                page.screenshot(
                    path=str(args.output_dir / f"welcome-{size[0]}.png"),
                    full_page=True,
                    animations="disabled",
                )
            checks.append("welcome images load and five responsive widths fit without overflow")
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.get_by_role("navigation", name="主导航")).not_to_be_visible()
            expect(page.get_by_role("textbox", name="发送给 NutriPilot 的消息")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.screenshot(
                path=str(args.output_dir / "mobile.png"), full_page=True, animations="disabled"
            )
            checks.append("mobile layout fits without horizontal overflow")
            if not args.real:
                checks.extend(verify_streaming_markdown(page, args.output_dir))
            assert not errors, errors
            result = {"checks": checks, "page_errors": errors}
            (args.output_dir / "result.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
        except Exception:
            page.screenshot(path=str(args.output_dir / "failure.png"), full_page=True)
            (args.output_dir / "failure.html").write_text(page.content(), encoding="utf-8")
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()
