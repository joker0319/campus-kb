# 平台化改造记录：第五步「前端运行轨迹面板（Run Trace Panel）」

> 承接 `docs/UPGRADE-RISK.md`。同样四问：为什么、怎么做、取舍、提升了什么。

## 1. 为什么做这一步

前四步的后端成果（trace、黑板、评测 runner、风险闸门）都只有接口，没有界面：

- `GET /api/traces/{runId}`、`done.pipeline.board` 已经能回答「这次运行每一步耗时多少、黑板任务被谁认领/跳过」，但用户在页面上看不到；
- 写文章页成稿后只有一行「导入校稿台」，改稿/排查时想知道「这次为什么被修订、哪步花了多久」只能翻 JSON 文件。

这一步把 trace 接出界面：成稿回复的操作条旁加一个可折叠的「运行轨迹」面板。

## 2. 怎么做

### 2.1 前端类型与接口（`src/lib/api.ts`）

- 新增 `TraceStep`、`TraceRunDetail`、`TraceRunSummary`、`TraceListResponse`、`PipelineBoard` 等类型；
- `PipelineTrace.board`（后端 `done.pipeline.board` 快照）；
- 新增 `getTrace(runId)` / `listTraces(limit)`；
- `streamPipeline` 的 `meta` 事件里若有 `runId` 就回调 `onRunId`；`step` 事件仍兼容顶层字段。

### 2.2 新组件 `RunTracePanel`（`src/components/RunTracePanel.tsx` + `styles/runTrace.module.css`）

- 默认折叠为一个「运行轨迹 ▾」小按钮；点开后展示三段：
  1. **步骤**：每步 label、耗时（`ms` 或 `1.2s`）、detail 摘要；
  2. **黑板任务**：每项状态徽标（完成 / 跳过 / 失败 / 进行中 / 待办）、标签、认领者（`by`）、细节；
  3. **黑板事件**：`task_claimed` / `task_done` / `task_failed` 等，带任务 id、发生者、时间戳与消息。
- 数据来源优先级：有 `runId` 时点开按需调用 `getTrace(runId)` 拉完整记录（含每步耗时）；否则用 `done.pipeline.board` 快照 + SSE 的 steps 兜底；加载失败展示错误文案，空数据显示「本次运行暂无轨迹记录」。

### 2.3 接入 `ComposeChat`

- `Turn` 增加 `runId`（`onRunId` 回调写入）；
- 成稿回复的操作条（`role=toolbar`）里在「导入校稿台 →」旁边渲染 `<RunTracePanel runId={t.runId} board={t.result.pipeline?.board} steps={t.steps} onLoadDetail={getTrace} />`。

## 3. 取舍

| 决策 | 选择 | 放弃的方案 | 理由 |
|---|---|---|---|
| 位置 | 成稿操作条旁折叠块 | 独立侧栏/新页面 | 不打断写稿动线；只在需要时展开 |
| 数据来源 | 先快照，点开按需拉完整 trace | 一进页面就请求 | 避免每次成稿多一次请求；耗时等细节只在展开时需要 |
| 展示粒度 | 只展示元信息（步骤/黑板/事件） | 展示完整产物内容 | 与 trace 存储一致，不落模型原文 |
| 状态覆盖 | 独立面板组件 | 复用步骤芯片 | 芯片只显示「✓ 步骤名」，面板要承担耗时与黑板语义 |

## 4. 提升了什么

1. **可观测落到界面**：成稿后点「运行轨迹」就能看到每步耗时、哪些任务被跳过（如「自动修订·跳过：没有需要修订的 error」）、黑板事件顺序。
2. **建立前后端闭环**：trace / 黑板两层数据第一次被页面消费，后续做「历史运行列表」「失败排查」只需复用同一组件。
3. **零行为变更**：面板默认折叠，不影响原有操作条与测试；`streamPipeline` 仅新增可选 `onRunId`。
4. **可测试**：组件单测覆盖折叠/展开、按需加载、失败与空态 4 种情况。

## 5. 验证

- 前端新增 `RunTracePanel.test.tsx` 4 项（默认折叠→展开显示任务状态、有 runId 时拉取并显示 ms、加载失败提示、空态）；
- `api.test.ts` 新增 3 项（`getTrace` 解析、404 报错、`listTraces` 摘要）；
- 前端全量 **155 项**（22 个文件）全过；typecheck / lint / prettier 通过；
- 后端 **449 项**保持通过；5174 前端在线（代理到 8000 正常）。

## 6. 下一步

- **任务队列**（批量成稿：多条 run 排队、进度页读 trace 列表）；
- 或 **历史运行列表页**（读 `listTraces`，点开看各次轨迹）——现有 `RunTracePanel` 可直接复用。
