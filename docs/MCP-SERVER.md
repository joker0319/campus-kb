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
| `read` | 只读查询/校验，无副作用 | `search_rules`、`search_archive`、`compare_rule_versions`、`archive_timeline`、`topic_ideas`、`review_draft`、`recommend_figures`、`list_skills`、`get_job` |
| `write` | 生成草稿、写文件、提交/重试任务 | `draft_article`、`submit_article_job`、`submit_skill_job`、`retry_job`、`content_plan`、`news_release`、`principal_speech`（技能默认 write，可在 `SKILL.md` frontmatter 用 `risk:` 声明；未登记工具按 `destructive` 兜底） |
| `destructive` | 删除/覆盖等不可逆操作 | 无（预留：后续知识库删除等操作按此级别登记） |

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

Web 端入口：管理员登录后侧栏出现「审计管理」（`#/audit`），展示「调用审计」列表（过滤 / 分页 / 脱敏摘要 / 耗时）；非管理员访问接口返回 403，页面显示「需要管理员权限」。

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

说明：
- 生成类工具（`draft_article` / 三个 skill）返回内容含标题、模式、发前检查、草稿文件路径与 Markdown 正文；草稿同时落盘到 `campus-kb/data/skill-drafts/`（本地，不入库）。
- `draft_article`、`recommend_figures`、`principal_speech` 等不跨调用保留状态；改稿请重新调用 `draft_article` 或在对话里让模型基于返回的 Markdown 调整。
- 三个 skill 与 CLI（`tools/skill_cli.py`）、FastAPI（`/api/skills/run`）共用 `api/skills.py` 实现，不会出现两套行为。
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
CAMPUS_EMBEDDING=off .venv/bin/python -m pytest -q tests/test_mcp_server.py tests/test_mcp_guard.py tests/test_tool_risk.py tests/test_audit.py tests/test_jobs.py
```

覆盖：工具清单（16 个：13 个内置工具含 4 个异步任务 + 3 个动态 skill）、规范检索、稿件校验、mock 下的成稿/配图/三个 skill、`list_skills`、注册表同步（禁用摘除 / 新增注册 / 动态调用）、缺密钥报错、真实 stdio 子进程握手（initialize → list_tools → call_tool）；
鉴权与限流（多 key 解析、Header/Bearer、未配置拒绝、滑动窗口超限、主体隔离、发现请求不占额度）；
异步任务（skill 入队校验/参数清洗/幂等重放/后台执行/轮询取结果/死信重排/中断恢复、成稿任务失败进死信再重试成功）；
风险分级与授权（清单元数据、未知工具兜底、角色矩阵、主体映射、confirm 校验、tools/list 过滤）；
调用审计（成功/报错/拒绝全路径落库、脱敏不落密钥、管理接口权限与过滤分页）。
