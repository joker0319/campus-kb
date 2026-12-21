# 成稿质量改造记录：第七步「规划 + 按大纲成稿（预览版）」

> 这是平台化六步之后第一个**直接改善成稿质量**的改动。沿用四问：为什么、怎么做、取舍、提升了什么。

## 1. 为什么做这一步

此前成稿是「一次 prompt 写完全篇 + 确定性收口」：段落数靠 `_cap_paragraphs` 截、字数靠 `_fit_word_limit` 砍尾巴。长一点的文章容易出现结构松散、小节重复、超字数被硬截断。

语料（往期推文 + 档案 + 规范）天然支持「先定结构，再逐节填素材」；黑板已经把流水线拆成独立阶段，插一个「规划」阶段很自然；刚做好的 `evals/runner.py` 正好用来验证「结构化成稿是否比一次成稿好」。

## 2. 怎么做

### 2.1 规划阶段（`compose.plan_outline` + `pipeline._stage_plan`）

- `compose.plan_prompts(ctx, topic)`：生成两份提示——系统提示给出大纲 JSON 结构（`title / lead / sections[{heading, points[], src[]}]`，小红书不分节给 1 节），用户提示含选题、风格、字数要求与检索素材。
- `compose.plan_outline(ctx, client, topic)`：一次 JSON 模式调用拿到大纲并校验（非空、有 sections），失败抛 `DeepSeekUnavailable`。
- `pipeline._stage_plan`（排在检索之后、成稿之前）：`use_outline=False` 时标 `skipped` 直接跳过（流水线与之前完全一致）；开启则认领 `plan` 任务、调 `plan_outline`、把大纲放进黑板 `outline` 产物，失败则标 `skipped` 并继续（**自动降级为一次成稿**）。
- `compose.outline_prompt_block(outline)`：把大纲写成「【已定大纲】标题 / 导语要点 / 1. 小标题：要点（素材：A1）」段落，追加进成稿阶段的 `user_prompt`，让模型按大纲写。

### 2.2 开关（预览）

- `PipelineRequest.useOutline: bool = False`；`run_pipeline_stream(..., use_outline=False)`；
- `PLANNED_STEPS` 在 `retrieve` 与 `compose` 之间加入 `{"id": "plan", "label": "大纲规划"}`（未开启时不产生该 step 事件，但计划清单里可见）；
- 前端 `streamPipeline(..., useOutline = false)`；写文章页（对话版）首屏加「先列大纲再成稿（预览）」勾选框，**默认勾选**，可取消后对比；旧版双栏 `Compose.tsx` 不传（保持默认 false）。

## 3. 取舍

| 决策 | 选择 | 放弃的方案 | 理由 |
|---|---|---|---|
| 调用次数 | 规划 + 成稿两次调用 | 一次调用里先输出大纲再输出正文 | 两次调用大纲可被校验/复用/记录，失败可独立降级；成本增加约 1 次短 JSON 调用 |
| 失败策略 | 规划失败 → skipped → 继续一次成稿 | 直接报错 | 预览期不能把正常成稿打挂 |
| 开关默认 | 接口默认 false，前端对话页最初默认 true，**A/B 后改为 false** | 全局默认开启 | 后端与旧路径保持兼容；A/B 实测大纲版无稳定收益（见 §5.1），改为默认关、可手动勾选对比 |
| 大纲内容 | 只存结构（heading/points/src），不存正文 | 存正文 | 大纲只做结构约束，正文仍由成稿阶段产出，避免重复与失控 |
| 平台差异 | 小红书不分节（1 节 + 4–6 要点） | 与公众号同结构 | 遵守平台体裁：小红书正文不分小标题 |

## 4. 提升了什么

1. **结构可控**：成稿前先定标题/导语/小节与要点，段落不再靠事后截断控制。
2. **可解释、可审计**：`plan` 是黑板上一个正经任务（`planner` 认领），trace 与「运行轨迹」面板都能看到「已规划 N 节：标题」。
3. **可比较**：开关可关，配合 `evals/runner` 能直接对比「有/无大纲」的通过率与字数（见 §5.1，结论是默认关）。
4. **不破坏现有行为**：默认关闭时流水线事件序列与之前一致；所有既有测试保持通过。

## 5. 验证

- 新增 `tests/test_outline.py`（7 项）：大纲提示块内容、平台化提示（公众号/小红书）、`plan_outline` 解析、非法 JSON 抛错、`use_outline=True` 时 plan 步骤 + 成稿 prompt 带大纲、规划失败降级（plan skipped 且仍出稿）、关闭时没有 plan 步骤。
- 更新：`test_pipeline.py` / `test_risk.py` 的计划步骤断言包含 `plan`。
- 前端：`Compose.test.tsx` 两处请求体断言补 `useOutline`（旧双栏页 false、对话页 true）。
- 后端 **462 项**、前端 **157 项**全过；typecheck / lint / prettier 通过；后端已重启（8000）、5174 在线。

### 5.1 A/B 实测（`evals/compose_eval` 12 个用例，真实模型，同一判定）

脚本走 `run_pipeline_stream`，同一用例分别 `use_outline=False/True` 各跑一次：

| 轮次 | 配置 | 通过率 | 平均字数 | 平均段数 | 引用覆盖 | 信息点命中 | 有据比例 | 平均耗时 |
|---|---|---|---|---|---|---|---|---|
| 第 1 轮 | 无大纲 | **11/12 (92%)** | 614 | 8.4 | 0.92 | 1.00 | 0.92 | 6.0s |
| 第 1 轮 | 大纲 | 10/12 (83%) | 753 | 10.0 | 0.93 | 1.00 | 0.93 | 14.0s |
| 第 2 轮（加提示约束） | 无大纲 | **12/12 (100%)** | 625 | 8.1 | 0.95 | 1.00 | 0.95 | 6.0s |
| 第 2 轮（加提示约束） | 大纲 | 7/12 (58%) | 630 | 9.3 | 0.94 | 0.86 | 0.94 | 9.9s |

**失败原因分析**（第 1 轮）：
- `admission-xhs` 大纲 1056 字超小红书 700 字上限：大纲把招生政策全文（13 省名单、5 个专业、选科、录取规则）逐条抄进 points，成稿按要点展开必然超限；
- `speech-wechat` 有 1 段无引用（结尾祝福段），导致有据比例 0.92 < 1.0。
- 第 2 轮试图用提示约束「要点不要抄数字/少写祝福」，结果反而把信息点命中从 1.00 拉到 0.86（`openday-wechat` 丢掉「五万」「从这里走向世界」，`research-xhs` 丢掉「2%」），已**回退**该实验改动。

**结论**：一次成稿（现有策略 + 确定性收口）在现有评测集上已很稳；大纲增加一次模型调用、耗时约 +65%~130%，通过率没有提升。预览版保留开关与实现，**前端默认改为关**，需要结构约束时手动勾选。

## 6. 下一步

- 大纲版若要用起来，需要换思路而不是加提示：例如只对长文（公众号 >1000 字）启用、或把大纲做成「成稿后校验结构」而非前置约束；
- 其它候选：账号风格画像、语义风险评测套件、草稿/对话后端化收尾。

## 7. 长文阈值：公众号 >1000 字自动启用大纲

按 §5 的结论，大纲只在「长文」上启用：公众号且**用户字数要求 > 1000 字**时才自动走规划阶段，短稿 / 未指定字数 / 小红书照旧一次成稿。开关与阈值并存：显式勾选「先列大纲再成稿」仍可强制开启（用于对比）。

### 7.1 怎么做

| 位置 | 改动 |
|---|---|
| `pipeline.OUTLINE_ABOVE_CHARS` | `{"wechat": 1000}`；`should_plan(ctx, use_outline, outline_above)` 判定：显式开关优先；阈值模式下仅公众号且 `ctx["word_limit"] > 阈值` 才规划 |
| `run_pipeline_stream(..., outline_above=None, word_limit=None)` | `word_limit` 透传给 `_stage_retrieve → compose._prepare`；`retrieve` 之后按 `should_plan` 决定是否跑 `_stage_plan`；不跑时 `board.skip("plan", reason=...)`（轨迹里能看到「字数要求 500 ≤ 1000 字，未启用大纲规划」） |
| `compose._prepare(..., word_limit=None)` | 显式 `word_limit` 优先于从选题文案解析（`word_limit or requested_word_limit(topic)`）；`/api/compose`、`/api/compose/stream`、`/api/pipeline/stream`、`/api/jobs` 都接受可选 `wordLimit`（20–2000），批量任务整批统一 |
| `schemas.PipelineRequest` | 新增 `outlineAboveChars`（默认取平台阈值；显式传 null/自定义可覆盖）；顺手修正之前重复声明两次的 `useOutline` 字段 |
| 对话页 `ComposeChat` | 底部输入框右下角加可选「字数」小输入框（空 = 不限制），填了就随 `streamPipeline(..., wordLimit)` 传给后端；后端是真相源（从选题解析的「用1500字写」同样生效） |

### 7.2 取舍

| 决策 | 选择 | 放弃的方案 | 理由 |
|---|---|---|---|
| 阈值依据 | 用户字数要求（`word_limit`） | 选题文案长度 / 平台默认篇幅 | 只有用户明确说了字数才需要结构约束；没说字的选题走原策略最稳 |
| 字数来源 | 请求 `wordLimit` 优先，其次从文案解析 | 只解析文案 | 对话页字数改一次不用重打；已有「用 100 字写」写法继续兼容 |
| 平台范围 | 仅公众号 | 公众号 + 小红书 | 小红书有 300–600 字硬约束，大纲抄素材必然超限（§5.1 已验证） |
| 显式开关关系 | 勾选即强制开；阈值只是自动托底 | 阈值与开关互斥 | 保留对比/调试能力，不破坏既有测试语义 |
| 未启用时 | 黑板记 `skipped` + 原因 | 什么都不记 | 轨迹/运行轨迹面板能解释「这次为什么没有规划」 |

### 7.3 实测（`run_pipeline_stream`，真实模型）

| 用例 | `wordLimit` | plan 状态 | 正文汉字数 | 耗时 |
|---|---|---|---|---|
| 招生政策（公众号） | 1500 | done（5 节大纲） | 1796 | 11.6s |
| 招生政策（公众号） | 500 | skipped（字数要求 500 ≤ 1000） | 529 | 3.2s |
| 招生政策（公众号） | 未指定 | skipped（字数要求 未指定 ≤ 1000） | 1634 | 10.4s |
| 招生政策（小红书） | 1500 | skipped（小红书不启用） | 594 | 7.4s |

端到端 SSE（`/api/pipeline/stream`）：`wordLimit:1500` → `plan=done 已规划 5 节`，正文 1763 字；`wordLimit:500` → `plan=skipped 字数要求 500 ≤ 1000`，正文 545 字且响应里没有 plan step 事件。

### 7.4 验证

- 后端新增 11 项测试（`tests/test_outline.py`）：`should_plan` 阈值矩阵（1001 开、1000/800/未指定关、小红书关、显式开关优先）、流水线长文自动规划、阈值跳过记原因、小红书从不自动规划、`wordLimit` 优先于文案解析、显式字数触发大纲；
- 前端新增 2 项测试（`ComposeChat.test.tsx`）：填字数 → 请求体带 `wordLimit:1500`；留空 → 请求体不带 `wordLimit`；
- 后端 **475** 项、前端 **159** 项全过；`tsc --noEmit`、`eslint` 通过；后端已重启（8000），5174 前端在线。

## 8. 再下一步

- 观察长文大纲模式下的超长截断/信息点情况（`admission` 类选题 1500 字大纲 → 成稿 1763 字，收口稳定）；
- 对话页字数输入目前只对「新成稿」生效，改稿轮次字数仍靠文案里的「压缩到 xxx 字」；
- 其它候选：账号风格画像、语义风险评测套件、草稿/对话后端化收尾。


## 9. 两段式：先看大纲 → 确认/修改 → 再成稿

### 9.1 为什么要改

之前的「勾选大纲规划」是**一段式**：`plan` 步骤在流水线里跑完，大纲只作为一个事件字段顺带下发，
前端在成稿气泡上方贴了一张只读的「大纲」卡片。用户看起来像「点了就直接出了整篇文章」：
- 大纲展示得太晚（成稿同时才看到），没有介入点；
- 卡片把每节 `points` 整段拼进去，字数太多，不像「大纲」；
- 用户觉得结构不好，只能等稿子出来再改稿——改文章比改大纲贵得多。

### 9.2 怎么做（两段式，三个接口）

```
① POST /api/pipeline/outline        → 只生成大纲（不调成稿）
② 前端展示可编辑大纲卡片，停住等确认
   ├─ 原地编辑：标题 / 各节小标题 / 要点（input）
   └─ 底部输入框：「第二节换成讲招生政策」→ POST /api/pipeline/outline/revise → 重生成大纲
③ 点「确认成稿」→ POST /api/pipeline/stream 带 confirmedOutline → 按这份大纲成稿
```

- `compose.normalize_outline(data)`：确认后回传的大纲做白名单归并（只留 title/lead/sections，空小节剔除）。
- `compose.revise_outline(ctx, outline, instruction)`：按用户指令重生成大纲，不写正文。
- `pipeline._stage_plan(..., confirmed=...)`：有确认大纲时直接用、**不再调模型生成**；
  `run_pipeline_stream(..., confirmed_outline=...)` 同理，`should_plan` 不再影响（有确认大纲必走 plan）。
- `PipelineRequest.confirmedOutline`：确认后带过来；确认过的大纲在黑板 `plan` 步骤里标记「已确认大纲 N 节」。
- 前端 `ComposeChat`：勾选「先列大纲再成稿」时 `send` 走 `startOutline`（调用 `/outline`，不调流水线）；
  回合停在 `outlineStage: 'review'`，卡片显示可编辑输入 + 「确认成稿」按钮；底部输入框在 review 态切为
  「改大纲」，placeholder/hint 也提示是改大纲。点确认才 `runCompose(query, confirmedOutline, turnId)`。
- 不勾选大纲规划时行为不变（直接 `runCompose` 一次成稿）。

### 9.3 取舍

| 决策 | 选择 | 放弃的方案 | 理由 |
|---|---|---|---|
| 停点实现 | 两个独立 HTTP 请求（outline → 用户确认 → stream） | SSE 流中途挂起等前端确认 | SSE 中途暂停需要长连接保活与断线恢复，复杂且脆弱；两段式每个请求短、可重试 |
| 改大纲方式 | 原地编辑（主体）+ 底部输入框（兜底） | 只用说话改 | 直接改小标题最快；说话改适合不想动手、或想整体换思路 |
| 默认开关 | 仍只有勾选「先列大纲再成稿」才走两段式 | 默认全走两段式 | 两段式多一次点击 + 一次模型调用；短稿 / 小红书没必要 |
| 确认大纲的模型调用 | 直接用，不重新生成 | 确认时再调一次模型 | 用户确认的就是最终结构，重生成会破坏一致性 |

### 9.4 验证

- 后端测试 **489 项**（新增 3 项：`normalize_outline`、`revise_outline`、`confirmed_outline` 不调规划模型）。
- 前端测试 **161 项**（重写大纲测试为两段式：先出大纲不调流水线 → 改大纲重生成 → 确认后才调流水线且带 `confirmedOutline`）。
- 真实端到端：`/outline` 4 节 → `/outline/revise` 改第一节标题为「科研平台建设」→ 确认成稿，`plan` 步骤为
  「已确认大纲 4 节」，成稿按改后大纲写（标题采用了新大纲）。
- 8000 后端已重启；`/api/pipeline/outline`、`/outline/revise`、`/stream`（带 `confirmedOutline`）均可用。


## 10. 大纲确认后的三个修正（改标题没生效 / 卡片字多 / 素材对不上）

### 10.1 问题

1. 大纲卡片把每节 `points` 整段拼进去，字数多；用户改了标题，下面要点还是旧的，自相矛盾；
2. 改了标题后成稿标题仍是旧大纲标题——确认大纲时把旧的 lead/points 也拼进 prompt，模型听到的是矛盾信息；
3. 改了大纲（如改成「学生生源」），素材库还是按原选题检索的，成稿内容与大纲对不上。

### 10.2 改法

- **卡片只显示骨架**：`OutlineCard` 去掉每节要点与导语，只留「文章标题 + 各节小标题」可编辑；
- **确认大纲后按新关键词重新检索**：
  - `compose.outline_search_terms(outline)`：取标题 + 各节小标题拼成的文本做分词，作为新检索词；
  - `pipeline` 在 `plan` 之后、`compose` 之前，若 `confirmed_outline` 存在且能提出检索词，就再跑一次
    `_stage_retrieve(..., search_query=...)`（用新关键词覆盖素材并重建 ctx）；轨迹里会看到
    「按大纲关键词重新检索：命中 N 条候选素材（检索词 学生、生源…）」；
  - `compose._prepare(..., search_query=None)`：`gather_material(search_query or topic)`，首次检索不变。
- **确认大纲只按骨架约束成稿**：
  - `compose.outline_prompt_block(outline, include_points=False)` 增加参数：确认过的大纲（`board["outlineConfirmed"]`）
    只把「标题 + 各节小标题（要求逐字一致）」拼进 prompt，不再拼旧的 lead/points；
  - 未确认的自动大纲仍按 `include_points=True` 带要点（保持原行为）。

### 10.3 验证

- 后端测试 **492 项**（新增：`outline_search_terms`、确认大纲触发重检索、确认大纲 prompt 只含骨架）；前端 **161 项**（卡片不显示要点、改标题后确认请求带新标题）。
- 真实端到端：`/outline` → 改成「学生生源质量再创新高」+ 第一节「学生生源：录取分数与位次双升」→ 确认成稿：
  - `retrieve`（首次，按选题）→ `plan`（已确认大纲 2 节）→ `retrieve`（**按大纲关键词重新检索**，检索词 学生、生源、质量…）
    → `compose`（12 段）→ 成稿标题与第一节小标题正是改后的内容。
