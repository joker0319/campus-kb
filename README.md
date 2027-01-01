# RAG 知识库 + Agent 内容助手 · campus-kb + campus-portal

把媒体传讯处的规范、档案与往期公众号推文沉淀成 **RAG 知识库**，用 **Agent 助手**检索、组织内容，产出**可使用的微信公众号文章**。

> [!NOTE] 项目主线
> **检索知识库 → Agent 组织内容 → 生成可发布文章**。稿件规范校验只是这条链上的**一个功能**，不是项目定位。

> [!IMPORTANT] 权威口径（媒体传讯处 2026-11-24 裁决）
> 规范版本以 **20260618** 为准，2027 年 QS 世界大学排名以 **第 52 位** 为准；`2026.05` 与带 `(2)` 的副本**一律忽略**。单一事实源为 [`campus-kb/authority.json`](campus-kb/authority.json)，规则引擎、Agent 系统提示与文章生成共用，不再在别处硬编码口径。

- **campus-kb** —— 知识库与后端：规则引擎（19 条可溯源规则）、档案/推文语料、**段落分块 + BM25 + 本地 embedding 混合检索**、FastAPI、DeepSeek Agent；
- **campus-portal/web** —— React + TypeScript 前端：内容助手（Agent 对话）、校稿台（校验功能之一）、首页。

> 内部工具。仓库只包含代码、规则与自建样例，**不含任何原始规范文件**。

## 1. 要解决的问题

| 现状 | 后果 |
| --- | --- |
| 规范、档案、往期推文散落在共享文件夹和公众号 | 写一篇公众号文章要翻多处资料，口径难统一 |
| 同一份手册多版本在流转 | 引用口径不一致；已裁决统一为 `20260618`，`2026.05` 与 `(2)` 副本忽略 |
| 规范文档自身存在矛盾 | 中文版「QS 第 63 位」/ 英文版 `52rd`；已裁决以 **QS 第 52 位** 为准，`52rd` 系序数词笔误（应为 `52nd`） |
| 写作靠人肉逐条对照 | 漏检靠记忆，良品率不稳定 |

三条设计原则：**可执行**（规范写成 JSON 规则）、**可溯源**（回答与命中都带出处）、**不臆测**（查不到出处的内容不输出）。

## 2. 当前状态

| 模块 | 状态 | 说明 |
| --- | --- | --- |
| 规则引擎 `campus-kb` | ✅ 可用 | 19 条规则 / 8 个规则文件；坏样例命中 17 项，合规样例 0 误报 |
| RAG 语义检索 `api/rag.py` | ✅ 可用 | 234 份公开推文切成带起止行号的段落块；BM25（字符 2-gram，标题单独加权）+ 本地 ONNX `bge-small-zh-v1.5` 向量，RRF 融合；模型缺失自动降级纯 BM25。向量索引按语料版本戳落盘，入库新文章自动重建 |
| 语料可见范围 `api/search.py` | ✅ 可用 | `scope=public`（默认）排除 26 份 `*_DOCUMENT.txt` 内部档案，成稿 / Agent / 公开检索都走这一档，避免把行程、采购论证、手机号写进公众号文章；`scope=all` 仅在人工显式调用时包含内部档案（`/api/search?scope=all`、评测 `--scope all`）。两档版本戳奇偶隔离、向量索引各建一份不互相覆盖；全量重建分批编码并限制 ONNX 线程，内存峰值从约 7GB 降到 1.2GB |
| 文章生成 `#/compose` | ✅ 可用 | 先选**发布平台**（公众号 / 小红书，共用同一检索库），再选文体（公众号：自动判断 / 新闻动态 / 喜讯捷报 / 致辞讲稿；小红书：自动判断 / 校园笔记 / 成果速报，各带结构骨架与语气要求）→ 输入选题 → 检索知识库 → DeepSeek 成结构化草稿（标题/导语/分节正文/配图建议）→ 后端校验每段出处 + 发前规范检查；成稿后可**继续下指令改稿**（沿用原素材编号、保留多版本可回看），草稿存本地刷新不丢；无依据段落明确标注，不臆测。成稿同时给一份**内联样式 HTML**，点「复制排版」粘进公众号编辑器就是排好的版式；小红书则给纯文本（标题 + 短段正文 + 话题标签），点「复制正文」即可发布。**成稿过程是流式的**：SSE 边写边显示，标题、导语、段落依次出现，不用干等十几秒。新增**一键成稿**（主按钮）：输入一句话自动串完检索→成稿→发前检查→自动修订→排版导出，右侧实时显示四步轨迹，`POST /api/pipeline/stream`；点「生成文章」则仍只走流式成稿，方便手动接力改稿。`POST /api/compose` + `POST /api/compose/stream` + `POST /api/compose/revise` + `POST /api/pipeline/stream`，真实密钥端到端验证通过 |
| 会话管理 `#/sessions` | ✅ 可用 | 列出本人与无主历史会话（管理员可见全部）：按标题/内容搜索、分页、查看完整轮次与摘要、改标题、二次确认删除；「继续对话」带 `#/assistant?session=<id>` 恢复历史回合。`GET /api/agent/sessions`、`GET/PATCH/DELETE /api/agent/sessions/{id}` |
| 配图推荐 `api/figures.py` | ✅ 可用 | 把往期推文抓下的 2331 张原图筛成 **672 张真配图**（滤掉分隔线/图标/占位块/动图，按字节去重），逐张标注描述与性质，其中 **397 张可推荐**；id 用**内容哈希**（`f` + sha1 前 10 位），重建不清空标注；成稿按「图注 + 来源文章」给每节推可用真图，实景优先、肖像不推、分数不够宁可空着；界面**只显示占位块 + 图注 + 尺寸 + 来源**，不加载真实照片，需要那张图时点「取原图」；导出的 Markdown 写〔配图占位：图注〕，编辑按此替换实拍图 |
| 公众号排版导出 `api/export_html.py` | ✅ 可用 | 结构化草稿 → 一段可直接粘进公众号编辑器的 HTML：**全部内联 `style`**（编辑器会把 `<style>` 与 class 剥掉）、标题居中、导语灰字、小标题带左侧竖线、正文 16px/1.9 两端对齐；不输出 `[A#]` 内部编号，跳过「素材不足」段，配图统一给虚线占位框（图注 + 尺寸 + 「请替换为对应现场照片」） |
| 薄后端（FastAPI） | ✅ 可用 | `/api/review`、`/api/rules`、`/api/health`、`/api/search`、`/api/review-file`（docx）、`/api/chat`（DeepSeek）、`/api/agent`（Agent 工具调用）、`/api/compose`（文章生成）、`/api/compose/stream`（流式成稿 SSE）、`/api/compose/revise`（改稿）、`/api/figure/{id}`（往期配图下发）、`/api/figures/stats`（图库状态）、`/api/agent/stream`（助手 SSE）、`/api/agent/multi` + `/api/agent/multi/stream`（多 Agent 协作 SSE）、`/api/agents`（注册表与模型路由）、`/api/runs` + `/api/runs/{runId}` + `/api/runs/stats`（运行日志与指标聚合）、`/api/pipeline/stream`（一键成稿 SSE）、`/api/metrics`（指标与告警，Prometheus 文本 / JSON）、1087 个 pytest 锁基线，见 [ADR-002](campus-portal/docs/adr-002-python-backend.md) |
| 公众号语料入库 | ✅ 可用 | `campus-kb/tools/fetch_wechat.py` 抓自有公众号推文转 `corpus/text/*_WX.txt`，`_WX` 标记来源；文字型直接提取，长图型用 macOS Vision OCR（`tools/ocr.swift`，切片拼接识别），OCR 前按模板比例剔除文末推荐卡片图、文字层截断容忍 OCR 错字。入库即可被 `/api/search` 与 Agent 检索，无需重启 |
| 校稿台前端 | ✅ 可用 | 三栏核对、筛选、忽略、键盘导航；可粘贴任意稿件、上传 docx 送审，按后端精确命中动态标红；档案检索接 `/api/search`，报告可下载为 Markdown |
| 首页 | ✅ 完成 | 导航 + 主体（左：标题与墨点入口；右：3D 稿件卡轮播）+ 底部；墨点指向 `#/assistant` |
| Agent 助手 `#/assistant` | ✅ 可用 | 单输入框的 Agent 对话：DeepSeek Function Calling 自选 9 个工具（查规范 / 查档案 / 比版本 / 排时间线 / 校稿件 + 写稿 / 改稿 / 配图 / 导出），工具在后端确定性执行并回灌，前端展示回答 + 执行轨迹 + 依据 + 可复制成稿卡片。校验结论仍由规则引擎产出。已用真实密钥端到端验证。另可切到**多 Agent 协作**（`event_driven_multi_agent`，见 [docs/MULTI-AGENT.md](docs/MULTI-AGENT.md)）：理解 / 风险 / 上下文 / 成稿 / 质检 / 后处理 / 回复 7 个业务 Agent 在共享任务板上按能力声明接单，协调器（同时列入注册表）控制轮次、模型预算、安全一票否决与最终采纳；写稿先由上下文 Agent 检索素材上板、闲聊走低阈值 RAG 兜底、回复支持逐 token SSE；`GET /api/agents`、`POST /api/agent/multi`、`POST /api/agent/multi/stream` |
| Docker 部署 | ✅ 全栈 | 根目录 `docker-compose.yml` + `deploy/`：nginx 托管前端并反代 `/api`（含 SSE），FastAPI 独立容器；带 Basic Auth、限流与数据卷说明，见 4.3 节。4.4 节给出域名 + Let's Encrypt 自动续期的 HTTPS 方案。Vercel 仅能托管静态前端、线上无 `/api`，不作为正式部署方式 |
| 镜像发布 / E2E / 压测 | ✅ 可用 | `.github/workflows/images.yml` 构建并发布 GHCR 镜像（PR 只构建校验；main → `:main/:latest/:sha`，`v*` → 语义化版本）；前端 Playwright E2E 5 条（真实 Chromium + `/api` 路由模拟）；后端 `tools/loadtest.py` 压测基线（阈值不达标退出码 1）；见 4.0 与 4.3.1 节 |
| 数据库 / 投稿流程 | 🟡 部分就绪 | 关系库底座已就绪（`api/db.py` + `api/models.py` 九张表 + Alembic 迁移 + JSON 导入脚本）：默认 SQLite `data/campus.db`，`CAMPUS_DATABASE_URL` 可切 PostgreSQL；用户与角色（`api/users.py`）、备份恢复（`tools/backup_db.py`）已就绪；业务读写切换与权限归属按 [docs/PLATFORM-GAP.md](docs/PLATFORM-GAP.md) 推进；投稿流程未开始 |
| docx 解析 / 导出报告 | ✅ 可用 | 上传 `.docx` 提取段落与表格文本，按同一套规则校验并给出处；导出 Markdown 报告。不在原文件写真批注 |

引擎实测（`campus-kb/samples/`，可复现）：

| 场景 | 结果 |
| --- | --- |
| `bad-draft.md`（埋 12 处典型错误） | 命中 **17 项**：错误 11 / 警告 6 |
| `good-draft.md`（完全合规） | 命中 **0 项**，零误报 |
| `University of Macau` 专有名词 | 正确跳过，未被 `Macau → Macao` 误伤 |

## 3. 目录结构

```
.
├── campus-kb/                     # 规则引擎 + FastAPI 薄后端
│   ├── checker.py                 # 引擎：加规则只改 JSON，不改代码
│   ├── api/                       # FastAPI：main.py 装配 / deps.py 依赖 / routes/ 路由 / services/ 服务 / worker.py 独立任务进程 + 检索等域模块
│   ├── tests/                     # pytest：契约 + bad 17 / good 0 基线断言
│   ├── rules/                     # 8 个规则文件
│   ├── samples/                   # 正反样例
│   └── reports/                   # 生成的 Markdown 报告样例
├── campus-portal/
│   ├── docs/                      # ADR-001 技术选型 / ADR-002 后端语言
│   ├── prototype/                 # 早期静态原型
│   └── web/                       # React 19 + TS + Vite 前端
│       ├── src/pages/             # Landing（首页）、Desk（校稿台）、Assistant（助手壳）
│       ├── src/components/        # 三栏校稿台、CaseStage（首页 3D 轮播）、PetMascot（助手入口）、SubmitDialog
│       ├── src/lib/               # review / segments / buildDraft / api / countUp 纯函数
│       └── src/styles/            # tokens.css 单一来源 + CSS Modules
└── .workbuddy/skills/campus-design-language/   # 设计语言规范
```

## 4. 快速开始

### 4.0 CI 门禁

`.github/workflows/ci.yml` 在每次 push / PR 到 `main` 时自动跑四条流水线，不依赖任何密钥；镜像构建发布另见 `.github/workflows/images.yml`（4.3.1 节）：

| Job | 内容 |
|---|---|
| backend | `uv sync --frozen` → `uv run pytest -q --cov --cov-fail-under=90`（覆盖率当前约 92%，先设 90% 软门槛；`CAMPUS_EMBEDDING=off`、`DEEPSEEK_API_KEY=""`，单测不调真实模型）→ `uv run pyright`（standard 模式，0 错误）→ `uv run pyright --project pyright.strict.json`（6 个核心模块 strict 增量门槛）→ 固定小语料检索评测（`evals/mini_corpus` 15 篇合成语料 + `evals/rag_mini_cases.json` 12 条，`--fail-under 0.95`）→ `evals.runner --fail-under 0.7`；真实语料目录不在时依赖它的测试自动 skip |
| frontend | `npm ci` → `npm run typecheck` → `npm run lint` → `npm run build` → `npm run test` |
| e2e | `npm ci` → `npx playwright install --with-deps chromium` → `npm run e2e`（先 build 再 `vite preview`，`e2e/app.spec.ts` 5 条：首页导航、未登录重定向登录回跳、会话管理全流程、助手深链、viewer 只读；`/api/*` 全部 route 模拟）；失败时上传 `playwright-report` |
| loadtest | `uv sync --frozen` → 启动 uvicorn（`evals/mini_corpus` 合成语料，`CAMPUS_EMBEDDING=off`）→ `tools/loadtest.py --scenario mixed --duration 8 --concurrency 8 --warmup 1 --max-p95-ms 2000 --max-error-rate 0.01 --min-rps 20`；上传 `loadtest-report.json` |

前端 job 也跑 `npm run lint`（ESLint + typescript-eslint 类型感知规则）。存量 15 个 lint error 已在 12-15 清掉，CI 不再豁免。

类型检查原本按 pyright `strict` 配置，存量 3837 条告警（`Unknown` 传播为主）会淹没新回归，因此先切到 `standard` 软门槛并把 19 条存量错误修完（含顺手修掉启动恢复把 `checker.load_rules()` 元组直接传给 `recover_unfinished_jobs` 的真实缺陷）。T3.5 起用 `pyright.strict.json` 做增量收紧：先锁住 `api/main.py`、`api/deps.py`、`api/worker.py`、`api/retention.py`、`api/ratelimit.py`、`api/services/streaming.py` 6 个核心模块 strict 0 错误并接入 CI，其余模块按同一配置逐批加入（全库直接 strict 仍有约 2900 条 `Unknown` 传播告警）。CI 同款本地命令：

```bash
cd campus-kb
uv run pytest -q --cov --cov-report=term-missing --cov-fail-under=90
uv run pyright
uv run pyright --project pyright.strict.json
CAMPUS_EMBEDDING=off uv run python -m evals.rag_eval --mode keyword \
  --cases evals/rag_mini_cases.json --corpus-dir evals/mini_corpus --fail-under 0.95
```

E2E 与压测基线本地命令（CI 同款）：

```bash
# 前端 E2E（先 build 再起 vite preview；本机已有 Chrome 可免下载浏览器）
cd campus-portal/web
npx playwright install chromium            # 首次需要（或直接 PLAYWRIGHT_CHANNEL=chrome）
npm run e2e                                # 等价于 npm run build && playwright test

# 后端接口压测（先在 campus-kb 启动 uvicorn --port 8000）
cd campus-kb
uv run python tools/loadtest.py --base-url http://127.0.0.1:8000 \
  --scenario mixed --duration 10 --concurrency 8 --warmup 1 \
  --max-p95-ms 1500 --max-error-rate 0.01 --min-rps 20 --output loadtest-report.json
```

### 4.1 规则引擎 / 后端

```bash
cd campus-kb
python3 checker.py samples/bad-draft.md                 # 终端输出（退出码：有 error 返回 1）
python3 checker.py samples/bad-draft.md --json          # 供其他系统调用
uv sync                                                 # 安装 API 依赖
uv run pytest                                           # 1087 个用例，默认 -n 4 并行；-n 0 串行
uv run uvicorn api.main:app --reload --port 8000        # 启动 API
```

关系数据库底座（默认 SQLite 单文件 `<CAMPUS_DATA_DIR>/campus.db`，启动时空库自动建表；生产可设 `CAMPUS_DATABASE_URL=postgresql+psycopg://...`，需 `uv sync --extra postgres`）：

```bash
cd campus-kb
uv run alembic upgrade head                             # 版本化迁移（空库或已有库均可用）
uv run python tools/migrate_json_to_db.py --dry-run     # 统计旧 JSON 数据，不连库
uv run python tools/migrate_json_to_db.py               # 幂等导入 data/ 下的元数据
```

表定义在 `api/models.py`（users / sessions / session_drafts / drafts / traces / runs / jobs / finals / feedback / audit）。业务运行时只读写关系库，`data/` 下的旧 JSON/JSONL 仅在执行迁移脚本时作为来源；空库启动会自动建表并写入 Alembic 版本戳，已有 0001 结构的旧库需先升级：

```bash
cd campus-kb
uv run alembic upgrade head                          # 旧库：0001 → 0003（session_drafts、drafts.owner/position、jobs 幂等/入队列、sessions.title/search_text）
uv run python tools/migrate_json_to_db.py --dry-run  # 统计旧 JSON 数据，不连库
uv run python tools/migrate_json_to_db.py            # 幂等导入 sessions/session_drafts/drafts/traces/runs/jobs/finals/feedback
```

差距与 TODO 见 [docs/PLATFORM-GAP.md](docs/PLATFORM-GAP.md)。

用户与角色（`users` 表 + token 带 `role`）：首次登录自动建用户（默认 `editor`），权限以数据库当前角色为准，改角色立即生效；`CAMPUS_ADMIN_EMAILS` 里的邮箱登录即 `admin`，也可 `uv run python tools/set_role.py <email> admin` 初始化管理员；管理接口 `GET /api/admin/users`、`POST /api/admin/users/{email}/role` 仅 admin 可调。

资源归属与只读角色（T0.5）：sessions / session_drafts / drafts / traces / runs / jobs / finals / feedback 在关系库中的记录统一带 `owner` 列（归一化小写邮箱）；查询、详情、统计与删除/重试按归属过滤——本人可见、他人记录按不存在处理（读/写交叉访问 403 或 404），admin 可看全部；升级前无 owner 的历史记录对所有登录用户可见（只读共享），无主会话首次写入时由写入者认领；`viewer` 角色只读（生成/反馈/最终版/草稿/任务/清会话等写接口 403）；`runlog` 的 owner 等权限标识不做 PII 脱敏，其余内容仍脱敏；迁移脚本会把记录里的 owner 回填到关系库 `owner` 列。

会话管理（T2.3，`api/memory.py` + `campus-portal/web/src/pages/Sessions.tsx`）：`sessions` 表新增 `title` / `search_text` 列（Alembic `0003_session_title` 自动回填历史会话检索文本）；首次写入取提问前 30 字作默认标题，之后可改名（最多 80 字）。

- 接口：`GET /api/agent/sessions?query=&limit=&offset=`（本人 + 无主历史，admin 看全部；按更新时间倒序，标题/内容/摘要模糊筛选下推到 SQL）、`GET /api/agent/sessions/{id}`（完整轮次 + brief）、`PATCH /api/agent/sessions/{id}`（改标题，editor/admin）、`DELETE /api/agent/sessions/{id}`（删除会话与跨轮草稿）；他人会话 403、不存在 404、`viewer` 只读 403；旧 `DELETE /api/agent/memory/{id}` 保留
- 前端 `#/sessions`：搜索与分页列表、详情轮次与摘要、标题编辑、二次确认删除、只读账号隐藏写入口；「继续对话」跳到 `#/assistant?session=<id>`，助手页加载服务端历史还原为回合后可直接接着问

备份与恢复（`tools/backup_db.py`，默认备份到 `<CAMPUS_DATA_DIR>/backups/`，可用 `CAMPUS_BACKUP_DIR` 覆盖；SQLite 用 `VACUUM INTO` 一致性快照，PostgreSQL 封装 `pg_dump` / `pg_restore`）：

```bash
cd campus-kb
uv run python tools/backup_db.py backup --keep 14        # 生成快照并只保留最近 14 份普通快照
uv run python tools/backup_db.py list                    # 列出快照（含恢复前自动备份）
uv run python tools/backup_db.py verify <FILE>           # 完整性检查 + 各表行数
uv run python tools/backup_db.py restore <FILE>          # 恢复当前库，恢复前自动留 pre-restore 快照
uv run python tools/backup_db.py restore <FILE> --to /tmp/rehearsal.db  # 演练：恢复到临时实例，不动当前库
```

定时任务与清理策略（T2.2）：`deploy/campus-maintenance.cron` 提供每日 03:00 备份（保留 14 份）与 03:30 数据清理示例（`crontab deploy/campus-maintenance.cron`，按需替换项目路径与日志路径）；容器日志由 docker-compose 的 json-file 驱动轮转（10MB × 5）。

知识库在线运维（T1.4，`api/kb.py`）：管理员可通过管理接口或 MCP 工具维护 `corpus/text/*.txt` 语料（文件名即文档名，`*_DOCUMENT` 视为内部档案，默认列表与公开检索不暴露），每次增删改 / 重建索引 / 快照回滚都会清空检索缓存并写入 `jobs` 表 `kind=kb` 操作记录（含耗时、状态、结果；重启中断的任务标为 failed，不支持重试）：

- 管理接口（`AdminDep`，仅 admin）：`GET/PUT/DELETE /api/admin/kb/docs[/{name}]`（`?scope=public|internal|all`）、`POST /api/admin/kb/rebuild`、`GET/POST /api/admin/kb/snapshots`、`POST /api/admin/kb/snapshots/{id}/rollback`、`GET /api/admin/kb/operations`
- MCP 工具：`list_kb_docs` / `read_kb_doc` / `list_kb_snapshots`（read），`save_kb_doc` / `rebuild_kb_index` / `create_kb_snapshot`（write），`delete_kb_doc` / `rollback_kb_snapshot`（destructive，走人工审批，见 `docs/MCP-SERVER.md`）
- 快照：`<CAMPUS_DATA_DIR>/kb-snapshots/kb-<UTC时间>-<随机>.zip`，内含 `manifest.json`（文件哈希）与 `text/` 正文；回滚先完整校验 zip 与逐文件 sha256，再自动生成 `pre-rollback:<id>` 安全快照后整目录替换，并删除快照之后新增的文档
- 验收：`tests/test_kb.py` 覆盖增删改后的检索可见性、内部档案隔离、索引重建、操作记录与恢复、快照回滚与损坏校验、管理员接口权限、MCP 删除/回滚工具的确认与审批链路

结构化日志与指标（T2.1，`api/telemetry.py`）：

- **结构化日志**：`configure_logging()` 在启动时给根 logger 挂 JSON（默认，`CAMPUS_LOG_FORMAT=json`）或 text handler；每条日志含 `ts / level / logger / message / requestId`，业务事件用 `log_event(logger, level, event, **fields)` 平铺事件名与自定义字段；`token / password / secret / api_key / authorization / cookie` 等敏感键自动打码，长字符串截断到 500 字符。
- **请求 ID**：纯 ASGI 中间件（不影响 SSE 流式响应）读取或生成 `X-Request-ID`（合法字符 `[A-Za-z0-9._-]{1,64}`，否则重新生成），写入 contextvar 随日志带到下游，并在响应头回写同一个值；未匹配路由的指标统一归到 `<unmatched>`，避免高基数。
- **指标端点** `GET /api/metrics`：配置 `CAMPUS_METRICS_TOKEN` 后只认 `X-Metrics-Token` 或 `Authorization: Bearer <token>`，未配置时要求 admin 登录；默认返回 Prometheus 文本（`?format=json` 或 `Accept: application/json` 返回 JSON，含 `metrics / alerts / thresholds / windowStats`）。自动采集 `http_requests_total{method,route,status}`、`http_request_duration_ms` 直方图、`model_calls_total{model,status}`、`model_duration_ms`，以及 `campus_uptime_seconds` 与各告警活跃状态。
- **告警阈值**（`evaluate_alerts` 按滚动窗口评估，状态切换写 `alert.fired / alert.resolved` 结构化日志，不重复刷屏）：HTTP 5xx 比例（`CAMPUS_ALERT_ERROR_RATE`，默认 0.05）、HTTP P95 延迟（`CAMPUS_ALERT_P95_MS`，默认 3000ms）、模型调用失败率（`CAMPUS_ALERT_MODEL_ERROR_RATE`，默认 0.10）、任务死信数（`CAMPUS_ALERT_DEAD_LETTERS`，默认 5）、数据盘使用率（`CAMPUS_ALERT_DISK_PERCENT`，默认 90%）；窗口长度 `CAMPUS_METRICS_WINDOW_SECONDS`（默认 300s），HTTP/模型规则最少样本 `CAMPUS_ALERT_MIN_REQUESTS`（默认 20）。配置 `CAMPUS_ALERT_WEBHOOK` 后，每次状态切换（含恢复）会向该地址 POST JSON 通知，发送失败只记 `alert.webhook.failed` 日志、不阻断指标响应。

数据保留与清理（T2.2，`api/retention.py` + `tools/retention.py`）：

- **保留期**（环境变量可调，天数设 0 表示不自动清理）：`traces` / `runs` 默认 90 天（`CAMPUS_RETENTION_TRACE_DAYS`）；`jobs` 只清理终态（done / failed / dead）且超期记录，默认 30 天（`CAMPUS_RETENTION_JOBS_DAYS`），pending / running 永不清理；`audit` 默认 365 天（`CAMPUS_RETENTION_AUDIT_DAYS`）；`sessions` 会话 TTL 默认 180 天（`CAMPUS_RETENTION_SESSION_DAYS`，按 `updated_at` 判断，连带删除其 `session_drafts` 跨轮草稿）；知识库快照只保留最近 20 份（`CAMPUS_RETENTION_SNAPSHOTS`，至少保留 1 份）。
- **日志轮转**：设置 `CAMPUS_LOG_FILE` 后结构化日志同时写按大小轮转的文件（`CAMPUS_LOG_MAX_BYTES` 默认 10MB、`CAMPUS_LOG_BACKUPS` 默认 5 份）；`prune_logs` 再按 `CAMPUS_RETENTION_LOG_DAYS`（默认 30 天）删除超期的 `*.log.N`，正在写的日志文件不删。容器部署下由 docker-compose 的 `json-file` 驱动（10m × 5）轮转。
- **执行入口**：`uv run python tools/retention.py policy|run [--dry-run] [--only traces,runs,jobs,audit,sessions,snapshots,logs]`；管理端 `GET /api/admin/maintenance/policy`、`POST /api/admin/maintenance/run`（支持 `dryRun` / `targets`）、`POST /api/admin/maintenance/backup`（等价于 `backup_db.py backup`，可带 `label` / `keep`）；每次清理写 `retention.complete` 结构化日志并返回每目标结果与耗时，单目标失败不阻断其它目标。
- **备份 cron**：`deploy/campus-maintenance.cron`（每日备份 + 每日清理）。

镜像发布、E2E 与压测基线（T2.4）：

- **镜像流水线**（`.github/workflows/images.yml`）：PR 只构建不推送；`main` 推送 `ghcr.io/<owner>/campus-kb-api:main|latest|sha-<short>` 与 `ghcr.io/<owner>/campus-portal-web:...`；`v*` 标签另推语义化版本（`1.2.3` / `1.2`）；Buildx GHA 缓存，镜像带 OCI 标签（`VERSION` / `REVISION`）。`deploy/api.Dockerfile` 内置 `alembic.ini` + `alembic/`（容器内可跑迁移）与 `HEALTHCHECK`；`docker-compose.yml` 的镜像名支持 `CAMPUS_API_IMAGE` / `CAMPUS_WEB_IMAGE` 覆盖（默认仍用本地构建镜像）
- **前端 E2E**：`campus-portal/web/e2e/app.spec.ts` 5 条（Playwright / 真实 Chromium，`/api/*` 用 `page.route` 模拟）：首页渲染与导航、未登录访问 `#/sessions` 跳登录并在登录后回跳、会话管理（列表/详情/改名/搜索/二次确认删除）、助手深链 `#/assistant?session=` 恢复历史、viewer 只读隐藏写入口；CI e2e job 失败时上传报告
- **压测基线**：`campus-kb/tools/loadtest.py`（仅标准库）：并发 keep-alive GET `mixed`（`/api/health` + `/api/rules` + `/api/search?q=奖学金&mode=keyword` 两条），支持 `--duration` / `--concurrency` / `--warmup` / `--timeout`，输出 p50/p90/p95/p99、状态码分布、错误样本、`--json` / `--output`；`--max-error-rate` / `--max-p95-ms` / `--min-rps` 不达标退出码 1。本机实测（合成小语料 15 篇、embedding off、8 并发 5s）：约 1000 rps、P95 ≈ 24ms、错误率 0%；CI 门槛放宽为错误率 ≤1%、P95 ≤2000ms、≥20rps 以适应共享 runner
- 验收：新增 `tests/test_loadtest.py` 11 条；后端全量 1053 passed、覆盖率 92.19%、pyright 0 errors；前端 190 单测 + 5 E2E 通过（typecheck / lint / build 通过）

后端分层整理（T2.5，`api/main.py` → `api/deps.py` + `api/routes/*` + `api/services/*`）：

- **应用装配** `api/main.py`（86 行）：只保留 `sys.path` 引导、lifespan、CORS / 请求上下文中间件与 `register_routes(app)`，不再定义任何路由。
- **共享依赖** `api/deps.py`：`EngineDep`（规则引擎）、`AuthUser` / `UserDep` / `AuthUserDep` / `EditorDep` / `AdminDep`、`require_metrics`、`owner_scope`、`session_guard`、`enforce_rate_limit`。
- **路由模块** `api/routes/*`（按业务域拆分，`register_routes` 统一挂载）：`health`（健康检查 / 指标）、`auth`（登录 / 用户角色）、`admin`（审批 / 审计 / 知识库运维 / 维护）、`review`（校稿 / 检索 / 问答 / 导出）、`agent`（单 / 多 Agent、会话）、`content`（成稿 / 流水线 / 改稿 / 技能 / 配图 / 往期）、`resources`（追踪 / 运行日志 / 反馈 / 最终版 / 草稿 / 风格画像 / 任务队列）。
- **服务层** `api/services/*`（逻辑下沉，路由只做参数校验与异常映射）：`review`（规则清单、findings 转换、docx 校稿与导出）、`assistant`（会话上下文、模型配置检查、Agent / 多 Agent 流式事件与 SSE 错误帧）、`metrics`（告警输入与指标渲染）、`maintenance`（保留策略 / 清理 / 备份响应）、`kb_ops`（操作记录序列化）、`queue`（任务跨用户可见性校验）、`streaming`（SSE 帧与响应头）。
- 验收：新增 `tests/test_layering.py` 5 条（`main.py` 无 `@app.` 路由且 <150 行、路由按域拆分且「方法+路径」无重复、fresh app 可挂载、依赖与服务导出）；后端全量 1058 passed、覆盖率 92.34%、pyright 0 errors。注：FastAPI 0.163 的 `include_router` 是懒加载包含路由，测试用 `effective_candidates()` 展开校验路径唯一性

会话 TTL 与清理（T3.1）：

- **会话 TTL**：`api/retention.py` 新增 `prune_sessions()`，按 `ChatSession.updated_at` 清理超过 `CAMPUS_RETENTION_SESSION_DAYS`（默认 180 天，0 关闭）的会话，并连带删除其 `session_drafts` 跨轮草稿（先删草稿再删会话，避免孤立草稿）；`policy()` 增加 `sessionDays`，`TARGETS` 增加 `sessions`，`run_cleanup()` 与 `POST /api/admin/maintenance/run` 自动纳入（`targets: ["sessions"]` 可单跑）。
- **CLI**：`tools/retention.py` 新增 `--session-days` 与 `--only sessions`，`policy` 输出新增会话保留天数。
- 验收：`tests/test_retention.py` 新增 `test_prune_sessions_removes_drafts`（dry-run 计数、草稿连带删除、新会话保留、0 关闭、天数/环境变量覆盖）并补策略/全目标清理/CLI/管理接口断言；后端全量 1059 passed、覆盖率 92.33%、pyright 0 errors

按用户配额限流（T3.2）：

- **配额桶**（`api/ratelimit.py`，沿用滑动窗口，key 为 `user:<email>`，大小写归一；配置格式 `次数/窗口秒`，写 `0` 或 `off` 关闭）：`CAMPUS_QUOTA_COMPOSE` 默认 60/3600（`/api/compose`、`/api/compose/stream`、`/api/compose/revise`、`/api/pipeline/outline`、`/api/pipeline/outline/revise`、`/api/pipeline/stream`、`/api/skills/plan|news|speech|run`）、`CAMPUS_QUOTA_AGENT` 默认 120/3600（`/api/agent`、`/api/agent/stream`、`/api/agent/multi`、`/api/agent/multi/stream`）、`CAMPUS_QUOTA_JOBS` 默认 20/3600（`POST /api/jobs`）
- **依赖与返回**：`api/deps.py` 新增 `enforce_user_quota(user, bucket)`，配额用尽返回 429 + `Retry-After`，消息「调用配额已用尽，请 N 秒后再试」；角色校验（如 viewer 403）与请求体校验先于配额，不消耗计数；admin 同样受配额约束（可用环境变量调高或关闭）
- 验收：新增 `tests/test_quota.py` 8 条（解析与关闭/非法回落、按用户隔离与窗口滑出、三组桶 HTTP 429 与 `Retry-After`、viewer 不消耗配额、admin 受约束、关闭后不拦）；后端全量 1067 passed、覆盖率 92.36%、pyright 0 errors；前端各接口已透传后端 `detail`，429 提示无需改动

独立 worker 进程（T3.3）：

- **原子认领**（`api/jobs.py`）：`claim_job(job_id)` 用条件 `UPDATE jobs SET status='running' WHERE id=... AND status='pending' AND kind != 'kb'`，数据库保证只有一方认领成功；`pending_job_ids()` 按创建时间取待执行非 kb 任务；`process_next_job(rules)` 认领并执行一条；`claim_and_run()` 认领失败直接返回 `None`（不重复执行）。
- **进程内开关**：`CAMPUS_INPROCESS_JOBS` 默认 `1`（兼容单机/本地开发）；设为 `0` / `false` / `off` / `no` 后，`POST /api/jobs`、`retry`、`resume` 与 MCP 提交只入队不挂后台任务，`api/main.py` lifespan 不再做启动自恢复（日志记 `app.jobs.external`）；路由统一经 `services/queue.schedule_job_run()` 调度。
- **独立 worker**（`api/worker.py`）：`uv run python -m api.worker`（`--once` 恢复并跑完当前队列后退出，`--poll-interval` 默认 1 秒）；启动时只接管 `running` 中断任务（`recover_unfinished_jobs(..., include_pending=False)`，pending 留给条件认领，避免多 worker 重复执行），随后轮询认领执行，支持 SIGINT/SIGTERM 优雅退出并写 `worker.startup / worker.job.done / worker.stopped` 结构化日志。
- **容器编排**：`docker-compose.yml` 抽 `x-api-env` / `x-api-volumes` 锚点，新增 `worker` 服务（同镜像、`command: ["python", "-m", "api.worker"]`、禁用 HTTP 健康检查、与 api 共享数据卷）；api 容器默认 `CAMPUS_INPROCESS_JOBS=0`（单机无 worker 可设回 `1`）；新增 `campus-data` 命名卷挂 `/app/data`，让 api 与 worker 共享 `campus.db` 等数据，镜像内创建并授权 `/app/data`。
- 验收：新增 `tests/test_worker.py` 13 条（开关解析、原子认领互斥与重置后可认领、待执行过滤与排序、`process_next_job` / `claim_and_run`、启动恢复 + 队列排空、轮询接起后创建任务、空转退出、CLI `--once` 与参数校验、`CAMPUS_INPROCESS_JOBS=0` 时 jobs/resume/retry 只入队并由 worker 完成、MCP `_start_job` 遵守开关）+ `tests/test_job_recovery.py` 补 `CAMPUS_INPROCESS_JOBS=0` 跳过启动恢复 1 条；后端全量 1081 passed、覆盖率 92.39%、pyright 0 errors；`.env.example`、README、矩阵同步

告警主动通知（T3.4）：

- **触发与载荷**：`api/telemetry.py` 的 `log_alert_transitions()` 在告警状态真正切换时（首次激活或恢复，去重逻辑不变）向 `CAMPUS_ALERT_WEBHOOK` POST JSON：`{event: alert.fired|alert.resolved, name, metric, severity, active, value, threshold, message, ts}`；同一轮多条切换逐条发送，状态锁外发送避免慢通知占用锁。
- **配置与容错**：`CAMPUS_ALERT_WEBHOOK` 仅接受 http/https 地址（留空、非法或非 http(s) 视为关闭）；超时 `CAMPUS_ALERT_WEBHOOK_TIMEOUT`（默认 3 秒，非法/≤0 回落默认）；网络错误或非 2xx 只写 `alert.webhook.failed` 告警日志，不抛出、不影响指标端点与已记录的告警状态；成功写 `alert.webhook.sent` 日志。
- 验收：新增 `tests/test_alert_webhook.py` 6 条（本地 HTTP 服务捕获 POST：仅切换时发、`fired` / `resolved` 载荷与请求头、多告警逐条发送、500 失败不阻断且不重发、不可达不阻断、未配置/非法 scheme 不发请求、URL 与超时配置解析）；后端全量 1087 passed、覆盖率 92.43%、pyright 0 errors

类型收紧与文档校准（T3.5）：

- **strict 增量门槛**：新增 `campus-kb/pyright.strict.json`（`typeCheckingMode: strict`），首批覆盖 `api/main.py`、`api/deps.py`、`api/worker.py`、`api/retention.py`、`api/ratelimit.py`、`api/services/streaming.py` 6 个核心模块；`ci.yml` backend job 增加 `uv run pyright --project pyright.strict.json`，后续模块按同一配置逐批加入。
- **类型修正**：`checker.load_rules()` 补 `tuple[list[dict[str, Any]], list[str]]` 返回注解（消除下游 Unknown 传播）；`deps.get_engine` / `EngineDep`、`services.streaming.sse_line`、`ratelimit.client_ip`、`retention._summary_count`、`main._lifespan`（`AsyncGenerator[None, None]`）补齐或收紧注解。
- **文档校准**：`docs/PLATFORM-GAP.md` 修正「数据持久化」行（已迁 SQLAlchemy 关系库 + Alembic 0003，SQLite 默认 / PostgreSQL 可选）与总述，更新「身份权限」「工具治理」「代码组织」行，勾选 T3.5；README 同步 strict 命令与说明。全库 strict 仍有约 2900 条 `Unknown` 传播告警，按模块增量收紧。
- 验收：`uv run pyright` 与 `uv run pyright --project pyright.strict.json` 均 0 errors；后端全量 1087 passed、覆盖率 92.43%

### 4.1.1 RAG 检索基线

`campus-kb/evals/rag_cases.json` 收了 28 条真实提问，期望写成「语料文件 + 必须出现的关键词」而不是写死行号；改分块或加新语料后行号会变、关键词不变。命中判定为 top-k 内出现期望文件且片段含关键词，同时记录 hit@k、MRR 与是否降级。

### 意图路由评测 `evals/intent_eval.py`

多 Agent 的入口是确定性规则 `detect_intent()`，正则边界脆，改一条规则容易修好一类、弄坏另一类。`campus-kb/evals/intent_cases.json` 按产品语义标注了 158 条用户原话（7 类各 ≥ 20 条，含 10 条带会话历史的追问 / 短指令），评测输出整体命中率、各类 precision / recall / F1、混淆矩阵、单轮与追问分组命中率及误判明细；纯离线确定性，无需模型与密钥。

```bash
cd campus-kb
CAMPUS_EMBEDDING=off python -m evals.intent_eval
python -m evals.runner --only intent      # 通过评测总入口，报告写入 data/eval-reports/
```

当前结果：**158/158（100%）**，macro-F1 1.0；追问 10/10，单轮 148/148。这是按首轮 36 条误判补规则后的结果，该标注集已参与规则调优，**100% 只能说明拟合，不代表泛化**，真正的泛化评估需要另建一份未参与调优的盲测集。改造前后对比：首轮基线 122/158（77.2%），36 条误判里 31 条落到 `chat` 兜底，其余是 `review→rules` 2 条、`topics→plan` 2 条、`rules→archive` 1 条；这次补了口语化的检查 / 润色 / 改写 / 换标题 / 规划 / 按时间等说法，把 `topics` 调到 `plan` 之前、`rules` 调到 `archive` 之前，并用 `_RE_PLAN_STRONG` 防止「这学期……选题安排」被选题参谋抢走。为避免规则越扩越宽误伤日常问法，`tests/test_intent_eval.py` 另加了 13 条防误伤用例（如「帮我改一下日程」「东莞有什么热门景点」「明天能不能请假」仍落 `chat`），并把下限抬到 ≥ 95%。

### 输入侧风险闸门评测 `evals/risk_eval.py`

`api/risk.py` 的 `check_topic()` 是成稿 / 多 Agent 的第一道闸门，词表加词或正则放松都可能一边补上漏拦、一边误杀正常选题。`evals/risk_cases.json` 把「输入 → 是否拦截 + 期望风险类别」标成 52 条（应拦 32 / 正常 20；敏感主题 13、主权表述 7、提示注入 14，含 2 条混合类别），正常档特意包含「海峡两岸暨香港」「港澳台地区」等规范说法与近义安全词。输出拦截 precision / recall / F1、各类别召回率、类别完全匹配率与漏拦 / 误杀 / 类别不符明细。

```bash
cd campus-kb
python -m evals.risk_eval
python -m evals.runner --only risk
```

当前基线：**52/52，precision 100%、recall 100%、F1 1.0000，类别完全匹配 100%（误杀 0 / 漏拦 0）**。与意图评测同理，用例按当前词表与规则口径标注，100% 表示拟合现有策略，作用是在后续改词表 / 正则时挡回归；新样本应从真实误判里补。`tests/test_risk_eval.py` 锁住 precision / recall ≥ 95%、类别完全匹配 ≥ 90%。

### 助手回答有据性评测 `evals/answer_eval.py`

多 Agent 自由问答会带 `[S1]` 引用与「参考来源」列表，但有引用编号不等于有据。`evals/answer_cases.json` 收 12 条素材摘自语料库真实推文的回答用例（4 条全有据，其余覆盖三类问题）：

| 判定项 | 口径 |
|---|---|
| 引用存在 | 正文与参考来源里的 `[S#]` 必须存在于给定素材；参考来源的文件名 / 行号要与素材对得上，否则 `fabricated_citation` |
| 素材支持 | 带引用句子里的数字 / 中文数量硬事实必须能在引用素材中找到，且句子与素材有实质用词重合，否则 `unsupported_claim` |
| 硬事实引用 | 含数字、数量词或规范职务（与 `compose` 同口径）的句子必须标引用，否则 `uncited_claim`；不含硬事实的引导句不强制引用 |

输出案例通过率、引用有效率（有效引用 / 全部引用标记）、有据率（被支撑的带引用句子占比）、硬事实引用率与三类问题的 precision / recall。本地有语料时会校验用例素材片段仍存在于原文件（CI 无语料则跳过该校验）。

```bash
cd campus-kb
python -m evals.answer_eval
python -m evals.runner --only answer
```

当前基线：**案例 12/12 通过；引用有效率 93.3%（28/30）、有据率 73.3%（11/15）、硬事实引用率 83.3%（15/18）**，问题检出 precision / recall 100%（TP=9，FP=0，FN=0）。后三项是这组「故意混入问题」的用例的测量值，不是线上助手实时指标；后续应把线上真实回答的失败案例补进评测集。

### 统一评测入口 `evals/runner.py`

一条命令跑完默认套件（`compose` / `rag` / `intent` / `risk` / `answer`；`judge` 与 `ab` 需显式 `--only`，二者会重新成稿、耗模型预算），统一汇总、写 `data/eval-reports/<时间戳>.json`；`--markdown` 额外汇总可贴进 README 的指标表，`--fail-under` 对已跑指标生效（含 risk precision/recall 与 answer passRate）。

```bash
cd campus-kb
CAMPUS_EMBEDDING=off python -m evals.runner                 # compose 无模型配置时自动跳过
python -m evals.runner --only risk --no-report
python -m evals.runner --markdown --no-report               # 打印统一指标表
```

2026-12-29 实测（`CAMPUS_EMBEDDING=off`）：compose 10/12（83%）、rag keyword hit@5 100%（MRR 0.8937）、intent 158/158（macro-F1 1.0000）、risk 52/52（F1 1.0000）、answer 12/12（问题检出 F1 1.0000）。

### 成稿质量评测 `evals/compose_eval.py`

检索有 `rag_eval` 锁基线，成稿质量原本只能人肉看一篇稿子判断「好像好点了」——分不清改动是全局变好还是这边好那边坏。这一层把「能不能直接发」拆成可计算的项目：

| 指标 | 判定方式 |
|---|---|
| 段数 / 字数 | 按平台区间（小红书 4–8 段、250–700 字；公众号 3–22 段、500–1600 字） |
| 通稿动词 | 「举行/召开/举办/隆重/圆满/出席/致辞」出现次数，小红书要求 0 |
| 引用覆盖率 | 有 `cites` 的段落占比，低于阈值判失败 |
| 无据硬事实 | 含数字但无引用的段落——中文数字量词（五万人次、四十一位）也识别，这类最容易在发布时出事 |
| 信息点覆盖 | 每条用例标注 2–3 个关键事实（`41`、`2%`、`五万|5万`），检查正文是否写到；只测字数会放过「字数够但信息不全」的薄稿 |
| 规范错误 / 禁用词 | checker 的 error 数与账号 blacklist 命中数 |

12 条用例覆盖开放日、招生、学术成果、致辞、会议、校园生活、新生，公众号与小红书各 6 条。跑真实模型，约 6 分钟：

| 判定项 | 口径 |
|---|---|
| 段数 / 字数 | 按平台区间 |
| 通稿动词 | 小红书要求 0，公众号允许报道体裁少量使用 |
| 引用覆盖 | 有 `cites` 的段落占比 |
| 有据比例 | 公众号要求逐段有据（1.0）；小红书允许通识段（0.75） |
| 信息点 | 每条用例标注 2–3 个关键事实（`41`、`2%`、`五万|5万`），支持 `|` 同义写法 |
| 必要信息 | `mustMention` 同样支持 `|` 同义写法 |
| 无据硬事实 | 含数字却无引用的段落，**0 段**（不放宽豁免） |
| 规范错误 / 禁用词 | checker error 数与账号 blacklist 命中数 |

```bash
cd campus-kb
CAMPUS_EMBEDDING=off python -m evals.compose_eval --report /tmp/compose.json
python -m evals.compose_eval --case openday-xhs
python -m evals.compose_eval --fail-under 0.7   # 通过率不达标时退出码 1
```

当前基线：**9–10/12（75%–83%）**。模型对同一选题的两次输出并不稳定（`meeting-wechat` 的 NAME-001、`campus-xhs` 的禁用词等反复出现），收紧阈值后的真实起点是 9/12。模型输出有随机性，回归对比应看趋势而非一次结果。

> 两处规则口径已按 2026-12-15 裁决（均选 A，保持规则严格、承认官方写法）：
> - **SOEV-003**：豁免清单补上官方推文常用写法「港澳台学生」「港澳台及国际生」「港澳台生」（官方原文就这么写，规则不改写官方称呼）
> - **NAME-001**：维持严格——「稿件」含标题，标题里首次用简称同样报 error（标题是全文第一处）

需要说清楚它的边界：这是**可计算指标的基线**，不是「内容好看」的证明。文风、信息密度、可读性仍需人工判断；改提示词时用它挡回归，不拿它当质量结论。

用例按可见范围分档：24 条公开推文用例默认参与评测；4 条命中 `*_DOCUMENT.txt` 内部档案的用例标了 `"scope": "all"`，只在显式 `--scope all` 时参与——与成稿 / Agent 默认不碰内部档案的口径一致。

```bash
cd campus-kb
CAMPUS_EMBEDDING=off python -m evals.rag_eval --mode keyword --k 5
python -m evals.rag_eval --mode hybrid --k 5 --report /tmp/rag_baseline.json
python -m evals.rag_eval --mode hybrid --k 5 --scope all   # 含内部档案用例
```

当前基线（234 份公开推文 + 26 份内部档案；2026-12-28 补全前为 119 份公开推文）：

| 档 / 模式 | hit@5 | MRR | 降级 |
|---|---|---|---|
| public · hybrid（BM25 + 向量） | **100%（24/24）** | 0.8972 | 否 |
| public · keyword（纯 BM25） | **100%（24/24）** | 0.8937 | 是 |
| all · hybrid | **100%（28/28）** | 0.8881 | 否 |
| all · keyword | **100%（28/28）** | 0.8702 | 是 |

检索前会去掉问句里的疑问短语（`clean_query`，避免「是多少」和相邻词拼出「名是」「多少」这类跨边界 2-gram 噪声；这些 bigram 在语料里罕见、IDF 偏高，会把无关文档顶上来），BM25 另外给标题（文件名去日期后缀）单独建倒排并按 `TITLE_WEIGHT=0.5` 加权。语料从 119 篇扩到 234 篇后，public keyword 一度掉到 22/24（MRR 0.7569），加上这两条后回到 24/24（MRR 0.8708）。

OCR 文章文末的「推荐阅读」卡片（模板 ~2.35:1 横图，连续 2~10 张，封面印着别的文章标题）原先会被 OCR 识进正文造成跨文档污染——Vlog 推文里混入「Q5 世界大学排名 亚洲第七…」，把 `qs-world-2027` 的稠密检索第 1 名顶成了噪声块。`tools/fetch_wechat.py` 现在在 OCR 前按模板比例剔除尾部卡片图（`strip_recommend_cards`），文字层的截断也改成按段落开头匹配并容忍 OCR 错一个字（`推荐阋读`）；34 篇 OCR 文章已重跑，`all · keyword` 随之从 27/28 回到 28/28（MRR 0.8429）。

hybrid 曾漏 `qs-world-2027`：清理后 top1 变成「全球第75！THE世界大学排名再创新高」等排名类文章，期望的「第52位」片段排在融合第 10。原因是两个排序信号缺失，现在一并补上：① **英文实体词约束**——查询点名了 `QS` / `THE` / `HKTech300` 这类带字母的词，候选块必须真的含它（`entity_tokens`，纯数字不算），否则「世界大学排名」这种通用词会让 THE / 软科 / QS 学科排名文章压过真正点名 QS 的段落；② **时效加权**——问「最新的…」且没指定年份时，近一年内的文档按新旧拿到最多 1.5 倍融合分（`RECENCY_ALPHA=0.5`、窗口 365 天，日期取文件名 `_YYYYMMDD_`），否则去年「QS 第 63 位」的旧文会和最新「2027 年第 52 位」平起平坐；查询已点名具体年份（如「2027 年 QS 亚洲大学排名」）则不做时间加权。`tests/test_rag_eval.py` 锁住两档 keyword 基线（public hit@5 ≥ 0.95、MRR ≥ 0.88；all hit@5 ≥ 0.92、MRR ≥ 0.84）并校验评测集没和语料脱节；混合检索基线用上面的命令手工跑。

`hybrid_search` 末尾再做一层**按文件限额重排**（`_cap_by_file`）：长文切块后同一篇的不同片段常同时进 top-k（如「十五运会187天」曾让同一篇占满前 5），现在同一文件最多保留 `MAX_CHUNKS_PER_FILE=2` 块、保持原融合分数顺序，其余名额让给其他来源；只留 1 块会把跨段事实丢掉（内部档案 `founding-agenda` 的「出席人员」和「议程」分属同文件两块），保留 2 块则四档基线全部维持 100%（`all · keyword` MRR 还从 0.8655 升到 0.8702），同时 top-5 不再被单篇霸榜。

真实语料被 gitignore、CI 干净检出没有 `corpus/`，所以另备一份**随仓库提交的合成小语料** `evals/mini_corpus/`（15 篇，全部人工构造，无真实人名与内部信息）与 `evals/rag_mini_cases.json`（12 条），`tests/test_rag_mini_eval.py` 与 CI 的「固定小语料检索评测」步骤都会跑 BM25 keyword 基线（hit@5 ≥ 95%、MRR ≥ 0.90；当前 hit@5 100%、MRR 0.9583）。它不改真实语料基线，只保证干净检出上也能挡住分块 / 打分 / 问句清洗的检索回归。

### 4.2 前端

```bash
cd campus-portal/web
npm install
npm run dev        # http://127.0.0.1:5173
npm run check      # 类型 + ESLint + Prettier + 测试，提交前跑这个
```

路由为 hash 形式，无需服务端配置：`#/` 首页、`#/compose` 写文章、`#/desk` 校稿台、`#/assistant` 内容助手。

### 4.3 Docker 部署（完整服务，含后端）

Vercel 只能托管静态前端、线上没有 `/api`，**正式使用走 Docker Compose**：一个容器跑 nginx 托管前端并反代 `/api`，一个容器跑 FastAPI（只入队异步任务），一个容器跑独立 worker（`python -m api.worker` 执行批量成稿/skill 任务，与 api 同镜像、共享数据卷）；后端端口不对外暴露，公网唯一入口是 nginx。

```bash
# 1. 配置环境变量（复制后填真实密钥与访问口令）
cp .env.example .env

# 2. 确认语料已在部署机上（这部分不在 git 里）
#    必需：campus-kb/corpus/text/、campus-kb/corpus/.index/、
#          campus-kb/corpus/images/{INDEX.json,captions.json}

# 3. 构建并启动
docker compose up -d --build

# 4. 访问 http://<服务器IP>:${CAMPUS_HTTP_PORT:-8080}，用 .env 里的账号密码登录
curl -u "$CAMPUS_BASIC_USER:$CAMPUS_BASIC_PASSWORD" http://127.0.0.1:8080/api/health
```

常用操作：`docker compose logs -f web`（访问日志/SSE 排障）、`docker compose logs -f worker`（任务执行与恢复）、`docker compose restart api`、`docker compose down`。改语料或规则后重建镜像：`docker compose up -d --build`。容器里 api 默认 `CAMPUS_INPROCESS_JOBS=0`（只入队），异步任务由 `worker` 服务执行；如只启动 api 不启 worker，可把 `.env` 的 `CAMPUS_INPROCESS_JOBS` 设为 `1` 回退进程内执行。

| 配置项 | 必填 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` | 是 | 成稿与 Agent 的密钥；未填时 health 仍为 ok，但生成类接口返回 503 |
| `CAMPUS_BASIC_USER` / `CAMPUS_BASIC_PASSWORD` | 是 | 整站 Basic Auth；不填则 web 容器拒绝启动，避免裸奔 |
| `CAMPUS_HTTP_PORT` | 否 | 对外端口，默认 8080 |
| `CAMPUS_EMBEDDING` | 否 | `auto`（默认，首次下载约 95MB 模型）/ `off`（纯 BM25） |
| `CAMPUS_ALLOW_ORIGINS` | 否 | 逗号分隔的 CORS 白名单；同源部署留空即可 |
| `CAMPUS_INPROCESS_JOBS` | 否 | 容器内 api 默认 `0`（只入队，worker 执行）；单机无 worker 时设 `1` 回退 API 进程内执行 |

数据卷与镜像的边界：

| 路径 | 挂载方式 | 原因 |
| --- | --- | --- |
| `campus-kb/corpus/text` | 只读 | 234 份公开推文 + 21 份小红书笔记（`_XHS`）+ 26 份内部档案（默认不进检索池），检索输入 |
| `campus-kb/corpus/.index` | 可写 | 向量索引是语料派生物，更新语料后需在容器内重建 |
| `campus-kb/corpus/images/INDEX.json`、`captions.json` | 只读 | 只挂图注/来源元数据；691MB 原图不进容器，界面按既定方案显示占位 |
| `campus-data`（命名卷 → `/app/data`） | 可写 | 数据库 `campus.db`、草稿、运行追踪、任务等持久化数据；api 与 worker 共享同一份，容器重建不丢 |
| `rules/`、`authority.json`、`checker.py` | 进镜像 | 规则与权威口径随代码版本走 |

安全边界：`api` 容器只有 `expose: 8000`（无 `ports`），公网无法直连；nginx 层整站 Basic Auth + 按 IP 限流（普通接口 30r/m，成稿/Agent/流水线 6r/m）；CORS 可通过环境变量收紧。4.4 节给出公网 HTTPS 的正式方案。

### 4.3.1 发布镜像（GHCR）

`.github/workflows/images.yml` 在 push `main` / tag `v*` 时把两个镜像推到 GitHub Container Registry（PR 只构建不推送）：

| 镜像 | main 分支标签 | `v*` 标签 | 说明 |
| --- | --- | --- | --- |
| `ghcr.io/<owner>/campus-kb-api` | `:main`、`:latest`、`:sha-<short>` | 语义化版本 `:1.2.3`、`:1.2`、`:sha-<short>` | 后端 FastAPI；镜像内含 Alembic 与 HEALTHCHECK（非 root 用户 `appuser`） |
| `ghcr.io/<owner>/campus-portal-web` | 同上 | 同上 | nginx 静态前端 + `/api` 反代（含 SSE 与 Basic Auth 入口脚本） |

用发布镜像部署（`<owner>` 为 GitHub 账号/组织，GHCR 包默认私有；首次发布后可在仓库 Packages 里设为 Public，或登录后拉取）：

```bash
# 1. 服务器登录 GHCR（PAT 需 read:packages；写包由 Actions 的 GITHUB_TOKEN 完成）
docker login ghcr.io -u <GitHub 用户名>

# 2. 在 .env 指定发布镜像（也可填具体 tag / 版本号）
#    CAMPUS_API_IMAGE=ghcr.io/<owner>/campus-kb-api:latest
#    CAMPUS_WEB_IMAGE=ghcr.io/<owner>/campus-portal-web:latest

# 3. 拉取并启动（不再本地构建；worker 与 api 同镜像）
docker compose pull api worker web
docker compose up -d --no-build

# 4. 旧库升级（0002 → 0003 等）：容器内执行 Alembic
docker compose run --rm api alembic upgrade head
```

说明：`CAMPUS_API_IMAGE` / `CAMPUS_WEB_IMAGE` 留空时 `docker compose up -d --build` 与原来完全一致（本地构建 `campus-kb:local` / `campus-portal-web:local`）。语料、`.env` 仍不进镜像，运行时按 4.3 节的卷与变量挂载。

### 4.4 生产 HTTPS（域名 + Let's Encrypt）

本机开发用 4.3 的 8080 明文即可；**公网部署必须走这一节**，否则 Basic Auth 密码会被明文传输。

**服务器与域名怎么选**

| 方案 | 适合 | 代价 |
| --- | --- | --- |
| 国内轻量云（阿里云 / 腾讯云，2 核 4G 起） | 国内访问快，长期自用 | 域名必须 **ICP 备案**（约 10–20 天），且域名要在国内注册商购买 |
| 海外 VPS + 海外注册商域名 | 急着上线、不想备案 | 国内访问延迟高且不稳定 |

服务器要求：能装 Docker、80/443 未被占用、内存 ≥2G（首次加载约 95MB 的 embedding 模型）。域名准备一条指向服务器公网 IP 的 `A` 记录，等 DNS 生效后再执行下面步骤。

**启用步骤**（在服务器项目根目录）

```bash
cp .env.example .env
# 在 .env 中填好 CAMPUS_DOMAIN（裸域名）、CAMPUS_TLS_EMAIL、密钥与 Basic Auth 口令

# 1. 构建镜像（只需一次；后续改代码再执行）
docker compose -f docker-compose.yml -f docker-compose.prod.yml build

# 2. 申请证书并切到 HTTPS（内部：HTTP 引导 → ACME 校验 → 重启 web）
./deploy/init-tls.sh              # 首次调试可先 ./deploy/init-tls.sh --staging

# 3. 验证
curl -I https://你的域名/                                  # 200 + HSTS
curl -I http://你的域名/                                   # 301 跳转
curl -u "$CAMPUS_BASIC_USER:$CAMPUS_BASIC_PASSWORD" https://你的域名/api/health
```

以后日常启停都带两个 compose 文件：

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f web
docker compose -f docker-compose.yml -f docker-compose.prod.yml down
```

**自动续期**：`certbot` 容器每 12 小时尝试续期，nginx 每 6 小时重载一次加载新证书，无需人工。`/.well-known/acme-challenge/` 是唯一免 Basic Auth 的路径（Let's Encrypt 校验请求不带密码），其余路径仍整站鉴权。证书未就绪时 web 自动以 HTTP 引导模式运行，申请成功后重启 web 即切换到 HTTPS，因此 `init-tls.sh` 可以重复执行。

## 5. 前端做了什么

**首页 `#/`**

- 回归首页本分：顶部导航（首页 / 内容助手 / 写文章 / 校稿台）+ 主体 + 页脚，去掉了统计条、能力卡片、流程条；hero 右栏轮播按项目定位改为「知识库 → Agent 成稿 → 复制直发」三步（STAGE-01/02/03，5.6s 切换、悬停暂停、reduced-motion 降级）；
- 墨点是「内容助手」的入口：SVG 精灵保留呼吸 / 眨眼 / 瞳孔跟随，点击进 `#/assistant`；
- 首页文案讲项目定位——「写出能发的公众号文章」，不堆校验数字；校稿台是导航里的一项功能。

**Agent 助手 `#/assistant`**

- 单输入框对话，用户不必选工具。DeepSeek Function Calling 自己判断调用哪一个：
  - 只读查询：`search_rules`（规则库）、`search_archive`（档案混合检索）、`compare_rule_versions`（现行口径 vs 废止值）、`archive_timeline`（跨档案时间线）、`topic_ideas`（选题参谋：按月份/主题列往期推文，给可续写选题清单）、`review_draft`（规则引擎校验，结论以此为准）
  - 成稿动作：`draft_article`（检索素材 → 成稿 → 出处与规范检查 → 配图，复用 `compose.py`；`platform` 可选 `wechat`/`xhs`，用户说「小红书/笔记」时模型会自己选 `xhs`）、`revise_draft`（按指令改稿，沿用同一平台）、`recommend_figures`（配图占位）、`export_article`（公众号导出 Markdown / HTML，小红书导出纯文本 `plain`）
- 工具在后端**确定性执行**，结果作为 tool 消息回灌模型；模型只做意图判断与语言组织，不产出校验结论。成稿工具是异步分发。循环上限 6 步，防止不收敛。
- **跨轮续稿**：成稿/改稿后草稿落库（关系库 `session_drafts` 表，按 sessionId 索引）。下一轮说「接着改第二段」时 `revise_draft` / `recommend_figures` / `export_article` 会从会话草稿恢复，无需重新成稿。草稿不进对话历史（避免整篇文章塞进每轮 prompt）；无 `sessionId` 时保持原行为（仅单轮内共享）。
- 前端展示模型回答 + 执行轨迹（每步调用了什么、传了什么参数、返回哪些依据条目）；成稿步骤额外给可展开、可复制的成稿卡片（小红书卡片带话题标签，复制的是无引用编号的纯文本）；查不到直说没依据，不臆测。

**成稿反馈与最终版（P3 闭环）**

- 成稿卡片（助手页）与写文章页结果区都有 **👍 / 👎**：点一下把「这篇可用/不可用」记进关系库 `feedback` 表，附带标题、平台、文体、模式、会话 id——这样「哪类稿子更容易被否」可以直接算出来（`GET /api/feedback/summary`）。
- **保存最终版**：把当前这一版固定为可发布版，落库 `finals` 表（`POST /api/final`、`GET /api/final`、`GET /api/final/{id}`）。草稿是过程中的可编辑状态，最终版是编辑认可的那一版。
- 两条数据都在 gitignore 内，只存本地；反馈只记录、不影响生成。
- 密钥配置：复制 `campus-kb/.env.example` 为 `campus-kb/.env`，填入 `DEEPSEEK_API_KEY`；`.env` 已 gitignore。未配置时 `/api/agent` 返回 503 并提示，上游失败返回 502。
- 旧的单轮问答 `/api/chat` 保留兼容，前端已不再使用；通用 UI 设计提示词见根目录 `UI-DESIGN-PROMPT.md`。

**写文章 `#/compose`（主线功能）**

- 首页主 CTA「开始写文章」进入；先选**发布平台**与文体（默认均「自动判断」），再输入选题（或点示例），一次请求拿到结构化草稿；
- 模板分两层（`api/styles.py`）：**平台**决定输出形态（篇幅、段落形态、emoji、话题标签、配图规格、导出格式），**文体**决定结构骨架与语气。模板只约束结构与语气，不碰素材与出处规则；

| 文体 | 结构骨架 | 语气 | 篇幅 |
|---|---|---|---|
| 新闻动态 `news` | 导语五要素 → 现场与主题 → 关键发言（每人一段） → 成果与共识 → 意义展望 | 第三人称客观，不抒情 | 800–1200 字 |
| 喜讯捷报 `celebration` | 来源背景 → 本校成果（带数字） → 名单明细 → 意义与表态 → 榜单说明 | 克制，用数字说话 | 600–900 字 |
| 致辞讲稿 `speech` | 称呼问候 → 开场 → 回顾与基础 → 规划与愿景 → 致谢 | 第一人称，庄重 | 800–1200 字 |

小红书平台（`platform=xhs`）另有两套：

| 文体 | 结构骨架 | 语气 | 篇幅 |
|---|---|---|---|
| 校园笔记 `note` | 钩子开头 → 3–5 个 emoji 要点 → 现场细节 → 结尾互动 | 第一/第二人称，口语短句，不打官腔 | 300–600 字，不分小节 |
| 成果速报 `flash` | 结果一句话 → 关键数字/名单 → 一句轻解释 → 克制收尾 | 轻快有情绪但不夸张 | 200–400 字 |

小红书约束：标题 ≤20 字、最多 1 个 emoji、不用「丨」式公文标题；正文每段 1–2 句、`heading` 一律留空；结尾 5–8 个 `#话题标签`；配图首图竖版 3:4、共 6–9 张。校名首现仍须写全称，但标题尽量不写校名（避免全称撑爆字数）。

往期小红书笔记按 `标题_YYYYMMDD_XHS.txt` 入库（与 `_WX` 同目录、同一检索池，默认 public 档可见）。账号公开约定放在 `campus-kb/xhs_account.json`：固定标签（`#香港城市大学东莞 #港城大东莞 #港城莞`）、标签数量 7–10、标题 8–20 字、emoji 2–4 处、正文段数上限 8 段（`maxParagraphs`）。段数靠提示词守不住，成稿后由 `compose._cap_paragraphs()` 把最短的相邻段合并到上限内——只拼接不改写，cites 取并集，出处仍对得上。成稿时档案注入提示词，成稿后 `xhs_account.ensure_tags()` 再把模型漏掉的固定标签补齐并去重——模型偶尔忘带，不靠提示词赌概率。档案缺失或 JSON 损坏时降级为兜底固定标签，不影响成稿。

**为什么不给小红书单独建一个 RAG 库**：检索库存的是事实（规范、档案、往期推文），事实与发布平台无关——同一篇开放日素材既写公众号也写小红书。分库会让索引构建时间与内存翻倍，还要双写保证一致（漏一个就出现「公众号查得到、小红书查不到」）。平台差异只在输出格式、篇幅与语气，属于提示词层；将来若有小红书专属语料，也只在同一库里加 `_XHS` 后缀做检索加权，不新建索引。

- 「自动判断」按选题关键词路由：致辞/讲话/发言 → `speech`；喜讯/获奖/入选/获批/榜单/排名 → `celebration`；其余 → `news`。判错可手动切换，显式选择永远优先；
- 结构取自本项目语料的真实成稿（合作大学联盟会议报道 / 41 位学者入选榜单喜讯 / 奠基仪式致辞），模板里不放任何具体事实，避免与语料冲突；
- 后端三段流水线（`api/compose.py`）：① 确定性检索——**整句选题走混合检索**（BM25 + 语义向量），从档案/往期推文取带文件名 + 起止行号的段落块编号 `A1..`，从规范取 `R1..`；整句结果充足时不再补逐词检索，避免「写一」「一篇」这类常见 2-gram 引入无关素材；② DeepSeek 以 JSON 模式成稿，每段必须带 `[A#]` 引用，素材不足写「（素材不足，待补充）」不许编造；③ 后端核对引用编号（无效引用/无出处段落都暴露），并跑规则引擎做发前检查；
- 发前检查用 `archive` 模式——公众号文章不是投稿件，跳过 SUB-* 投稿格式规则（标题格式/英文标注/内容分类），只保留 NAME/PUNCT 等内容规范；
- 成稿走 **SSE 流式**（`POST /api/compose/stream`）：`meta`（文体）→ 若干 `delta`（模型原文）→ `done`（完整结果）。JSON 模式保留，前端 `readPartial()` 只认已闭合的字符串字段，标题、导语、段落依次铺开，模型一句没写完不会先吐半句再改；状态更新按 60ms 节流，避免一秒上百次重渲染。真实链路 0.75s 出 `meta`、1.22s 出第一个字、4.4s 完成；
- 前端展示草稿 + 每段引用标记 + 配图建议；「事实依据」列出被引用素材的文件与行号，可回溯；「发前检查」列规范命中；顶部三个出口：**复制排版**（富文本 HTML，粘进公众号编辑器直接带版式）、复制 Markdown、下载 `.md`；
- `POST /api/compose`：`{ topic, style?, platform? }`，`style` 缺省 `auto`、`platform` 缺省 `wechat`；未知值按默认处理不报 422。跨平台文体（如小红书请求带 `speech`）按该平台 `auto` 重判，不会输出公众号骨架。未配置密钥 503、上游失败 502。真实密钥端到端验证：产出标题/导语/3 节正文/3 条配图建议，`grounded=True`（所有段落有出处），发前检查 0 误报。

**一键成稿 `POST /api/pipeline/stream`（SSE，主线入口）**

- 写文章页的主按钮「一键成稿」：用户只给一句话，后端把中间环节全部串完，直接给出可复制的干净稿；「生成文章」保留为手动接力改稿的入口；
- 编排顺序（`api/pipeline.py`，复用 `compose.py` 的确定性函数，不重复实现）：检索语料 → Agent 成稿（逐字 `delta`）→ 发前检查 → **error 级命中时自动改稿一轮**（最多一次，避免无限往返烧 token）→ 排版导出；
- 事件序列：`meta`（文体 + 计划步骤 + 素材数）→ `step`（每步完成，检索/成稿/检查/修订/导出）与 `delta`（成稿原文）交错 → `done`（结果同 `/api/compose`，另带 `pipeline` 轨迹：是否自动修订、修订前后命中数）；
- 右侧实时显示步骤轨迹（打勾 + 详情），完成后列出「已自动修订 N 轮」；请求体 `{ topic, style?, autoRevise? }`，`autoRevise=false` 可关掉自动修订；出错发 `error` 事件。真实链路：首字节 0.009s，4 步 + 1040 帧增量，成稿 8 段全部有据、发前检查 0 命中、HTML 5934 字符带 8 处配图占位。

**改稿 `POST /api/compose/revise`**

- 一次成稿很难直接发，所以成稿后可以继续说怎么改：点快捷指令（标题更短 / 更抓人 / 更简洁 / 展开某部分 / 改成新闻体 / 语气更暖）或自己写要求；
- **不重新检索**——前端把上一版 `article` 连同 `sources`（`A#` 素材块）与 `rules` 原样回传，服务端无状态。重新检索会让正文里的 `[A3]` 指到别的内容，引用核对随即失真；
- 改完只重跑两件事：引用编号核对 + `archive` 模式的发前检查；结构完整保留时 `grounded` 仍为 `True`；
- 模型返回不可解析内容时**保留原稿**，不拿空白覆盖用户已认可的版本；
- 前端保留最近 4 个版本可切换回看（在历史版本上继续改会从该版本分叉）；草稿存 `localStorage`（最多 5 篇，只留最新一版），刷新不丢。

**排版导出：可直粘的 HTML（`api/export_html.py`）**

- 公众号编辑器只认真实 HTML，而且会把 `<style>` 标签和 class 全剥掉——只留下内联 `style=""`。所以导出不写样式表：标签只用 `section / h1 / h2 / p`，所有版式落在标签自己身上，粘过去就是排好的样子；
- 版式：标题 22px 居中加粗、导语 14.5px 灰字居中、细分隔线、小标题 17.5px 带 `#A6192E` 左侧竖线、正文 16px / 行高 1.9 / 两端对齐、段间距 18px；
- 发布稿里不该出现的都清掉：`[A1]` 这类内部素材编号不渲染（编辑核出处看界面即可），「（素材不足，待补充）」整段跳过，整节都空时连小标题一起不出；
- 配图给虚线占位框：「配图占位 · 请替换为对应现场照片」+ 图注 + 原图尺寸，与界面上的占位卡片一致，编辑按图注换成现场照片；
- 前端「复制排版」用 `ClipboardItem` 同时写 `text/html` 与 `text/plain`（不支持富文本的编辑器至少拿到 Markdown），粘贴即带版式；剪贴板被拒时按钮回到未复制状态，不弹错。

**配图：从往期推文里挑真图（`api/figures.py`）**

- 成稿只给「建议配什么图」没用——稿子要发出去得有真照片。语料 67 篇推文的 2331 张原图都扒下来了，这里把它们变成可检索图库（**672 张真配图、397 张可推**）；
- 建库三步（都在 `campus-kb/tools/`）：`build_figure_index.py` 过滤碎图（分隔线 / 图标 / 1KB 占位块 / 动图）并按字节去重 → 2331 张筛出 **672 张真配图**，id 取自**内容哈希**（重建不位移、标注不丢）；`make_contact_sheets.py` 只给未标注的图拼九宫格；`apply_captions.py` 把逐格标注（一句话描述 + 图像性质）累加回填；
- 标注结果：实景 175 / 海报 129 / 合影 61 / 图表 32（可推 397 张），其余为肖像、长图分段、二维码、logo；
- 两条硬规则：**单人肖像不推**（真实师生影像涉及肖像权，留给编辑决定）；**分数不达阈值宁可不配图**，不拿不相关的图凑数；
- 匹配按「图注相关度 0.7 + 来源文章相关度 0.3」× 图像性质权重（实景 1.0 / 合影 0.9 / 图表 0.75 / 海报 0.65），全篇不重复用同一张；图注与段落至少共享两个 2-gram 才算真命中，只靠来源标题蹭到分的标 `weak`（前端显示「关联度一般，请确认」）；
- `GET /api/figure/{id}` 下发图片，`GET /api/figures/stats` 看图库状态；成稿 / 改稿返回 `figures[]`，每节末尾用**占位块**给出图注、原图尺寸与来源推文——界面默认**不加载真实照片**，避免首屏拉几百 KB 原图、也避免稿子里的旧 id 变成破图；确实要用这张时点「取原图」再下载；
- 导出的 Markdown 不嵌本地图片链接（贴到公众号后台别人打不开），只写 `〔配图占位：图注〕　参考来源：《…》日期`，编辑按图注替换成现场实拍图；
- 真实链路（机器人战队选题）：6 张全部命中「水下机器人调试 / 水池测试 / 携横幅合影」等真图，取图 200 `image/jpeg` 81KB，未知 id 404。

**校稿台 `#/desk`**

- 三栏：正文（命中标红、行号对齐）→ 问题清单（错误 / 警告 / 已忽略，j/k 导航）→ 依据（规则原文 + 出处）；
- 顶栏「粘贴稿件」送审任意正文，「上传 docx」走 `/api/review-file` 提取文本并校验；后端 finding 返回精确命中 `hit`，前端 `buildDraft` 据此切分标红，不再依赖内置样例；
- 「导出批注」在 docx 路径下真正下载 Markdown 报告（文件名沿用原稿，仅换后缀 `.md`）；
- 问题条目 key 为 `${ruleId}@${line}`，不用数组下标——筛选后下标会漂移；
- 同一段命中多条规则时，只要有一条 `error` 就按错误样式标记（警告淹没在错误里反而是误导）。

**设计语言**（通用提示词见根目录 `UI-DESIGN-PROMPT.md`）

- `tokens.css` 是颜色 / 字号 / 字距的唯一来源；
- 动效三铁律：默认样式可见、动画由运行态 class 驱动、一律提供 `prefers-reduced-motion` 降级；
- 不用 Tailwind——版式数值太具体（1px 描边 + 3px 外扩阴影），utility 反而难读，用 CSS Modules。

## 6. 工程约束

- TypeScript `strict`；ESLint 10 flat config 开 `recommendedTypeChecked`；
- Prettier 管格式，`eslint-config-prettier` 关掉 ESLint 冲突项；
- 测试：前端 120 个（Vitest + Testing Library，含写文章页 23 项 + 增量解析 6 项 + 助手成稿卡片 3 项 + 选题参谋卡片 1 项），后端 391 个（pytest，含文章生成 19 项 + 文体模板 14 项 + 平台与小红书模板 28 项 + 成稿评测 16 项 + 通识段豁免 4 项 + 账号档案 10 项 + 配图推荐 16 项 + 流式成稿 6 项 + 一键流水线 6 项 + 排版导出 9 项 + 语义检索 15 项 + RAG 评测基线 + 语料可见范围隔离 12 项 + Agent 成稿工具 18 项 + 跨轮续稿 4 项 + 选题参谋 4 项 + 草稿存储 6 项 + 反馈与最终版 16 项）；单测默认关闭本地 embedding、用假向量注入，不依赖模型下载；
- 运行时依赖只有 React 本体 + FastAPI（docx 解析用 `python-docx`，文件上传用 `python-multipart`，AI 问答用 `httpx` + `pydantic-settings`）。

## 7. 开发日志

- **11-11 规则引擎**：三份规范拆成 19 条规则；首跑即发现规范自身矛盾（QS 排名中英不一致、版本号并存）。原则：规则只报告冲突，权威值由传讯处确认。
- **11-11 技术选型**：定前后端分离方案（ADR-001）。
- **11-12 原型三轮**：v1 全页 mosaic 被判「AI 味太重」，v3 定型。
- **11-13 React 落地**：首页与校稿台从零实现，测试从 0 到 39。
- **11-18 后端**：后端语言定为 Python（ADR-002），FastAPI 封装引擎并锁基线。
- **11-20 梳理**：清理目录与文档。
- **11-20 任意稿件**：后端 finding 增加精确 `hit`，前端按 `hit` 动态标红；校稿台支持粘贴任意正文送审。
- **11-20 首页改版**：首页回归导航 + 主体 + 底部，去掉校验罗列；墨点改为「知识库的个人助手」入口；新增 `#/assistant` 界面壳（能力待接入）。3D 轮播按用户要求保留在 hero 右栏原位置。
- **11-21 助手接接口**：三项工具接本地 `/api/rules`、`/api/search`、`/api/review`，确定性路由、逐条给出处，不接大模型。Vercel 部署问题排查后按用户要求终止上线。
- **11-21 docx 闭环**：后端 `POST /api/review-file` 用 `python-docx` 提取段落/表格文本并复用同一套规则，返回命中与 Markdown 报告；前端加上传入口与下载按钮。真实浏览器端到端验证：17 项命中（错误 11 / 警告 6）、19 处标红、报告下载文件名正确。
- **11-21 接入 DeepSeek**：保留三个零幻觉工具，新增第四项「AI 问答」。后端 `api/deepseek.py` 用字符 2-gram + 关键词打分从规则与档案检索片段，拼 system prompt 后经 `httpx` 调 DeepSeek OpenAI 兼容接口；`POST /api/chat` 未配置密钥 503、上游失败 502。前端新增 `postChat`、`answerFromChat` 与生成标记，明确与确定性结论区分。用户填入密钥后完成真实模型端到端验证：回答正确引用 `[S1]`/`[S3]`/`[S4]`，返回 9 条来源；浏览器实测生成标记、来源列表与免责声明均正常，console 无报错。
- **11-23 转 Agent + 明确主线**：按用户澄清，项目主线是 RAG 知识库 + Agent 助手，不是文稿校订。把助手从「四工具手动切换」重构为 Agent：后端 `api/agent.py` 用 DeepSeek Function Calling 自选 `search_rules` / `search_archive` / `review_draft`，工具在后端确定性执行并回灌，循环上限 4 步；`POST /api/agent` 返回回答 + 工具轨迹。前端助手改为单输入框对话并展示执行轨迹与依据，删除旧的 `assistantTools.ts` 死代码。真实密钥端到端验证三个工具均能自动选中并正确作答。通用 UI 设计整理为根目录 `UI-DESIGN-PROMPT.md`（非 skill）。前端 68 项 / 后端 43 项测试全绿。
- **11-23 公众号语料入库**：按用户「把自有公众号往期推文当 RAG 语料」的诉求，新增 `campus-kb/tools/fetch_wechat.py`——从 `#js_content` 提取段落、剔除「点击蓝字关注」等模板噪音、图片转 `[图N]` 占位并落本地（公众号 CDN 有 referer 防盗链，直链外站必裂）、元数据记入 `corpus/wechat-sources.json`；输出格式对齐 `corpus/text/*.txt`，检索侧零改动。首篇实测即为长图型推文（29 张切片，HTML 只有 158 字），故新增 `tools/ocr.swift` 走 macOS Vision 做中文 OCR（零三方依赖、离线），并用 `--stitch` 按累积高度拼接后识别以缓解切片接缝缺字，该篇找回约 2000 字。顺带修掉三处 Agent 检索缺陷：命中行带 ±2 行上下文（否则模型看不到相邻的「地点/开放时间」，会误答「档案未记载」）、多词 AND 空结果降级单关键词重试（模型习惯堆同义词导致全空）、语料缓存加文件版本戳（抓完文章无需重启进程）。真实端到端：Agent 从该推文答出咨询地点「学生公寓4栋1楼·芦苇渡」、24 小时热线 400-098-2525、紧急 110/120。后端 61 项测试全绿。
- **11-24 全量采集**：解决「怎么把整个公众号都抓下来」——公众号没有公开列表 API，新增 `campus-kb/tools/collect_links.js`，在后台「已发表」页面用登录态直接调同源接口翻页，浏览器自动带 cookie（不把登录态交给任何外部程序），兼容 `appmsgpublish` / `appmsg` 两套接口、自动过滤已删文章与视频号链接，产出 `urls.txt` 后接 `fetch_wechat.py --urls` 批量入库。配套改动：`wechat-sources.json` 改为逐篇落盘（原先整批结束才写，几百篇中途中断会全部重抓）；新增 `--drop-images`（OCR 落盘后清图，长图型每篇约 20MB）；解析逻辑补 10 项 node 测试（`node --test tools/collect_links.test.js`），其中「空响应」用例发现并修掉了 `parseLegacy` 对 `null` 未做保护的崩溃。
- **11-24 推文入库 11 篇**：按用户分两批给出的 10 个链接抓取，语料库现有 11 篇推文（约 2.2 万字），检索扫描量 27 → 37 份。10 篇均为文字型（HTML 直取），只有「压力值」一篇是长图型需 OCR。过程中发现并修掉一处**跨文档污染**：长图末尾的「推荐阅读 / 点击关注」卡片会被 OCR 进正文，导致在 A 文里能搜到 B 文的标题（实测「品鉴岭南」在《压力值》一文 L96 命中，还带出 `and Nanotechnology` 重复串）。新增 `truncate_tail`：遇到文末卡片标记即截断，该篇 98 行 2023 字 → 91 行 1897 字，污染清零，补 6 项测试。真实 Agent 验证两问：QS 排名答出「亚洲第 4、香港第 2」并**主动说明档案主体是香港城市大学整体、未单独区分东莞校区**（未顺着提问编造）；1000 万捐赠答出捐赠方森拓建设集团·黎建波与用途「未来智能中心」。
- **11-24 推文累计 24 篇**：第三批 14 条链接（其中 1 条与上批重复，自动跳过）入库 13 篇，全部为文字型，1 分钟跑完、0 失败。语料库现 **24 篇推文 / 约 5 万字**，检索扫描量 37 → 50 份。质量体检 24 篇：模板噪音 0（唯一命中「扫描二维码」的是《硕士申请指南》正文里的申请步骤，属正文非残留）、无重复串、无过短文件。Agent 三问全部准确：到访官员答「陈国基、10 月 24 日」并主动标注**档案未写年份**；顶尖科学家答「年度榜 41 位 / 终身榜 29 位」区分口径；申请截止答出三轮日期与申请平台域名。
- **11-24 推文扩到 43 篇（第四批 19 条链接）**：用户直发 19 条链接，16 篇 HTML 直取入库，3 篇为长图型（正文仅 8～76 字）加 `--ocr` 后补入。语料库现 **43 篇推文 / 约 8.6 万字**，覆盖 2026-09-01 ~ 2026-11-23，检索扫描量 50 → 69 份（含 26 份 2021 档案），段落块 771 → 917，向量索引自动重建（首次 43s，之后 0.05s）。**补上的关键缺口**：上一轮真实成稿里「师资建设与科研支持的具体举措」出现「（素材不足，待补充）」，这次靠《2026年秋季战略研讨会》补上「有组织交叉科研、国际化科研平台建设、人才与成果双培育」等五抓手；致辞文体样本从 2021 奠基一批扩到含《2026年开学典礼》（段宝岩校长开学第一课，6807 字）。回归验证：师资与科研选题、开学典礼致辞两篇真实成稿 `grounded=True`、待补充 0、规范错 0。顺带把 `corpus/INDEX.md` 的推文清单改为由 `tools/corpus_index.py` 从元数据生成，不再手写。后端 158 项测试全绿。
- **11-24 推文扩到 67 篇（第五批 24 条链接）**：23 篇 HTML 直取、3 篇长图型（报到攻略、一图读懂招生政策、社团活动）走 OCR，其中 1 篇首次抓取超时，单独重试入库。语料库现 **67 篇推文 / 约 14.2 万字**，时间跨度往前推到 **2026-06-24**（覆盖招生季全链路：投档线公布 → 录取收官 → 志愿填报 → 入学须知 → 报到 → 开学典礼），检索扫描量 69 → 93 份，段落块 917 → **1144**，原图 1425 → 2331 张。**这次补上的是「可直发的信息型内容」**：新生报到时间地点（8/11–8/19 线上、8/20 与 8/23 现场、学术楼）、两版《入学须知》、一键读懂招生政策与亮点——上一轮成稿里最容易「素材不足」的操作性细节，现在能落到具体日期和地点。回归验证：《2026级本科新生报到与入学指引》真实成稿 `grounded=True`、8 处出处、待补充 0。同时修掉两处模型照抄素材导致的规范问题：素材只写「副校长李娟教授」「港澳台学生」，模型直接抄就踩 TITLE-001 / SOEV-003，两份系统提示补口径要求，并从 TITLE-001 规则的 `people/must_near` **动态生成「人物=规范职务」对照表**（规则改了提示自动跟着改），发前检查 error 1→0、warn 1→0。后端 158 → **162 项**测试全绿。图库仍是短板：可用图 692 张，索引只覆盖 177 张。
- **11-25 成稿改流式输出**：一次成稿要等十几秒、界面全程空转。新增 `POST /api/compose/stream`（SSE）：`_stream_model_raw` 逐行解析 DeepSeek 的 `data:` 帧，注释行/心跳行跳过不中断；**保留 JSON 模式**（结构化输出优先），代价是增量是 JSON 片段，于是前端写了 `readPartial()` 增量解析——只认已闭合的字符串字段，按 title→lead→sections 的出现顺序铺开，模型一句话没写完不会先吐半句再改。事件三件套 `meta`/`delta`/`done`，`done` 的结构与 `/api/compose` 完全一致；流被截断（解不出 sections）直接报错不发空稿。前端状态更新按 60ms 节流（模型一秒吐上百个碎片）。真实链路：0.75s `meta`、1.22s 首字、4.4s `done`，890 帧 / 2105 字符，4 节、`grounded=True`、配图 8 张。后端 175 → **181 项**、前端 85 → **93 项**。
- **11-25 排版导出：可直粘的 HTML**：产品此前只产出 Markdown，编辑还得在公众号后台手动排一遍，这是「能直发」的最后一公里。新增 `api/export_html.py`：结构化草稿 → 内联样式的 HTML 片段（公众号编辑器会剥掉 `<style>` 与 class，所以标签只用 `section/h1/h2/p`，版式全写在 `style=""` 里）。标题 22px 居中、导语灰字居中、小标题带 `#A6192E` 左侧竖线、正文 16px/1.9 两端对齐；`[A1]` 内部编号不渲染，「（素材不足，待补充）」整段跳过（整节都空时连小标题一起不出）；配图统一虚线占位框（图注 + 尺寸 + 「请替换为对应现场照片」）。前端加「复制排版」，用 `ClipboardItem` 同时写 `text/html` 与 `text/plain`，粘进编辑器即带版式。真实成稿：5986 字符 HTML、8 个占位框、11 段正文，`<img>` 与 `class=` 均 0 处。后端 166 → **175 项**、前端 83 → **85 项**。
- **11-25 配图全部改占位展示**：用户明确「以后只用占位图」。图卡不再渲染 `<img>`，改为灰底斜纹占位块（「配图占位」+ 原图尺寸），下面仍给图注、性质、来源与日期，点「取原图」才请求 `/api/figure/{id}`。图库匹配逻辑不动；导出 Markdown 去掉 `![](url)`，改写 `〔配图占位：图注〕　参考来源：《…》日期`——本地接口地址贴到公众号后台打不开。顺带消掉旧 id 404 破图问题，首屏也不再拉几十张几百 KB 原图（截图验证页面 `img` 元素为 0）。
- **11-25 图库重建：顺序 id 换内容哈希**：语料扩到 2331 张原图后，图库仍停在首批 24 篇的 177 张。直接重建会踩一个坑——`build_figure_index.py` 用 `f0001…` 顺序编号，文件夹按文章名排序，新文章插进中间会让后面所有 id 整体位移，`captions.raw.json` 里那批标注就错位到别的图上。改法是把 id 换成**内容哈希**（`f` + sha1 前 10 位），标注库 `captions.json` 以 id 为键，重建多少次都不变（实测连跑两次，672 个 id 顺序完全一致、标注零丢失）；老索引的 177 条标注用 `tools/migrate_captions.py` 按字节重算哈希一次性认领。同时把标注流程改成**增量式**：`make_contact_sheets.py` 只拼未标注的图（sheet 编号接着往下排、映射累加不覆盖），`apply_captions.py` 累加合并并清理失效 id。结果：**672 张全部标注完毕、397 张可推**（原 120 张），新增 495 张分了 18 批九宫格标完。真实成稿验证：《2026级本科新生报到与入学指引》配图从「3 张全弱命中」变「8 张全强命中」——报到段落推出「新生在报到现场排队交谈」「新生在报到台办理资格核验」，开学典礼段落推出「嘉宾在开学典礼上讲台致辞」，来源都是新入库推文。**副作用**：改造前存的草稿里旧 `f0001` 链接会 404，重新生成即可。后端 162 项测试全绿。
- **11-25 P3 一键成稿流水线**：此前写文章要手动串四步——生成 → 看校验 → 自己改 → 点导出，仍是「工具拼装」不是「Agent 助手」。新增 `api/pipeline.py` 编排 + `POST /api/pipeline/stream`（SSE），复用 `compose.py` 的确定性函数不重复实现：检索语料 → Agent 成稿（逐字 delta）→ 发前检查 → error 级命中时自动改稿一轮（最多一次避免烧 token）→ 排版导出。事件 `meta`（文体 + 计划步骤 + 素材数）→ `step` 与 `delta` 交错 → `done`（结果同 `/api/compose`，另带 pipeline 轨迹）。写文章页主按钮改为「一键成稿」（右侧实时四步轨迹、完成显示自动修订轮数），「生成文章」保留为手动接力改稿入口。自动修订范围只取 error 级命中转指令，warn/info 不误触发；`autoRevise=false` 可关。真实链路：首字节 0.009s、4 step + 1040 delta、成稿 8 段全有据、校验 0 命中、HTML 5934 字符带 8 占位框。后端 209 → **215 项**、前端 98 → **101 项**。
- **11-25 P2 公网 HTTPS 准备**：用户打算买服务器与域名（当前本机是电信家宽、无公网 IP，没法直接端口映射），先把生产 TLS 配置做好，等域名到手一条命令启用。新增 `docker-compose.prod.yml`（覆盖 8080 为 80/443，加 certbot 容器每 12h 续期）+ `deploy/nginx-tls.conf` / `nginx-bootstrap.conf` / `nginx-locations.conf`：证书未就绪时走 HTTP 引导模式保留 ACME 校验，申请后重启 web 自动切 HTTPS。`deploy/init-tls.sh` 负责域名/DNS 预检、webroot 申请（支持 `--staging`/`--force`）、切换。两个真实坑：① `add_header` 在 location 级不继承，`/index.html` 的 Cache-Control 把 server 级 HSTS 覆盖了 → 改成按模式模板渲染 `__HSTS__`；② 整站 Basic Auth 把 `/.well-known/acme-challenge/` 也挡成 401，Let's Encrypt 不带密码 → 该路径单独 `auth_basic off`。本地用自签证书在隔离项目名验证：HTTPS 200/HTTP 301/HSTS 存在/ACME 匿名 404/Basic Auth 401、Agent SSE 首字节 0.029s + 190 delta + done（HTTP/2 下无缓冲），引导模式同样通过；测试栈已清理，主 8080 服务未受影响。顺带把新加的 `/api/pipeline/*` 补进生成类接口限流。README 新增 4.4 节含服务器/域名选购（国内备案 vs 海外免备案）与完整启用步骤。

- **11-24 逐篇入库通道**：用户拿不到公众号后台登录态，只能一篇篇复制链接，原「先导 `urls.txt` 再批量抓」的路径走不通。抓取工具改为接受**任意粘贴文本**：全局扫描 `mp.weixin.qq.com/s` 链接，标题、分享卡片、粘连无分隔、带 `?scene=1#rd` 追踪参数的都能解析；短链归一成规范形态，同一篇从不同入口复制多次只抓一遍。新增 `--paste`（读 stdin）与 `corpus` 外的累积收件箱 `inbox.txt`（不带任何参数时默认读它，已 gitignore），攒几条抓一次、已入库自动跳过。过程中修掉一个真 bug：整体正则贪婪匹配会吞掉相邻链接的 `https`，实测 4 条粘连链接只抽到 2 条，改为前缀与正文分开扫描。后端测试 67 → **79 项**（新增 12 项链接抽取与来源汇总测试）。
- **11-24 定位再明确 + 文章生成（主线落地）**：用户再次明确整体定位是「RAG 知识库 + Agent 助手 → 生成可使用的微信公众号文章」，规范校验只是其中一个功能；据此把全项目定位表述（README 三份、前端文案、模块 docstring、Agent system prompt）统一改正。随后实现 P0 主线功能：新增 `api/compose.py` 三段流水线（确定性检索素材编号 → DeepSeek JSON 模式成稿 → 后端校验出处 + 发前规范检查），`POST /api/compose`；前端新增 `#/compose` 写文章页（选题输入、结构化草稿预览、引用标记、配图建议、事实依据、发前检查、复制/下载 Markdown），首页主 CTA 改为「开始写文章」。真实调用暴露一个误报——发前检查把 SUB-* 投稿格式规则套到公众号文章上，改用 `archive` 模式跳过（公众号非投稿件）。真实密钥端到端验证：产出标题/导语/3 节正文/3 条配图建议，`grounded=True`、发前检查 0 误报。后端 79 → **94 项**、前端 68 → **72 项**。

- **11-24 P0 落地：RAG 语义检索（混合召回）**：用户「做 p0」。新增 `api/rag.py`：语料按行聚合成 771 个段落块（带 file + start_line/end_line，空行弱边界、超长行滑窗切、相邻块重叠一行），稀疏路纯 Python BM25（中文字符 2-gram）、稠密路本地 ONNX `fastembed` + `BAAI/bge-small-zh-v1.5`（512 维，不调外部 embedding API、无需额外密钥），两路按 RRF 融合；向量索引按语料版本戳落盘 `corpus/.index/`（gitignore），新增文章自动重建。`GET /api/search` 加 `mode`（hybrid 默认 / keyword / semantic / strict 旧 AND 回归对照），Agent 的 `search_archive` 与 `compose` 素材检索同步切到混合召回，compose 改为整句入检、只在结果不足时补词。模型缺失 / 下载失败 / `CAMPUS_EMBEDDING=off` 时自动降级纯 BM25，功能永不挂；测试用假向量注入并默认关模型，不依赖 95MB 下载。过程中修掉一个真 bug：分块最小长度会丢掉短文件（语料最短 14 字），导致文章生成素材为空。真实端到端：换词提问「学生心理辅导应该去哪里预约」hybrid 前三条全是心理相关（top1 命中地点 + 24 小时热线），纯 keyword 第三条混入「巡检机器人」；`/api/compose` 用「学生心理健康支持服务」选题产出 3 段全带出处的正文（含地点、开放时间、热线），`grounded=True`。后端 94 → **109 项**（新增 15 项）全绿。

- **11-24 口径裁决落地**：用户明确「QS 52、20260618 为准，副本忽略」。此前规则只报冲突、把权威值留给传讯处确认；现新建 `campus-kb/authority.json` 作单一事实源（版本 20260618、取代 2026.05、忽略带 `(2)` 的副本、QS 2027 = 52，并以两篇官方推文为证），`checker.py` 增 `load_authority()` / `authority_brief()`，`h_rank_conflict` 升级为「偏离权威值即判错」（冲突与偏离合并为一条命中，坏样例 17 项基线不变）；`rank.json` 及其余 5 个规则文件出处统一到 20260618。口径经 `authority_brief()` 注入 Agent 系统提示与 `/api/compose` 素材上下文，避免生成文章沿用旧值。合规样例 `good-draft.md` 改为第 52 位；`bad-draft.md` 与前端演示稿里的「第63位 / 52rd」保留为**故意错误样例**（正是新规则要抓的偏离），演示报告重新生成。前端 `content.ts` / `cases.ts` / 测试夹具同步为已裁决表述，README 两份与 ADR 同步。

- **11-24 多轮修订 + 草稿留存**：补上「一次成稿改不到能发」这个最大断点。新增 `POST /api/compose/revise`——沿用上一版的 `sources` 素材编号，把当前 `article` 一起塞回给模型，只按指令改被点名的部分，其余逐字保留；服务端无状态，改完只重跑引用核对与发前检查。前端写文章页加「继续改」区（6 条快捷指令 + 自由输入）、版本切换条（最近 4 版，在历史版本上改会分叉）、草稿箱（`localStorage`，最多 5 篇，刷新不丢）。真实链路验证：成稿 → 标题改短 → 压缩第三部分，三次均 `200`、`grounded=True`、结构保持 4 节。过程中发现一个真实质量问题：模型把标题改短时会擅自用「港城大」简称，而规则库只对「港城莞」有 NAME-001 命中，对「港城大」不判——先在两份 system prompt 里明确「校名首次出现写全称、不要为标题简短改简称」，改后发前检查从 1 个 error 降到 0。规则库这处缺口留作后续（加规则需要权威依据，不擅自造）。后端 109 → **125 项**、前端 72 → **79 项**全绿，typecheck / eslint / prettier / vite build 均通过。

- **11-24 多文体模板（新闻 / 喜讯 / 致辞）**：把「一次成稿的起点质量」从通用骨架抬到按文体成型。新增 `api/styles.py`——三套模板各含标题规则、导语要求、结构骨架、语气、篇幅、避免项，**只约束结构不碰事实**（模板里不放任何具体数字与人名，避免与素材冲突）；结构均从本项目语料真实成稿提炼（合作大学联盟会议报道 / 41 位学者入选榜单喜讯 / 于吉红院士奠基致辞）。`auto` 按选题关键词路由（致辞类优先，其次喜讯类，其余落新闻），显式指定永远优先，未知值按 auto 处理不 422。文体块注入 compose 与 revise 两处 system prompt——改稿不带文体极易把致辞改成新闻腔。前端输入区加 4 个文体 chip（带 hover 说明），结果栏标出实际文体（auto 时显示「自动 · 新闻动态」），改稿沿用成稿文体。首轮真实生成暴露一个问题：模型会把结构项名称直接当小标题（「开场：代表致辞，点明意义」），加一句「heading 必须是文章自己的小标题、不要照抄结构项」后改善为「共启湾区教育新篇」「数字里的师资实力」。真实三文体验证：新闻 1160 字 / 喜讯 667 字 / 致辞 882 字，全部落在设计区间，`grounded=True`、发前检查 0 错。后端 125 → **139 项**（新增 14 项）、前端 79 → **81 项**。



| 现象 | 根因 | 处理 |
| --- | --- | --- |
| 整页白屏 | `opacity: 0` 写在默认样式，运行态 class 移除后元素落回透明 | 隐藏态只挂 `[data-run='true']` 下 |
| 入场动画全页失效 | CSS 挂 `.root[data-run]`，实际元素类名是 `.page` | 改成 `.page[data-run='true']` |
| 类名不生效 | TSX 用字面量 `"in"`，CSS Modules 会 hash | 一律 `s.in` |
| 测试多次命中元素 | 未开 `globals` 时 Testing Library 不自动 cleanup | `setup.ts` 加 `afterEach(cleanup)` |
| 小助手放大后几乎没变 | SVG `viewBox` 留白，放大的是透明区 | viewBox 裁到图形本身 |
| 悬停后轮播永久停住 | 移出只回正 3D 倾斜，没恢复定时器 | 移出解除暂停，假计时器测试锁住 |

## 8. 已知限制

- 只做**文本规则**：不判断事实真伪，不校验图片（仍需人工）；
- 中文分词靠正则，长句中的职务简称（如「段校长」）可能漏判，靠人名 + 窗口匹配兜底；
- docx 支持正文提取与报告导出，但不在原 `.docx` 上写真批注（只输出 Markdown 报告）；扫描件 PDF 仍需人工/OCR；
- Agent / AI 问答依赖 `DEEPSEEK_API_KEY`（本地 `campus-kb/.env`、Docker 部署时为根目录 `.env` 注入的环境变量，均已 gitignore）；模型只做意图判断与语言组织，回答不替代规则引擎的确定性校验，且受检索质量限制；
- 语义检索依赖本地 ONNX 模型（约 95MB，首次自动下载到本机缓存）；下载失败或设 `CAMPUS_EMBEDDING=off` 时自动降级纯 BM25，接口不会挂。向量索引是语料的派生物、未入库，可随时重建；尚未接入 reranker 重排序；
- 公众号抓取只处理**自有账号**；长图型推文靠 Vision OCR 提取，存在少量形近字与切片接缝处的缺字，适合做检索语料，不适合直接引用出版；
- `layout.json` 只是排版参数，尚未接入文档生成。

## 9. 下一步（主线：RAG 知识库 + Agent → 生成公众号文章）

1. **RAG 检索升级（✅ 已完成）**：段落分块（771 块，带起止行号）+ 本地 ONNX embedding + BM25 混合召回 + RRF 融合；语义召回经真实对比验证（换词提问「学生心理辅导去哪预约」命中「心理咨询预约信息卡」，纯关键词则混入无关档案）。下一步可做 reranker 重排序与分块质量抽样评估。
2. **文章生成质量提升**：现已能产出可溯源草稿（✅ 完成）；下一步做多稿对比、段落级改写、按公众号风格微调语气，并接入成稿后的一键复核闭环。
3. **公众号历史语料持续入库**：批量抓取往期推文，补齐选题、口径与活动记录，让 Agent 的答案与生成文章有更厚的依据；对 OCR 文本做抽样校对，重点看长图接缝处与形近字。
4. **Agent 能力扩展**：增加只读工具（如规则版本对比、跨档案时间线），引入对话记忆持久化；稿件规范校验作为生成后的质量关卡继续保留。
5. 投稿流程与版本管理（数据模型要点见 [ADR-001](campus-portal/docs/tech-selection.md) 第四节；投稿流程见第五节分期）；
6. 如需在原 docx 上写真批注或处理扫描件，再单独立项。

## 10. 说明

- 规则条目来自媒体传讯处规范手册，**原始手册文件未入库**；
- `campus-kb/samples/` 中稿件为自建测试文本，人物与事件均为虚构。
