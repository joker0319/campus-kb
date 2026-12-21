# 平台化改造记录：第六步「任务队列（批量成稿 Jobs）」

> 承接 `docs/UPGRADE-TRACE-UI.md`。同样四问：为什么、怎么做、取舍、提升了什么。

## 1. 为什么做这一步

前五步都在优化「一次写一篇」：追踪、黑板、评测、风险闸门、轨迹面板。但平台与「单页 RAG 应用」最直观的差别是**能不能排队写一批**：
- 内容号的实际工作流往往是「一周选题一次排期、批量出稿」；
- 手动一次一次输入、等一次一次生成，效率低且无法回看整批进度；
- 后端已有 trace（每次运行有记录）、risk（每条选题有闸门）、黑板（每步状态可查），正好可以让「批量」变成「多条 单篇运行」的简单组合。

## 2. 怎么做

### 2.1 后端 `campus-kb/api/jobs.py`

一次任务 = `data/jobs/<jobId>.json`：

```json
{
  "id": "job-...", "topics": [...], "platform": "wechat", "style": "auto",
  "autoRevise": true, "status": "pending|running|done",
  "items": [{ "topic", "status": "pending|running|done|failed", "runId", "title", "error", "counts" }]
}
```

- `create_job(topics, platform, style, auto_revise)`：校验 1–10 条、每条 2–400 字；
- `run_job(job_id, rules)`：逐条执行——先过 `risk.check_topic`（命中直接标 `failed`，原因写「输入风险拦截：…」不调模型）→ 否则跑 `pipeline.run_pipeline_stream` + `RunRecorder`；单条异常只标该条 `failed`，继续下一条；全部跑完 `status=done`；
- 每条只留摘要（`title` / `counts` / `runId` / `error`），完整成稿在 trace 与草稿箱里；
- 存储沿用原子写 + `JOB_ID_RE` 校验（与 drafts/traces 一致）。

### 2.2 接口（均需登录）

- `POST /api/jobs`：提交 `{topics[], platform, style, autoRevise}` → 立即返回 `{id, status, items}`，用 FastAPI `BackgroundTasks` 后台执行；未配置 `DEEPSEEK_API_KEY` 返回 503；
- `GET /api/jobs?limit=N`：最近任务摘要（含各状态计数）；
- `GET /api/jobs/{jobId}`：任务详情（每条状态、runId、结果标题、错误）。

### 2.3 前端 `BatchJobs` 弹层 + 侧栏入口

- `AppRail` 导航下方新增「批量成稿」（带「批」角标）按钮，只在写文章页传 `onBatch` 时显示；
- `BatchJobs`：一行一个选题 → 提交 → 显示每条状态徽标（待办/进行中/完成/失败）；任务未完成时每 2 秒轮询 `GET /api/jobs/{id}`；完成后可「再提交一批」；
- `api.ts` 新增 `createJob` / `getJob` / `listJobs` 及类型。

## 3. 取舍

| 决策 | 选择 | 放弃的方案 | 理由 |
|---|---|---|---|
| 执行方式 | 串行、后台任务、逐条落盘 | 并发跑多条 | 模型调用有速率限制；串行稳定且每步可观察 |
| 结果存储 | 只留摘要（runId/标题/计数） | 整篇结果塞进 job 文件 | 完整内容已在 trace 与草稿箱，避免重复与膨胀 |
| 进度获取 | 前端轮询 2s | SSE/WebSocket | 最小版；轮询实现简单，任务完成即停 |
| 风险闸门 | 每条选题单独过 | 整批提交时统一校验 | 一条风险不连坐整批；失败原因可定位到具体选题 |
| 草稿写入 | 本轮不写草稿箱 | 自动写草稿 | 最小版先跑通队列；后续把任务结果写入草稿箱只需在 `run_job` 里加一步 |

## 4. 提升了什么

1. **批量能力**：一次提交多条选题，后台排队逐条成稿，进度可查——平台化的第一块「任务」能力。
2. **复用而非重造**：每条就是一次标准 `run_pipeline_stream`，自动获得 trace、黑板、风险闸门与轨迹面板的全部能力。
3. **失败隔离**：单条失败/被风险拦截不影响其它条，错误信息定位到选题。
4. **为排期/批量发布铺路**：`list_jobs` + 各条 `runId` 可直接接「历史批量任务」页面或定时任务。

## 5. 验证

- 后端新增 `tests/test_jobs.py`（5 项）：选题校验（空/过短/超 10 条）、jobId 校验、逐条执行（正常 done + 风险 failed 且不调模型）、单条失败不中断、接口鉴权（未登录 401）与提交/查询/列表/404。
- 前端新增 `BatchJobs.test.tsx`（2 项）：多行提交 → 轮询 → 完成态与风险失败展示；空输入禁用提交。
- 后端全量 **454 项**、前端 **157 项**全过；typecheck / lint / prettier 通过。
- 后端已重启（8000 在线），`/api/jobs` 未登录返回 401；前端 5174 已重启在线。

## 6. 下一步（可选）

- 任务结果写入草稿箱（让批量成稿直接进「草稿箱」可改）；
- 「历史批量任务」页面（读 `list_jobs`，点开看每条 `runId` 的轨迹）；
- 定时/排期任务（某天自动跑一批选题）。

---

## 增量：批量成稿写入草稿箱 + 历史任务（2026-12-21）

**为什么**：最小版里批量成稿完成后只有标题/状态，稿子不在草稿箱，没法接着改稿/导入校稿台；历史任务也只能看到当前 job 的 items。

**做了什么**
- 后端 `jobs.run_job(job_id, rules, email=...)`：每条 `done` 时调用 `drafts` 写入该用户草稿箱（最新在前，最多 `MAX_DRAFTS` 篇），`item.draftId` 记录对应草稿 id；写盘失败只忽略、不中断任务。`POST /api/jobs` 把登录邮箱传给后台任务。
- 前端 `BatchJobs`：完成的条目显示「打开草稿 →」（`#/compose?draft=<draftId>`）；头部新增「历史任务」按钮，读 `listJobs` 列出最近批量任务（条数 / 完成 / 失败计数），点「查看」加载该任务详情。
- 测试：`tests/test_jobs.py` 补「完成后写入用户草稿箱（最新在前、旧草稿保留）」；`BatchJobs.test.tsx` 补打开草稿链接断言。

**验证**：后端 455 项、前端 157 项全过；typecheck / lint / prettier 通过；后端已重启（8000）、前端 5174 在线。
