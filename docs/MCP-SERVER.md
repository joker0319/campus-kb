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

> `streamable-http` 模式没有内置鉴权，只应监听 `127.0.0.1` 或放在有鉴权的反向代理后，不要直接暴露公网。

依赖：`mcp>=2.4`（已写入 `campus-kb/pyproject.toml` 与 `uv.lock`）。模型配置沿用 `campus-kb/.env`，与 FastAPI 服务共用；`CAMPUS_AI_PROVIDER=mock` 可无密钥离线跑通全流程（只做演示，产出不是真稿）。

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
      "url": "http://127.0.0.1:8010/mcp"
    }
  }
}
```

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

说明：
- 生成类工具（`draft_article` / 三个 skill）返回内容含标题、模式、发前检查、草稿文件路径与 Markdown 正文；草稿同时落盘到 `campus-kb/data/skill-drafts/`（本地，不入库）。
- `draft_article`、`recommend_figures`、`principal_speech` 等不跨调用保留状态；改稿请重新调用 `draft_article` 或在对话里让模型基于返回的 Markdown 调整。
- 三个 skill 与 CLI（`tools/skill_cli.py`）、FastAPI（`/api/skills/run`）共用 `api/skills.py` 实现，不会出现两套行为。
- 三个 skill 工具由 `api/skill_registry.py` 扫描 `SKILL.md` 后动态注册：新增一个 skill 目录并重启即多一个 MCP 工具；把 `enabled` 改为 `false` 对应工具会被摘掉（`sync_skill_tools()`）。工具的系统提示词来自 `SKILL.md` 的 `## 执行指令`，改该段即可生效，不用改代码。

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
CAMPUS_EMBEDDING=off .venv/bin/python -m pytest -q tests/test_mcp_server.py
```

覆盖：工具清单、规范检索、稿件校验、mock 下的成稿/配图/三个 skill、`list_skills`、注册表同步（禁用摘除 / 新增注册 / 动态调用）、缺密钥报错、真实 stdio 子进程握手（initialize → list_tools → call_tool）。
