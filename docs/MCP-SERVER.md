# MCP 工具服务（campus-kb）

把 Agent 工具与 skill 暴露成标准 MCP Server，外部 Claude Desktop / Claude Code / Cursor / WorkBuddy 等支持 MCP 的客户端无需本机 CLI 包装，直接调用知识库与写作能力。三个内容 skill 的工具由 `SKILL.md` 注册表动态注册（工具名取 frontmatter 的 `mcp_tool`，参数取自 handler 签名，执行提示词取正文 `## 执行指令`）。

## 启动

```bash
# stdio（默认，本地客户端推荐）
campus-kb/.venv/bin/python campus-kb/tools/mcp_server.py

# 等价写法（需在 campus-kb 目录下）
cd campus-kb && uv run python -m api.mcp_server

# 常驻 HTTP（streamable-http，默认只绑本机 8010）
campus-kb/.venv/bin/python campus-kb/tools/mcp_server.py --transport streamable-http --port 8010
```

> `streamable-http` 模式强制 API Key 鉴权与按主体限流（见下一节）；默认只绑 `127.0.0.1`，公网部署仍建议放在反向代理后。

依赖：`mcp>=2.4`（已写入 `campus-kb/pyproject.toml` 与 `uv.lock`）。模型配置沿用 `campus-kb/.env`，与 FastAPI 服务共用；`CAMPUS_AI_PROVIDER=mock` 可无密钥离线跑通全流程（只做演示，产出不是真稿）。

## 鉴权与限流（`api/mcp_guard.py`）

由 `MCPServer(middleware=[guard_middleware])` 在最外层拦截每个入站请求：

- **HTTP 鉴权**：请求头带 `X-API-Key: <key>` 或 `Authorization: Bearer <key>`。密钥来自
  `CAMPUS_MCP_API_KEY`（单客户端）或 `CAMPUS_MCP_API_KEYS=claude:key-a,cursor:key-b`（多客户端，按客户端分别限流）；
  未配置任何密钥时 HTTP 请求全部拒绝（fail closed），比较使用 `hmac.compare_digest`。鉴权失败返回 JSON-RPC 错误码 `-32001`。
- **stdio**：本机受信任通道（由客户端直接拉起进程），不要求 API Key，主体记为 `stdio`。
- **限流**：按调用主体统计 `tools/call`，滑动窗口默认 **60 次 / 60 秒**，用 `CAMPUS_MCP_RATE_LIMIT` 与 `CAMPUS_MCP_RATE_WINDOW` 调整；
  `initialize` / `tools/list` 等发现请求不占额度。超限返回 JSON-RPC 错误码 `-32029`，并提示剩余等待秒数。

```bash
# 启动带鉴权的 HTTP 服务
CAMPUS_MCP_API_KEYS="claude:sk-key-a,cursor:sk-key-b" \
  campus-kb/.venv/bin/python campus-kb/tools/mcp_server.py --transport streamable-http --port 8010
```

## 风险分级与授权（`api/tool_risk.py`，T1.1）

工具按副作用分成三级，随 `tools/list` 返回（`_meta.risk` + 标准 `ToolAnnotations`）：

| 级别 | 含义 | 当前工具 |
|---|---|---|
| `read` | 只读查询/校验，无副作用 | `search_rules`、`search_archive`、`compare_rule_versions`、`archive_timeline`、`topic_ideas`、`review_draft`、`recommend_figures`、`list_skills`、`get_job`、`list_kb_docs`、`read_kb_doc`、`list_kb_snapshots` |
| `write` | 生成草稿、写文件、提交/重试任务、维护知识库 | `draft_article`、`submit_article_job`、`submit_skill_job`、`retry_job`、`content_plan`、`news_release`、`principal_speech`、`save_kb_doc`、`rebuild_kb_index`、`create_kb_snapshot`（技能默认 write，可在 `SKILL.md` frontmatter 用 `risk:` 声明；未登记工具按 `destructive` 兜底） |
| `destructive` | 删除/覆盖等不可逆操作（需管理员人工审批，见下节） | `delete_kb_doc`、`rollback_kb_snapshot` |

角色可调集合（与 Web 端同一套角色名，MCP 主体到角色的映射见下）：

| 角色 | 可调风险级别 |
|---|---|
| `viewer` | `read` |
| `editor` | `read` + `write` |
| `admin` | `read` + `write` + `destructive` |

- **主体角色**：`stdio` 本机通道固定 `admin`；HTTP API Key 主体用 `CAMPUS_MCP_KEY_ROLES=claude:viewer,cursor:admin` 配置（`name:role`，逗号分隔）；未列出的 Key 默认 `editor`（兼容旧配置）；写了非法角色按 `viewer`。一个主体只能配一个角色，需要多角色时配多个 Key。
- **显式确认**：`write` / `destructive` 工具的参数签名多一个 `confirm: bool = False`，调用时必须显式传 `confirm: true`（严格布尔真）才执行；只读工具没有这个参数。
- **未授权 / 未确认**：中间件直接返回 `CallToolResult`（`isError=true`），正文是结构化 JSON，不会进入工具函数：

```json
{
  "ok": false,
  "error": {
    "code": "forbidden",
    "message": "角色 viewer 无权调用 write 级工具 draft_article（需要角色：admin/editor）",
    "tool": "draft_article",
    "risk": "write",
    "role": "viewer",
    "required_roles": ["admin", "editor"]
  }
}
```

缺少确认标记时 `code` 为 `confirmation_required`，并带 `confirm_required: true`。`tools/list` 也按调用主体角色过滤，只返回该角色有权调用的工具。

## 人工审批（`api/approvals.py`，T1.3）

`destructive` 级工具（含未登记工具按 fail-closed 兜底）通过角色授权与 `confirm=true` 确认后，还要经过人工审批闸门；审批记录写入关系库 `audit` 表：

| `audit.action` | 含义 |
|---|---|
| `tool.approval` | 审批单本体（`id = ap-*`，`status` 为状态，`actor` 为调用主体，`target_id` 为工具名，`detail` 保存参数摘要/摘要值/有效期/审批人/时间） |
| `tool.approval.decision` | 管理员审批动作（`actor` 为管理员邮箱，`target_id` 为审批单 id，`status = approved / rejected`） |
| `tool.approval.consumed` | 审批通过后的执行消费（`actor` 为调用主体，`status = consumed`） |

状态机：

```
pending ──approve──▶ approved ──consume──▶ consumed
   │
   ├────reject─────▶ rejected
   └────过期────────▶ expired
```

- **发起**：调用 destructive 工具并带 `confirm=true`、未带审批单 → 不执行工具，返回 `approval_required`，`error` 里带 `approval_id`、`status: "pending"`、`expires_at`；同主体同工具同参数重复调用复用同一张 pending 审批单。
- **审批**（仅 `admin` 登录用户，Web 端同源接口）：
  - `GET /api/admin/approvals?status=pending&limit=50` 列表（可按状态过滤，最近优先）
  - `POST /api/admin/approvals/{approval_id}/approve`（可选 JSON `{"reason": "..."}`）→ `approved`
  - `POST /api/admin/approvals/{approval_id}/reject` → `rejected`
  - 重复审批/驳回、审批已过期返回 409；审批单不存在 404；非管理员 403、未登录 401。
- **执行**：审批通过后，原调用主体以**同一工具、同一参数**重新调用（可带 `{"confirm": true}` 直接重放，或显式加 `"approval_id": "ap-..."`）才执行**一次**，审批单随即变为 `consumed`；之后再次调用会重新生成 pending 审批单。参数/工具/主体任一不一致返回 `approval_mismatch`，不会执行。
- **绑定与有效期**：审批绑定 `principal + tool + argsDigest`（`confirm` / `approval_id` 不参与摘要）；默认 30 分钟过期，可用 `CAMPUS_MCP_APPROVAL_TTL`（秒）调整；过期/已用/被驳回分别返回 `approval_expired` / `approval_used` / `approval_rejected`，均不进入工具函数。
- **参数脱敏**：`detail.argsSummary` 对 `secret` / `token` / `password` / `api_key` 等敏感键打码 `***`，长字符串截断到 200 字符，不落密钥原文（脱敏工具由 `api/audit.py` 提供）。
- **工具签名**：destructive 级 skill 自动暴露 `approval_id: str = ""` 参数（与 `confirm` 一样在分发前弹出）；新增 destructive 级基础工具时需在签名里同时声明 `confirm: bool = False` 与 `approval_id: str = ""`。

待审批时的结构化返回示例：

```json
{
  "ok": false,
  "error": {
    "code": "approval_required",
    "message": "destructive 级工具 delete_archive 需要人工审批（审批单 ap-1a2b3c4d5e6f7a8b9c0d，等待管理员审批）",
    "tool": "delete_archive",
    "risk": "destructive",
    "role": "admin",
    "approval_id": "ap-1a2b3c4d5e6f7a8b9c0d",
    "status": "pending",
    "expires_at": "2026-12-29T13:30:00+00:00"
  }
}
```

## 调用审计（`api/audit.py`，T1.2）

每次 `tools/call` 无论成功、工具报错、异常还是被限流 / 权限 / 确认拦截，都会往 `audit` 表写一条 `action = tool.call` 的记录：

- 调用者：`actor` 为调用主体（HTTP API Key 名 / stdio），`detail.role` 为当时角色，`detail.transport` 为 `http` / `stdio`；
- 工具：`target_id` 为工具名，`risk` 为风险级；
- 结果：`status` 取 `ok`（正常返回）/ `error`（工具返回错误或抛异常）/ `denied`（被拦截），`detail.code` / `detail.message` 为拒绝或错误原因（如 `forbidden`、`confirmation_required`、`rate_limited`、`exception`）；
- 参数：`detail.argsDigest` 为规范化参数摘要（SHA-256，剔除 confirm / approval_id），`detail.argsSummary` 为脱敏摘要（`secret` / `token` / `password` / `api_key` / `authorization` / `cookie` 等键打码为 `***`，长字符串截断）；
- 耗时：`detail.durationMs` 为本次调用处理耗时（毫秒）。

审计写入失败只记日志，不阻断工具调用。管理员查询接口（仅 admin，401/403）：

```http
GET /api/admin/audit?action=tool.call&status=denied&risk=write&actor=claude&tool=draft_article&limit=50&offset=0
```

返回 `{ "total": 12, "items": [{ "id": "ev-...", "at": "...", "actor": "claude", "action": "tool.call", "targetType": "tool", "targetId": "draft_article", "risk": "write", "status": "denied", "detail": { "role": "viewer", "argsDigest": "...", "argsSummary": { ... }, "durationMs": 2, "code": "forbidden", "message": "..." } }] }`。

Web 端入口：管理员登录后侧栏出现「审计管理」（`#/audit`），包含「调用审计」列表（过滤 / 分页 / 脱敏摘要 / 耗时）与「人工审批」tab（待审批单的通过 / 驳回，即 T1.3 的 Web 审批入口）；非管理员访问接口返回 403，页面显示「需要管理员权限」。

## 客户端配置

### Claude / Cursor / WorkBuddy 通用 JSON（stdio）

```json
{
  "mcpServers": {
    "campus-kb": {
      "command": "/Users/jojo/WorkBuddy/2026-11-11-21-03-47/campus-kb/.venv/bin/python",
      "args": ["/Users/jojo/WorkBuddy/2026-11-11-21-03-47/campus-kb/tools/mcp_server.py"],
      "env": { "CAMPUS_EMBEDDING": "off" }
    }
  }
}
```

启动脚本自行定位项目根，不依赖当前工作目录。

### Claude Code 命令行

```bash
claude mcp add campus-kb -- /Users/jojo/WorkBuddy/2026-11-11-21-03-47/campus-kb/.venv/bin/python \
  /Users/jojo/WorkBuddy/2026-11-11-21-03-47/campus-kb/tools/mcp_server.py
```

### 远程 HTTP（可选）

```json
{
  "mcpServers": {
    "campus-kb": {
      "url": "http://127.0.0.1:8010/mcp",
      "headers": {
        "X-API-Key": "sk-your-mcp-key"
      }
    }
  }
}
```

> 服务端需配置同名密钥（`CAMPUS_MCP_API_KEY` 或 `CAMPUS_MCP_API_KEYS` 里的某一项）；否则 HTTP 请求会被拒绝。

## 工具清单

| 工具 | 作用 | 是否需要模型 |
|---|---|---|
| `search_rules(keyword)` | 规范规则关键词检索（标点、校名、序数、标题等） | 否 |
| `search_archive(query)` | 本校档案 + 往期推文混合检索（词面 + 语义） | 否 |
| `compare_rule_versions(topic="")` | 规范现行版 vs 旧版/废止口径对比 | 否 |
| `archive_timeline(topic)` | 按主题把档案按日期排成时间线 | 否 |
| `topic_ideas(month="", topic="")` | 按月份/主题列往期推文，给可续写选题 | 否 |
| `review_draft(content)` | 确定性规则引擎校验稿件 | 否 |
| `draft_article(topic, platform, style)` | 成稿：检索素材 → 生成 → 引用核对 → 规范检查 → 配图 | 是 |
| `recommend_figures(markdown)` | 给正文每一节匹配往期配图占位与图注 | 否 |
| `list_skills()` | 列出注册表里的 skill 元数据（名称、版本、启用状态、对应 MCP 工具） | 否 |
| `content_plan(node, period, platform, count, focus)` | 内容策划：节点选题清单（注入节点卡 + 标题卡） | 是 |
| `news_release(who, what, when, where, result, background, requirements)` | 新闻稿：要素成稿 + 发前检查 | 是 |
| `principal_speech(occasion, event, speaker, ...)` | 校长致辞：按活动内容写致辞 | 是 |
| `submit_article_job(topics, platform, style, auto_revise, word_limit, idempotency_key)` | 提交异步批量成稿任务，立即返回 jobId | 否（后台执行时） |
| `submit_skill_job(skill, params, idempotency_key)` | 提交异步 skill 任务（内容策划/新闻稿/致辞），立即返回 jobId | 否（后台执行时） |
| `get_job(job_id)` | 查询任务进度与结果（JSON），完成后含草稿路径/正文或成稿摘要 | 否 |
| `retry_job(job_id)` | 失败/死信条目重排重跑；中断任务（停在 running）恢复续跑 | 否 |
| `list_kb_docs(scope)` | 列出知识库文档（`public` 默认 / `internal` / `all`） | 否 |
| `read_kb_doc(name)` | 读取文档正文与元信息（行数、字节、scope） | 否 |
| `save_kb_doc(name, content)` | 新建或覆盖文档（write，需 `confirm=true`），写后清缓存立即生效 | 否 |
| `delete_kb_doc(name)` | 删除文档（destructive，需 `confirm=true` + 人工审批） | 否 |
| `rebuild_kb_index(warm_vectors)` | 清空旧向量并全量重建索引，返回文档/分块统计 | 否 |
| `list_kb_snapshots()` | 列出知识库快照（id、时间、备注、文件数、大小） | 否 |
| `create_kb_snapshot(label)` | 生成知识库快照 zip（write，需 `confirm=true`） | 否 |
| `rollback_kb_snapshot(snapshot_id)` | 回滚到指定快照（destructive，需 `confirm=true` + 人工审批） | 否 |

说明：
- 生成类工具（`draft_article` / 三个 skill）返回内容含标题、模式、发前检查、草稿文件路径与 Markdown 正文；草稿同时落盘到 `campus-kb/data/skill-drafts/`（本地，不入库）。
- `draft_article`、`recommend_figures`、`principal_speech` 等不跨调用保留状态；改稿请重新调用 `draft_article` 或在对话里让模型基于返回的 Markdown 调整。
- 三个 skill 与 CLI（`tools/skill_cli.py`）、FastAPI（`/api/skills/run`）共用 `api/skills.py` 实现，不会出现两套行为。
- 知识库运维工具与 `api/kb.py` 共用实现：增删改 / 重建索引 / 快照回滚都会清检索缓存，并把操作耗时、状态、结果写入 `jobs` 表（`kind=kb`）；这类记录只供查询，不支持 `retry_job` 重试。管理端对应接口为 `/api/admin/kb/*`（仅 admin）。
- 三个 skill 工具由 `api/skill_registry.py` 扫描 `SKILL.md` 后动态注册：新增一个 skill 目录并重启即多一个 MCP 工具；把 `enabled` 改为 `false` 对应工具会被摘掉（`sync_skill_tools()`）。工具的系统提示词来自 `SKILL.md` 的 `## 执行指令`，改该段即可生效，不用改代码。

## 异步任务（复用 `api/jobs.py`）

长任务（批量成稿 / 三个 skill）可走异步任务，避免客户端同步等待模型生成：

1. `submit_article_job` 或 `submit_skill_job` 立即返回 `{id, status: "pending", replayed, items}`；
   后台在 MCP 服务进程内用 `asyncio` 任务执行 `jobs.run_job`。
2. 客户端用 `get_job(job_id)` 轮询，`status` 为 `done` 时 skill 任务在 `items[0].result` 返回完整结果
   （含 `markdown` / `draftPath`），成稿任务返回 `items[].title/counts/runId/draftId`。
3. 复用现有任务治理：`idempotency_key` 幂等键（重复提交返回原任务 `replayed=true`，同键不同参数报错）、
   失败指数退避重试（默认 3 次，封顶 8s）、重试耗尽进死信（`status="dead"`）、`retry_job` 重放死信，
   以及进程中断后对 `running/pending` 条目的恢复（`jobs.resume_job`）。
4. 任务落盘 `data/jobs/<jobId>.json`，与 FastAPI `/api/jobs*` 共用同一套记录，网页端也能看到 MCP 提交的任务。
5. `submit_skill_job` 的 `skill` 可用 `SKILL.md` 的 name（`campus-content-plan`）或 `mcp_tool`（`content_plan`）；
   入队前即校验 skill 存在/启用/必填参数，参数不合法直接报错返回，不入队。

## 与现有入口的关系

| 入口 | 说明 |
|---|---|
| `POST /api/agent`、`/api/agent/stream` | 站内「资料库查询」助手使用，同一批 Agent 工具 |
| `GET /api/skills`、`POST /api/skills/run` | 站内「策划工具」页使用（按 skill 名经注册表分发；旧 `/api/skills/{plan,news,speech}` 保留兼容） |
| `tools/skill_cli.py` | 给老师的 skill 安装包调用（含参考卡与语料，进程内跑） |
| `api/mcp_server.py` | 本文件，给外部 MCP 客户端调用 |

## 测试

```bash
cd campus-kb
CAMPUS_EMBEDDING=off .venv/bin/python -m pytest -q tests/test_mcp_server.py tests/test_mcp_guard.py tests/test_tool_risk.py tests/test_approvals.py tests/test_audit.py tests/test_jobs.py
```

覆盖：工具清单（24 个：21 个内置工具含 4 个异步任务 + 8 个知识库运维 + 3 个动态 skill）、规范检索、稿件校验、mock 下的成稿/配图/三个 skill、`list_skills`、注册表同步（禁用摘除 / 新增注册 / 动态调用）、缺密钥报错、真实 stdio 子进程握手（initialize → list_tools → call_tool）；
鉴权与限流（多 key 解析、Header/Bearer、未配置拒绝、滑动窗口超限、主体隔离、发现请求不占额度）；
异步任务（skill 入队校验/参数清洗/幂等重放/后台执行/轮询取结果/死信重排/中断恢复、成稿任务失败进死信再重试成功）；
风险分级与授权（清单元数据、未知工具兜底、角色矩阵、主体映射、confirm 校验、tools/list 过滤）；
人工审批（destructive 审批状态机与一次性消费、管理接口）、调用审计（成功/报错/拒绝全路径落库、脱敏不落密钥、管理接口权限与过滤分页）；
知识库在线运维（`tests/test_kb.py`：文档增删改后检索可见性、内部档案隔离、索引重建、操作记录与中断恢复、快照/回滚与损坏校验、管理接口全流程、MCP 写/删除工具经确认与审批后执行）。
