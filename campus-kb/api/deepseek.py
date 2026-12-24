"""模型连接层：统一的 provider 配置与对话调用（非流式 / 流式）。

本模块有三块职责：
1. 配置（Settings）：一个 provider 选择（deepseek / openai / ollama / mock）加各自的连接信息；
   评审（LLM-as-Judge）可用 JUDGE_* 单独指定模型，留空沿用生成模型。
2. 调用（chat / stream_chat）：把 OpenAI 兼容协议的统一收口，返回 message / delta；
   各业务模块只管拼提示词与解析结果，不再各自拼 HTTP 请求。
3. 资料库问答（ask / build_context）：把知识库片段作为上下文交给模型做解读与自由问答。

红线：确定性校验仍由 checker.py 负责。本模块不判断稿件是否合规。
mock provider 不联网、不读密钥，按提示词结构产出可跑通链路的占位内容（见 api/mock_llm.py）。

配置见 campus-kb/.env.example。
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import mock_llm, search as corpus_search

KB = Path(__file__).resolve().parent.parent

SYSTEM_PROMPT = """你是香港城市大学（东莞）媒体传讯处知识库的助手。
只依据下面【知识库片段】回答用户问题，并在引用处标注片段编号，如 [S1]、[A1]。

- 片段没有依据时，明确说「知识库中没有找到足够依据」，不要凭常识猜测或编造。
- 涉及稿件是否符合规范的问题，以规则引擎的确定性校验为准，不要把你的判断说成规则结论。
- 回答用简洁中文，不要输出与问题无关的内容。

【知识库片段】
{context}
"""


class DeepSeekNotConfigured(RuntimeError):
    """未配置密钥：可明确提示用户，不是服务故障。"""


class DeepSeekUnavailable(RuntimeError):
    """模型调用失败：网络、鉴权或上游错误。"""


# 支持的模型来源：
# - deepseek：默认，DeepSeek 官方接口（DEEPSEEK_API_KEY / DEEPSEEK_MODEL / DEEPSEEK_BASE_URL）
# - openai：任意 OpenAI 兼容服务（OPENAI_API_KEY / OPENAI_MODEL / OPENAI_BASE_URL）
# - ollama：本机 Ollama（OLLAMA_BASE_URL / OLLAMA_MODEL），无需密钥
# - mock：离线演示（api/mock_llm.py），不联网、不读密钥
PROVIDERS = ("deepseek", "openai", "ollama", "mock")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(KB / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    deepseek_api_key: str = Field(default="", description="DeepSeek API Key")
    deepseek_model: str = Field(default="deepseek-chat")
    deepseek_base_url: str = Field(default="https://api.deepseek.com")

    ai_provider: str = Field(
        default="deepseek",
        validation_alias=AliasChoices("CAMPUS_AI_PROVIDER", "AI_PROVIDER", "ai_provider"),
        description="模型来源：deepseek / openai / ollama / mock",
    )
    openai_api_key: str = Field(default="", validation_alias=AliasChoices("OPENAI_API_KEY", "CAMPUS_OPENAI_API_KEY"))
    openai_model: str = Field(default="gpt-4o-mini", validation_alias=AliasChoices("OPENAI_MODEL", "CAMPUS_OPENAI_MODEL"))
    openai_base_url: str = Field(
        default="https://api.openai.com/v1",
        validation_alias=AliasChoices("OPENAI_BASE_URL", "CAMPUS_OPENAI_BASE_URL"),
    )
    ollama_base_url: str = Field(
        default="http://127.0.0.1:11434",
        validation_alias=AliasChoices("OLLAMA_BASE_URL", "CAMPUS_OLLAMA_BASE_URL"),
    )
    ollama_model: str = Field(default="qwen2.5:7b", validation_alias=AliasChoices("OLLAMA_MODEL", "CAMPUS_OLLAMA_MODEL"))

    # 评审模型（LLM-as-Judge）：留空则沿用当前生成模型的连接与密钥
    judge_api_key: str = Field(default="", validation_alias=AliasChoices("JUDGE_API_KEY", "CAMPUS_JUDGE_API_KEY"))
    judge_model: str = Field(default="", validation_alias=AliasChoices("JUDGE_MODEL", "CAMPUS_JUDGE_MODEL"))
    judge_base_url: str = Field(default="", validation_alias=AliasChoices("JUDGE_BASE_URL", "CAMPUS_JUDGE_BASE_URL"))

    @property
    def provider(self) -> str:
        """归一后的 provider 名；未知值原样返回，由 configured / _connection 报错。"""
        return (self.ai_provider or "deepseek").strip().lower()

    @property
    def configured(self) -> bool:
        """当前 provider 是否可用：mock / ollama 不需要密钥，openai / deepseek 需要。"""
        p = self.provider
        if p in ("mock", "ollama"):
            return True
        if p == "openai":
            return bool(self.openai_api_key.strip())
        if p == "deepseek":
            return bool(self.deepseek_api_key.strip())
        return False

    @property
    def model(self) -> str:
        """当前 provider 实际会用的模型名（用于结果里的 model 字段与展示）。"""
        p = self.provider
        if p == "openai":
            return self.openai_model
        if p == "ollama":
            return self.ollama_model
        if p == "mock":
            return "mock"
        if p == "deepseek":
            return self.deepseek_model
        return ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """配置进程内只读一次；测试改环境变量后调用 cache_clear() 即可。"""
    return Settings()


def _terms(text: str, limit: int = 12) -> list[str]:
    """提取检索词：英文按词，中文按 2-gram，避免整句 AND 检索必然落空。"""
    parts = re.findall(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]+", text.lower())
    out: list[str] = []
    for part in parts:
        if part[0].isalnum() and not "\u4e00" <= part[0] <= "\u9fff":
            if len(part) > 1:
                out.append(part)
        elif len(part) == 1:
            out.append(part)
        else:
            out.extend(part[i : i + 2] for i in range(len(part) - 1))

    seen: set[str] = set()
    uniq: list[str] = []
    for term in out:
        if term not in seen:
            seen.add(term)
            uniq.append(term)
    return uniq[:limit]


def _score(text: str, terms: list[str]) -> int:
    low = text.lower()
    return sum(1 for t in terms if t in low)


def build_context(
    question: str,
    rules: list[dict],
    limit_rules: int = 5,
    limit_archive: int = 5,
) -> tuple[str, list[dict]]:
    """检索规则与档案片段，返回 (拼好的上下文文本, 供前端展示的来源列表)。"""
    terms = _terms(question)
    blocks: list[str] = []
    sources: list[dict] = []

    if not terms:
        return "（问题中没有可检索的关键词）", sources

    scored_rules: list[tuple[int, dict]] = []
    for rule in rules:
        hay = " ".join(
            str(rule.get(k, "")) for k in ("id", "category", "desc", "suggestion", "type")
        )
        hit = _score(hay, terms)
        if hit:
            scored_rules.append((hit, rule))
    scored_rules.sort(key=lambda x: -x[0])

    for _hit, rule in scored_rules[:limit_rules]:
        ref = f"S{len(sources) + 1}"
        desc = f"[{rule['id']}] {rule['desc']}"
        suggestion = rule.get("suggestion", "")
        detail = f"{desc}；建议：{suggestion}" if suggestion else desc
        sources.append({"ref": ref, "kind": "rule", "title": rule["id"], "detail": detail})
        blocks.append(f"[{ref}] {detail}")

    archive: list[tuple[int, str, int, str]] = []
    try:
        docs = corpus_search.load_corpus(str(corpus_search.corpus_dir()))
    except OSError:
        docs = ()
    for doc in docs:
        if not _score(doc.text, terms):
            continue
        lines = doc.text.split("\n")
        line_no, line = max(enumerate(lines, 1), key=lambda pair: _score(pair[1], terms))
        if _score(line, terms):
            archive.append((_score(doc.text, terms), doc.name, line_no, line.strip()))
    archive.sort(key=lambda x: -x[0])

    for _hit, name, line_no, line in archive[:limit_archive]:
        ref = f"A{len(sources) + 1}"
        excerpt = line[:160] + ("…" if len(line) > 160 else "")
        detail = f"{name} · 第 {line_no} 行：{excerpt}"
        sources.append({"ref": ref, "kind": "archive", "title": name, "detail": detail})
        blocks.append(f"[{ref}] {detail}")

    if not blocks:
        return "（知识库中未检索到相关片段）", sources
    return "\n".join(blocks), sources


# ---------------------------------------------------------------- provider 连接

def _connection(cfg: Settings) -> tuple[str, str, str]:
    """当前 provider 的 (base_url, api_key, model)；未配置或未知 provider 直接报错。"""
    p = cfg.provider
    if p not in PROVIDERS:
        raise DeepSeekNotConfigured(
            f"不支持的 CAMPUS_AI_PROVIDER：{cfg.ai_provider}（可选 {' / '.join(PROVIDERS)}）"
        )
    if p == "deepseek":
        if not cfg.deepseek_api_key.strip():
            raise DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
        return cfg.deepseek_base_url, cfg.deepseek_api_key, cfg.deepseek_model
    if p == "openai":
        if not cfg.openai_api_key.strip():
            raise DeepSeekNotConfigured("未配置 OPENAI_API_KEY（或改用 CAMPUS_AI_PROVIDER=deepseek / mock）")
        return cfg.openai_base_url, cfg.openai_api_key, cfg.openai_model
    if p == "ollama":
        return cfg.ollama_base_url, "", cfg.ollama_model
    return "", "", "mock"  # mock 不走网络


def chat_url(cfg: Settings) -> str:
    """当前 provider 的对话接口地址（OpenAI 兼容 /chat/completions）。"""
    if cfg.provider == "mock":
        return ""
    base_url, _key, _model = _connection(cfg)
    base = base_url.rstrip("/")
    # Ollama 的 OpenAI 兼容层挂在 /v1 下；用户已写到 /v1 时不重复拼
    if cfg.provider == "ollama" and not base.endswith("/v1"):
        base += "/v1"
    return f"{base}/chat/completions"


def _headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    return headers


# ---------------------------------------------------------------- 统一对话调用

async def chat(
    cfg: Settings,
    messages: list[dict[str, Any]],
    *,
    temperature: float = 0.2,
    json_mode: bool = False,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    timeout: float = 120.0,
    client: httpx.AsyncClient | None = None,
    error_label: str = "模型调用失败",
) -> dict[str, Any]:
    """一次非流式对话；返回 {"content": str, "tool_calls": list}（OpenAI message 风格）。

    client 非空时复用调用方传入的连接（测试注入 fake client）；为空时自建并关闭。
    provider=mock 时直接返回离线占位内容，不建连接、不读密钥。
    """
    if cfg.provider == "mock":
        return mock_llm.reply(messages, json_mode=json_mode, tools=tools)

    url = chat_url(cfg)
    _base, api_key, model = _connection(cfg)
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"

    try:
        if client is not None:
            response = await client.post(url, headers=_headers(api_key), json=payload)
            response.raise_for_status()
            data = response.json()
        else:
            async with httpx.AsyncClient(timeout=timeout) as http:
                response = await http.post(url, headers=_headers(api_key), json=payload)
                response.raise_for_status()
                data = response.json()
        message = data["choices"][0]["message"]
        return {
            "content": message.get("content") or "",
            "tool_calls": message.get("tool_calls") or [],
        }
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise DeepSeekUnavailable(f"{error_label}：{exc}") from exc


async def stream_chat(
    cfg: Settings,
    messages: list[dict[str, Any]],
    *,
    temperature: float = 0.2,
    json_mode: bool = False,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    timeout: float = 180.0,
    client: httpx.AsyncClient | None = None,
    error_label: str = "模型生成调用失败",
) -> AsyncIterator[dict[str, Any]]:
    """流式对话：逐片产出 OpenAI 风格的 delta 字典（含 content / tool_calls 字段）。

    解析 SSE 时跳过心跳/注释与非 JSON 行，不中断整段输出。
    provider=mock 时把离线占位内容切成小片依次产出。
    """
    if cfg.provider == "mock":
        text = mock_llm.reply(messages, json_mode=json_mode, tools=tools).get("content") or ""
        for piece in mock_llm.stream_pieces(text):
            yield {"content": piece}
        return

    url = chat_url(cfg)
    _base, api_key, model = _connection(cfg)
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"

    async def _iter(http: httpx.AsyncClient) -> AsyncIterator[dict[str, Any]]:
        async with http.stream("POST", url, headers=_headers(api_key), json=payload) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    chunk = json.loads(raw)
                except ValueError:
                    continue  # 心跳/注释行
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                if delta.get("content") is not None or delta.get("tool_calls"):
                    yield delta

    try:
        if client is not None:
            async for delta in _iter(client):
                yield delta
        else:
            async with httpx.AsyncClient(timeout=timeout) as http:
                async for delta in _iter(http):
                    yield delta
    except httpx.HTTPError as exc:
        raise DeepSeekUnavailable(f"{error_label}：{exc}") from exc


async def ask(
    question: str,
    rules: list[dict],
    history: list[dict] | None = None,
    settings: Settings | None = None,
) -> dict:
    """知识库问答：把规则/档案片段作为上下文调模型；返回回答与引用来源。"""
    cfg = settings or get_settings()
    if not cfg.configured:
        raise DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")

    context, sources = build_context(question, rules)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT.format(context=context)}
    ]
    for turn in (history or [])[-6:]:
        if turn.get("role") in ("user", "assistant") and isinstance(turn.get("content"), str):
            messages.append({"role": turn["role"], "content": turn["content"]})
    messages.append({"role": "user", "content": question})

    message = await chat(cfg, messages, temperature=0.2, timeout=90, error_label="DeepSeek 调用失败")
    answer = (message.get("content") or "").strip()
    return {"answer": answer, "sources": sources, "model": cfg.model}
