#!/usr/bin/env python3
"""采集 13 所对标高校（清北 + S11）的公众号推文，存成对标参考库。

定位：对标库只借「选题角度 / 标题范式 / 结构节奏」，不是事实来源。
- 自有语料在 corpus/text（事实源，会进 RAG 引用）；
- 对标语料在 corpus/benchmark/13（单独目录、单独元数据，不进检索事实通道）。

用法（把链接粘进 inbox 或直接给参数，一篇篇/一批批都行）：
    uv run python tools/fetch_benchmark.py                # 默认读 inbox.txt
    uv run python tools/fetch_benchmark.py URL1 URL2
    uv run python tools/fetch_benchmark.py --stats        # 看采集进度
    uv run python tools/fetch_benchmark.py URL --school 清华大学 --tag 开学

字段说明：
- 学校：优先按页面 og:site_name（公众号名）自动匹配 13 所；匹配不上报错，
  用 --school 显式指定（只允许 13 所之一）。
- 节点标签：标题命中直接打；标题没中的只看导语（前 300 字）里的明确主题词
  （开学/毕业/招生/五一/十一/圣诞/校庆/科研/活动/节日）。可用 --tag 追加，
  也可用 --set-tags 按链接手工覆盖（写入 tag_overrides.json），--retag 重打。
- 图片型推文（正文几乎都在图片里）跳过：对标只取写法，不做 OCR。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

try:  # 作为包导入（pytest）时走这条
    from tools import fetch_wechat as fw
except ImportError:  # 直接当脚本跑时 tools/ 已在 sys.path
    import fetch_wechat as fw  # type: ignore[no-redef]

KB_ROOT = Path(__file__).resolve().parent.parent
BENCH = KB_ROOT / "corpus" / "benchmark" / "13"
TEXT_DIR = BENCH / "text"
SOURCES = BENCH / "sources.json"
INBOX = BENCH / "inbox.txt"
TAG_OVERRIDES = BENCH / "tag_overrides.json"  # 手工指定标签：{文章链接: [节点, ...]}

# 13 所：清华、北大 + S11（其中港城莞是自己，自有语料已在 corpus/text，保留用于统计口径）
SCHOOLS: list[dict[str, object]] = [
    {"name": "清华大学", "slug": "tsinghua", "aliases": ["清华大学"]},
    {"name": "北京大学", "slug": "pku", "aliases": ["北京大学"]},
    {"name": "香港中文大学（深圳）", "slug": "cuhk-sz",
     "aliases": ["香港中文大学（深圳）", "香港中文大学(深圳)", "香港中文大学深圳", "港中大（深圳）"]},
    {"name": "香港科技大学（广州）", "slug": "hkust-gz",
     "aliases": ["香港科技大学（广州）", "香港科技大学(广州)", "香港科技大学广州", "港科大（广州）"]},
    {"name": "香港城市大学（东莞）", "slug": "cityu-dg",
     "aliases": ["香港城市大学（东莞）", "香港城市大学(东莞)", "香港城市大学东莞", "港城莞"]},
    {"name": "西交利物浦大学", "slug": "xjtlu", "aliases": ["西交利物浦大学", "西交利物浦", "XJTLU"]},
    {"name": "宁波诺丁汉大学", "slug": "unnc", "aliases": ["宁波诺丁汉大学", "宁波诺丁汉", "UNNC"]},
    {"name": "上海纽约大学", "slug": "nyu-shanghai",
     "aliases": ["上海纽约大学", "上海纽约", "NYU Shanghai"]},
    {"name": "昆山杜克大学", "slug": "duke-kunshan",
     "aliases": ["昆山杜克大学", "昆山杜克", "Duke Kunshan"]},
    {"name": "温州肯恩大学", "slug": "kean", "aliases": ["温州肯恩大学", "温州肯恩"]},
    {"name": "深圳北理莫斯科大学", "slug": "msu-bit",
     "aliases": ["深圳北理莫斯科大学", "深北莫"]},
    {"name": "广东以色列理工学院", "slug": "gtiit", "aliases": ["广东以色列理工学院", "广以"]},
    {"name": "北京师范大学-香港浸会大学联合国际学院", "slug": "uic",
     "aliases": ["北京师范大学-香港浸会大学联合国际学院", "北师香港浸会大学", "北师港浸大", "UIC"]},
]

# 节点顺序也是 --stats 的展示顺序；和内容策划的节点日历保持一致
NODE_ORDER = [
    "开学", "毕业", "招生", "五一", "十一", "圣诞",
    "校庆", "科研", "活动", "节日", "其他",
]

# 每个节点的自动标签规则：(标题关键词, 导语关键词, 最少命中次数)。
# 标题命中直接打；标题没中的，只在正文开头的导语（前 LEDE_CHARS 字）里找明确主题词。
# 导语只认「硬词」（开学典礼/毕业典礼/招生简章…），不认可有主题泛词
# （新生/毕业生/学者/科技/校庆），避免人物稿、校友故事、软文被错标。
LEDE_CHARS = 300

# 关键词里会误命中的常见搭配：匹配前先剔掉（如「创新生态」含「新生」、「迎新春」含「迎新」）
_FALSE_PHRASES = ("创新", "迎新春", "贺新春", "新春")

NODE_RULES: list[tuple[str, tuple[str, ...], tuple[str, ...], int]] = [
    ("开学", ("开学", "迎新", "新生", "报到", "入学典礼"),
     ("开学典礼", "入学典礼", "新生报到", "报到日"), 1),
    ("毕业", ("毕业", "学位授予", "拨穗"), ("毕业典礼", "毕业季"), 1),
    ("招生", ("招生", "报考", "录取", "简章", "综合评价", "申请指南", "扩招", "offer", "专业上新"),
     ("招生简章", "招生计划", "招生章程", "综合评价", "录取通知书", "录取工作", "扩招"), 1),
    ("五一", ("五一", "劳动节"), ("劳动节", "五一假期"), 1),
    ("十一", ("国庆", "十一假期", "黄金周"), ("国庆", "黄金周", "升旗仪式"), 1),
    ("圣诞", ("圣诞", "平安夜", "元旦", "跨年", "新年"),
     ("圣诞晚会", "新年晚会", "元旦晚会", "跨年晚会", "平安夜"), 1),
    # 校庆只认标题（「周年」在标题里都是书院/建校周年庆，正文导语提「20周年校庆」的多是校友故事）
    ("校庆", ("校庆", "院庆", "周年"), (), 1),
    ("科研", ("科研", "论文", "榜单", "排名", "院士", "获奖", "实验室", "高交会",
              "纪录", "冠军", "金奖", "专利", "殊荣", "Nature", "Science", "Cell", "PNAS"),
     ("科研成果", "研究成果", "科研团队", "科研项目", "学术论文", "论文发表", "发表论文",
      "国家自然科学基金", "高交会", "榜单", "顶刊", "影响因子"), 1),
    ("活动", ("论坛", "峰会", "签约", "签订", "揭牌", "研讨", "大会", "大赛", "竞赛",
              "捐赠", "成立", "启幕", "开幕", "活动", "晚宴", "音乐季", "音乐会",
              "讲座", "沙龙", "运动会", "联欢", "展览", "签署", "缔结", "启航", "开营",
              "启动", "调研", "考察", "来访", "座谈会", "交流会", "文化周", "嘉年华",
              "开放日", "见面会", "分享会", "颁奖", "开班", "落幕", "文化节", "音乐节",
              "艺术节", "招聘会", "社团", "博览会", "体验营"),
     ("论坛", "峰会", "签约", "揭牌", "研讨会", "大赛", "竞赛", "晚会", "捐赠",
      "音乐季", "音乐会", "招聘会", "嘉年华", "开放日", "颁奖", "座谈会"), 1),
    ("节日", ("端午", "中秋", "春节", "元宵", "清明", "教师节", "妇女节"),
     ("端午", "中秋", "春节", "元宵", "清明", "教师节", "妇女节"), 1),
]

_TAG_RE = re.compile(r"\s+")


def _norm(text: str) -> str:
    """归一化：去空白、全角括号转半角、ascii 小写。用于校名/公众号名比对。"""
    text = _TAG_RE.sub("", text or "")
    text = text.replace("（", "(").replace("）", ")")
    return text.lower()


def match_school(site: str) -> dict[str, object] | None:
    """按公众号名匹配 13 所校。先精确匹配别名，再按长别名做包含匹配。"""
    key = _norm(site)
    if not key:
        return None
    for school in SCHOOLS:
        if any(_norm(a) == key for a in school["aliases"]):  # type: ignore[union-attr]
            return school
    for school in SCHOOLS:
        for alias in school["aliases"]:  # type: ignore[union-attr]
            a = _norm(alias)
            # 短别名（UIC 这类 3 字符）只允许精确匹配，避免误伤
            if len(a) >= 4 and a in key:
                return school
    return None


def resolve_school(value: str) -> dict[str, object]:
    """--school 参数：支持校名 / slug / 别名；不在 13 所内直接报错。"""
    key = _norm(value)
    for school in SCHOOLS:
        names = [str(school["name"]), str(school["slug"])] + list(school["aliases"])  # type: ignore[arg-type]
        if any(_norm(n) == key for n in names):
            return school
    raise ValueError(f"未知学校：{value!r}（只接受 13 所对标高校）")


def _clean_for_match(text: str) -> str:
    for phrase in _FALSE_PHRASES:
        text = text.replace(phrase, "")
    return text


def auto_nodes(title: str, body: str) -> list[str]:
    """标题命中直接打标签；标题没中的节点，只在正文导语（前 LEDE_CHARS 字）里找明确主题词。"""
    head = _clean_for_match(title or "")
    lede = _clean_for_match((body or "")[:LEDE_CHARS])
    tags: list[str] = []
    for node, title_words, lede_words, min_hits in NODE_RULES:
        if any(w in head for w in title_words):
            tags.append(node)
            continue
        if lede_words and sum(lede.count(w) for w in lede_words) >= min_hits:
            tags.append(node)
    return tags or ["其他"]


def merge_nodes(auto: list[str], extra: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for n in [*auto, *extra]:
        n = n.strip()
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out or ["其他"]


def safe_filename(title: str, published: str, url: str = "", taken: set[str] | None = None) -> str:
    """标题_日期_BENCH.txt；同名冲突时用链接哈希后缀区分。"""
    stem = re.sub(r'[\\/:*?"<>|]', "", title or "")
    stem = re.sub(r"\s+", "", stem)[:40] or "untitled"
    stamp = re.sub(r"\D", "", published or "")[:8] or datetime.now().strftime("%Y%m%d")
    name = f"{stem}_{stamp}_BENCH.txt"
    if taken and name in taken:
        name = f"{stem}_{stamp}_{hashlib.sha1(url.encode()).hexdigest()[:6]}_BENCH.txt"
    return name


def load_sources() -> list[dict[str, object]]:
    if not SOURCES.exists():
        return []
    try:
        data = json.loads(SOURCES.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    items = data.get("articles", []) if isinstance(data, dict) else []
    return [a for a in items if isinstance(a, dict)]


def save_sources(articles: list[dict[str, object]]) -> None:
    SOURCES.parent.mkdir(parents=True, exist_ok=True)
    SOURCES.write_text(
        json.dumps({"articles": articles}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def load_overrides() -> dict[str, list[str]]:
    """读手工标签覆盖表：{url: [节点, ...]}；文件不存在或损坏时当空表。"""
    if not TAG_OVERRIDES.exists():
        return {}
    try:
        data = json.loads(TAG_OVERRIDES.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, list[str]] = {}
    for url, nodes in data.items():
        if isinstance(url, str) and isinstance(nodes, list):
            out[url] = [str(n) for n in nodes if str(n).strip()]
    return out


def save_overrides(overrides: dict[str, list[str]]) -> None:
    TAG_OVERRIDES.parent.mkdir(parents=True, exist_ok=True)
    TAG_OVERRIDES.write_text(
        json.dumps(overrides, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def parse_page(page: str) -> tuple[dict[str, str], list[str], int]:
    """从公众号文章页 HTML 抽元数据 + 正文段落；风控/非文章页/纯图直接报错。"""
    if "环境异常" in page or "去验证" in page:
        raise RuntimeError("被微信风控拦截，稍后重试或换网络环境")

    parser = fw.BodyParser()
    parser.feed(page)
    if not parser.found:
        raise RuntimeError("页面里没找到 #js_content，可能不是文章页或已被删除")

    paragraphs = fw.truncate_tail(parser.result())
    chars = sum(len(p) for p in paragraphs if not p.startswith("[图"))
    if chars < fw.IMAGE_ONLY_CHARS and len(parser.images) >= fw.IMAGE_ONLY_MIN_IMAGES:
        raise RuntimeError("图片型推文，正文做在图片里，对标库跳过不采")
    if not paragraphs:
        raise RuntimeError("正文为空")

    return fw.parse_meta(page), paragraphs, chars


def build_entry(
    url: str,
    page: str,
    *,
    school_override: dict[str, object] | None = None,
    extra_nodes: list[str] | None = None,
    taken: set[str] | None = None,
    overrides: dict[str, list[str]] | None = None,
) -> tuple[dict[str, object], str]:
    """把一页 HTML 变成 (元数据条目, 落盘正文)；不写盘，便于单测。"""
    meta, paragraphs, chars = parse_page(page)
    title = meta["title"] or paragraphs[0][:40]
    site = meta["site"]
    school = school_override or match_school(site)
    if school is None:
        raise RuntimeError(f"无法从公众号名「{site}」识别学校，请用 --school 指定 13 所校名之一")

    body = "\n".join(paragraphs)
    if overrides and url in overrides:
        nodes = merge_nodes(overrides[url], [])
    else:
        nodes = merge_nodes(auto_nodes(title, body), extra_nodes or [])
    slug = str(school["slug"])
    filename = safe_filename(title, meta["published"], url, taken)
    text = fw.render(title, paragraphs)
    entry: dict[str, object] = {
        "url": url,
        "title": title,
        "site": site,
        "school": str(school["name"]),
        "slug": slug,
        "published": meta["published"],
        "file": f"text/{slug}/{filename}",
        "chars": chars,
        "nodes": nodes,
        "fetched": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M"),
    }
    return entry, text


def fetch_one(
    client: httpx.Client,
    url: str,
    *,
    school_override: dict[str, object] | None,
    extra_nodes: list[str],
    known: list[dict[str, object]],
    force: bool,
    overrides: dict[str, list[str]] | None = None,
) -> dict[str, object] | None:
    existing = next((a for a in known if a.get("url") == url), None)
    if existing and not force:
        print(f"  跳过（已采过）：{str(existing.get('title', url))[:30]}")
        return None

    resp = client.get(url, headers=fw.HEADERS, timeout=30, follow_redirects=True)
    resp.raise_for_status()

    slug = str(school_override["slug"]) if school_override else "unknown"
    folder = TEXT_DIR / slug
    taken = {p.name for p in folder.glob("*.txt")} if folder.exists() else set()
    entry, text = build_entry(
        url, resp.text, school_override=school_override, extra_nodes=extra_nodes, taken=taken,
        overrides=overrides,
    )

    target = BENCH / str(entry["file"])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")

    # --force 重采时替换旧记录，避免同一链接出现两条
    known[:] = [a for a in known if a.get("url") != url]
    known.append(entry)
    print(
        f"  {entry['school']} | {str(entry['title'])[:36]} | {entry['chars']} 字 | "
        f"标签 {','.join(entry['nodes'])}"
    )  # type: ignore[arg-type]
    return entry


def collect_urls(args: argparse.Namespace) -> list[str]:
    chunks: list[str] = []
    if args.url:
        chunks.append(" ".join(args.url))
    if args.urls:
        path = Path(args.urls)
        if not path.exists():
            sys.exit(f"链接清单不存在：{path}")
        chunks.append(path.read_text(encoding="utf-8"))
    if args.paste:
        chunks.append(sys.stdin.read())
    if args.inbox:
        path = Path(args.inbox)
        if not path.exists():
            sys.exit(f"收件箱不存在：{path}")
        chunks.append(path.read_text(encoding="utf-8"))
    if not chunks:
        if not INBOX.exists():
            sys.exit("没有可采集的链接：把链接粘进 corpus/benchmark/13/inbox.txt，或作为参数传入。")
        chunks.append(INBOX.read_text(encoding="utf-8"))

    urls = fw.extract_links("\n".join(chunks))
    seen: set[str] = set()
    unique = [u for u in urls if not (u in seen or seen.add(u))]
    if not unique:
        sys.exit("没有可采集的链接（文本里没找到 mp.weixin.qq.com/s 链接）")
    return unique


def print_stats() -> None:
    """打印采集进度：各校篇数 + 节点分布 + 还没开张的学校。"""
    articles = load_sources()
    by_slug: dict[str, int] = {}
    by_node: dict[str, int] = {}
    for a in articles:
        by_slug[str(a.get("slug", ""))] = by_slug.get(str(a.get("slug", "")), 0) + 1
        for n in a.get("nodes", []) or []:  # type: ignore[union-attr]
            by_node[str(n)] = by_node.get(str(n), 0) + 1

    print(f"对标库（13 所）：共 {len(articles)} 篇")
    print("\n各校篇数：")
    for s in SCHOOLS:
        slug = str(s["slug"])
        mark = "（自有，可选）" if slug == "cityu-dg" else ""
        print(f"  {str(s['name']):<22} {by_slug.get(slug, 0):>3} 篇 {mark}")
    missing = [str(s["name"]) for s in SCHOOLS if str(s["slug"]) != "cityu-dg" and not by_slug.get(str(s["slug"]))]
    if missing:
        print(f"\n还没采的学校（{len(missing)}）：{'、'.join(missing)}")
    print("\n节点分布：")
    for node in NODE_ORDER:
        if by_node.get(node):
            print(f"  {node:<4} {by_node[node]:>3} 篇")
    others = {k: v for k, v in by_node.items() if k not in NODE_ORDER}
    for node, count in others.items():
        print(f"  {node:<4} {count:>3} 篇")


def retag_all() -> int:
    """按当前规则重打全部已采文章的节点标签（读落盘正文，不联网）。"""
    articles = load_sources()
    overrides = load_overrides()
    changed = 0
    for a in articles:
        if str(a.get("url", "")) in overrides:
            nodes = merge_nodes(overrides[str(a.get("url", ""))], [])
        else:
            path = BENCH / str(a.get("file", ""))
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8")
            title = str(a.get("title", ""))
            body = text[len(title):] if text.startswith(title) else text
            nodes = auto_nodes(title, body)
        if nodes != a.get("nodes"):
            a["nodes"] = nodes
            changed += 1
    save_sources(articles)
    print(f"重打标签完成：{len(articles)} 篇，其中 {changed} 篇标签有变化")
    return changed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="采集 13 所对标高校公众号推文到对标参考库（只借写法，不做事实来源）"
    )
    ap.add_argument("url", nargs="*", help="文章链接，可多个")
    ap.add_argument("--urls", help="链接清单文件，一行一个")
    ap.add_argument("--paste", action="store_true", help="从标准输入读粘贴文本，自动抽链接")
    ap.add_argument("--inbox", nargs="?", const=str(INBOX), metavar="路径",
                    help=f"读收件箱（默认 {INBOX.relative_to(KB_ROOT)}）")
    ap.add_argument("--school", help="强制指定学校（13 所之一），用于公众号名识别不出时")
    ap.add_argument("--tag", action="append", default=[], help="追加节点标签，可多次传")
    ap.add_argument("--force", action="store_true", help="覆盖已采过的同链接")
    ap.add_argument("--interval", type=float, default=1.5, help="多篇之间的间隔秒数")
    ap.add_argument("--stats", action="store_true", help="只打印采集进度，不抓取")
    ap.add_argument("--retag", action="store_true", help="按当前规则重打已采文章的节点标签，不联网")
    ap.add_argument("--set-tags", nargs=2, action="append", default=[], metavar=("URL", "标签"),
                    help="手工指定某篇的节点标签（逗号分隔，如 科研,活动），写入 tag_overrides.json 并重打")
    args = ap.parse_args(argv)

    if args.set_tags:
        overrides = load_overrides()
        for url, raw in args.set_tags:
            nodes = [n.strip() for n in raw.replace("，", ",").split(",") if n.strip()]
            overrides[url.strip()] = nodes or ["其他"]
        save_overrides(overrides)
        print(f"已写入手工标签 {len(args.set_tags)} 条 → {TAG_OVERRIDES.relative_to(KB_ROOT)}")
        retag_all()
        return 0
    if args.retag:
        retag_all()
        return 0
    if args.stats:
        print_stats()
        return 0

    school_override = None
    if args.school:
        try:
            school_override = resolve_school(args.school)
        except ValueError as exc:
            ap.error(str(exc))

    urls = collect_urls(args)
    known = load_sources()
    overrides = load_overrides()
    added: list[dict[str, object]] = []
    failures: list[tuple[str, str]] = []

    with httpx.Client() as client:
        for i, url in enumerate(urls, 1):
            print(f"[{i}/{len(urls)}] {url}")
            try:
                entry = fetch_one(
                    client, url,
                    school_override=school_override,
                    extra_nodes=list(args.tag),
                    known=known,
                    force=args.force,
                    overrides=overrides,
                )
                if entry:
                    added.append(entry)
                    save_sources(known)  # 逐篇落盘：中途断了重跑只补没采完的
            except (httpx.HTTPError, RuntimeError, OSError) as exc:
                print(f"  ✗ 失败：{exc}", file=sys.stderr)
                failures.append((url, str(exc)))
            if i < len(urls):
                time.sleep(args.interval)

    if added:
        print(f"\n入库 {len(added)} 篇 → {BENCH.relative_to(KB_ROOT)}")
        print("看进度：uv run python tools/fetch_benchmark.py --stats")
    if failures:
        print(f"\n{len(failures)} 篇失败：", file=sys.stderr)
        for url, err in failures:
            print(f"  {url}\n    {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
