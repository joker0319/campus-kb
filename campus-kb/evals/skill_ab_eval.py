"""三个 skill 的 A/B 成对盲评与符号检验：对标写法参考到底有没有用。

为什么需要这一层：前面已经有「单稿打分」（judge_eval），但单稿绝对分对细微差异不敏感，
也说不清「加上对标参考 / 参考卡」是稳定变好还是没差。这里做同题成对比较：

    A（基线）＝ 只用本校素材与口径，屏蔽对标写法参考与跨校参考卡
    B（完整版）＝ 当前线上提示词（对标写法参考 + 节点选题卡 / 标题范式卡）

流程：
1. 每条用例用同一套参数各生成一份 A、B 稿（同模型、同素材）；
2. 以固定种子为每条用例随机决定左右顺序（稿件一 / 稿件二），盲评模型只看到
   需求、本校素材与两份匿名稿，选出更好的一份或判平（tie）；
3. 把「稿件一/二」的胜负还原回 A/B，对每个 skill 做精确双侧符号检验
   （只统计非平局：H0 为 B 胜率 50%；n 对里 B 胜 k 次，p = 2·Σ C(n,i)/2ⁿ）。

设计取舍：
- 盲评模型复用 judge_eval 的独立配置（JUDGE_*），也可回落到当前模型；
- 屏蔽参考用上下文管理器临时清空 skills 里的对标参考入口，不改 skill 公开签名；
- 18 条用例（每 skill 6 条）：6 对全胜时精确双侧 p = 0.031 < 0.05，
  是符号检验在当前成本下能给出显著性结论的最小样本量；
- 评分严格：winner 不是 1/2/tie 直接判无效，不替评审模型兜底。

用法见 evals/runner.py：
    python -m evals.runner --only ab
    python -m evals.runner --only ab --json
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from api import compose, deepseek, skills

from . import judge_eval

CASES_PATH = Path(__file__).with_name("skill_cases.json")
SKILLS = ("plan", "news", "speech")
SKILL_NAMES = {"plan": "内容策划", "news": "新闻稿", "speech": "校长致辞"}
SKILL_SHORT = {"plan": "策划", "news": "新闻稿", "speech": "致辞"}
ORDER_SEED = "skill-ab-v1"
# 盲评必须看到与生成模型完全相同的素材（约 24 块 / 最多 ~10k 字符）。
# 曾按 3500 字截断，导致评委看不到 A10 之后的块，把 B 合法引用的 [A10][A11]、
# 学费/住宿费等后段事实误判为「素材外编造」——核验类截断等于制造假阳性。
MATERIAL_LIMIT = 20000
REASON_LIMIT = 120
WINNERS = ("1", "2", "tie")
ALPHA = 0.05

AB_SYSTEM = """你是香港城市大学（东莞）媒体传讯处的终审编辑，现在做一次成对盲评：
同一需求下有两份匿名稿件（稿件一、稿件二），请判断哪一份更适合直接发布。

只依据给出的【需求】【本校素材与口径】【稿件一】【稿件二】比较，不要猜测哪份来自哪个版本，
也不要假设先出现或更长的更好。依次看五个方面：
- 需求贴合：是否回应了节点/平台/场合与侧重要求，内容是否可执行（策划）或完整成文（新闻稿、致辞）；
- 事实有据：人名、职务、日期、数字、成果能否落到素材，是否编造素材外的具体事实；
- 口径合规：校名首次全称、港澳台表述、领导职务、禁用词与称谓是否准确；
- 结构完整：标题、导语/称呼、分节符合体裁，无半句、无占位、无重复；
- 语气得体：符合高校官方账号的稳重与亲和，不堆砌通稿腔，不口语化过头。

一方明显更好就选它；差距很小、各有明显优劣或难分高下时选 tie。
只输出 JSON 对象，不要 markdown 代码块：
{"winner": "1" | "2" | "tie", "reason": "不超过 60 字的中文理由"}
"""

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.S)


# ---------------------------------------------------------------- 用例集

def load_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    """读 A/B 用例集；缺字段直接报错，避免静默漏评。"""
    source = Path(path) if path else CASES_PATH
    data = json.loads(source.read_text(encoding="utf-8"))
    cases = data.get("cases") or []
    if not cases:
        raise ValueError(f"用例集为空：{source}")
    seen: set[str] = set()
    for case in cases:
        cid = str(case.get("id") or "").strip()
        if not cid:
            raise ValueError(f"用例缺 id：{case}")
        if cid in seen:
            raise ValueError(f"用例 id 重复：{cid}")
        seen.add(cid)
        skill = case.get("skill")
        if skill not in SKILLS:
            raise ValueError(f"用例 {cid} 的 skill 不支持：{skill}")
        params = case.get("params")
        if not isinstance(params, dict) or not params:
            raise ValueError(f"用例 {cid} 缺少 params")
        needed = {
            "plan": ("node",),
            "news": ("who", "what"),
            "speech": ("occasion",),
        }[skill]
        for key in needed:
            if not str(params.get(key) or "").strip():
                raise ValueError(f"用例 {cid} 缺少参数 {key}")
    return cases


def describe_case(case: dict[str, Any]) -> str:
    """把用例参数改写成盲评模型能读懂的需求说明（不带 A/B 版本信息）。"""
    p = case.get("params") or {}
    skill = case["skill"]
    if skill == "plan":
        platform = {"wechat": "公众号", "xhs": "小红书"}.get(str(p.get("platform") or "wechat"), str(p.get("platform") or ""))
        lines = [
            f"任务：内容策划（输出 {p.get('count', 5)} 条选题，不写正文、不写大纲）",
            f"节点：{p.get('node', '')}",
            f"档期：{p.get('period') or '未指定'}",
            f"平台：{platform}",
            f"侧重方向：{p.get('focus') or '无'}",
        ]
        return "\n".join(lines)
    if skill == "news":
        fields = [
            ("人物/主体", "who"), ("事件", "what"), ("时间", "when"), ("地点", "where"),
            ("成果/亮点", "result"), ("背景/补充", "background"), ("额外要求", "requirements"),
        ]
        lines = ["任务：新闻稿（公众号）"]
        for label, key in fields:
            if str(p.get(key) or "").strip():
                lines.append(f"{label}：{str(p.get(key)).strip()}")
        return "\n".join(lines)
    fields = [
        ("场合", "occasion"), ("活动/主题", "event"), ("讲话人", "speaker"),
        ("讲话人姓名", "speaker_name"), ("时间", "date"), ("地点", "place"),
        ("听众", "audience"), ("要提到的亮点", "highlights"), ("篇幅要求", "length"),
        ("其他要求", "requirements"),
    ]
    lines = ["任务：校长致辞"]
    for label, key in fields:
        if str(p.get(key) or "").strip():
            lines.append(f"{label}：{str(p.get(key)).strip()}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 盲评解析

def parse_ab_judgment(raw: str) -> dict[str, str]:
    """严格解析成对盲评输出：winner 只能是 1 / 2 / tie，否则抛 ValueError。"""
    text = _FENCE_RE.sub("", (raw or "").strip()).strip()
    if not (text.startswith("{") and text.endswith("}")):
        first, last = text.find("{"), text.rfind("}")
        if first == -1 or last <= first:
            raise ValueError("盲评输出不是 JSON 对象")
        text = text[first:last + 1]
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"盲评输出不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("盲评输出不是 JSON 对象")
    winner_raw = data.get("winner")
    if isinstance(winner_raw, bool):
        raise ValueError(f"盲评 winner 非法：{winner_raw!r}")
    winner = str(winner_raw).strip().lower() if winner_raw is not None else ""
    if winner not in WINNERS:
        raise ValueError(f"盲评 winner 非法（应为 1/2/tie）：{winner_raw!r}")
    reason = str(data.get("reason") or "").strip()[:REASON_LIMIT]
    return {"winner": winner, "reason": reason}


def decode_winner(judge_winner: str, order: str) -> str:
    """把「稿件一/二」的胜负还原成 A/B 版本；平局保留 tie。"""
    if judge_winner == "tie":
        return "tie"
    if judge_winner == "1":
        return order[0]
    if judge_winner == "2":
        return order[1]
    raise ValueError(f"未知盲评结果：{judge_winner}")


def randomize_order(case_id: str, seed: str = ORDER_SEED) -> str:
    """按固定种子给每条用例随机决定左右顺序（AB 或 BA），保证可复现且无位置偏置。"""
    digest = hashlib.sha256(f"{seed}:{case_id}".encode("utf-8")).digest()
    return "AB" if digest[0] % 2 == 0 else "BA"


# ---------------------------------------------------------------- 提示词

def build_ab_messages(
    case: dict[str, Any],
    texts: dict[str, str],
    material_context: str,
    order: str,
) -> list[dict[str, str]]:
    """把需求、同一份本校素材与两份匿名稿打包成盲评输入（不出现 A/B/版本字样）。"""
    first, second = (texts[order[0]], texts[order[1]])
    payload = {
        "技能": SKILL_NAMES[case["skill"]],
        "需求": describe_case(case),
        "本校素材与口径": (material_context or "（无检索素材）")[:MATERIAL_LIMIT],
        "稿件一": first,
        "稿件二": second,
    }
    return [
        {"role": "system", "content": AB_SYSTEM},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
    ]


# ---------------------------------------------------------------- A/B 生成

@contextmanager
def _without_references() -> Iterator[None]:
    """A 基线：临时屏蔽对标写法参考与跨校参考卡，退出后恢复原函数。"""
    saved = (
        skills.benchmark_refs,
        skills._plan_card_block,
        skills.title_pattern_block,
    )
    skills.benchmark_refs = lambda *a, **k: []  # type: ignore[assignment]
    skills._plan_card_block = lambda *a, **k: ""  # type: ignore[assignment]
    skills.title_pattern_block = lambda *a, **k: ""  # type: ignore[assignment]
    try:
        yield
    finally:
        (
            skills.benchmark_refs,
            skills._plan_card_block,
            skills.title_pattern_block,
        ) = saved


async def _call_skill(
    case: dict[str, Any],
    rules: list[dict[str, Any]],
    settings: deepseek.Settings,
    client: Any = None,
) -> dict[str, Any]:
    params = dict(case["params"])
    if case["skill"] == "plan":
        return await skills.plan_content(rules=rules, settings=settings, client=client, **params)
    if case["skill"] == "news":
        return await skills.write_news(rules=rules, settings=settings, client=client, **params)
    return await skills.write_speech(rules=rules, settings=settings, client=client, **params)


async def generate_arm(
    case: dict[str, Any],
    arm: str,
    rules: list[dict[str, Any]],
    settings: deepseek.Settings,
    *,
    client: Any = None,
) -> dict[str, Any]:
    """生成一版稿件：arm=A 屏蔽对标参考，arm=B 走当前完整提示词。"""
    if arm not in ("A", "B"):
        raise ValueError(f"未知版本：{arm}")
    if arm == "A":
        with _without_references():
            data = await _call_skill(case, rules, settings, client)
    else:
        data = await _call_skill(case, rules, settings, client)
    text = str(data.get("markdown") or data.get("plain") or "").strip()
    if not text:
        raise ValueError(f"{case['id']} 的 {arm} 版成稿为空")
    return {"text": text, "references": list(data.get("references") or [])}


def _material_query(case: dict[str, Any]) -> str:
    """与 skills.py 实际检索用的查询式保持一致，用于给盲评模型提供同一份事实底稿。"""
    p = case.get("params") or {}
    if case["skill"] == "plan":
        return f"{p.get('node', '')} {p.get('focus', '')}".strip()
    if case["skill"] == "news":
        # 新闻稿内部走 compose_article(topic=brief)，检索输入是整段五要素简报而非关键词拼接
        return skills.news_topic(
            str(p.get("who") or ""), str(p.get("what") or ""),
            when=str(p.get("when") or ""), where=str(p.get("where") or ""),
            result=str(p.get("result") or ""), background=str(p.get("background") or ""),
            requirements=str(p.get("requirements") or ""),
        )
    keys = ("occasion", "event", "highlights", "speaker")
    return " ".join(str(p.get(k) or "").strip() for k in keys if str(p.get(k) or "").strip())


def material_context(case: dict[str, Any], rules: list[dict[str, Any]]) -> str:
    """统一检索一次本校素材与口径，两份稿与盲评共用，避免素材差异干扰比较。"""
    blocks, rule_items, _meta = compose.gather_material(_material_query(case), rules or [])
    return compose.build_context(blocks, rule_items)


# ---------------------------------------------------------------- 评审

class ABJudge:
    """成对盲评客户端：复用 judge_eval 的评审模型配置与 deepseek.chat 入口。"""

    def __init__(
        self,
        settings: deepseek.Settings,
        *,
        client: Any = None,
    ) -> None:
        self.settings = judge_eval.judge_settings(settings)
        self.client = client

    async def judge(
        self,
        case: dict[str, Any],
        texts: dict[str, str],
        material_context: str,
        order: str,
    ) -> dict[str, str]:
        messages = build_ab_messages(case, texts, material_context, order)
        message = await deepseek.chat(
            self.settings, messages, temperature=0.0, json_mode=True, timeout=120,
            client=self.client, error_label="盲评模型调用失败",
        )
        return parse_ab_judgment(message.get("content") or "")


async def run_case(
    case: dict[str, Any],
    rules: list[dict[str, Any]],
    settings: deepseek.Settings,
    *,
    client: Any = None,
    order: str | None = None,
) -> dict[str, Any]:
    """同题生成 A/B 两版，随机盲评并还原胜负，返回一行结果。"""
    order = order or randomize_order(case["id"])
    if order not in ("AB", "BA"):
        raise ValueError(f"order 只能是 AB 或 BA：{order}")
    material = material_context(case, rules)
    arm_a = await generate_arm(case, "A", rules, settings, client=client)
    arm_b = await generate_arm(case, "B", rules, settings, client=client)
    texts = {"A": arm_a["text"], "B": arm_b["text"]}
    judged = await ABJudge(settings, client=client).judge(case, texts, material, order)
    winner = decode_winner(judged["winner"], order)
    return {
        "id": case["id"],
        "skill": case["skill"],
        "label": case.get("label", ""),
        "order": order,
        "judgeWinner": judged["winner"],
        "winner": winner,  # A / B / tie
        "reason": judged["reason"],
        "references": {"A": len(arm_a["references"]), "B": len(arm_b["references"])},
        "texts": texts,
    }


# ---------------------------------------------------------------- 符号检验与汇总

def sign_test(b_wins: int, a_wins: int) -> dict[str, Any]:
    """精确双侧符号检验：只统计非平局对，H0 为 B 与 A 胜率各 50%。"""
    if b_wins < 0 or a_wins < 0:
        raise ValueError("胜场数不能为负")
    n = b_wins + a_wins
    if n == 0:
        return {"n": 0, "k": 0, "pValue": 1.0, "significant": False}
    tail = sum(math.comb(n, i) for i in range(0, min(b_wins, a_wins) + 1))
    p = min(1.0, 2 * tail / (2 ** n))
    return {"n": n, "k": b_wins, "pValue": round(p, 4), "significant": p < ALPHA}


def _tally(rows: list[dict[str, Any]], *, suite: str | None = None) -> dict[str, Any]:
    pairs = [r for r in rows if r.get("winner") in ("A", "B", "tie")]
    a_wins = sum(1 for r in pairs if r["winner"] == "A")
    b_wins = sum(1 for r in pairs if r["winner"] == "B")
    ties = sum(1 for r in pairs if r["winner"] == "tie")
    test = sign_test(b_wins, a_wins)
    out: dict[str, Any] = {
        "pairs": len(pairs),
        "aWins": a_wins,
        "bWins": b_wins,
        "ties": ties,
        "decided": test["n"],
        "bWinRate": round(b_wins / test["n"], 3) if test["n"] else 0.0,
        "pValue": test["pValue"],
        "significant": test["significant"],
    }
    if suite:
        out = {"suite": suite, **out}
    return out


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总：整体与分 skill 的胜负、B 胜率及双侧符号检验 p 值。"""
    summary = _tally(rows, suite="ab")
    summary["cases"] = len(rows)
    summary["errors"] = sum(1 for r in rows if r.get("winner") not in ("A", "B", "tie"))
    summary["bySkill"] = {
        skill: _tally([r for r in rows if r.get("skill") == skill])
        for skill in SKILLS
    }
    return summary


def print_table(rows: list[dict[str, Any]]) -> None:
    """终端明细：每条用例的左右顺序、胜者与理由。"""
    print(f"{'用例':<18}{'技能':<6}{'顺序':<5}{'胜者':<7}理由")
    print("-" * 92)
    for r in rows:
        skill = SKILL_NAMES.get(r.get("skill", ""), r.get("skill", ""))
        if r.get("winner") not in ("A", "B", "tie"):
            print(f"{r.get('id', ''):<18}{skill:<6}--  执行失败：{str(r.get('error', ''))[:48]}")
            continue
        mark = {"A": "A（基线）", "B": "B（完整）", "tie": "平局"}[r["winner"]]
        print(f"{r['id']:<18}{skill:<6}{r.get('order', ''):<5}{mark:<9}{str(r.get('reason', ''))[:52]}")
