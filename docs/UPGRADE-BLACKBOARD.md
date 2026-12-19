# 平台化改造记录：第二步「黑板抽象（Blackboard）」

> 承接 `docs/UPGRADE-TRACE.md`。同样四问：为什么、怎么做、取舍、提升了什么。

## 1. 为什么做这一步

第一步把每次运行记成了 trace，但**流水线本身还是「一个函数里串起五个阶段」**：

- 五个阶段直接写在同一段 `run_pipeline_stream` 里，靠局部变量（`ctx`、`article`、`result`）传递状态，阶段之间紧紧耦合。
- 想加一步（比如「风险闸门」）、想换检索器、想让多个 Agent 并行认领任务，都只能改这一个长函数。
- 跑完一次后，内部「谁认领了什么、产出了什么」没有结构化记录，trace 只知道「拉了五个步骤」，不知道它们在协作上的状态。

mind-py 用「共享黑板 + 任务认领 + artifact」做多 Agent 协作。我们不需要它的并发调度，但**值得先拿到它的数据模型**：这样后续加 Agent、加条件分支、加并行都不用重写编排。

## 2. 怎么做

### 2.1 新增 `campus-kb/api/blackboard.py`

- `RunBoard`：一次运行的共享状态
  - `tasks: list[BoardTask]` —— 计划任务（`pending / running / done / skipped / failed`），`plan()` 幂等登记，`claim()` / `done()` / `skip()` 推进状态；
  - `artifacts: dict[str, Any]` —— 阶段产物（`ctx`、`article`、`result`、`revisions`），后续阶段只读它，不直接调用上游；
  - `events: list[BoardEvent]` —— `task_claimed` / `task_done` 等，带相对时间戳（毫秒），可审计、可回放。
- 提供 `summary()` 快照：给接口与日志用（tasks / events / artifactNames）。

### 2.2 `pipeline.py` 拆成五个阶段函数

`run_pipeline_stream` 不再承载实现，只做调度：

| 阶段 | 函数 | 读黑板 | 写黑板 |
|---|---|---|---|
| 检索 | `_stage_retrieve` | topic/rules/settings | `ctx`、`mode` |
| 成稿 | `_stage_compose` | `ctx`、`mode` | `article`、`prepared` |
| 发前检查 | `_stage_review` | `article`、`ctx` | `result`、`initialCounts` |
| 自动修订 | `_stage_revise` | `initialCounts`、`result` | 覆盖 `result`、`revisions` |
| 排版导出 | `_stage_export` | `result` | — |

每个阶段只做三件事：`board.claim(task)` → 读产物 → `board.done(task)`；**阶段之间没有直接调用**。

### 2.3 调度层统一产出事件与 trace

`run_pipeline_stream` 把每个阶段 yield 的 `step` 事件统一记入 `RunRecorder`，`meta` 事件仍带 `runId`；`done` 结果里多带一份 `pipeline.board` 快照（任务状态 + 事件 + 产物名），trace 的 `finish()` 会把它存进 `data/traces/<runId>.json` 的 `board` 字段。

## 3. 取舍

| 决策 | 选择 | 放弃的方案 | 理由 |
|---|---|---|---|
| 调度 | 仍串行 | 多 Agent 并发认领 | 当前业务有明确顺序；先落数据结构，等真有并行需求再换调度器 |
| 事件最小集 | `task_claimed` / `task_done` | 完整黑板书（含每个 Agent 的输入输出） | 避免日志膨胀；需要时再加 `artifact_written` |
| 黑板存储 | 内存（随一次运行） | 落盘持久化 | 黑板是「一次运行的协作状态」，持久层交给 trace（已做） |
| 阶段间依赖 | 只经 `board.get/put` | 保留函数返回值传递 | 保证可替换：换一个检索器，只需重写过 `ctx` 即可 |

## 4. 提升了什么

1. **可替换**：任一阶段（检索 / 成稿 / 检查 / 修订 / 导出）可以独立替换、单独单测，不再被长函数绑死。
2. **可扩展**：加「风险闸门」只需新增 `_stage_risk` 并在调度里插到 `_stage_review` 之前；加并行（例如大纲与素材同时取）只需换调度层。
3. **可审计**：一次运行后能回答「哪个任务被谁认领、跳过了什么、为什么跳过」——`done.pipeline.board` 与 trace `board` 字段都能看到。
4. **向多 Agent 平滑演进**：`BoardTask` 的 `by` 字段已经预留「认领者」，将来一个任务可以被 `writer` / `reviser` 不同角色认领，数据结构不用改。
5. **行为不变**：SSE 事件序列、`done` 结构、前端均未变；既有 426 项测试保持通过。

## 5. 验证

- 新增 `tests/test_blackboard.py`（6 项）：任务幂等登记、认领/完成、计划外任务自动登记、跳过语义、产物读写、快照、`new_board_id` 唯一、`done.pipeline.board` 状态（含 revise 未触发时 `skipped`）。
- 回归：`tests/test_pipeline.py` 事件序列与「最多修订一轮」用例保持通过；`tests/test_trace.py` 的 trace 步骤记录通过。
- 后端全量 **432 项全过**；前端未改动（146 项）。

## 6. 下一步

- **评测 runner**（把 `evals/` 做成一条命令汇总成稿/检索/Agent 三类 + 接 CI）。
- **输入侧风险闸门**（插到 `_stage_retrieve` 之前，命中即跳过成稿并给出原因）。
- **任务队列**（批量成稿，多条 run 并行排队）。
- **前端「运行轨迹」面板**（读 `/api/traces/{runId}`，展示步骤与黑板事件）。
