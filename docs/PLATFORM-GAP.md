# 平台化差距梳理（campus-kb vs mind-py）与分阶段 TODO

> 对照日期：2026-12-29；更新：2027-01-01（P0–P3 全部完成，T3.5 文档校准）。对照对象：`campus-kb`（FastAPI 后端 `campus-kb/api` + React 前端 `campus-portal/web`）与 `~/Desktop/mind-py`。
> 目的：把「功能演示能跑」推进到「多人可稳用」，只列**可验证的工程差距**，不重复已经做到的。

---

## 一、总体结论

经过黑板、追踪、评测、风险闸门、风格画像、任务队列、事件驱动多 Agent 几轮迭代，以及 P0–P3 平台化改造，**功能与平台底座均已追平 mind-py，局部领先**（本地检索效果、前后端测试规模、评测闭环、部署外壳、离线能力）。原四块底座差距均已补齐：

1. **数据底座**：SQLAlchemy 2 关系库（SQLite 默认 / PostgreSQL 可选）+ Alembic 迁移至 `0003` + 备份/校验/恢复 + JSON→DB 迁移 + 保留期清理与会话 TTL；
2. **权限与归属**：邮箱验证码 + HMAC token、viewer / editor / admin 三角色，全部资源按 `owner` 隔离，接口 IP 限流 + 按用户配额；
3. **工具治理**：MCP 工具三档风险分级 + `confirm` + 审计落库 + 人工审批闭环，任务队列由独立 worker 条件 UPDATE 原子认领执行；
4. **评测与可观测**：7 套离线评测 + CI 固定小语料 / 覆盖率 / pyright / strict 增量门槛 / E2E / 压测；结构化日志、请求 ID、`/api/metrics`、5 条告警阈值与 webhook 主动通知。

原两处**现成缺陷**已修（T0.7）：`/api/style-profile` 路由重复注册、`jobs.resume_job()` 缺 HTTP 与启动自恢复。剩余差距主要是**单实例限制**（限流计数、审批锁、告警状态仍在进程内，无 Redis / 分布式队列）与检索未接 reranker；T3.5 已将核心模块纳入 pyright strict 增量门槛，其余模块分批收紧。

---

## 二、逐项对照矩阵

| 维度 | campus-kb 现状（证据） | mind-py | 差距判定 |
|---|---|---|---|
| 数据持久化 | SQLAlchemy 2 关系库（默认 SQLite，`CAMPUS_DATABASE_URL` 可切 PostgreSQL，`api/db.py`）：users / sessions / session_drafts / drafts / traces / runs / jobs / finals / feedback / audit 全部落表；Alembic 迁移至 `0003`（含会话标题与检索文本回填）；JSON→DB 迁移、`backup_db.py` 备份/校验/恢复（`api/backup.py`）；无 Redis：限流与指标为进程内，任务队列用关系库条件 UPDATE 原子认领 | MySQL + SQLAlchemy + Redis 短期记忆 | **关系库与迁移已追平**（无 Redis） |
| 身份权限 | 应用层邮箱验证码登录（开发模式可回显）+ HMAC token（`api/auth.py`）；viewer / editor / admin 三角色（`require_role` / `EditorDep` / `AdminDep`），写接口与管理接口独立鉴权，`/api/metrics` 支持 admin 或 `CAMPUS_METRICS_TOKEN`；nginx 反代 + TLS（含 Let's Encrypt 续期） | `UserAccount` + `ROLE_USER/ROLE_ADMIN`，admin 路由单独隔离 | **已追平**（角色粒度更细） |
| 多租户隔离 | 关系库记录统一带 `owner`（T0.5）：drafts / traces / runs / jobs / finals / feedback / sessions 按登录邮箱过滤（本人 + 无主历史，admin 看全部），交叉访问 403/404；会话管理页 `#/sessions` 本人可见（admin 全部）；管理接口独立 `AdminDep` 鉴权；按登录用户配额限流（T3.2：`compose` / `agent` / `jobs` 三桶滑动窗口，429 + Retry-After，可配可关） | 会话、报告、case、预警按 `user_id` 归属；管理员接口单独鉴权 | **已追平**（配额限流为单实例进程内计数） |
| 会话记忆 | 关系库 `sessions` 表；12 轮窗口 + 抽取式 brief 摘要；会话标题（首句自动生成，可改名）、列表/搜索分页/详情/删除接口与管理页 `#/sessions`（配合 T0.5 归属与只读校验，助手深链可恢复历史）；会话 TTL 默认 180 天（T3.1，按 `updated_at` 清理并连带删跨轮草稿，`CAMPUS_RETENTION_SESSION_DAYS`，0 关闭） | MySQL 消息全量 + Redis 最近 40 条 TTL + 压缩摘要；有用户会话列表与详情 | **基本追平**（TTL 走每日清理；无 Redis） |
| 知识库检索 | 本地 ONNX bge-small-zh + BM25 + RRF + 实体词硬约束 / 时效加权 / 按文件限额重排；234 篇推文 + 26 档案；四档基线 100%（`README.md` §4） | Chroma + OpenAI embedding + BM25 + 本地 reranker；支持降级 | **检索效果与离线能力更强** |
| 知识库运维 | `api/kb.py`：管理接口 + 8 个 MCP 工具在线增删改文档、重建索引、快照/回滚（快照 zip 含 manifest + sha256，回滚前自动安全快照）；操作耗时/结果入 `jobs`（`kind=kb`）可查，删除与回滚走人工审批；快照保留策略由 T2.2 定期裁剪（默认留最近 20 份） | 启动同步默认知识、后台追加文章、rebuild-vector、快照备份与裁剪 | **已追平** |
| Agent 编排 | 事件驱动 runtime、TaskBoard、预算/token 上限、超时重试、取消、产物契约、模型路由、8 Agent 注册表、黑板、评分/验收（`api/agent_runtime.py`、`api/multi_agent.py`） | Coordinator + SafetyAgent + ContextAgent/ResponseAgent、黑板、artifact、SAFETY_OVERRIDE | **基本追平，局部领先** |
| 工具治理 | MCP 工具三档风险（read / write / destructive，`api/tool_risk.py`）：写操作需批准、destructive 强制 `confirm=true` 并走人工审批（pending → approved → consumed，`api/approvals.py`），调用与审批落 `audit` 表；批量成稿队列支持幂等、退避重试、死信、统计（`api/jobs.py`、独立 worker T3.3）；接口 IP 限流 + 按用户配额（T3.2） | 工具按风险等级授权、`ToolAuditRecord` 审计、tool_jobs 队列、邮件限流、死信 | **已追平**（限流为单实例进程内计数） |
| 评测体系 | 7 套：rag 28 条 + CI 固定合成小语料 15 篇 / 12 条、compose 12 条、intent 158 条、judge 5 维、skill A/B 30 对 + 符号检验、risk 52 条、answer 12 条；统一 runner 一键汇总（含 `--markdown` 指标表）；后端 1087 测试 + 前端 190 单测 + 5 条 Playwright E2E；CI 跑小语料检索评测、pyright、90% 覆盖率门槛、E2E 与压测基线（`evals/`、`docs/SKILL-AB-EVAL.md`） | 4 个 runner：rag、answer_eval 30 条、agent A/B 30 条、risk_eval；另有 harness 6 套 | **评测闭环与 CI 均领先** |
| 可观测性 | 结构化 JSON 日志 + 请求 ID 中间件 + `/api/metrics`（Prometheus/JSON）+ 5 条告警阈值与状态切换日志（`api/telemetry.py`，T2.1、T3.4）：状态切换可 POST `CAMPUS_ALERT_WEBHOOK` 主动通知（失败只记日志不阻断）；trace/runlog 落库、`/api/runs/stats`、工具调用审计与审批落 `audit` 表、前端轨迹面板与审计管理页 | `AgentRunTrace` 表、审计表 + 管理员查询 | **已追平**（查询化、审计落库、指标与告警均具备） |
| 数据保留 | `api/retention.py` + `tools/retention.py`：traces/runs 90 天、终态 jobs 30 天、audit 365 天、会话 180 天（连带删跨轮草稿，T3.1）、知识库快照留最近 20 份、轮转日志 30 天（均可配）；结构化日志文件按大小轮转（10MB×5），容器日志 json-file 轮转；`deploy/campus-maintenance.cron` 每日备份（保留 14 份）+ 清理；管理接口可查策略 / 手动清理 / 触发备份 | 快照备份与裁剪、定时任务 | **已追平** |
| 部署发布 | 多阶段镜像（`deploy/api.Dockerfile` / `web.Dockerfile`，非 root、OCI 标签、HEALTHCHECK、镜像内含 Alembic）+ `.github/workflows/images.yml`：PR 构建校验，main 推送 GHCR `:main/:latest/:sha`，`v*` 推语义化版本；compose 可用 `CAMPUS_API_IMAGE` / `CAMPUS_WEB_IMAGE` 指向发布镜像；4 容器：web（nginx+TLS+certbot）/ api（只入队）/ worker（`python -m api.worker`，条件 UPDATE 原子认领 pending 任务）/ certbot；api 与 worker 共享 `campus-data` 卷；`CAMPUS_INPROCESS_JOBS=0` 时 API 进程不做任务自恢复与后台执行；前后端 CI + Playwright E2E 5 条 + `tools/loadtest.py` 压测基线（CI 门槛：错误率 ≤1%、P95 ≤2000ms、≥20rps；本机基线约 1000rps / P95 ≈24ms） | Docker Compose 起 MySQL/Redis/app、单测 CI | **任务执行已独立 worker**；限流/审批锁/告警状态仍为进程内单实例 |
| 代码组织 | 后端约 1.5 万行 / 62 个模块：`api/main.py` 仅 86 行做应用装配，路由按域拆到 `api/routes/*`（7 个模块）、共享依赖在 `api/deps.py`、逻辑编排下沉到 `api/services/*`（8 个模块）、任务执行独立 `api/worker.py`，`models.py` / `schemas.py` 独立；pyright 已接入 CI（standard 模式 0 错误；`pyright.strict.json` 对 6 个核心模块启用 strict 增量门槛，其余按批收紧） | `api/routes.py` + `services/` + `models/` + `schemas/` + `core/` 分层 | **已追平** |

**不要照搬 mind-py 的部分**：Basic Auth（SHA256 口令）、8 个测试文件 33 个用例、原生 HTML 前端、无迁移脚本——这些是我们已经领先的或成形度更低的选择。

---

## 三、分阶段 TODO

每个任务给出「改动面 / 验收」。优先级按「不做会卡住多人使用」排，不按实现难度排。

### P0 — 数据底座与权限归属（先做）

目标：元数据进关系库、资源有主、接口有角色与限流。

- [x] **T0.1 引入 SQLite + SQLAlchemy（开发/单机默认）与 Postgres 兼容（生产可选）** — 2026-12-29 完成
  - 落地：`api/db.py`（连接串/Engine/Session/`init_db`/`session_scope`）、`api/models.py`（9 张表，`owner` 列先留空）、`alembic/`（`0001_initial` 迁移）、`api/main.py` 启动 lifespan 空库自动建表、`pyproject.toml` 依赖 + `postgres` 可选 extra、`.env.example` 的 `CAMPUS_DATABASE_URL`；`tests/test_db.py` 6 条覆盖建表/事务/回滚/迁移与模型一致性
  - 保留：检索语料与图片仍留文件；现有 `data/*.json(l)` 兼容读
  - 验收：空库启动自动建表（TestClient lifespan 验证 9 张表）；`alembic upgrade head` 与 `Base.metadata` 表/列/索引一致；原有 861 条测试全绿（含新增共 872 passed）
- [x] **T0.2 迁移脚本与兼容读** — 随 T0.1 一并完成
  - 脚本 `tools/migrate_json_to_db.py`：支持 `--dry-run` / `--data-dir` / `--database-url`，按主键 merge 幂等，输出各表条数与跳过数；兼容旧版运行日志 `kind` 字段；`tests/test_migrate_json_to_db.py` 5 条
  - 实测导入（`data/`）：sessions 11、drafts 5（跳过 2 个会话草稿）、traces 162、runs 21、jobs 1、finals 3、feedback 8；重复执行条数不变
- [x] **T0.3 备份恢复** — 2026-12-29 完成
  - `api/backup.py`：`backup_database`（SQLite 用 `VACUUM INTO` 一致性快照、原子落盘；PostgreSQL 封装 `pg_dump --format=custom`；默认保留最近 10 份普通快照，`pre-restore` 不参与清理）、`verify_backup`（`PRAGMA integrity_check` + 应用表齐全，PostgreSQL 校验 `PGDMP` 头与 `pg_restore --list`）、`restore_database`（先校验再恢复；当前库先自动留 `…-pre-restore.db`；SQLite 原子替换目标并清理 `-wal`/`-shm` 与缓存 Engine；`target_url` 可指向临时实例演练）、`list_backups`
  - `tools/backup_db.py`：`backup` / `list` / `verify` / `restore [--to]` 子命令，支持 `--label`、`--keep`、`--no-pre-backup`、`CAMPUS_BACKUP_DIR`；定时快照交给 cron（示例见脚本头注释）
  - 验收：`tests/test_backup.py` 12 条（round-trip 恢复、恢复到临时实例且原库不动、损坏/空库/异种备份拒绝、当前库损坏时跳过 pre-restore 仍能恢复、WAL 清理与缓存 Engine 刷新、保留策略、PostgreSQL 命令封装与工具缺失报错、CLI 全流程）；对真实 `data/campus.db` 备份后恢复到 `/tmp` 临时实例，9 张表行数逐表一致；后端全量 892 passed
- [x] **T0.4 用户与角色模型** — 2026-12-29 完成
  - `api/users.py`：`record_login`（首次登录建用户，默认 `editor`；`CAMPUS_ADMIN_EMAILS` 命中授予 `admin`）、`get_role`、`list_users`、`set_role`（非法角色 / 降级最后一名 admin 拒绝）；`tools/set_role.py` 运维脚本（不存在则新建，用于初始化首个管理员）
  - `api/auth.py`：token 载荷加 `role`（`sub`/`role`/`exp`），`token_claims` / `token_role`，旧 token 无 role 仍可解析；`api/schemas.py` 的登录与 `/api/auth/me` 响应带 `role`
  - `api/main.py`：`AuthUser` + `current_user`（角色查 `users` 表，改角色立即生效）、`require_role(*roles)` 工厂；管理接口 `GET /api/admin/users`、`POST /api/admin/users/{email}/role`（仅 admin，404/400 处理）
  - 验收：`tests/test_roles.py` 8 条（token 带 role、环境变量授予 admin、editor/viewer 403、匿名 401、升降级即时生效、最后一名 admin 保护、非法角色/未知用户、旧 token 兼容、CLI）；`tests/test_auth.py` 已适配临时库与 `role` 字段；后端全量 880 passed
  - 说明：viewer 对业务写接口的只读限制、资源归属过滤留待 T0.5
- [x] **T0.5 资源归属与查询过滤** — 2026-12-29 完成
  - 存储层（记录自带 `owner` 字段，文件存储不变）：`memory.append(owner=…)`（无主会话首写认领）、`RunRecorder(owner=…)`、`runlog.start_run(owner=…)`（owner 不做 PII 脱敏）、`jobs.create_job/create_skill_job(owner=…)`（owner 进幂等指纹，跨用户同键不重放）、`feedback.record_feedback/save_final(owner=…)`；各 `load/list/stats/get` 支持 `owner` 过滤（本人 + 无主历史，admin 传 None 看全部）；草稿仍按登录邮箱哈希天然隔离
  - 接口层（`api/main.py`）：`AuthUserDep` + `_owner_scope()` 统一过滤 traces / runs / jobs / finals / feedback（交叉访问详情 404、会话 403、重试 404）；`EditorDep = require_role("admin","editor")` 锁住生成、反馈、最终版、草稿写、任务创建/重试、风格画像审批等写接口，`viewer` 只读可查自己的资源；`memory` 会话归属校验（他人会话 403）
  - 前端：`api.ts` 的 `postFeedback` / `saveFinal` / `getFinals` 改用 `authFetch`，带登录头
  - 迁移：`tools/migrate_json_to_db.py` 读取记录 `owner` 并回填关系库 `owner` 列；`conftest.py` 把默认关系库隔离到临时目录，测试不再碰真实 `data/campus.db`
  - 验收：`tests/test_ownership.py` 6 条（traces/runs/反馈/最终版/任务/会话交叉访问 404/403、admin 全量、无主历史可见、会话认领、viewer 写 403/读 200、任务幂等键按归属隔离）；`tests/test_migrate_json_to_db.py` 补 owner 回填 1 条；后端全量 899 passed；前端 177 passed
- [x] **T0.6 生产邮件通道与接口级限流** — 2026-12-29 完成
  - `api/mail.py`：`CAMPUS_MAIL_PROVIDER` 切换 noop（默认，开发回显 dev_code）/ smtp（`CAMPUS_SMTP_*`：主机、端口、账号、STARTTLS/SSL、超时、发件人）/ sso（预留，显式报错）；发送失败抛 `MailError`，`auth.request_code` 回滚本次验证码与冷却，接口层转 503
  - `api/ratelimit.py`：通用进程内滑动窗口（`次数/秒` 环境变量配置，按 IP 计数；内网反代取 X-Real-IP，不信任公网直连的转发头）；`/api/auth/code` 默认 5/60、`/api/auth/verify` 默认 10/60，超限 429 + `Retry-After`
  - 验收：`tests/test_auth_mail_ratelimit.py` 11 条（本地 SMTP 捕获服务端到端收码登录、缺 host/SSO/未知通道 503、SMTP 默认值、两端点 429 与窗口过期、IP 提取与配置回落）；后端全量 919 passed
- [x] **T0.7 修现成缺陷** — 2026-12-29 完成
  - 删除 `api/main.py` 重复注册的第二段 `/api/style-profile` 三路由（OpenAPI 与 `app.routes` 各路径只出现一次）；顺手清理 `tests/test_jobs.py`、`tests/test_auth.py` 里整段复制粘贴的重复用例
  - `api/jobs.py`：`unfinished_jobs`（未完成任务枚举）、`mark_interrupted_failed`（缺模型时标记失败原因、可 retry 重排）、`recover_unfinished_jobs`（启动恢复；条目全终态仅收尾、单个任务异常不阻塞其它）；`api/main.py` lifespan 启动时若有未完成任务则在后台恢复（不阻塞启动，shutdown 取消）；新增 `POST /api/jobs/{job_id}/resume`（editor、归属 404、无中断条目 400）
  - 验收：`tests/test_job_recovery.py` 9 条（任务枚举、续跑、缺模型标记失败、全终态收尾、异常隔离、HTTP 恢复/跨用户 404、lifespan 触发、style-profile 路由唯一）；后端全量 919 passed
- [x] **T0.8 业务读写切到关系库（owner 字段 + 事务）** — 2026-12-29 完成
  - 存储层：`memory`（sessions + 新增 `session_drafts` 跨轮草稿）、`drafts`（草稿箱，加 `owner`/`position`）、`trace`、`runlog`（meta/events/summary 分列）、`jobs`（幂等键/指纹/入队耗时落唯一索引列与 `enqueue_ms`）、`feedback`（feedback + finals）全部改为关系库读写；写路径统一 `db.session_scope()` 单事务提交/回滚，会话追加与运行日志事件追加用 `with_for_update()` 锁行；`owner` 归一化小写存列并按列过滤（本人 + 无主历史，admin 看全部）
  - 迁移：Alembic `0002_business_db`（新增 `session_drafts` 表，`drafts.owner/position`、`jobs.idempotency_key/idempotency_fingerprint/enqueue_ms` 列与唯一索引）；`migrate_json_to_db.py` 支持会话草稿、`jobs/idem/` 幂等映射回填；`init_db` 空库建表后写入 Alembic 版本戳，旧结构库启动时提示先 `alembic upgrade head`；`backup` 允许 0001 旧库备份
  - 实测：本地库备份 → 升级到 `0002_business_db` → 重导 JSON（sessions 11、session_drafts 2、drafts 5、traces 192、runs 21、jobs 1、finals 3、feedback 8）；业务模块读取冒烟通过
  - 验收：新增 `tests/test_db_store.py` 4 条（草稿覆盖事务回滚、各表 owner 归一化、草稿归属补记、任务幂等/入队列与唯一约束）；`test_db.py` 7 条（含 0001→0002 升级）；`test_migrate_json_to_db.py` 7 条；`test_backup.py` 13 条；后端全量 926 passed

### P1 — 工具治理、知识库运维、评测闭环

- [x] **T1.1 MCP 工具风险分级与授权** — 2026-12-29 完成
  - 新增 `api/tool_risk.py`：三级风险（read / write / destructive，未知工具按 destructive 兜底）；角色矩阵 viewer=read、editor=read+write、admin=全部；主体角色用 `CAMPUS_MCP_KEY_ROLES=name:role` 配置（未列出默认 editor、非法按 viewer，stdio 固定 admin）；`catalog()` / `allowed_tools(role)` 供清单与测试使用
  - 工具元数据：`tools/list` 每个工具带 `_meta.risk` 与 `ToolAnnotations`（readOnlyHint / destructiveHint）；三个 SKILL.md 声明 `risk: write`，技能注册表解析 `risk` 字段（缺省 write、非法 destructive）
  - 中间件（`api/mcp_guard.py`）：鉴权 → 限流 → 风险授权；write/destructive 工具要求参数显式 `confirm=true`（严格布尔真），未授权或未确认直接返回结构化 JSON 拒绝（CallToolResult，isError=true，error.code = forbidden / confirmation_required），不进入工具函数；`tools/list` 按角色过滤
  - 验收：新增 `tests/test_tool_risk.py` 9 条（清单与元数据一致、未知工具兜底、SKILL.md 风险声明、角色矩阵、主体映射、授权矩阵含字符串 confirm 拒绝、中间件结构化拒绝不调用下游、tools/list 按角色过滤、真实 stdio 子进程写工具需 confirm 且带 confirm 可执行）；`tests/test_mcp_guard.py`、`tests/test_mcp_server.py` 全通过；后端全量 935 passed（T1.1 完成时）
- [x] **T1.2 工具调用审计落库与审计管理页** — 2026-12-29 完成
  - 新增 `api/audit.py`：每次 `tools/call`（成功 `ok`、工具返回错误或抛异常 `error`、被限流/权限/确认拦截 `denied`）写入 `audit` 表 `action = tool.call`，含调用主体（actor + detail.role）、工具名、风险级、结果状态、`durationMs`、`error.code` / `message`、`argsDigest` 与脱敏 `argsSummary`（敏感键打码、字符串截断，confirm / approval_id 不进摘要）；审计写库失败只记日志，不阻断工具调用
  - `api/mcp_guard.py` 全路径接入审计（限流抛错、授权拒绝、下游异常/错误结果、正常返回）；`api/main.py` + `schemas.py`：`GET /api/admin/audit`（仅 admin；action / status / actor / tool / risk 过滤 + limit / offset 分页）
  - 前端：新增 `#/audit` 审计管理页（`campus-portal/web/src/pages/AdminAudit.tsx`），含「调用审计」列表（过滤、分页、脱敏参数摘要、耗时、错误码）与「人工审批」tab（查看审批单、通过/驳回，补齐 T1.3 的 Web 审批入口）；侧栏仅 admin 显示「审计管理」，登录响应保留 role，旧会话经 `/api/auth/me` 补齐
  - 验收：新增 `tests/test_audit.py` 7 条（拒绝/确认/审批拦截/工具错误/异常/限流全路径落库、参数脱敏不落密钥、审计失败不阻断、管理接口 401/403/过滤/分页/422）；前端 `AdminAudit.test.tsx` 4 条（列表与脱敏摘要、筛选翻页、403 无权限、审批通过/驳回）；后端全量 952 passed、前端 181 passed
- [x] **T1.3 人工审批点** — 2026-12-29 完成
  - 新增 `api/approvals.py`：审批单与流转记录存 `audit` 表（`tool.approval` / `tool.approval.decision` / `tool.approval.consumed`），状态机 `pending → approved → consumed`，`pending → rejected`、超时 `→ expired`；条件 `UPDATE` 原子流转；默认有效期 30 分钟（`CAMPUS_MCP_APPROVAL_TTL`）；绑定 `principal + tool + argsDigest`（剔除 confirm/approval_id），审批通过后原主体同工具同参数重调只执行一次；`argsSummary` 敏感键打码与截断（脱敏工具由 `api/audit.py` 提供）
  - `api/mcp_guard.py`：destructive 工具在角色与 confirm 校验后过审批闸门，未审批返回结构化拒绝 `approval_required`（带 approval_id / status / expires_at），不进入下游工具；被驳回/过期/已用/主体工具参数不一致（`approval_rejected` / `approval_expired` / `approval_used` / `approval_mismatch`）均不执行
  - `api/main.py` + `schemas.py`：`GET /api/admin/approvals`（状态过滤、limit）、`POST /api/admin/approvals/{id}/approve|reject`（仅 admin，404/409/422）
  - `api/mcp_server.py`：destructive 级 skill 自动补 `approval_id: str = ""` 参数（与 confirm 同在分发前弹出）
  - 前端：审计管理页「人工审批」tab 提供审批单状态过滤、意见填写与通过/驳回操作（Web 审批入口）
  - 验收：新增 `tests/test_approvals.py` 10 条（pending→approved→consumed 状态机、驳回与非法流转、过期、中间件未审批不调用下游、审批后一次性执行与绑定校验、被驳回拦截、管理接口权限与 404/409/422、审计参数脱敏、真实 stdio 子进程破坏级 skill 端到端）；前端 `AdminAudit.test.tsx` 审批 tab 用例；后端全量 952 passed、前端 181 passed
  - 说明：审批记录已进 `audit` 表；Web 端审批入口在审计管理页「人工审批」tab（T1.2 同步补齐）
- [x] **T1.4 知识库在线运维接口** — 2026-12-29 完成
  - 新增 `api/kb.py`：文档 = `corpus/text/*.txt`（`*_DOCUMENT` 为内部档案，默认公开范围不可见）；`list_docs` / `read_doc` / `save_doc` / `delete_doc` / `rebuild_index` / `create_snapshot` / `list_snapshots` / `rollback_snapshot`，每次写操作清检索缓存（`search.clear_caches` + `rag.clear_index_caches`）保证立即生效；文件名白名单校验、1 MB 上限、临时文件 + `os.replace` 原子写
  - 快照：`data/kb-snapshots/kb-<UTC时间>-<随机>.zip`（`manifest.json` 记录文件列表/字节数/sha256 + `text/` 正文）；回滚先完整校验 zip 与逐文件 sha256，自动打 `pre-rollback:<id>` 安全快照后 staging 整目录替换，并删除快照中不存在的新增文档
  - 操作记录复用 `jobs` 表：`kind="kb"`（`start_kb_operation` / `finish_kb_operation` / `list_kb_operations`），记录 action、target、actor、耗时、状态、结果/错误；`kb` 类记录不支持重试/恢复/后台重跑，启动恢复将残留 running 记录标为 failed
  - 接口：管理端（`AdminDep`）`GET/PUT/DELETE /api/admin/kb/docs[/{name}]`、`POST /api/admin/kb/rebuild`、`GET/POST /api/admin/kb/snapshots`、`POST /api/admin/kb/snapshots/{id}/rollback`、`GET /api/admin/kb/operations`；MCP 新增 8 个工具（`list_kb_docs` / `read_kb_doc` / `list_kb_snapshots` 为 read，`save_kb_doc` / `rebuild_kb_index` / `create_kb_snapshot` 为 write，`delete_kb_doc` / `rollback_kb_snapshot` 为 destructive 并带 confirm + approval_id 走 T1.3 审批链路）
  - 验收：新增 `tests/test_kb.py` 14 条（增删改后检索可见性、缺失文档失败记录、内部档案隔离、名校验、索引重建清旧向量、操作记录不可重试、中断恢复标 failed、快照回滚恢复文档与检索、坏 id/缺快照/篡改 zip 拒绝、损坏快照列表展示、管理接口权限、HTTP 全流程、MCP 审批链路与工具执行）；`test_mcp_server.py` / `test_tool_risk.py` 同步工具清单与风险断言；后端全量 1007 passed、覆盖率 91.98%、pyright 0 errors
- [x] **T1.5 评测补齐** — 2026-12-29 完成
  - `evals/risk_cases.json` + `evals/risk_eval.py`：52 条（应拦 32 / 正常 20；敏感主题 13、主权表述 7、提示注入 14，含 2 条混合类别），输出拦截 precision / recall / F1、各类别召回率、类别完全匹配率与漏拦 / 误杀 / 类别不符明细
  - `evals/answer_cases.json` + `evals/answer_eval.py`：12 条素材摘自真实推文的回答用例，确定性检查 `fabricated_citation`（引用不存在 / 参考来源文件行号不符）、`unsupported_claim`（硬事实不在引用素材或用词无重合）、`uncited_claim`（硬事实无引用）；输出引用有效率、有据率、硬事实引用率与问题检出 precision / recall；本地有语料时校验素材片段仍存在于原文件
  - `evals/runner.py`：`risk` / `answer` 加入默认套件与 `--only`，`overall` 汇总新增风险与回答指标并纳入 `--fail-under`；新增 `--markdown` 统一指标表（`markdown_summary`），一条命令输出统一报告
  - 验收：新增 `tests/test_risk_eval.py` 13 条、`tests/test_answer_eval.py` 23 条、`test_eval_runner.py` 补 2 条；后端全量 990 passed；基线写入 `README.md` §4（risk 52/52 100%；answer 12/12，引用有效率 93.3% / 有据率 73.3% / 硬事实引用率 83.3%）
- [x] **T1.6 CI 补强** — 2026-12-29 完成
  - `evals/mini_corpus/`（15 篇人工合成语料，随仓库提交，无真实人名/内部信息）+ `evals/rag_mini_cases.json`（12 条）；`tests/test_rag_mini_eval.py` 3 条与 CI 步骤跑 BM25 keyword 基线（hit@5 ≥ 95%、MRR ≥ 0.90；当前 hit@5 100%、MRR 0.9583）
  - 开发依赖加入 `pyright`、`pytest-cov`；`[tool.pyright]` 从 `strict`（存量 3837 条 `Unknown` 传播告警）先切到 `standard` 软门槛并修完 19 条存量错误（`agent_runtime` 空上下文、`approvals` rowcount 类型、`blackboard` 重复函数、`deepseek` usage 判空、`docx_io` 段落/表格类型、`main` 启动恢复误传 `load_rules()` 元组、`auth` 返回 TypedDict、`rag` 模型注解、`style_profile` platforms 判空），CI 0 错误
  - CI backend job：`pytest --cov --cov-fail-under=90`（当前 92.12%）、`uv run pyright`、固定小语料 `rag_eval --fail-under 0.95`、统一 runner；README §4.0 同步本地等价命令
  - 验收：后端全量 993 passed（覆盖率 92.12%）、pyright 0 errors、小语料评测 12/12（MRR 0.9583）；PR/push 上 CI 显示覆盖率、类型检查与固定语料评测结果

### P2 — 运维与体验打磨

- [x] **T2.1 结构化日志、请求 ID、指标端点、告警阈值** — 2027-01-01 完成
  - 新增 `api/telemetry.py`：`configure_logging()`（`CAMPUS_LOG_FORMAT` json 默认 / text、`CAMPUS_LOG_LEVEL`）、`JsonFormatter`（ts/level/logger/message/requestId/event/自定义字段，敏感键打码、长字符串截断）、`log_event()`；`RequestIdFilter` 把 contextvar 请求 ID 注入每条日志
  - `RequestContextMiddleware`（纯 ASGI，不破坏 SSE）：读取/生成 `X-Request-ID`（`[A-Za-z0-9._-]{1,64}` 校验，非法重新生成），响应头回写；写 `http.request` 结构化访问日志（method/path/route/status/durationMs，4xx warn / 5xx error）；自动记 `http_requests_total{method,route,status}` 与 `http_request_duration_ms` 直方图，路由取模板（未匹配归 `<unmatched>`），`/api/metrics` 自身不计入
  - 指标注册表 `MetricsRegistry`（线程安全计数器/仪表/直方图 + 滚动窗口），`api/deepseek.py` 在 chat / stream_chat 的成功、失败与 mock 路径记录 `model_calls_total{model,status}` 与 `model_duration_ms`
  - `GET /api/metrics`：配置 `CAMPUS_METRICS_TOKEN` 后只认 `X-Metrics-Token` / Bearer 令牌，否则要求 admin 登录（401/403）；默认 Prometheus 文本（含直方图桶、`campus_uptime_seconds`、`campus_alert_active/value/threshold`），`?format=json` 或 `Accept: application/json` 返回 `{metrics, alerts, thresholds, windowStats}`
  - 告警阈值：HTTP 5xx 比例、HTTP P95 延迟、模型调用失败率、任务死信数、数据盘使用率 5 条规则，窗口与阈值可用环境变量覆盖（`CAMPUS_ALERT_*`、`CAMPUS_METRICS_WINDOW_SECONDS`）；`log_alert_transitions()` 仅在激活/恢复切换时写 `alert.fired / alert.resolved` 结构化日志
  - 验收：新增 `tests/test_telemetry.py` 15 条（请求 ID 生成/回显/非法替换与并发隔离、JSON 日志字段与脱敏、纯日志 requestId、日志配置幂等与格式切换、访问日志与 HTTP 指标、路由模板与异常 500、`/api/metrics` 排除、指标端点 401/403/管理员/令牌鉴权与两种输出、5xx 比例/P95/模型失败率/死信/磁盘告警及状态切换日志、Prometheus 标签转义与告警 gauge、deepseek mock 调用计数）；后端全量 1022 passed、覆盖率 92.05%、pyright 0 errors；README、`.env.example`、矩阵同步
- [x] **T2.2 数据保留与清理策略** — 2027-01-01 完成
  - 新增 `api/retention.py`：按保留期清理 `traces` / `runs`（默认 90 天，`at<=0` / `started_at<=0` 历史记录不删）、`jobs`（仅终态 done/failed/dead，默认 30 天，pending/running 永不清理）、`audit`（默认 365 天）、知识库快照（保留最近 N 份，默认 20、至少 1 份，按快照 UTC 名排序）；天数设 0 表示关闭该目标；所有清理函数支持 `dry_run`，返回删除数 / 截止时间 / 释放字节
  - 日志轮转：`telemetry.configure_logging()` 在设置 `CAMPUS_LOG_FILE` 时挂 `RotatingFileHandler`（`CAMPUS_LOG_MAX_BYTES` 默认 10MB、`CAMPUS_LOG_BACKUPS` 默认 5，幂等、改路径或清空变量会重建 / 移除），`prune_logs` 按 `CAMPUS_RETENTION_LOG_DAYS`（默认 30 天）清理超期 `*.log.N` 且永不删活动日志文件；`docker-compose.yml` 为 api/web 加 json-file 日志轮转（10m × 5）
  - 编排与入口：`run_cleanup()` 按目标执行（单目标异常写 `error` 不阻断其它目标），写 `retention.complete` 结构化日志；CLI `tools/retention.py policy|run [--dry-run] [--only ...]`；管理接口 `GET /api/admin/maintenance/policy`、`POST /api/admin/maintenance/run`（dryRun / targets）、`POST /api/admin/maintenance/backup`（`label` / `keep`，复用 `backup_database`，失败 500）
  - 备份 cron：新增 `deploy/campus-maintenance.cron`（每日 03:00 `backup_db.py backup --label nightly --keep 14`，03:30 `retention.py run --actor cron`）；`.env.example` 补齐保留期 / 日志轮转环境变量；README 同步说明
  - 验收：新增 `tests/test_retention.py` 12 条（保留策略默认 / 覆盖 / 非法回落 / 0 关闭、traces+runs 保留期与 dry-run、终态 jobs 过滤、audit 清理、快照裁剪与空目录、轮转日志清理与活动文件保护、文件日志按大小轮转 / 幂等 / 清空移除、全目标编排与日志事件、子集校验与单目标容错、管理接口 401/403/admin 全流程与备份失败 500、CLI policy/run/错误退出码）；后端全量 1034 passed、覆盖率 92.08%、pyright 0 errors；README、`docs/PLATFORM-GAP.md`、`.env.example`、`docker-compose.yml` 同步
- [x] **T2.3 会话管理前端** — 2027-01-01 完成
  - 数据层：`models.ChatSession` 新增 `title`、`search_text` 列；Alembic `0003_session_title`（回填历史会话检索文本）；`memory.derive_title` 首写自动取提问前 30 字作标题（保留自定义标题），`list_sessions`（owner 过滤 + title/id/brief/search_text SQL 模糊匹配 + 更新时间倒序 + 分页）、`get_session`、`rename_session`（去空白、80 字上限、空标题 400）、`clear` 连带删除跨轮草稿
  - 接口：`GET /api/agent/sessions?query=&limit=&offset=`、`GET/PATCH/DELETE /api/agent/sessions/{id}`（AuthUserDep 列表/详情、EditorDep 改名/删除；他人会话 403、不存在 404、viewer 写 403；旧 `DELETE /api/agent/memory/{id}` 保留）
  - 前端：新增 `#/sessions` 会话管理页（`Sessions.tsx` + `sessions.module.css`）：搜索/分页列表、详情轮次与 brief、标题编辑、二次确认删除、只读角色隐藏写操作、继续对话链接；`Assistant.tsx` 支持 `#/assistant?session=<id>` 深链恢复服务端历史为回合并接续提问；`AppRail` 加「会话管理」入口，`AUTH_ROUTES` 纳入 sessions
  - 验收：新增 `tests/test_sessions.py` 7 条（自动标题与摘要、归属过滤/搜索/排序/分页、标题校验与持久化、历史无标题兜底、清理附带跨轮草稿、HTTP 归属与 viewer 只读、改名/删除全流程）+ `test_db.py` 补 0002→0003 迁移回填 1 条；前端新增 `Sessions.test.tsx` 7 条 + `Assistant.test.tsx` 深链 2 条；后端全量 1042 passed、覆盖率 92.18%、pyright 0 errors；前端 190 passed（typecheck / lint / build 通过）
- [x] **T2.4 镜像构建发布流水线与前端 E2E / 压测基线** — 2027-01-01 完成
  - 镜像流水线：新增 `.github/workflows/images.yml`（PR 只构建校验；push main 推 GHCR `:main` / `:latest` / `:sha-<short>`；`v*` 推语义化版本；buildx GHA 缓存 + OCI 标签）；`deploy/api.Dockerfile` 补 `ARG VERSION/REVISION` + OCI LABEL、`alembic.ini`/`alembic/` 与 `HEALTHCHECK`；`web.Dockerfile` 补 LABEL；`docker-compose.yml` 镜像名改为 `${CAMPUS_API_IMAGE:-campus-kb:local}` / `${CAMPUS_WEB_IMAGE:-campus-portal-web:local}`，`.env.example` 补说明
  - 前端 E2E：新增 `@playwright/test` 依赖、`playwright.config.ts`（vite preview + Chromium，CI 装浏览器，本地可用 `PLAYWRIGHT_CHANNEL=chrome` 复用系统 Chrome）、`e2e/app.spec.ts` 5 条（首页导航、未登录跳登录并回跳、会话管理列表/详情/改名/搜索/二次确认删除、助手深链恢复历史、viewer 只读）；`npm run e2e` = build + playwright test；tsconfig include 加 `e2e`，ESLint 放行 `playwright.config.ts`
  - 压测基线：新增 `tools/loadtest.py`（标准库并发压测，keep-alive + 预热，`health`/`rules`/`search`/`mixed` 场景，汇总 p50/p90/p95/p99、rps、状态码、错误样本，`--output`/`--json`，阈值 `--max-error-rate`/`--max-p95-ms`/`--min-rps` 不达标退出 1）与 `tests/test_loadtest.py` 11 条
  - CI（`.github/workflows/ci.yml`）：新增 `e2e` job（安装 Chromium → `npm run e2e` → 失败上传 playwright-report）与 `loadtest` job（uv + 合成小语料启动 uvicorn → `loadtest.py --duration 8 --concurrency 8 --max-p95-ms 2000 --max-error-rate 0.01 --min-rps 20` → 上传报告）
  - 验收：后端全量 1053 passed、覆盖率 92.19%、pyright 0 errors；前端 190 单测 + 5 E2E 通过（typecheck / lint / build 通过）；本机压测（合成小语料 15 篇、embedding off、8 并发 5s）5011 请求、约 1001 rps、P95 24.17ms、错误率 0%。注：本机 Docker 守护进程未启动，镜像构建未在本地实测，由 images.yml 在 PR/main 上校验
- [x] **T2.5 后端分层整理** — 2027-01-01 完成
  - 装配层：`api/main.py` 从 1707 行缩到 86 行，只保留 `sys.path` 引导、lifespan（建表 / 启动任务自恢复）、CORS 与请求上下文中间件、`register_routes(app)`，不再定义路由
  - 共享依赖：新增 `api/deps.py`（`get_engine` / `EngineDep`、`require_user` / `UserDep`、`AuthUser` / `current_user` / `AuthUserDep`、`require_role` / `AdminDep` / `EditorDep`、`require_metrics`、`owner_scope`、`session_guard`、`enforce_rate_limit`）
  - 路由层：新增 `api/routes/*` 7 个域模块（`health` / `auth` / `admin` / `review` / `agent` / `content` / `resources`），`routes/__init__.py` 的 `register_routes(app)` 统一挂载，接口路径、鉴权依赖与响应模型保持不变
  - 服务层：新增 `api/services/*` 7 个模块（`review` 规则清单 / findings / docx 校稿导出、`assistant` 会话上下文 / 模型配置检查 / Agent 与多 Agent 流式事件、`metrics` 告警输入与指标渲染、`maintenance` 保留策略 / 清理 / 备份响应、`kb_ops` 操作记录序列化、`queue` 任务可见性校验、`streaming` SSE 帧与响应头），路由只保留参数校验与 HTTP 异常映射
  - 验收：新增 `tests/test_layering.py` 5 条（main 无路由定义且 <150 行、路由按域拆分且「方法+路径」无重复、fresh app 挂载、deps 归属范围与规则引擎、services 导出）；既有测试的 monkeypatch 目标随拆分迁移到 `api.routes.content` / `api.deps` / 真实域模块；后端全量 1058 passed、覆盖率 92.34%、pyright 0 errors；README 目录结构与 T2.5 说明同步

### P3 — 多实例与资源治理（单实例上限与运营缺口）

目标：把「单团队单实例可用」推到「可多实例 / 有用户配额 / 告警可触达」。

- [x] **T3.1 会话 TTL 与清理** — 2027-01-01 完成
  - `api/retention.py`：新增 `prune_sessions()`（按 `ChatSession.updated_at` 清理超期会话，先删其 `session_drafts` 跨轮草稿再删会话）、`DEFAULT_SESSION_DAYS = 180`，`policy()` 增加 `sessionDays`（`CAMPUS_RETENTION_SESSION_DAYS`，0 关闭），`TARGETS` 增加 `sessions`，`run_cleanup()` 分支接入
  - `tools/retention.py`：新增 `--session-days`，`policy` 输出补会话保留天数，`--only` 说明更新；管理接口 `POST /api/admin/maintenance/run` 自动支持 `targets: ["sessions"]`，`GET /api/admin/maintenance/policy` 返回 `sessionDays`
  - 验收：`tests/test_retention.py` 新增 `test_prune_sessions_removes_drafts`（dry-run 计数、草稿连带删除、新会话保留、0 关闭、天数/环境变量覆盖），并补策略默认/覆盖/非法回落、全目标清理、CLI 与管理接口断言；后端全量 1059 passed、覆盖率 92.33%、pyright 0 errors；`.env.example`、README、矩阵与「数据保留」行同步
- [x] **T3.2 按用户配额限流** — 2027-01-01 完成
  - `api/ratelimit.py`：`parse_quota`（`0` / `off` 关闭、非法回落默认）、`_QUOTA_RULES` 三个桶（`CAMPUS_QUOTA_COMPOSE` 60/3600、`CAMPUS_QUOTA_AGENT` 120/3600、`CAMPUS_QUOTA_JOBS` 20/3600，均按 `user:<email>` 小写归一计数）、`hit_user_quota` / `quota_usage`，`hit` 抽公共 `_hit_with_rule`
  - `api/deps.py`：`enforce_user_quota(user, bucket)`；用尽抛 429 + `Retry-After`（「调用配额已用尽，请 N 秒后再试」）；路由层在参数/角色校验后调用，不消耗未授权请求的配额
  - 接入：`routes/content.py`（compose / stream / revise / pipeline outline 与 stream / skills 4 个接口）走 `compose`；`routes/agent.py`（agent / stream / multi / multi/stream）走 `agent`；`routes/resources.py` 的 `POST /api/jobs` 走 `jobs`
  - 验收：新增 `tests/test_quota.py` 8 条（配置解析与关闭/非法回落、按用户隔离/大小写归并/窗口滑出、agent/compose/jobs 三桶 HTTP 429 与 `Retry-After`、viewer 403 先于配额不计数、admin 受约束、`off` 关闭不拦），`conftest.py` 将该文件加入不走默认已登录客户端的列表；后端全量 1067 passed、覆盖率 92.36%、pyright 0 errors；`.env.example` / README / 矩阵同步
- [x] **T3.3 任务执行独立 worker 进程** — 2027-01-01 完成
  - `api/jobs.py`：`inprocess_jobs_enabled()` 读 `CAMPUS_INPROCESS_JOBS`（默认开，`0`/`false`/`off`/`no` 关）；`claim_job()` 条件 `UPDATE ... WHERE status='pending' AND kind != 'kb'` 原子认领；`pending_job_ids()` 按创建时间取待执行任务；`claim_and_run()` 未认领到返回 `None`；`process_next_job()` 认领并执行一条；`recover_unfinished_jobs(..., include_pending=False)` 供 worker 只接管中断（running）任务与知识库残留记录，pending 留给条件认领
  - `api/worker.py`：独立进程入口（`python -m api.worker`，`--once` / `--poll-interval`，默认 1s）；启动配置日志、建表、只接管 running 中断任务，然后轮询认领执行；SIGINT/SIGTERM 优雅停止；写 `worker.startup / worker.job.done / worker.stopped` 结构化日志
  - `api/main.py`：`CAMPUS_INPROCESS_JOBS=0` 时 lifespan 跳过启动自恢复并记 `app.jobs.external`；`api/services/queue.py` 新增 `schedule_job_run()`，关闭时只入队，`routes/resources.py`（create / retry / resume）与 `mcp_server.py`（`_start_job` / `_run_job_bg`）统一遵守开关
  - `docker-compose.yml`：抽 `x-api-env` / `x-api-volumes` 锚点，新增 `worker` 服务（同镜像、`command: ["python", "-m", "api.worker"]`、禁 HTTP 健康检查、依赖 api 健康、与 api 共享卷）；api 默认 `CAMPUS_INPROCESS_JOBS=0`；新增 `campus-data` 命名卷挂 `/app/data` 共享数据库，`deploy/api.Dockerfile` 创建并授权 `/app/data`
  - 验收：新增 `tests/test_worker.py` 13 条 + `tests/test_job_recovery.py` 补 lifespan 关闭开关跳过恢复 1 条；后端全量 1081 passed、覆盖率 92.39%、pyright 0 errors；`.env.example`、README、矩阵同步
- [x] **T3.4 告警主动通知** — 2027-01-01 完成
  - `api/telemetry.py`：`alert_webhook_url()`（读 `CAMPUS_ALERT_WEBHOOK`，仅接受 http/https，留空或非法视为关闭）、`_webhook_timeout()`（`CAMPUS_ALERT_WEBHOOK_TIMEOUT`，默认 3s，非法/≤0 回落）、`_post_alert_webhook()`（标准库 `urllib.request` POST JSON，2xx 记 `alert.webhook.sent`，异常/非 2xx 记 `alert.webhook.failed` 不抛出）
  - `log_alert_transitions()`：状态切换日志照旧，锁外对每条切换告警发送 `{event, name, metric, severity, active, value, threshold, message, ts}`；重复评估不重发，发送失败仍保留已切换状态（避免失败重试风暴）
  - 验收：新增 `tests/test_alert_webhook.py` 6 条（本地 HTTP 服务捕获：仅切换时发、fired/resolved 载荷与 Content-Type、多告警逐条发、500 失败不阻断、不可达不阻断、未配置/非法 scheme 不发请求、URL 与超时解析）；后端全量 1087 passed、覆盖率 92.43%、pyright 0 errors；`.env.example`、README、可观测性行同步
- [x] **T3.5 类型收紧与文档校准** — 2027-01-01 完成
  - `pyright.strict.json`：strict 增量门槛，首批覆盖 `api/main.py` / `api/deps.py` / `api/worker.py` / `api/retention.py` / `api/ratelimit.py` / `api/services/streaming.py` 6 个核心模块；`.github/workflows/ci.yml` backend job 增加 `uv run pyright --project pyright.strict.json`
  - 类型修正：`checker.load_rules()` 补 `tuple[list[dict[str, Any]], list[str]]` 返回注解；`deps.get_engine` / `EngineDep`、`services.streaming.sse_line`、`ratelimit.client_ip`、`retention._summary_count`、`main._lifespan`（`AsyncGenerator[None, None]`）补齐/收紧注解
  - 文档校准：修正矩阵「数据持久化」行（SQLAlchemy 关系库 + Alembic 0003，SQLite/PostgreSQL）、总述、「身份权限」「工具治理」「代码组织」行；README 同步 strict 命令与 T3.5 说明
  - 验收：`uv run pyright`（standard）0 errors、`uv run pyright --project pyright.strict.json` 0 errors；后端全量 1087 passed、覆盖率 92.43%；全库直接 strict 仍有约 2900 条 `Unknown` 传播告警，后续模块按批纳入门槛

---

## 四、阶段完成标准（Exit Criteria）

| 阶段 | 完成判定 |
|---|---|
| P0 | 空库启动自动建表；现有数据迁移完成且条数对照一致；两个用户交叉访问全部资源被拒；鉴权/角色/限流测试齐全；重复路由与自恢复缺陷修复 |
| P1 | 工具调用全部有审计记录、写操作可审批；知识库可在线增删重建并回滚；risk_eval / answer_eval / 汇总报告可一键运行并入基线 |
| P2 | 指标与日志可查、备份定时、会话管理可前端操作、CI 含类型与评测检查 |
| P3 | 会话有 TTL、用户有配额、任务可脱离 API 进程执行、告警可主动通知、pyright 收紧且矩阵无过时描述 |

## 五、建议执行顺序

1. **T0.1 → T0.2 → T0.4 → T0.5 → T0.7**（数据底座 + 角色 + 归属 + 修缺陷，一次做完再验收）
2. **T0.3 → T0.6**（备份恢复 + 邮件/限流）
3. **T1.1 → T1.2 → T1.3**（工具治理三件套）
4. **T1.5 → T1.6**（评测补齐与 CI）
5. **T1.4 → T2.x**（知识库运维与运维打磨）
6. **T3.1 → T3.2 → T3.3 → T3.4 → T3.5**（会话 TTL、用户配额、独立 worker、告警通知、类型与文档校准）
