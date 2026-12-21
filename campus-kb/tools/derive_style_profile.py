#!/usr/bin/env python3
"""从往期推文语料统计出「账号风格画像」，写入 style_profiles.json。

为什么要有这一层：
- 现有 `styles.py` 的文体模板解决「写成什么形态」（结构/语气要点），
  但「像不像这个号」——篇幅怎么分布、标题爱不爱带「！」、导语是否以日期开头、
  长句短句比例、有没有「来源：」一行、规范命中率如何——一直靠拍脑袋写死。
- 往期推文（`corpus/text/*_WX.txt` 119 篇、`*_XHS.txt` 21 篇）就是最好的样本。
  这里把可量化的约定从样本里统计出来，产出可审核的档案；模型侧只负责把
  「文风」总结成一段话，且必须人工确认（`--ai` 产出 status=pending）。

用法：
    cd campus-kb
    python -m tools.derive_style_profile              # 只跑统计层（wechat + xhs）
    python -m tools.derive_style_profile --platform wechat
    python -m tools.derive_style_profile --ai         # 额外调模型总结文风 → pending，需人工确认
    python -m tools.derive_style_profile --ai --activate   # 模型总结直接置 active（谨慎）

设计取舍：
- 统计层纯确定性、零模型调用；同样的语料跑两次结果一致（浮点四舍五入）。
- 只产出「可以做规范」的量化数字 + 高频措辞样本，不做主观评价。
- 写入是**合并**：保留已有文件中的人工字段（handle / banned / persona / status 等），
  只覆盖本次统计产出的 stats 与 generatedAt；xhs 的固定标签等人工字段不丢。
- 语料目录为空（CI 干净检出）时明确报错退出，不写半份档案。
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

KB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KB))

import checker  # noqa: E402
from api import compose, deepseek, style_profile  # noqa: E402

PROFILES_PATH = KB / "style_profiles.json"

_IMG_LINE = re.compile(r"^\[图\d+\]$")
_SOURCE_LINE = re.compile(r"^来源[:：]")
_SENT_SPLIT = re.compile(r"[。！？!?\n]")
_HAN = re.compile(r"[\u4e00-\u9fff]")

# 个人号常用的口语化/情绪化表达：统计出现次数，答案写进 persona 参考，而不是当禁用词
_COLLOQUIAL_HINTS = ("真的", "简直", "居然", "竟然", "居然", "宝子", "姐妹们", "同学", "大家", "咱们")


# ---------------------------------------------------------------- 语料读取


def corpus_text_dir() -> Path:
    import os

    override = os.environ.get("CAMPUS_CORPUS_DIR")
    return Path(override) if override else KB / "corpus" / "text"


def _read_articles(suffix: str) -> list[dict[str, Any]]:
    """读 `*_WX.txt` / `*_XHS.txt`：首行是标题，其余行是正文（去图注、来源行）。"""
    folder = corpus_text_dir()
    out: list[dict[str, Any]] = []
    for p in sorted(folder.glob(f"*{suffix}.txt")):
        raw = p.read_text(encoding="utf-8", errors="replace")
        lines = [x.strip() for x in raw.splitlines()]
        if not lines:
            continue
        title = lines[0]
        body_lines = [
            x for x in lines[1:]
            if x and not _IMG_LINE.fullmatch(x) and not _SOURCE_LINE.match(x)
        ]
        has_source_line = any(_SOURCE_LINE.match(x) for x in lines[1:] if x)
        out.append({
            "name": p.stem,
            "title": title,
            "lines": body_lines,
            "raw": raw,
            "hasSourceLine": has_source_line,
        })
    return out


# ---------------------------------------------------------------- 统计层


def _pct(part: int, total: int) -> float:
    return round(part / total, 2) if total else 0.0


def _quantiles(values: list[int]) -> dict[str, int]:
    if not values:
        return {"p25": 0, "median": 0, "p75": 0}
    ordered = sorted(values)

    def q(frac: float) -> int:
        return ordered[min(len(ordered) - 1, int(len(ordered) * frac))]

    return {"p25": q(0.25), "median": statistics.median(ordered), "p75": q(0.75)}


def _sentences(body: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT.split(body) if len(s.strip()) > 3]


def compute_stats(platform: str) -> dict[str, Any]:
    """纯统计：从往期推文算出可量化的账号约定（不调模型）。"""
    suffix = "_WX" if platform == "wechat" else "_XHS"
    articles = _read_articles(suffix)
    if not articles:
        raise RuntimeError(f"语料目录没有 *{suffix}.txt：{corpus_text_dir()}")

    titles = [a["title"] for a in articles]
    bodies = ["".join(a["lines"]) for a in articles]
    char_counts = [len(b) for b in bodies]
    han_counts = [len(_HAN.findall(b)) for b in bodies]

    all_sentences = [s for b in bodies for s in _sentences(b)]
    short_ratio = _pct(sum(1 for s in all_sentences if len(s) <= 20), len(all_sentences))
    long_ratio = _pct(sum(1 for s in all_sentences if len(s) > 40), len(all_sentences))

    title_lens = [len(t) for t in titles]
    n = len(articles)

    rules, _ = checker.load_rules()
    findings = [checker.run(a["raw"], rules, mode="archive") for a in articles]
    severity = Counter()
    for fs in findings:
        for f in fs:
            severity[f["severity"]] += 1
    total_findings = sum(severity.values())

    # 来源行：公众号常见「来源：xxx」文末署名（在过滤正文前统计，raw 里保留）
    source_lines = sum(1 for a in articles if a.get("hasSourceLine"))

    # 标签：小红书笔记结尾 #话题
    tags = [t for a in articles for t in re.findall(r"#[^\s#，。！？、]+", a["raw"])] if platform == "xhs" else []

    # 高频 2–4 字词（去掉停用词与数字），给出「语气参考」而不是当规则
    text = "".join(bodies)
    tokens = [w for w in re.findall(r"[\u4e00-\u9fff]{2,4}", text) if w not in ("我们", "他们", "这个", "一个", "以及", "进行")]
    top_words = [w for w, _ in Counter(tokens).most_common(15)]

    stats: dict[str, Any] = {
        "sampleSize": n,
        "chars": _quantiles(char_counts),
        "hanChars": _quantiles(han_counts),
        "sentences": {
            "count": len(all_sentences),
            "avgLength": round(sum(len(s) for s in all_sentences) / len(all_sentences), 1) if all_sentences else 0,
            "shortRatio": short_ratio,
            "longRatio": long_ratio,
        },
        "title": {
            "length": _quantiles(title_lens),
            "withExclamation": _pct(sum("！" in t or "!" in t for t in titles), n),
            "withVerticalBar": _pct(sum(("丨" in t or "|" in t) for t in titles), n),
            "withNumber": _pct(sum(bool(re.search(r"\d", t)) for t in titles), n),
        },
        "sourceLineRate": _pct(source_lines, n),
        "ruleFindings": {
            "total": total_findings,
            "error": severity.get("error", 0),
            "warn": severity.get("warn", 0),
            "info": severity.get("info", 0),
            "perArticle": round(total_findings / n, 2) if n else 0,
        },
        "topWords": top_words,
    }
    if platform == "xhs":
        stats["tags"] = {
            "withHashtag": _pct(sum("#" in a["raw"] for a in articles), n),
            "total": len(tags),
            "top": [t for t, _ in Counter(tags).most_common(10)],
        }
    return stats


# ---------------------------------------------------------------- 文风层（模型总结，需人工确认）


def _pick_diverse(articles: list[dict[str, Any]], k: int = 8) -> list[dict[str, Any]]:
    """按正文长度分位均匀抽样，避免只看到长文或只看到短文。"""
    ordered = sorted(articles, key=lambda a: len("".join(a["lines"])))
    if len(ordered) <= k:
        return ordered
    step = len(ordered) / k
    return [ordered[min(len(ordered) - 1, int(i * step))] for i in range(k)]


def _summarize_prompt(articles: list[dict[str, Any]], platform: str) -> tuple[str, str]:
    subject = "公众号" if platform == "wechat" else "小红书"
    samples = []
    for i, a in enumerate(articles, 1):
        body = "\n".join(a["lines"])[:600]
        samples.append(f"【样本{i}】标题：{a['title']}\n{body}")
    system = (
        f"你在为{subject}号整理「账号文风画像」。下面是从往期推文里抽的代表样本。"
        "只总结**写法特征**：常用句式、人称视角、开头结尾习惯、节奏（长句/短句）、"
        "报道口吻还是人味口吻、标题措辞偏好、慎用的空话。"
        "不要编造样本里没有的事实，不要写具体人名与数据。"
        "【硬性】描述里不得出现任何校名简称的写法（如「港城大」「港城莞」「CityU」），"
        "因为规范要求正文首次出现校名写全称「香港城市大学（东莞）」；"
        "提到校名时只写「学校」或全称。"
        "只输出一段 80–160 字的中文，作为 persona 字段内容，不要 markdown。"
    )
    user = "\n\n".join(samples)
    return system, user


async def summarize_persona(platform: str, k: int = 8) -> str:
    """调模型从样本总结一段 persona（候选，不直接上线）。"""
    suffix = "_WX" if platform == "wechat" else "_XHS"
    articles = _read_articles(suffix)
    picks = _pick_diverse(articles, k)
    cfg = deepseek.get_settings()
    if not cfg.configured:
        raise RuntimeError("未配置 DEEPSEEK_API_KEY，无法运行 --ai")
    system, user = _summarize_prompt(picks, platform)
    return await compose._call_model_text(cfg, system, user)  # type: ignore[attr-defined]


def _summarize_sync(platform: str, k: int = 8) -> str:
    import asyncio

    return asyncio.run(summarize_persona(platform, k))


# ---------------------------------------------------------------- 档案读写


def _load_existing() -> dict[str, Any]:
    try:
        data = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _default_profile(platform: str) -> dict[str, Any]:
    if platform == "xhs":
        # 从小红书人工档案迁移：标签/禁用词等人工字段保留
        try:
            acc = json.loads((KB / "xhs_account.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            acc = {}
        return {
            "platform": "xhs",
            "label": "小红书账号",
            "source": "xhs_account.json 迁移 + 语料统计",
            "handle": acc.get("handle", ""),
            "region": acc.get("region", ""),
            "fixedTags": list(acc.get("fixedTags") or []),
            "defaultTags": list(acc.get("defaultTags") or []),
            "banned": list(acc.get("banned") or []),
            "tagCount": acc.get("tagCount"),
            "titleLength": acc.get("titleLength"),
            "emojiRange": acc.get("emojiRange"),
            "maxParagraphs": acc.get("maxParagraphs"),
            "persona": acc.get("persona", ""),
            "status": "active",
        }
    return {
        "platform": "wechat",
        "label": "公众号账号",
        "source": "corpus/text 往期推文统计",
        "handle": "香港城市大学（东莞）",
        "banned": [],
        "persona": "",
        "status": "active",
    }


def merge_profile(existing: dict[str, Any], stats: dict[str, Any], platform: str) -> dict[str, Any]:
    """已有档案为底，覆盖本次统计产出；人工字段（persona/banned/status…）原样保留。"""
    base = dict(existing) if existing else _default_profile(platform)
    base["platform"] = platform
    base["stats"] = stats
    base["statsAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    base.setdefault("generatedAt", datetime.now(timezone.utc).isoformat())
    return base


def build_profiles(platforms: list[str], *, use_ai: bool, activate: bool) -> dict[str, Any]:
    existing = _load_existing()
    existing_platforms = existing.get("platforms") if isinstance(existing.get("platforms"), dict) else {}
    out = dict(existing)
    out_platforms = dict(existing_platforms)
    for platform in platforms:
        stats = compute_stats(platform)
        profile = merge_profile(existing_platforms.get(platform) or {}, stats, platform)
        if use_ai:
            persona = _summarize_sync(platform)
            hits = style_profile.persona_violations(persona)
            if hits:
                # 模型把「简称高频」当成账号习惯写进文风 → 确认后会被照抄进正文（踩 NAME-001）
                print(f"  [警告] persona 含校名简称 {hits}，不写入；请重跑或人工改写", file=sys.stderr)
                continue
            profile["persona"] = persona
            # 模型总结默认 pending：人工确认后由接口/脚本置 active
            profile["status"] = "active" if activate else "pending"
            profile["personaAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out_platforms[platform] = profile
        print(f"[{platform}] 样本 {stats['sampleSize']} 篇 | 字数中位 {stats['chars']['median']} "
              f"| 标题带！ {stats['title']['withExclamation']:.0%} | 规范命中/篇 {stats['ruleFindings']['perArticle']}")
        if use_ai:
            print(f"  persona（{profile['status']}）：{profile['persona'][:80]}…")
    out["platforms"] = out_platforms
    out["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从往期推文统计账号风格画像")
    parser.add_argument("--platform", action="append", choices=["wechat", "xhs"], help="只统计指定平台，可重复")
    parser.add_argument("--ai", action="store_true", help="额外调模型总结文风（默认写入 pending，需人工确认）")
    parser.add_argument("--activate", action="store_true", help="模型总结直接置 active（谨慎）")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    args = parser.parse_args(argv)

    platforms = args.platform or ["wechat", "xhs"]
    try:
        data = build_profiles(platforms, use_ai=args.ai, activate=args.activate)
    except RuntimeError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    PROFILES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已写入 {PROFILES_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
