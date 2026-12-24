"""配图推荐：从往期推文的真实照片里，给成稿的每一节找能用的图。

语料里的图是整篇扒下来的，同一篇推文里混着实拍、合影、榜单截图、二维码、
招生长图的「PART 1/2/3」分段页。直接按文章相关度推，用户点开十次有七次是二维码，
所以这里先按图像性质筛，再按文字相关度排。

两条硬规则：
1. `portrait`（真实师生单人肖像）不进推荐——公众号发别人照片涉及肖像权，留给编辑自己决定；
2. 分数不达阈值的段落宁可不配图，也不拿不相关的图凑数（absence 比 noise 好）。
"""

from __future__ import annotations

import json
import math
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Sequence

from .rag import tokenize

CORPUS = Path(__file__).resolve().parent.parent / "corpus"
IMAGES = CORPUS / "images"
INDEX = IMAGES / "INDEX.json"

# 图像性质权重：实景最能说明现场，合影次之，榜单截图只适合数据段落。
# 海报权重压得较低但不判死——「心理咨询预约信息卡」这类长图，在讲服务的段落里
# 恰恰是最合适的配图，权重给 0 会把它们一起误杀。
KIND_WEIGHT = {"scene": 1.0, "crowd": 0.9, "chart": 0.75, "poster": 0.65}
# 单人肖像、纯文字分段页、二维码、logo 一律不推。
SKIP_KINDS = {"portrait", "slide", "qr", "icon", "unknown"}

MIN_SCORE = 0.5  # 低于此分视为「没有合适的图」，宁可空着
# 图注与段落至少共享两个实词 2-gram、且覆盖图注四成以上才算真命中。
# 只共享「新生」「校园」这类泛词（全库图注都有的词）时覆盖度被 IDF 压低，不再算命中。
EXACT_MIN_SHARED = 2
MIN_CAPTION_COVERAGE = 0.4
DEFAULT_PER_SECTION = 1

# 含这些虚词的 2-gram 没有区分度（「生与」「在校」「后的」之类），不参与匹配
_STOP_CHARS = frozenset("的了和与及在是为等也都就而之其于并或但把被让向从对到有这那个们")


class FigureIndexMissing(RuntimeError):
    """索引还没建，提示跑 tools/build_figure_index.py。"""


def _load() -> tuple[dict, ...]:
    if not INDEX.exists():
        raise FigureIndexMissing("配图索引不存在，请先在 campus-kb 下执行 uv run python tools/build_figure_index.py")
    data = json.loads(INDEX.read_text(encoding="utf-8"))
    return tuple(item for item in data.get("images", []) if item.get("kind") not in SKIP_KINDS)


@lru_cache(maxsize=1)
def _cached(stamp: float) -> tuple[dict, ...]:
    return _load()


def _images() -> tuple[dict, ...]:
    stamp = INDEX.stat().st_mtime if INDEX.exists() else 0.0
    return _cached(stamp)


def available() -> int:
    try:
        return len(_images())
    except FigureIndexMissing:
        return 0


@lru_cache(maxsize=4096)
def _terms(text: str) -> frozenset[str]:
    """2-gram 词项，滤掉含虚词的组合，减少「新生/在校」这类噪音命中。"""
    return frozenset(t for t in tokenize(text) if not any(ch in _STOP_CHARS for ch in t))


def _idf(images: Sequence[dict]) -> dict[str, float]:
    """图注词项的逆文档频率：全库通用的词（新生、校园）权重低，专属词权重高。

    图注里没出现过的词（只出现在标题里的专名）按未登录词取最高权重；
    `__default__` 存这个默认值，避免调用方再传一个参数。
    """
    n = len(images)
    df: Counter[str] = Counter()
    for item in images:
        for term in _terms(item.get("caption", "")):
            df[term] += 1
    default = math.log((n + 1) / 1) + 1.0
    out = {term: math.log((n + 1) / (count + 1)) + 1.0 for term, count in df.items()}
    out["__default__"] = default
    return out


def _score(
    section_text: str, heading: str, item: dict, idf: dict[str, float] | None = None
) -> tuple[float, bool]:
    """返回（分数，是否真命中）。

    图注相关度占八成、来源标题相关度占两成。标题项权重压低且只做加分：
    同一篇推文里的所有图都会沾到标题的光，不区分的话会议报道会推出那篇推文里的
    「机器人队合影」。图注覆盖度按 IDF 加权，再乘「共享实词数 / 3」的折减——
    只共享一两个泛词的图分数会被压到阈值以下，宁可不配也不凑数。
    """
    body = _terms(f"{heading} {section_text}")
    caption = _terms(item.get("caption", ""))
    if not body or not caption:
        return (0.0, False)
    weights = idf or {}
    default = weights.get("__default__", 1.0)

    def weight(term: str) -> float:
        return weights.get(term, default)

    shared = body & caption
    cap_total = sum(weight(t) for t in caption)
    coverage = sum(weight(t) for t in shared) / cap_total if cap_total else 0.0
    title = _terms(item.get("title", ""))
    title_total = sum(weight(t) for t in title)
    title_score = (
        sum(weight(t) for t in body & title) / math.sqrt(title_total)
        if title_total
        else 0.0
    )
    raw = 0.8 * coverage * min(1.0, len(shared) / 3) + 0.2 * min(title_score / 2, 1.0)
    exact = len(shared) >= EXACT_MIN_SHARED and coverage >= MIN_CAPTION_COVERAGE
    return (raw * KIND_WEIGHT.get(item.get("kind", "unknown"), 0.0), exact)


def _row(item: dict, section_index: int, heading: str, score: float, weak: bool) -> dict:
    return {
        "id": item["id"],
        "url": f"/api/figure/{item['id']}",
        "caption": item.get("caption") or "往期推文配图",
        "kind": item.get("kind", "unknown"),
        "width": item.get("w", 0),
        "height": item.get("h", 0),
        "sourceTitle": item.get("title", ""),
        "sourcePublished": item.get("published", ""),
        "sectionIndex": section_index,
        "sectionHeading": heading,
        "score": round(score, 3),
        "weak": weak,
    }


def recommend(
    sections: Sequence[dict],
    *,
    per_section: int = DEFAULT_PER_SECTION,
    min_score: float = MIN_SCORE,
) -> list[dict]:
    """给每一节挑图；全篇不重复用同一张，避免一篇文章里同一张图出现两次。

    只靠标题蹭到分的图（weak）不进正式推荐；整节一张对得上的都没有时，
    才补一张 weak 并标注，让编辑知道「有关联但需自己确认」，而不是空着或硬凑。
    """
    images = _images()
    idf = _idf(images)
    used: set[str] = set()
    picked: list[dict] = []

    for index, section in enumerate(sections):
        heading = str(section.get("heading", "")).strip()
        text = " ".join(str(p.get("text", "")) for p in section.get("paragraphs", []))
        if not text.strip() and not heading.strip():
            continue

        strong: list[tuple[float, dict]] = []
        weak: list[tuple[float, dict]] = []
        for item in images:
            if item["id"] in used:
                continue
            score, exact = _score(text, heading, item, idf)
            if score < min_score:
                continue
            (strong if exact else weak).append((score, item))

        strong.sort(key=lambda pair: -pair[0])
        chosen = [(score, item, False) for score, item in strong[:per_section]]
        if not chosen and weak:
            weak.sort(key=lambda pair: -pair[0])
            chosen = [(weak[0][0], weak[0][1], True)]

        for score, item, is_weak in chosen:
            used.add(item["id"])
            picked.append(_row(item, index, heading, score, is_weak))

    return picked


@lru_cache(maxsize=2)
def _paths(stamp: float) -> dict[str, Path]:
    """id → 文件路径。每张图要走一次这个查询，不能每次重读索引。"""
    if not INDEX.exists():
        return {}
    data = json.loads(INDEX.read_text(encoding="utf-8"))
    out: dict[str, Path] = {}
    for item in data.get("images", []):
        out[item["id"]] = IMAGES / item["article"] / item["file"]
    return out


def resolve(figure_id: str) -> Path | None:
    """按 id 找到文件真身，供接口下发；找不到返回 None（前端显示占位）。"""
    stamp = INDEX.stat().st_mtime if INDEX.exists() else 0.0
    path = _paths(stamp).get(figure_id)
    return path if path is not None and path.is_file() else None


def kind_stats() -> Counter:
    """给文档/自检用：各类图有多少张。"""
    return Counter(item.get("kind", "unknown") for item in _images())


def iter_all() -> Iterable[dict]:
    return _images()
