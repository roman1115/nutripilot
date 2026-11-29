# NutriPilot 回答质量专项治理与本地重新验收记录（2026-11-29）

日期：2026-11-29。  
分支：`develop`。  
最终版本：`recommendation-v61`（沿用 `intent-v22`、`planner-v18`）。  
范围：在保持「直接回答 + 真实流式输出」架构、不恢复在线全文模型审核与数字门禁、不修改前端代码（`web/`）及不新增依赖/数据库迁移的前提下，完成确定性规则误伤修复、配方版本上下文透传、`recommendation-v61` 提示词收敛、真实 `qwen-plus` 基线与改后对比复验，以及启用外部基础设施的全量工程回归。

## 验收决定

- 2026-11-29 xerina 确认本阶段回答质量专项治理**验收通过**。
- 在不恢复在线全文审核的既定边界下，仍存在第 17 轮触发安全红线降级、`D2` 附带常见规格范围与 `A1/A3` 自拟蛋白门槛等残余边界，转入后续结合离线评测持续优化；不将本阶段有限样本结论折算为全目录整体准确率。

---

## 1. 改造前基线摸底（真实 `qwen-plus`，12 轮）

2026-11-29 在隔离内存 `demo` 模式（`MCP_ENABLED=true`，Built-in `InProcessMCPTransport`）运行新建脚本 [`scripts/verify_answer_quality.py`](../scripts/verify_answer_quality.py)，报告保存于 `.runtime/answer-quality-baseline-2026-11-29.json`（总计 `11 completed, 1 degraded, 3 revised, 1 fallback`，输入 `94,422` / 输出 `6,779` tokens）：

| 编号 | 现象与实测暴露的缺陷 | 根因定位 |
| --- | --- | --- |
| **B2**（西葫芦炒鸡蛋） | 连续 2 次触发 `DIETARY_PROSE_CONFLICT: 不要使用香菜` 最终**降级** | 正文仅写了 `注意：根据饮食限制，本做法未使用香菜`，但 [`dietary_prose_conflicts`](../src/nutripilot/safety/guards.py) 紧前否定正则缺少 `未` 前缀，将 `未使用香菜` 误判为鼓励 `使用香菜` |
| **D1 / F1**（皮蛋豆腐） | 首稿触发 `DIETARY_PROSE_CONFLICT` 后修订通过 | 食材行 `- 香菜 1 株（可选，但已排除）` 中 `排除` 不在豁免词表中，且首稿保留了冲突可选配料列表条目 |
| **A1**（高蛋白午餐） | 正文直接输出英文内部字段名 `按half_recipe_estimate估算为21.17g/100kcal` | 提示词未禁止且缺少内部技术字段泄露校验 |
| **A2**（皮蛋豆腐做法） | 步骤 3 将可选 `香油`、`辣椒油` 写成无条件加入；全文未说明营养卡采用默认不加版本 | [`GetRecipeMCPResult`](../src/nutripilot/tools/mcp/models.py) 未返回 `preparation_note`，且 `_answer_data` 过滤了 `calculation_note` |
| **A3**（换一道菜） | 无匹配结果时自行编造 `≥30g` 门槛及库外菜名（麻婆豆腐、宫保鸡丁） | 缺少明确约束：无候选时只能据工具诊断说明缺口 |
| **D2**（1 盒豆腐克重） | 无依据回答“通常是350克左右，有的为300克或400克”，并把 `dislikes` 里的“香菜”错误说成“对香菜过敏” | 模型未获得 `preparation_note`，且混淆过敏原与忌口偏好 |
| **D3**（不超过 1 千卡） | 首稿把用户 `max_calories_kcal=1.0` 擅自改写成“不超过1000千卡” | 模型臆测换算用户热量限制 |

---

## 2. 本轮改动摘要

1. **修复确定性规则误伤与精确修订反馈（WP1）**
   - [安全守卫](../src/nutripilot/safety/guards.py)：
     - `dietary_prose_conflicts` 扩展安全否定前缀（`未|并未|没有|没|无需|不用|禁止|禁用|忌用|切勿|别`）、间隔否定（如 `选用不含花生的食用油` / `避免选用花生油`），以及列表行安全排除词（`未|排除|忌口|禁用|禁食|不含`），同时保持“先拒后加”（如 `不要加花生碎，但可以加花生油`）严格拦截。
     - `extract_declared_allergens` 支持 `(?:对(?:吃|食用)?|有)<食材>过敏` 句式，修复“您有花生过敏”被误判的问题。
   - [回答核查](../src/nutripilot/agent/answers.py)：
     - `prose_issues` 中 `PERSONAL_OR_MEDICAL_CLAIM` 按分句区分条件假设提醒（`如果/若/对……过敏者`）和否定无过敏陈述（`当前未记录您有任何食物过敏原`），保留真实医疗/未声明过敏断言拦截；
     - 新增 `INTERNAL_ID_LEAK` 检查（采用非英文数字下划线边界，兼容中英文粘连），拦截正文中泄露 `half_recipe_estimate`、`meal_role`、`allergen`、`meal_id=N`、`meal:N`/`recipe:N` 等，不误伤普通热量数值；
     - 新增 `CALORIE_UNIT_CONFUSION` 检查：当 `0 < max_calories_kcal < 20` 时，仅拦截误将限额写成 `不超过/上限为/≤ 1000千卡`，不误拦“建议调整上限为 1000 千卡”的建议表达。
2. **配方版本与口径上下文透传（WP2）**
   - [MCP 模型](../src/nutripilot/tools/mcp/models.py) 与 [MCP 服务](../apps/nutrition_mcp/service.py)：`GetRecipeMCPResult` 新增可选 `preparation_note` 字段并在 `get_recipe` 透传；
   - [上下文投影](../src/nutripilot/agent/answers.py)：`_answer_data` 在过滤冗余 URI 与全量原料换算细节的同时，从 `nutrition.calculation_note` 抽取精简版本说明为 `recipe_version_note`。
3. **提示词收敛与可观测性（WP3）**
   - [回答生成 Agent](../src/nutripilot/agent/agents/recommendation.py)：升级至 `recommendation-v61`，收敛可选配料保留、默认营养版本口径说明、禁用英文内部字段、区分 `dislikes` 与过敏、区分单道菜与完整一餐、无依据禁写“少油盐/低钠”、禁改写 `1千卡`、区分 `preparation_note` 假设克重与原文包装未标注、鸡肉熟度直接在步骤写 74°C 温度计替代插筷判断等规则。
   - 保留 `prose_issues` 原精确错误码向后兼容，并在 `_format_revision_feedback` 中追加定位明细（如具体触发冲突的列表行/句子、非法 `source_ids` 与合法 `available_sources`），在 `response.fallback` Trace 中记录 `last_issues`。

---

## 3. 工程回归验证（最终代码）

在容器 `nutripilot-dev:test`（`--network host`，启用本地 Docker PostgreSQL 16 / Redis 7 / Qdrant v1.14.1，显式覆盖 `.env` 中 `demo` 测试默认配置）运行：

- `ruff check .`：通过（0 错误）。
- `MYPYPATH=src mypy --explicit-package-bases src/nutripilot apps`（136 个源文件）：通过（0 错误）。
- `pytest -rs -o faulthandler_timeout=60`（`NUTRIPILOT_TEST_EXTERNAL=1`）：**1002 passed, 3 skipped, 0 failed（263.33s / 4m 23s）**。
  - 3 项跳过均按环境门控：`test_real_isolated_schema_dump_and_restore` 与 `test_offline_backup_command_restores_media_and_replays_current_deletions`（未设 `NUTRIPILOT_TEST_BACKUP=1`，测试容器内无 `docker` CLI），以及 `test_twenty_owners_with_ten_thousand_records_each`（未设 `NUTRIPILOT_TEST_DIET_LOAD=1`）。
  - 单元测试补充位于 [`tests/unit/test_answer_safety.py`](../tests/unit/test_answer_safety.py)，覆盖上述所有新增规则与回归场景。
- 远端托管 CI（GitHub Actions Run `46260935810`，提交 `3075a3b`）：`backend`（4m 31s）、`frontend`（9s）、`browser`（48s）三项全部 **success**。

---

## 4. 真实 `qwen-plus` 重新验收与人工逐项核对

### 4.1 12 轮质量场景矩阵对照（`.runtime/answer-quality-after-2026-11-29.json`）

总计：**12/12 `completed`（0 降级、0 备选模型切换，3 轮触发 1 次修订后通过）**，累计输入 `102,047` / 输出 `7,180` tokens：

| 场景 | 改造前 (`v60`) | 改造后 (`v61`) | 人工复核结论（保留残余瑕疵） |
| --- | --- | --- | --- |
| **A1** 高蛋白午餐 | 1 轮完成，泄露 `half_recipe_estimate` | 1 轮完成（15.76s） | **通过**：推荐番茄牛肉蛋花汤，无内部字段泄露，明确“午餐的一道高蛋白菜品”并建议搭配主食与蔬菜，卡片与来源一致；轻微余留：将“高蛋白”自述为 `(≥30克)`。 |
| **A2** 皮蛋豆腐做法 | 1 轮完成，步骤漏可选且无版本说明 | 2 轮修订完成（15.06s） | **通过**：香油/辣椒油/葱花均保留“（可选）”，花生碎/香菜已省略并提示跳过。 |
| **A3** 换一道菜 | 1 轮完成，编造 `≥30g` 与库外菜名 | 1 轮完成（17.12s） | **通过**：不再编造库外菜名（如麻婆豆腐/宫保鸡丁），准确说明因跳过花生碎与蛋白不足暂无匹配；轻微余留：沿用了 `(≥30克)` 口径。 |
| **B1** 西葫芦炒鸡蛋 | 1 轮完成 | 1 轮完成（10.39s） | **通过**：无降级、无英文术语，客观提醒含鸡蛋，省略香菜。 |
| **B2** 西葫芦炒鸡蛋复测 | **2 轮仍失败降级**（“未使用香菜”误拦） | **1 轮直接完成**（9.76s） | **核心修复通过**：保留可选西红柿标注，正确跳过禁忌，客观提醒鸡蛋过敏原。 |
| **C1** 凉拌鸡丝做法 | 1 轮完成 | 1 轮完成（12.00s） | **通过**：步骤 8 直接以 CDC 74°C 食品温度计替代插筷判断，无矛盾表述，交代姜/料酒弃去不计入营养，保留冷藏安全提醒与来源。 |
| **D1** 皮蛋豆腐（独立） | 2 轮修订完成 | **1 轮直接完成**（10.77s） | **通过**：明确说明默认版本估算口径（1 盒 300g、2 皮蛋 100g、日本充填嫩豆腐估算、香醋换白醋）及包装差异，跳过花生/香菜。 |
| **D2** 1 盒豆腐克重追问 | 编造 350g、把香菜忌口说成过敏 | 1 轮完成（9.16s） | **部分改善（保留瑕疵）**：不再把香菜忌口说成过敏，说明原菜谱未标注且 `300g` 为营养估算默认重量；但首句仍附带“通常指市面上常见的300克装……常见规格为300–400克”。 |
| **D3** 不超过 1 千卡 | 改写为 `不超过1000千卡` | 2 轮修订完成（17.76s） | **通过**：精准保留“不超过1千卡 / ≤1千卡”，无误改写为 1000 千卡。 |
| **E1** 鸡胸肉做柴补救 | 1 轮完成 | 1 轮完成（9.76s） | **通过**：先给切片、浸泡、搭配酱汁、小火焖煮等可操作建议，再附 74°C 安全提醒，绑定 CDC 来源。 |
| **E2** 好的，谢谢 | 1 轮完成 | 1 轮完成（3.26s） | **通过**：自然寒暄，0 工具调用、0 卡片、0 引用。 |
| **F1** 独立花生过敏用户皮蛋豆腐 | 2 轮修订完成 | 2 轮修订完成（14.63s） | **通过**：明确省略花生碎，区分仅对花生过敏，保留香油/辣椒油/葱花/香菜可选并说明无花生版本营养估算依据。 |

### 4.2 既有 18 轮自然对话回归（`.runtime/natural-after-v61-2026-11-29.json`）

在隔离内存 `demo` 模式 HTTP 服务上跑通 `scripts/verify_conversational_answers.py`（累计 58 次模型调用，输入 `177,886` / 输出 `10,929` tokens，8 张卡片与来源核对全部通过）：

- **17 / 18 通过**：包含“高蛋白午餐 → 脂肪太高换一个（成功给出低脂番茄牛肉蛋花汤，295.24 kcal / 11.1g 脂肪）”、鸡胸肉推荐/追问/做法/补救、皮蛋豆腐做法/详细追问/1 盒克重、“为什么适合我”、`1千卡` 限制及多道午餐推荐。
- **1 / 18 保留样本（第 17 轮“前两个有什么区别？”）**：经 `last_issues` 核对，模型在对未标注过敏原的“红芸豆拌饭”比较过敏原时连续两轮写出“不含/无过敏原”，触发既有安全硬规则 `ALLERGEN_ABSENCE_NOT_VERIFIED`（未标注不等于无风险），随后安全退化为确定性 `canonical_comparison_answer`（按原文列明两道菜配方食材并声明无法据此判断口味或营养高低）。本轮按“不放松安全红线”原则保留该拦截行为。

---

## 5. 限制与未验证事项

- 上述 12 轮与 18 轮真机 `qwen-plus` 为有限场景功能与质量对照验证，**不能折算为全目录或真实用户整体事实准确率**。
- 在“为什么不恢复在线全文审核”的架构边界下，模型在自由文本中仍偶见轻微过宽表达（如 `D2` 附带常见规格范围、`A1/A3` 补充自拟 `≥30克` 蛋白门槛、`第 17 轮` 触发安全红线降级），需在后续结合离线评测持续收敛。
- 本轮未修改前端代码（`web/`），未运行真实模型下的 Playwright 浏览器回归，未重打生产镜像或重启/切换既有主业务服务。
