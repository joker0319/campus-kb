# 多 Agent 协作（event_driven_multi_agent）

把内容助手的职责从「一个系统提示词 + 一串工具」拆成 **7 个各管一段的业务 Agent + 1 个协调器**，跑在事件驱动运行时上：共享任务板、能力声明、协调器统一控制轮次 / 预算 / 安全审查 / 最终采纳。

设计参考 MindBridge 的多 Agent 协作思路（`event_driven_multi_agent`），并按本项目的业务落成可运行实现：

- 单一 prompt 很难同时兼顾「理解、风险、上下文、回复、后处理」——例如写稿前要先拦风险、查规范要只看规则库、校验结论必须来自规则引擎而不是模型、成稿后还要经发前检查与输出审查；
- 把职责拆开后，每类 Agent 只做一件事，各自的能力声明、预算成本、是否接单都写在注册表里，协调器不直接调 Agent，只经任务板发布任务、监听事件、决定最终是否采纳。

## 模块

| 文件 | 作用 |
| --- | --- |
| `campus-kb/api/agent_runtime.py` | 与业务无关的调度内核：`TaskBoard`、`BaseAgent`、`AgentProfile`、`AgentOutput`、`Budget`、`run_event_driven` |
| `campus-kb/api/multi_agent.py` | 7 个内容业务 Agent + 协调器注册项、确定性意图判定、工作流（事件 → 后续任务）、验收规则、对外入口 |
| `campus-kb/api/observability.py` | contextvars 钩子：把当前任务的模型参数覆盖与模型调用用量传到 `deepseek.chat` |
| `campus-kb/api/runlog.py` | 运行日志：每轮事件按 JSONL 追加落盘（`data/runs/<runId>.jsonl`）、runId 查询与指标聚合 |
| `campus-kb/api/artifacts.py` | 产物契约：按产物名（intent / safety.* / evidence / material / draft / review / reply / plan / revision / figures）定义 pydantic 模型并校验 |
| `campus-kb/api/privacy.py` | PII 脱敏：身份证、手机号、邮箱、银行卡打码；用于日志落盘与历史注入前 |
| `campus-kb/api/main.py` | `GET /api/agents`、`POST /api/agent/multi`、`POST /api/agent/multi/stream`、`GET /api/runs`、`GET /api/runs/{runId}`、`GET /api/runs/stats` |
| `campus-portal/web/src/components/CollabPanel.tsx` | 助手页「多 Agent 协作」模式的任务板 / 事件流 / 验收 / 成稿卡片 |
| `campus-kb/tests/test_agent_runtime.py` | 运行时 21 条：能力认领、优先级、依赖、预算、否决、超时重试、预算退还、并发取消、产物隔离、轮次、任务上限 |
| `campus-kb/tests/test_multi_agent.py` | 业务 54 条：意图与多轮追问、各流程端到端、修订与降级、安全拦截、验收、流式、接口契约、任务限制配置 |
| `campus-kb/tests/test_observability.py` | 可观测性 15 条：token 估算、模型路由、用量采集与并发隔离、JSONL 往返与聚合、接口与鉴权 |
| `campus-kb/tests/test_guardrails.py` | 安全与契约 33 条：产物契约校验与失败重试、输出安全扩面、PII 脱敏、token 预算 |
| `campus-kb/tests/test_intent_eval.py` | 意图评测 29 条：标注集校验、指标与混淆矩阵、上下文透传、基线回归、日常问法防误伤、CLI |
| `campus-kb/tests/test_reasoning_stream.py` | 推理链补全与流式 9 条：闲聊 RAG 兜底（命中 / 停止词跳过 / 无关片段过滤）、写稿素材上板与契约、逐 token SSE、协调器入注册表 |
| `campus-kb/evals/intent_cases.json` | 意图标注集：158 条用户原话，7 类各 ≥ 20 条，含 10 条带会话历史的追问 / 短指令 |
| `campus-kb/evals/intent_eval.py` | 意图路由评测：命中率、各类 P/R/F1、混淆矩阵、单轮与追问分组、误判明细与 CLI |

## 职责拆分

| Agent | 角色 | capabilities | 价格 | 做什么 |
| --- | --- | --- | --- | --- |
| `coordinator` | 协调 | `coordinate` | 0 | 不是业务 Agent、不接任务也不调模型：由运行时的调度循环 + `_workflow` + `acceptance` 扮演；列入注册表让接口与前端看得到调度者 |
| `interpreter` | 理解 | `understand` | 0 | 确定性规则判意图（规范 / 档案 / 校验 / 成稿 / 策划 / 选题 / 自由问答），抽平台、关键词、月份、策划节点等参数 |
| `guardian` | 风险 | `safety` | 0 | 输入与输出安全审查（复用 `risk.check_topic`：敏感主题、主权表述、提示注入），命中即 `approved=False` 一票否决 |
| `researcher` | 上下文 | `context` | 0 | 规范检索、档案检索、档案时间线、往期选题、写稿素材（`context.material` 上板）、闲聊低阈值检索（`context.chat`）：只用本地知识库，结果带出处 |
| `writer` | 成稿 | `compose` | 1 | 公众号 / 小红书成稿（消费板上的 `material` 素材，不再自行检索）、按发前检查结果修订、内容策划（`skills.plan_content`） |
| `checker` | 质检 | `review` | 0 | 规则引擎校验（`checker.py`）与成稿发前检查，只报命中、不改结论 |
| `post` | 后处理 | `postprocess` | 0 | 配图占位匹配（`compose.attach_figures`），失败不阻断回复 |
| `responder` | 回复 | `respond` | 0（自由问答 1） | 按意图只复述板上证据组织答复；自由问答结合低阈值检索片段并支持逐 token 流式输出 |

`GET /api/agents` 返回同一份注册表（协调器排在首位，共 8 项），SSE 的 `meta.agents` 与运行结果 `agents` 也包含它，前端与文档都读它。

## 事件驱动流程

1. 协调器在任务板发布 `understand` 任务，按能力声明找 Agent；`interpreter` 接手产出意图；
2. 任务完成事件触发 `safety.input`；输入被拦截则协调器立刻停止并返回拒答，**不调用模型**；
3. 通过后按意图发布业务任务，完成事件继续派生后续任务：

| 意图 | 任务链 |
| --- | --- |
| 规范查询 `rules` | `context.rules` → `respond` → `safety.output` |
| 档案检索 `archive` | `context.archive` 或 `context.timeline` → `respond` → `safety.output` |
| 选题参谋 `topics` | `context.topics` → `respond` → `safety.output` |
| 稿件校验 `review` | `review.draft` → `respond` → `safety.output` |
| 文章成稿 `write` | `context.material`（researcher 检索素材上板）→ `compose.article`（writer 消费素材）→ `review.article` →（有 error 且预算允许）`revise.article` → `review.article` → `postprocess.article` → `respond` → `safety.output` |
| 内容策划 `plan` | `compose.plan` → `respond` → `safety.output` |
| 自由问答 `chat` | `context.chat`（低阈值检索兜底）→ `respond`（调模型，流式时逐 token 推 SSE）→ `safety.output` |

- 阶段之间不直接调用，只通过黑板产物交换：`intent` / `evidence` / `draft` / `review` / `figures` / `plan` / `reply` / `safety.input` / `safety.output` / `revision`；
- 同轮就绪的任务并发执行（`asyncio.wait`，先完成先处理），完成顺序回写任务板；某个任务否决时立即取消同轮仍在运行的兄弟任务并退回其预算；
- 每个任务的状态变化都落事件：`run.started`、`task.published`、`task.claimed`、`task.completed`、`task.failed`、`task.retry`、`task.skipped`、`task.cancelled`、`model.usage`、`run.vetoed`、`budget.exhausted`、`run.stalled`、`rounds.exhausted`、`acceptance`、`run.finished`；
- 产物按任务隔离：`TaskBoard.task_artifacts[taskId]` 保存每个任务自己的产物，并发检索 / 检查写同名 `evidence` / `review` 时不会互相覆盖，`artifacts` 仍保留最新值供回复组装。

### 协调器控制

| 控制项 | 默认 | 说明 |
| --- | --- | --- |
| 轮次上限 | 12（`CAMPUS_MULTI_AGENT_MAX_ROUNDS`） | 每轮派发一批就绪任务；成稿 + 修订 + 复检 + 后处理 + 输出审查约 9 轮。超限补发 `rounds.exhausted`、未完成任务跳过 |
| 模型调用预算 | 4（`CAMPUS_MULTI_AGENT_BUDGET`） | 按任务声明 cost 扣减（成稿 / 修订 / 策划 / 自由问答各 1）；预算不足跳过任务并标记验收不通过，可选修订则跳过并保留草稿；任务失败 / 超时 / 被否决取消会退回预算 |
| token 预算 | 0 = 不启用（`CAMPUS_MULTI_AGENT_TOKEN_BUDGET`） | 可选的 token 硬上限：累计用量超出后发 `budget.exhausted(unit=token)`，不再派发 cost>0 的任务、不再重试；验收的「预算未耗尽」一并检查 |
| 单任务超时 | 90 秒（`CAMPUS_MULTI_AGENT_TASK_TIMEOUT`） | 单个任务执行超过时限按失败处理并退回预算，避免模型卡住拖垮整次协作 |
| 任务重试 | 2 次（`CAMPUS_MULTI_AGENT_TASK_ATTEMPTS`） | 任务失败 / 超时 / 产物不符合契约自动重试，发 `task.retry` 事件并重新扣费；耗尽后记 `failed`，依赖它的任务跳过 |
| 任务上限 | 16 | 防止工作流异常膨胀，超限 `task.rejected` |
| 产物契约 | 按产物名校验 | `TaskBoard(artifact_validator=artifacts.validate_artifacts)`：必填字段缺失 / 类型不对 / 意图枚举非法 → 任务当场失败并在错误里点名字段，不发下游 |
| 安全审查 | 两处 | 输入审查在检索 / 成稿前；输出审查扫描成稿正文 + 来源引用文本 + 配图图注 + 策划 + 回复 + 最近 12 条历史助手回复；任何一处 `approved=False` → 一票否决、取消待办、不采纳、拦截内容不下发 |
| 最终采纳 | 5 项检查 | 安全审查通过 / 必要产物存在 / 回复已生成 / 成稿时发前检查零 error / 预算未耗尽（次数与 token）；任一不通过 → `accepted=False` 并给出原因，回复仍如实返回并标注未通过原因 |

失败与降级：

- 单个任务异常 / 超时先按上限重试（默认 2 次），仍失败记 `failed` 且不残留预算占用；依赖它的任务被跳过（详情标注阻塞依赖）并记 `run.stalled`；
- 自动修订失败不覆盖原稿，保留原稿与问题清单继续复检、回复与验收；
- 配图失败跳过配图，不影响回复。

### 可观测性：用量、模型路由与运行日志

- **按 Agent 配模型**：`AgentProfile` 支持 `model` / `temperature` / `max_tokens`，`deepseek.build_model_router` 从 `CAMPUS_AGENT_MODELS` / `CAMPUS_AGENT_TEMPERATURES` / `CAMPUS_AGENT_MAX_TOKENS` 解析覆盖（如 `writer=deepseek-reasoner,responder=deepseek-chat`）。调度执行任务前用 `observability.model_scope` 写入覆盖，`deepseek.chat / stream_chat` 自动改请求的 `model` / `temperature` / `max_tokens`，没有配置的 Agent 沿用全局模型；`/api/agents` 的 `models` 与每个 Agent 的 `model` 字段展示当前生效配置。
- **token 计量**：`deepseek.chat` 返回 `usage` 并把 `{model, provider, promptTokens, completionTokens, totalTokens, estimated}` 上报给 `observability.usage_scope`；上游带 `usage` 用真实值，mock / 未返回时按字符粗估并标 `estimated=true`。`TaskBoard.record_usage` 按发起任务与 Agent 归属，累加到 `Task.tokens` / `board.tokens`，并发任务通过 contextvars 隔离，发 `model.usage` 事件。
- **JSONL 运行日志**：`data/runs/<runId>.jsonl` 每行一个对象：首行 `record=run`（提问截断 500 字、运行时、模型、Agent、预算、轮次上限）、中间 `record=event`（任务板事件原样追加）、末行 `record=summary`（采纳、轮次、预算、token、各 Agent 用量、耗时、意图、否决与错误）。事件发生时顺序追加，进程中途崩溃仍保留已发生事件；落盘失败静默跳过，不影响主流程。
- **查询与聚合**：`GET /api/runs?limit=20` 最近运行摘要（按开始时间倒序）；`GET /api/runs/{runId}` 返回头部 + 全部事件 + 汇总（非法 id 400、不存在 404）；`GET /api/runs/stats` 聚合采纳率、否决数、未收尾数、平均轮次 / 耗时、token 总量，以及按 Agent / 模型 / 意图的分布。
- **响应字段**：`MultiAgentResponse` 新增 `tokens`（本次总量）、`usage`（每次调用明细）、`durationMs`、`tokenBudget`（`{used, limit}`）；任务快照新增 `tokens` / `model` / `durationMs`，任务板快照带 `tokenBudget`。SSE 的 `meta` 增加 `models`（路由快照）与 `tokenBudget`，`done.result` 带同样字段。

### 安全与契约加固

- **产物契约校验**：`artifacts.py` 用 pydantic 定义各产物最小契约（`extra="allow"`，只约束下游真正依赖的字段，新增业务字段不用改契约）：
  - `intent`：`kind` 必须是 7 类之一，`label` / `reason` 必填，`params` 为对象；
  - `safety.input` / `safety.output`：`blocked` 必填布尔，`hits` 列表；
  - `evidence`：`structured` 必填对象；`draft`：`article` 对象与 `markdown` 文案必填；
  - `review`：`counts` 对象必填；`reply`：`answer` 必填字符串；`plan`：`markdown` 必填；
  - `revision`：`before` / `after` / `instruction`；`figures` 必须是对象列表；`revisionError` 必须是字符串；未登记产物名放行。
  校验在调度侧 `_execute` 完成：不符合契约按任务失败处理，带字段名错误信息发 `task.failed` 并走既有重试；通用运行时默认不注入校验器，保持与业务解耦。
- **输出安全扫描面扩全**：`_output_text` 除成稿正文、策划、回复外，还扫描成稿的来源引用文本（`sources[].text/title/file`）、草稿与任务板上的配图图注（`caption/sectionHeading/sourceTitle`），以及会话历史中最近 12 条助手回复——这些内容都会触达用户或进入下一轮模型上下文。
- **PII 脱敏**：`privacy.py` 对 18 位身份证（校验出生日期）→ `[身份证已脱敏]`，手机号保留前 3 后 4（`138****5678`），邮箱保留首字符与域名（`a***@b.com`），16–19 位银行卡保留前 4 后 4。落点两处：`runlog` 每次写盘前对整条记录递归脱敏（问题原文、事件消息、收尾汇总），多 Agent 闲聊把历史消息与早前摘要注入模型前脱敏。**不改写**用户当前提问与最终回复。可用 `CAMPUS_PRIVACY_SANITIZE=0` 关闭。
- **token 预算**：`TaskBoard(token_budget=N)` 在 `record_usage` 累计 token，首次超出时置 `token_shortfall` 并只发一次 `budget.exhausted(unit=token, used, limit)`；`run_event_driven` 在派发与重试前检查 `token_exhausted()`，跳过 `cost>0` 的任务（不调模型的任务照常完成）；验收的「预算未耗尽」把次数与 token 一起检查，detail 同时列出两者。默认 0 不启用，按次数的 `Budget` 保持原语义，两者可同时生效。

## 接口

```http
GET  /api/agents               注册表（Agent 职责 / 能力 / 成本 / 生效模型 / 默认轮次预算与模型路由）
POST /api/agent/multi          运行一次，返回 MultiAgentResponse（answer/accepted/acceptance/intent/board/tokens/draft...）
POST /api/agent/multi/stream   同一运行，SSE 事件流：meta → 任务板事件 → acceptance → run.finished → done（或 error）
GET  /api/runs                 最近多 Agent 运行摘要（?limit=1..100）
GET  /api/runs/stats           聚合指标：采纳率 / 平均轮次与耗时 / token / 按 Agent、模型、意图分布
GET  /api/runs/{runId}         一次运行完整记录：头部 + 事件流 + 汇总
```

请求体同 `/api/agent`：`{"message": "...", "history": [...], "sessionId": "..."}`。意图判定会读 `history` 解析追问：「那再写一篇」沿用上一轮主题与平台，「那 10 月呢」沿用选题范围并换月份，「第 2 点展开」交给自由问答结合历史展开。与单 Agent 共用会话记忆与草稿：

- `done` 后问答追加到 `memory`（`sessionId` 存在时）；
- 成稿意图成功后写回会话草稿（`memory.save_draft`），切回单 Agent 助手可以接着改稿 / 配图 / 导出；
- 校验类意图的短指令（如「帮我检查一下」）会优先检查会话最近一份草稿。

SSE 事件示例（节选；闲聊回复还会在 `respond` 执行期间插入若干 `{"type":"token","text":"增量"}` 事件）：

```json
{"type":"meta","runtime":"event_driven_multi_agent","model":"deepseek-chat","agents":[...],"maxRounds":12,"budget":4}
{"type":"run.started","seq":1,"actor":"coordinator","message":"协调器启动：7 个 Agent 待命，轮次上限 12，模型调用预算 4"}
{"type":"task.published","seq":2,"taskId":"t1","message":"理解用户请求","capability":"understand","kind":"understand"}
{"type":"task.claimed","seq":3,"actor":"interpreter","taskId":"t1","message":"理解｜interpreter 接手「理解用户请求」","role":"理解","cost":0}
{"type":"task.completed","seq":4,"actor":"interpreter","taskId":"t1","message":"意图：规范查询（命中规范类问法）"}
...
{"type":"acceptance","message":"最终采纳：通过","acceptance":{"accepted":true,"checks":[...],"reasons":[]}}
{"type":"run.finished","message":"运行结束：5 轮，预算 0/4，已采纳","accepted":true}
{"type":"done","result":{"answer":"...","accepted":true,...}}
```

前端入口：助手页顶部在「单 Agent / 多 Agent 协作」间切换；多 Agent 模式运行中实时展示共享任务板事件，收到 `token` 事件时实时显示回复增量，完成后展示任务列表、验收结论与成稿卡片。

## 意图路由评测

`evals/intent_cases.json` 按产品语义标注用户原话（不是按当前正则能匹配到什么），`evals/intent_eval.py` 调 `detect_intent()` 逐条判定并汇总；纯离线确定性，不依赖模型与密钥，已接入 `evals.runner` 默认套件（`--only intent` 可单跑，`--fail-under` 参与阈值判定）。

**当前结果**：命中 **158/158（100%）**，macro-F1 1.0；追问 10/10，单轮 148/148。

> 注意：这 158 条已用于按误判补规则，100% 属于拟合结果，不代表泛化能力；首轮基线是 122/158（77.2%），泛化评估需要另建未参与调优的盲测集。

| 意图 | 支持 | 预测 | 命中 | 精确率 | 召回率 | F1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 规范查询 `rules` | 22 | 22 | 22 | 1.00 | 1.00 | 1.00 |
| 档案检索 `archive` | 22 | 22 | 22 | 1.00 | 1.00 | 1.00 |
| 稿件校验 `review` | 22 | 22 | 22 | 1.00 | 1.00 | 1.00 |
| 文章成稿 `write` | 24 | 24 | 24 | 1.00 | 1.00 | 1.00 |
| 内容策划 `plan` | 23 | 23 | 23 | 1.00 | 1.00 | 1.00 |
| 选题参谋 `topics` | 23 | 23 | 23 | 1.00 | 1.00 | 1.00 |
| 自由问答 `chat` | 22 | 22 | 22 | 1.00 | 1.00 | 1.00 |

首轮误判 36 条（31 条业务意图漏判落到 `chat`，`chat` 精确率仅 0.4151；另 `review→rules` 2、`topics→plan` 2、`rules→archive` 1），已按误差补规则：扩展口语化的检查 / 润色 / 改写 / 换标题 / 规划 / 按时间等说法；把 `topics` 判定放到 `plan` 之前、`rules` 放到 `archive` 之前；新增 `_RE_PLAN_STRONG` 让明确要方案 / 排期的句子不被选题参谋抢走。同时收紧「改一下」「热门」「能不能」「按时间」等易误伤分支，并在 `tests/test_intent_eval.py` 增加 13 条日常问法防误伤用例，下限抬到 ≥ 95%。后续仍需：另建未参与调优的盲测集、给低置信度加模型兜底或追问、支持组合意图。

## 配置

`.env.example` 新增：

```dotenv
# 可选：多 Agent 协作（api/multi_agent.py）
CAMPUS_MULTI_AGENT_BUDGET=4
CAMPUS_MULTI_AGENT_MAX_ROUNDS=12
# 单个任务最长执行秒数与最多尝试次数（含首次；失败/超时自动重试）
CAMPUS_MULTI_AGENT_TASK_TIMEOUT=90
CAMPUS_MULTI_AGENT_TASK_ATTEMPTS=2
# 可选：token 预算硬上限（0 = 不启用）
# CAMPUS_MULTI_AGENT_TOKEN_BUDGET=50000
# 可选：按 Agent 配模型 / 温度 / 输出上限（name=value，逗号分隔；不填沿用全局模型）
# CAMPUS_AGENT_MODELS=writer=deepseek-reasoner,responder=deepseek-chat
# CAMPUS_AGENT_TEMPERATURES=writer=0.5,responder=0.2
# CAMPUS_AGENT_MAX_TOKENS=writer=2000
# PII 脱敏（日志落盘与历史注入前）；设为 0 关闭
CAMPUS_PRIVACY_SANITIZE=1
```

`CAMPUS_AI_PROVIDER=mock` 时全流程离线可跑（意图 → 风控 → 检索 → 回复 / 成稿 → 输出审查 → 验收），用于演示与测试。运行日志写在 `data/runs/`（`CAMPUS_DATA_DIR` 可改根目录），已加入 `.gitignore`。

`run_multi_agent` / `run_multi_agent_stream` 还支持调用级覆盖：`budget_limit`（次数）、`token_budget`（token，0 不启用）、`max_rounds`。

## 扩展

- **加一个 Agent**：继承 `BaseAgent`，声明 `profile = AgentProfile(name, role, description, capabilities, cost, priority)`，实现 `accepts(task, board)`（可按任务参数补充拒绝条件）与 `handle(task, board, context)` 返回 `AgentOutput`，再加入 `build_agents()` 与（必要时）`_workflow` 的分支；
- **改工作流**：只改 `_workflow(board, task, output)`，在任务完成事件后发布后续任务；不需要改运行时；
- **改验收**：只改 `acceptance(board)`，往 `checks` 加检查项即可；
- **对话式「聊天追问」**：`interpreter` 目前是确定性规则，不花预算、可复现；如果以后要接模型判意图，保持「解析结果写入 `intent` 产物」的契约，其余工作流不用动。

## 测试

```bash
cd campus-kb
CAMPUS_EMBEDDING=off .venv/bin/python -m pytest -q tests/test_agent_runtime.py tests/test_multi_agent.py tests/test_observability.py tests/test_guardrails.py tests/test_intent_eval.py tests/test_reasoning_stream.py
cd ../campus-portal/web && npx vitest run src/pages/Assistant.multi.test.tsx
```

后端 161 条（运行时 21 + 业务 54 + 可观测性 15 + 安全与契约 33 + 意图评测 29 + 推理链与流式 9），前端 6 条；后端全量 844 条、前端全量 177 条均通过。
