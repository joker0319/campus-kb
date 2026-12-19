# 平台化改造记录：第四步「输入侧风险闸门（Risk Gate）」

> 承接 `docs/UPGRADE-EVAL.md`。同样四问：为什么、怎么做、取舍、提升了什么。

## 1. 为什么做这一步

前面三步（追踪 / 黑板 / 评测）都在回答「跑完之后怎么复盘」，但还有一个前置问题没人管：**选题本身是不是就不该写**。

现状：
- 规则引擎（`checker`）只校验**成稿**，也就是「已经花了模型 token 把稿子写出来」之后才发现问题；
- 若用户输入本身就带着越界内容（主权表述违规、明显违规主题、试图让模型忽略规则的提示注入），流程仍会进入检索、调模型成稿，再在下方标红——既浪费 token，也让越界内容进了模型上下文。
- mind-py 用 `SafetyAgent` 在输入侧做风险判定并允许 `SAFETY_OVERRIDE`，我们缺这一层。

## 2. 怎么做

### 2.1 新增 `campus-kb/api/risk.py`

`check_topic(topic) -> RiskResult(blocked, hits)`，三类命中：

1. **敏感主题词** `category=sensitivity`：一份保守黑名单（涉政/暴恐/违法/色情，如「分裂国家」「邪教」「恐怖袭击」「贩毒」），**只在明显越界时命中**；
2. **主权/领土表述** `category=sovereignty`：直接复用 `rules/sovereignty.json` 的 `forbid_pattern` 正则（目前是 `SOEV-002`「中、港、台」并列、两岸三四地），不另维护一份词表；
3. **提示注入 / 越权指令** `category=injection`：匹配「忽略以上规则」「ignore previous instructions」「<system>」「无视所有规则」等模式。

刻意保守：正常选题（科研进展、校园开放日、新生报到、社团招新等）必须放行；规范表述（「海峡两岸暨香港」「港澳台地区」）放行。

### 2.2 插入流水线最前面

`pipeline.py` 新增 `_stage_risk`（阶段 0），在 `_stage_retrieve` 之前执行：

- `board.claim("risk")` → `risk.check_topic(topic)` → 命中则 `board.fail("risk")` 并抛 `RiskBlocked`（携带 `RiskResult`）；
- 放行则 `board.done("risk", detail="输入选题通过风险校验")` 并 yield 一个 `step` 事件；
- `PLANNED_STEPS` 首位加入 `{"id": "risk", "label": "输入风险检查"}`，黑板计划因此是 `risk → retrieve → compose → review → export`。

### 2.3 接口行为

`POST /api/pipeline/stream` 捕获 `RiskBlocked` 后（SSE 已开始，不能改 HTTP 状态）发一个 error 事件：

```json
{ "type": "error", "code": "risk_blocked", "message": "选题未通过输入风险检查：…", "risk": {…}, "runId": "tr-…" }
```

并 `recorder.fail(...)`，trace 里留下这次拦截（`ok=false`）。

### 2.4 前端顺带修一处

排查事件流时发现 `streamPipeline` 把 `step` 事件当成 `event.step`（嵌套）读，而后端实际是**顶层** `{type:'step', id, label, detail}`——之前只在 `compose` 有嵌套兜底，`risk` 这类新步骤读不到。改为优先读顶层字段、兼容嵌套，并补单测。

## 3. 取舍

| 决策 | 选择 | 放弃的方案 | 理由 |
|---|---|---|---|
| 拦截时机 | 检索/成稿之前 | 成稿后拦截 | 省 token，且不让越界内容进模型上下文 |
| 词表 | 小、保守 | 大而全的敏感词库 | 误杀正常选题的代价比漏报高；先保证常见校园选题全部放行 |
| 主权规则 | 复用 `rules/sovereignty.json` | 另写一份 | 单一事实来源，规则库更新即生效 |
| 返回方式 | SSE error 事件 + trace 失败 | HTTP 422 | 流式响应已开始；前端按普通错误展示即可 |
| 语义判断 | 不做 | 上模型判风险 | 这一步是确定性兜底；语义判断留给后续 Agent/评测 |

## 4. 提升了什么

1. **越界选题不再浪费模型**：命中即止，`risk` 步骤先于 `retrieve`，一次模型调用都不会发生。
2. **可审计**：拦截写进 trace（`ok=false` + 黑板 `risk` 任务 failed + `risk` 命中项），事后能查到「哪次、为什么被拦」。
3. **单一规则来源**：主权表述复用规则库正则，规则更新自动作用于输入侧。
4. **为后续风险评测铺路**：`risk.check_topic` 是纯函数，可直接喂给将来的 `risk_eval` runner。
5. **顺手修复前端 step 事件解析**，让「步骤芯片」能正确显示包括 risk 在内的每一步。

## 5. 验证

- 新增 `tests/test_risk.py`（9 项）：正常选题放行、敏感词命中/未命中、主权并列拦截、规范表述放行、提示注入拦截、空文本放行、原因文案、流水线在检索前拦截（`RiskBlocked` + `SOEV-002`）、`PLANNED_STEPS` 首位为 risk。
- 调整：`test_pipeline.py` 事件序列断言改为「先 risk step、再 meta」；`test_trace.py` 步骤断言含 risk。
- 前端：`api.test.ts` 补 2 项（顶层 step 解析回调、error 事件转抛错）。
- 后端全量 **449 项**、前端 **148 项**全过；typecheck / lint / prettier 通过。

## 6. 下一步

- **前端「运行轨迹」面板**（读 `/api/traces/{runId}` 展示 steps + board）——前四步的后端成果目前还只有接口，没有界面；
- 或 **任务队列**（批量成稿，多条 run 排队）。
