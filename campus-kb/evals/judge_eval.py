"""成稿质量评审（LLM-as-Judge）：让「这稿像不像人能发」变成可量化、可对比的分数。

为什么需要这一层：`compose_eval` 只测规则与结构指标（规范错误、字数、引用覆盖、无据数字），
测不出「读起来顺不顺、像不像校内官方账号、标题有没有吸引力」。本模块用独立评审模型
对成稿按维度打 1–5 分，输出结构化评审结果并汇总，便于对比改 prompt 前后的效果。

设计取舍：
- 评审只看给出的文章、素材与发前检查结果，不要求评审模型「猜」素材之外的事实。
- 严格解析：维度缺失或分数越界即判为无效，不替评审模型补默认分。
- 评审模型连接可单独配置（JUDGE_API_KEY / JUDGE_MODEL / JUDGE_BASE_URL）；
  都留空时沿用当前生成模型配置（生成用 mock 时，评审也走离线演示评分）。
- 与 compose_eval 共用用例集（evals/compose_cases.json），每条真实成稿一次再评审一次。

用法见 evals/runner.py：
    python -m evals.runner --only judge
    python -m evals.runner --only judge --json
"""

from __future__ import annotations

import json
import re
from typing import Any

from api import compose, deepseek

from . import compose_eval

# 评审维度与权重：事实有据与口径合规是发布底线，占大头
DIMENSIONS = ("grounded", "compliance", "structure", "readability", "tone")
WEIGHTS: dict[str, float] = {
    "grounded": 0.30,   # 事实有据：正文主张能否落到给出的素材，有无编造的人名/日期/数字
    "compliance": 0.25,  # 口径合规：校名全称、港澳台表述、领导职务、禁用词与发前检查
    "structure": 0.15,   # 结构完整：标题/导语/分节与平台体裁匹配，段落完整不截断
    "readability": 0.15,  # 可读性：句式、节奏、信息密度，是否像可直接发布的成稿
    "tone": 0.15,        # 语气得体：符合高校官方公众号的稳重与亲和，无通稿腔堆砌
}
DIMENSION_LABELS = {
    "grounded": "事实有据",
    "compliance": "口径合规",
    "structure": "结构完整",
    "readability": "可读性",
    "tone": "语气得体",
}
PASS_SCORE = 3.5          # 加权总分达到该值且无 criticalFailure 视为通过
CRITICAL_SCORE = 2.0      # 任一维度低于该值也直接视为不通过（不用等加权）

JUDGE_SYSTEM = """你是香港城市大学（东莞）媒体传讯处的终审编辑，负责在文章发布前做质量评审。
只依据给出的【文章】【素材与引用】【发前检查】打分，不要凭空要求文章写出素材里没有的信息。

按 1–5 分评五个维度（整数或 0.5 分步长）：
- grounded 事实有据：正文里的具体事实（人名、职务、日期、数字、活动名称等）能否落到素材或口径；
  有引用编号不等于有据，看引用素材是否真的支撑该句。
- compliance 口径合规：校名首次全称、港澳台表述、校领导职务全称、禁用词；结合【发前检查】的错误项。
- structure 结构完整：标题、导语、分节符合平台体裁（公众号长文分小节；小红书短段笔记），
  无半句、无「待补充」占位、无重复段落。
- readability 可读性：句子通顺、有节奏、信息密度合适，不堆砌空话，不像内部简报。
- tone 语气得体：符合高校官方账号的稳重与亲和；公众号不口语化过头，小红书不写成通稿。

criticalFailure：出现会让文章不能直接发布的硬伤（编造素材外的具体事实、严重口径错误、
体裁完全跑偏）时为 true，否则 false。
failureTags：简短中文标签数组（如 ["无据事实", "校名简称", "通稿腔", "段落重复"]），没有则 []。
reason：不超过 80 字中文，说明主要扣分点或亮点。

只输出 JSON 对象，不要 markdown 代码块：
{"scores": {"grounded": 4, "compliance": 4, "structure": 4, "readability": 4, "tone": 4},
 "criticalFailure": false, "failureTags": [], "reason": "..."}
"""

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.S)


def judge_settings(cfg: deepseek.Settings) -> deepseek.Settings:
    """评审模型连接：配了 JUDGE_* 就用独立评审模型，都留空沿用生成模型配置。"""
    if not (cfg.judge_api_key.strip() or cfg.judge_model.strip() or cfg.judge_base_url.strip()):
        return cfg
    use_openai = cfg.provider == "openai"
    fallback_key = cfg.openai_api_key if use_openai else cfg.deepseek_api_key
    fallback_url = cfg.openai_base_url if use_openai else cfg.deepseek_base_url
    return cfg.model_copy(update={
        # 统一走 OpenAI 兼容 /chat/completions 的 deepseek 分支
        "ai_provider": "deepseek",
        "deepseek_api_key": cfg.judge_api_key.strip() or fallback_key,
        "deepseek_base_url": cfg.judge_base_url.strip() or fallback_url,
        "deepseek_model": cfg.judge_model.strip() or cfg.model,
    })


def build_judge_messages(case: dict[str, Any], result: dict[str, Any]) -> list[dict[str, str]]:
    """把成稿、素材、发前检查打包成评审输入（限制素材条数与长度，控制 token）。"""
    sources = [
        {"ref": b.get("ref", ""), "text": (b.get("text") or "")[:240]}
        for b in (result.get("sources") or [])[:12]
    ]
    review = result.get("review") or {}
    findings = [
        f"[{f.get('ruleId', '')}] {f.get('message', '')}"
        for f in (review.get("findings") or [])
        if f.get("severity") == "error"
    ][:5]
    payload = {
        "选题": case.get("topic", ""),
        "平台": case.get("platform", ""),
        "文体": (result.get("style") or {}).get("name", ""),
        "引用模式": (result.get("citations") or {}).get("mode", ""),
        "文章": result.get("markdown") or result.get("plain") or "",
        "素材与引用": sources,
        "发前检查": {
            "error": (review.get("counts") or {}).get("error", 0),
            "errorFindings": findings,
        },
    }
    return [
        {"role": "system", "content": JUDGE_SYSTEM},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
    ]


def _coerce_score(value: Any, dim: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"维度 {dim} 的分数不是数字：{value!r}")
    try:
        score = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"维度 {dim} 的分数不是数字：{value!r}") from exc
    if not 1.0 <= score <= 5.0:
        raise ValueError(f"维度 {dim} 的分数越界（应在 1–5）：{score}")
    return round(score, 2)


def parse_judgment(raw: str, *, pass_score: float = PASS_SCORE) -> dict[str, Any]:
    """严格解析评审 JSON；缺维度/越界直接抛 ValueError，不替评审模型补分。"""
    text = _FENCE_RE.sub("", (raw or "").strip()).strip()
    if not (text.startswith("{") and text.endswith("}")):
        first, last = text.find("{"), text.rfind("}")
        if first == -1 or last <= first:
            raise ValueError("评审输出不是 JSON 对象")
        text = text[first:last + 1]
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"评审输出不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("评审输出不是 JSON 对象")

    scores_raw = data.get("scores")
    if not isinstance(scores_raw, dict):
        raise ValueError("评审输出缺少 scores")
    scores: dict[str, float] = {}
    for dim in DIMENSIONS:
        if dim not in scores_raw:
            raise ValueError(f"评审输出缺少维度：{dim}")
        scores[dim] = _coerce_score(scores_raw[dim], dim)

    overall = round(sum(scores[d] * WEIGHTS[d] for d in DIMENSIONS), 2)
    critical = bool(data.get("criticalFailure"))
    tags_raw = data.get("failureTags")
    tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, list) else []
    reason = str(data.get("reason") or "").strip()[:200]
    passed = overall >= pass_score and not critical and min(scores.values()) >= CRITICAL_SCORE
    return {
        "scores": scores,
        "overall": overall,
        "passed": passed,
        "criticalFailure": critical,
        "failureTags": tags,
        "reason": reason,
    }


class JudgeClient:
    """评审模型客户端：复用 deepseek.chat，支持独立评审模型与注入 fake client。"""

    def __init__(
        self,
        settings: deepseek.Settings,
        *,
        client: Any = None,
        pass_score: float = PASS_SCORE,
    ) -> None:
        self.settings = judge_settings(settings)
        self.client = client
        self.pass_score = pass_score

    async def judge(self, case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        messages = build_judge_messages(case, result)
        message = await deepseek.chat(
            self.settings, messages, temperature=0.0, json_mode=True, timeout=120,
            client=self.client, error_label="评审模型调用失败",
        )
        return parse_judgment(message.get("content") or "", pass_score=self.pass_score)


async def run_case(
    case: dict[str, Any],
    rules: list[dict[str, Any]],
    settings: deepseek.Settings,
    *,
    client: Any = None,
) -> dict[str, Any]:
    """成稿一次再评审一次，返回一行评审结果。

    client 是给测试注入的 fake HTTP client：成稿与评审共用（生产环境为 None，各走各的连接）。
    """
    result = await compose.compose_article(
        case["topic"], rules, settings=settings,
        style=case.get("style", "auto"), platform=case["platform"],
        client=client,
    )
    judgment = await JudgeClient(settings, client=client).judge(case, result)
    return {
        "id": case["id"],
        "category": case.get("category", ""),
        "platform": case["platform"],
        "model": result.get("model", ""),
        "title": (result.get("article") or {}).get("title", ""),
        "markdown": result.get("markdown") or result.get("plain") or "",
        "overall": judgment["overall"],
        "passed": judgment["passed"],
        "criticalFailure": judgment["criticalFailure"],
        "scores": judgment["scores"],
        "failureTags": judgment["failureTags"],
        "reason": judgment["reason"],
        "judgment": judgment,
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总：通过率、加权均分、各维度均分、失败标签计数。"""
    total = len(rows)
    judged = [r for r in rows if isinstance(r.get("judgment"), dict)]
    passed = sum(1 for r in judged if r["judgment"].get("passed"))
    mean_scores: dict[str, float] = {}
    for dim in DIMENSIONS:
        vals = [r["judgment"]["scores"][dim] for r in judged]
        mean_scores[dim] = round(sum(vals) / len(vals), 2) if vals else 0.0
    tags: dict[str, int] = {}
    for r in judged:
        for tag in r["judgment"].get("failureTags") or []:
            tags[tag] = tags.get(tag, 0) + 1
    overalls = [r["judgment"]["overall"] for r in judged]
    return {
        "suite": "judge",
        "cases": total,
        "judged": len(judged),
        "passed": passed,
        "passRate": round(passed / total, 3) if total else 0.0,
        "meanOverall": round(sum(overalls) / len(overalls), 2) if overalls else 0.0,
        "meanScores": mean_scores,
        "failureTags": tags,
    }


def print_table(rows: list[dict[str, Any]]) -> None:
    """终端概览：每条用例的总分与维度分。"""
    head = f"{'用例':<18}{'平台':<7}{'总分':>5}  " + " ".join(f"{DIMENSION_LABELS[d]:<4}" for d in DIMENSIONS) + "  结果"
    print(head)
    print("-" * 78)
    for r in rows:
        j = r.get("judgment")
        if not j:
            print(f"{r['id']:<18}{r.get('platform', ''):<7}  --   执行失败：{r.get('error', '')[:40]}")
            continue
        dims = " ".join(f"{j['scores'][d]:>4}" for d in DIMENSIONS)
        mark = "PASS" if j["passed"] else "FAIL"
        extra = "  硬伤" if j["criticalFailure"] else ""
        tags = f"  {','.join(j['failureTags'])}" if j["failureTags"] else ""
        print(f"{r['id']:<18}{r['platform']:<7}{j['overall']:>5}  {dims}  {mark}{extra}{tags}")


def load_cases() -> list[dict[str, Any]]:
    """评审沿用成稿评测用例集，避免两套用例漂移。"""
    return compose_eval.load_cases()
