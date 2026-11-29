# NutriPilot 真实流式输出验收记录（2026-11-29）

日期：2026-11-29。
分支：`develop`。
范围：打通模型正文真实流式增量输出、持久事件重放与断线去重、修订/崩溃恢复重置、方案 B 持久化取消（保留经硬安全校验的半截文本并隔离记忆）、脱敏工具状态事件、零依赖安全 Markdown 增量渲染及本机真实 `qwen-plus` 小样本实测。
不新增第三方 Python/npm 依赖、不新增外部服务、不新增数据库表/迁移。

## 1. 已实现范围

### 1.1 模型网关与增量 JSON 解析
- [增量 JSON 字段提取器](../src/nutripilot/model_gateway/stream_parser.py)：实现确定性状态机 `JsonStringFieldExtractor`，支持任意 JSON 字段顺序、转义字符、跨 chunk 拆分的 `\uXXXX` 与 UTF-16 代理对合成、嵌套同名键过滤，非法 JSON 不泄露原始字符。
- [OpenAI 兼容网关](../src/nutripilot/model_gateway/openai_compatible.py)：新增 `generate_structured_stream`，启用 `stream=True` 与 `stream_options={"include_usage": True}`，循环中执行 `budget.check()` 并在 `finally` 中安全关闭上游流；重试或切备选模型前若已发出增量则触发 `on_reset("retry")`。
- [预算网关](../src/nutripilot/model_gateway/budget.py) 与 [Fake 网关](../src/nutripilot/model_gateway/fake.py)：透传 `generate_structured_stream` 预算预检/结算并在 Fake 模式下分片异步回调 `on_delta`，兼容 `GatedGateway` 等既有测试子类。

### 1.2 Agent 流式合批、工具事件与持久队列
- [流式辅助模块](../src/nutripilot/agent/streaming.py)：封装 `DeltaBatcher`（按 `>=24` 字、换行或 `>=80ms` 合批发送，附 `generation_id` 与字符 `offset`）、`StreamTracker`（记录最新一代已发出正文）以及脱敏 `execute_tool_with_events`（在 [工具节点](../src/nutripilot/agent/nodes/tool.py) 与 [饮食工具节点](../src/nutripilot/agent/nodes/diet_tools.py) 前后发送 `tool_start`/`tool_end`，不含原始参数或私密结果）。
- [契约与回答 Agent](../src/nutripilot/agent/agents/recommendation.py)：`RecommendationDraft.message` 置于 schema 首位，`RecommendationAgent` 升级至 `recommendation-v60`，并在 `prose_issues` 触发修订前发出 `stream_reset(reason="revision")`；`IntentAgent`、`PlannerAgent`、`MemoryNodes.summarize` 与 `PersonalMealRecommendation` / `DietToolsNode` 确认契约保持不变。
- [Supervisor 图](../src/nutripilot/agent/graph.py)、[持久 Worker](../src/nutripilot/application/chat_worker.py)、[订阅服务](../src/nutripilot/application/chat_runs.py) 与 [SSE 接口](../src/nutripilot/api/app.py)：升级为 LangGraph `stream_mode=["updates", "custom"]`；Worker 崩溃恢复重跑（`attempts > 1`）先发 `stream_reset(reason="recovery")`；`subscribe` 改为自适应轮询（有事件立刻追平，无事件时运行态 `0.1s`、排队态 `0.25s`，`>=1s` 发心跳）；`POST /api/v1/chat/stream` 补齐 `Cache-Control: no-cache` 与 `X-Accel-Buffering: no`。

### 1.3 方案 B 持久化取消与记忆隔离
- [领域模型](../src/nutripilot/domain/models.py) 与 [图终止逻辑](../src/nutripilot/agent/graph.py)：流式途中点击停止并已流出正文时，经 `OutputGuard` 与医疗/过敏原硬规则检查通过后保留部分正文并设置 `unverified_partial=True` 与未完整核对告警写入 `chat_messages` / `snapshot`（命中硬拦截或尚未流出正文时回退标准停止提示）。
- [上下文投影](../src/nutripilot/memory/context.py) 与 [记忆节点](../src/nutripilot/memory/nodes.py)：`unverified_partial=True` 的助手消息在传给后续模型上下文和摘要时投影为占位说明（`"上一轮助手回复在生成中途被用户停止，未完成完整核对，不作为事实或建议依据。"`），并从历史关键词召回中跳过。

### 1.4 前端安全 Markdown 与增量去重
- [Markdown 组件](../web/src/components/MarkdownContent.tsx)：零依赖纯 React 元素渲染（禁用 `dangerouslySetInnerHTML`），支持标题、段落、有序/无序列表、引用块、围栏/行内代码、加粗/斜体与仅放行 `http/https` 的安全链接（含括号 URL 兼容及流式未闭合语法容错）。
- [SSE 客户端](../web/src/lib/api.ts)、[聊天界面](../web/src/features/chat/ChatView.tsx) 与 [样式表](../web/src/styles.css)：重连同时发送 `after` 与 `Last-Event-ID`，按 `event.id` + `generation_id` + `offset` 严格去重，`stream_reset` 清空旧草稿，`completed` 权威替换最终正文、卡片与来源，仅在接近消息底部时跟随滚动。

## 2. 已执行验证

- **静态检查与类型校验（容器内 `nutripilot-dev:test` + `nutripilot-web-build:test`）**：
  - `ruff check src apps tests scripts`：通过（0 错误）。
  - `mypy --explicit-package-bases src/nutripilot apps`（136 个源文件）：通过（0 错误）。
  - `npm run typecheck` 与 `npm run build`（`tsc -b && vite build`）：通过（0 错误）。
- **新增流式专项测试**：
  - `pytest tests/unit/test_streaming_parser_and_gateway.py tests/integration/test_chat_streaming.py -vv`：**11 passed（7.81s）**，覆盖单字符/代理对解析、任意键顺序、非法 JSON 零泄露、网关流重试/取消/超时、多块 SSE 推送、修订 `stream_reset`、`OutputGuard` 替换、`after`/`Last-Event-ID` 断线去重、Worker 崩溃恢复 `stream_reset(recovery)`、方案 B 安全部分保留与记忆隔离、医疗冲突回退、工具事件脱敏与跨用户隔离 `404`。
- **全量后端回归（`APP_MODE=demo`、`MODEL_PROVIDER=fake`、`MCP_ENABLED=true`，外部基础设施测试按配置跳过）**：
  - `pytest --tb=short -o faulthandler_timeout=60`：**959 passed, 26 skipped, 1 failed（203.61s）**。
  - 唯一失败项为 `tests/unit/test_food_catalog.py::test_supplement_preserves_source_qualifiers_and_rejects_changes`，经现场只读核验为 Windows Git 检出 `data/supplemental_ingredients.json` 含 CRLF 行尾导致字节 SHA-256 与 Linux LF 快照不一致（`CRLF_present=True, raw_match=False, lf_match=True`），与本次流式改动无关。
- **Playwright 浏览器端到端回归（容器内 Chromium + Fake API + 编译后前端 `dist/`）**：
  - `verify_web.py --navigation-only`（1440px、390px）：**7 项检查全部通过，0 `page_errors`**。
  - 完整 `verify_web.py`：**17 项检查全部通过，0 `page_errors`**，包含新增流式 `stream_reset` 清空、重叠 `offset` 去重、Markdown 安全渲染（含拒绝 `javascript:` 链接）及 1440/1024/768/390/320 五种视口零横向溢出；已目视查看 320px `streaming-markdown.png`。
- **本机真实 `qwen-plus` 流式小样本实测（隔离内存 `demo` 模式 + 本地 `uvicorn` TCP HTTP）**：
  - 实测脚本共运行 5 个请求（4 轮场景 + 1 轮取消后记忆隔离续聊），全部调用真实 `qwen-plus`（零切备选模型）：
    1. 通用烹饪问答（“为什么鸡胸肉容易做柴？怎么防止和补救？”）：TTFT **7.75s**，最后 delta **14.68s**，总耗时 **14.68s**，`56` 次 `delta`，`input=6068 / output=611` tokens，零降级，返回结构化 Markdown 回答。
    2. 菜谱做法查询（“西葫芦炒鸡蛋怎么做？”）：TTFT **4.89s**，最后 delta **14.18s**，总耗时 **14.72s**，`79` 次 `delta`，`1` 次 `stream_reset`（触发 `prose_issues` 修订后仍未通过并安全降级），`4` 条脱敏工具事件，`input=8393 / output=864` tokens，保留鸡蛋过敏原提醒与安全提示。
    3. 普通菜品推荐（“晚餐推荐两道清淡的菜”）：TTFT **11.87s**，最后 delta **14.03s**，总耗时 **14.03s**，`16` 次 `delta`，`6` 条工具事件，`input=10042 / output=637` tokens，零降级，终态返回“清蒸南瓜”“清炒花菜”推荐卡片与 8 条来源，满足花生/香菜约束。
    4. 中途停止生成（方案 B，收到第 3 条 `delta` 时发起 `/cancel`）：TTFT **7.22s**，最后 delta **7.64s**，总耗时 **7.85s**，`5` 次 `delta`，`run_status="cancelled"`，`status="degraded"`，`unverified_partial=True`，保留部分标题正文并附未完整核对告警，`snapshot` 与消息历史一致；随后续聊“谢谢”（TTFT `3.13s`，`3` 次 `delta`）验证 `IntentAgent` 上下文已将上轮部分输出隔离为占位说明。

## 3. 限制与未验证事项

- 本次 4 轮真实 `qwen-plus` 为小样本功能与流式时序验证，不代表整体事实准确率；第 2 轮在真实模型下触发修订并按既有质量规则降级，说明真实做法问答仍需在后续“回答质量”专项中继续优化。
- 真实模型环境下未运行 Playwright 浏览器实测；容器内浏览器回归使用的是 Fake 模型与内存存储。
- 首轮本地回归时未启用本地 PostgreSQL / Redis / Qdrant，亦未执行生产镜像重打或服务部署；以下第 4 节已补齐本地外部基础设施验证与工程收尾。

## 4. 工程收尾与真实基础设施复验（2026-11-29 续）

- **Windows CRLF 根治**：新增根目录 [`.gitattributes`](../.gitattributes) 锁定 `data/**`、`docs/specs/**`、`*.json`、`*.sh` 为 LF 行尾并重检出，消除 `data/supplemental_ingredients.json` SHA-256 差异，`tests/unit/test_food_catalog.py` **32 passed（2.75s）**。
- **PostgreSQL 并发启动死锁修复**：修复 [应用运行时](../src/nutripilot/application/runtime.py) 中 `start_container` 的 `checkpointer.setup()` 锁竞争问题，将阻塞 `pg_advisory_lock` 改为非阻塞 `pg_try_advisory_lock` 轮询（超时 60s），避免等待方持有活跃 `virtualxid` 阻塞持锁方的 `CREATE INDEX CONCURRENTLY`。`test_real_api_and_worker_can_initialize_an_empty_checkpoint_schema` 连续两次通过（7.15s / 7.30s）。
- **新增真实 PG 流式持久化用例**：在 [流式集成测试](../tests/integration/test_chat_streaming.py) 补充 `test_postgres_durable_sse_streams_and_persists_partial_cancel`，在真实 PostgreSQL + Redis + `ChatWorker` 下验证流式事件落库、重连 `after` 去重与途中 `/cancel` 方案 B 持久化及 `/snapshot` 一致性。
- **启用本地外部基础设施的全量回归（`NUTRIPILOT_TEST_EXTERNAL=1` + 本地 Docker PG / Redis / Qdrant）**：
  - `ruff check .`：通过（0 错误）。
  - `mypy --explicit-package-bases src/nutripilot apps`（136 文件）：通过（0 错误）。
  - 全量 `pytest -rs -o faulthandler_timeout=60`：**984 passed, 3 skipped, 0 failed（334.49s）**。
  - 3 项跳过明细（按环境与选项门控）：
    - `tests/integration/test_diet_persistence.py::test_real_isolated_schema_dump_and_restore`（未设 `NUTRIPILOT_TEST_BACKUP=1`，测试容器内无 `docker` CLI）；
    - `tests/integration/test_diet_backup_cli.py::test_offline_backup_command_restores_media_and_replays_current_deletions`（未设 `NUTRIPILOT_TEST_BACKUP=1`，测试容器内无 `docker` CLI）；
    - `tests/integration/test_diet_load.py::test_twenty_owners_with_ten_thousand_records_each`（未设 `NUTRIPILOT_TEST_DIET_LOAD=1` A13 压测）。
