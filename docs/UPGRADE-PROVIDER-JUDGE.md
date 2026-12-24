# 模型 Provider 抽象与成稿评审（LLM-as-Judge）

对应「从 mind-py 借鉴的第一批」：先补两项地基——一个让全链路能离线跑的 provider 抽象，
一个让「生成质量」可量化的评审套件。两项都不改变成稿业务逻辑，只在模型调用层与评测层加能力。

---

## 一、Provider 抽象 + Mock

### 改了什么

- `api/deepseek.py`：
  - `Settings` 增加 `ai_provider`（env `CAMPUS_AI_PROVIDER`，默认 `deepseek`）以及
    `OPENAI_*`、`OLLAMA_*`、`JUDGE_*` 配置；
  - 新增 `configured` / `model` / `provider` 属性：mock 与 ollama 不需要密钥；
  - 新增统一调用 `chat()`（非流式，返回 `{"content", "tool_calls"}`）与
    `stream_chat()`（逐片产出 OpenAI 风格 delta），SSE 解析、错误包装、provider 选择都在这一层；
  - `ask()` 改为走 `chat()`，不再自己拼 HTTP。
- 原先散在 4 个模块里的 8 处 HTTP 调用点（`compose` 的 JSON/文本/流式/大纲生成/大纲修改、
  `agent` 的非流式/流式、`deepseek.ask`）全部改为调用 `deepseek.chat` / `stream_chat`。
  - 各调用点保留原有的 `client` 注入参数与 `error_label` 文案，既有 547 条测试无需改动即通过。
- `api/mock_llm.py`（新增）：离线占位实现，按提示词结构判定场景：
  - 成稿（公众号 / 小红书）：从【素材库】行里摘真实片段并带上对应 `A#` 引用；
  - 大纲生成 / 完成、单节重写、按指令改稿（原样返回草稿）；
  - 内容策划（Markdown 选题清单，按请求条数输出）；
  - 终审评审（固定 4 分 JSON，`reason` 标明离线演示）；
  - 资料库问答 / Agent（回答带「离线演示」字样，Agent 不发起工具调用）。
- 结果里的 `model` 字段改为当前 provider 的真实模型名（mock 时为 `"mock"`）。

### Provider 一览

| `CAMPUS_AI_PROVIDER` | 读取的配置 | 需要密钥 | 接口地址 |
|---|---|---|---|
| `deepseek`（默认） | `DEEPSEEK_API_KEY` / `DEEPSEEK_MODEL` / `DEEPSEEK_BASE_URL` | 是 | `<base>/chat/completions` |
| `openai` | `OPENAI_API_KEY` / `OPENAI_MODEL` / `OPENAI_BASE_URL` | 是 | `<base>/chat/completions` |
| `ollama` | `OLLAMA_BASE_URL` / `OLLAMA_MODEL` | 否 | `<base>/v1/chat/completions` |
| `mock` | 无 | 否 | 不联网 |

### 用法

```bash
# 离线跑通成稿 / Agent / 三个 skill（不填密钥）
cd campus-kb
CAMPUS_AI_PROVIDER=mock CAMPUS_EMBEDDING=off .venv/bin/python -m uvicorn api.main:app --port 8000
CAMPUS_AI_PROVIDER=mock CAMPUS_EMBEDDING=off .venv/bin/python tools/skill_cli.py plan --node 开学 --count 3
```

说明：mock 只保证「结构与口径可跑通」，不代表模型写作质量；正文在无素材时使用泛化段落，
有素材时摘录素材原句并带引用编号。不要把 mock 产物当真实稿件发布。

---

## 二、成稿评审（LLM-as-Judge）

### 做了什么

- `evals/judge_eval.py`（新增）：
  - 五个维度 1–5 分：**事实有据**（0.30）、**口径合规**（0.25）、**结构完整**（0.15）、
    **可读性**（0.15）、**语气得体**（0.15）；
  - 加权总分 ≥ 3.5 且无 `criticalFailure` 且单维度不低于 2 分才算通过；
  - 严格解析：缺维度、分数越界、非数字直接报错，不替评审模型补默认分；
  - 评审输入包含成稿 Markdown、素材与引用（限 12 条 × 240 字）、发前检查的 error 项；
  - 评审模型可独立配置：`JUDGE_API_KEY` / `JUDGE_MODEL` / `JUDGE_BASE_URL`，
    三项都留空沿用当前生成模型；只填 `JUDGE_MODEL` 时沿用生成模型的密钥与地址。
- `evals/runner.py`：新增 `judge` 套件（与 `compose` / `rag` 并列），
  `--only judge` 每条用例成稿一次并评审一次；报告里新增 `overall.judgePassRate` 并纳入
  `--fail-under` 阈值判断。默认 `python -m evals.runner` 仍只跑 compose + rag，
  评审需显式 `--only judge`——它会重新成稿一遍，避免默认跑出双倍生成成本。

### 用法

```bash
cd campus-kb
python -m evals.runner --only judge              # 表格式逐条结果 + 汇总
python -m evals.runner --only judge --json       # 机器可读（含每条的 markdown 与理由）
python -m evals.runner --only judge --fail-under 0.8
CAMPUS_AI_PROVIDER=mock python -m evals.runner --only judge   # 离线演示整条流程
```

报告落 `campus-kb/data/eval-reports/<时间戳>.json`（`data/` 已在 `.gitignore`）。

### 测试与覆盖

- `tests/test_llm_provider.py`（23 条）：provider 选择与密钥判断、三种真实 provider 的
  URL/鉴权/模型路由、tools 透传、mock 不触网、mock 各场景输出结构、mock 下成稿/流式/Agent/问答
  全链路、非 mock 仍走注入的 fake client。
- `tests/test_judge_eval.py`（22 条）：加权与通过规则（含单维度否决、硬伤否决）、
  解析严格性、评审模型配置回退、评审输入裁剪、评审请求 JSON 模式、汇总统计、
  runner 分发/汇总/阈值/打印、mock provider 离线跑通评审、fake client 验证评审拿到真实成稿。
