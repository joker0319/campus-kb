#!/usr/bin/env python3
"""三个 skill 的命令行入口：内容策划 / 新闻稿 / 校长致辞。

skill 直接调本脚本（进程内跑，不用登录），结果落成 Markdown 草稿文件，
stdout 输出一份 JSON：{kind, title, draftPath, markdown, references, ...}。

用法：
    uv run python tools/skill_cli.py plan --node 圣诞 --period 2026-12 --count 5
    uv run python tools/skill_cli.py news --who "香港城市大学（东莞）" \\
        --when 2026-12-20 --where 松山湖 --what "举行××论坛" --result "签署合作协议"
    uv run python tools/skill_cli.py speech --occasion 开学典礼 --event "2027 年开学典礼" \\
        --speaker 校长 --audience "2027 级新生" --highlights "学校科研进展…"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

# skill 常被短进程反复调用：默认关掉本地向量模型（缺失时每次要重试下载、白等几十秒）。
# 需要稠密检索时显式 CAMPUS_EMBEDDING=auto 覆盖即可。
os.environ.setdefault("CAMPUS_EMBEDDING", "off")

KB_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KB_ROOT))

import checker  # noqa: E402
from api import deepseek, skills  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="内容策划 / 新闻稿 / 校长致辞，结果落草稿文件")
    sub = ap.add_subparsers(dest="kind", required=True)

    plan = sub.add_parser("plan", help="内容策划：按节点给选题清单")
    plan.add_argument("--node", required=True, help="节点：开学/毕业/招生/五一/十一/圣诞/校庆/科研/活动")
    plan.add_argument("--period", default="", help="档期，如 2026-12")
    plan.add_argument("--platform", default="wechat", choices=["wechat", "xhs"])
    plan.add_argument("--count", type=int, default=5, help="选题条数（1–12）")
    plan.add_argument("--focus", default="", help="侧重方向")

    news = sub.add_parser("news", help="新闻稿：谁在何时何地做了什么")
    news.add_argument("--who", required=True, help="人物/主体")
    news.add_argument("--what", required=True, help="做了什么/发生了什么事")
    news.add_argument("--when", default="")
    news.add_argument("--where", default="")
    news.add_argument("--result", default="", help="成果/亮点")
    news.add_argument("--background", default="")
    news.add_argument("--requirements", default="")

    speech = sub.add_parser("speech", help="校长致辞：绑定活动内容")
    speech.add_argument("--occasion", required=True, help="场合：开学典礼/毕业典礼/签约/揭牌/论坛/校庆等")
    speech.add_argument("--event", default="", help="活动名称或主题")
    speech.add_argument("--speaker", default="校长", help="讲话人职务")
    speech.add_argument("--speaker-name", default="", help="讲话人姓名（可空）")
    speech.add_argument("--date", default="")
    speech.add_argument("--place", default="")
    speech.add_argument("--audience", default="")
    speech.add_argument("--highlights", default="", help="要提到的活动亮点/学校进展")
    speech.add_argument("--length", default="", help="篇幅要求，如 1200 字 / 8 分钟")
    speech.add_argument("--requirements", default="")
    return ap


async def _run(args: argparse.Namespace) -> dict:
    rules, _skipped = checker.load_rules()
    if args.kind == "plan":
        return await skills.plan_content(
            args.node, period=args.period, platform=args.platform,
            count=args.count, focus=args.focus, rules=rules,
        )
    if args.kind == "news":
        return await skills.write_news(
            args.who, args.what, when=args.when, where=args.where, result=args.result,
            background=args.background, requirements=args.requirements, rules=rules,
        )
    return await skills.write_speech(
        args.occasion, event=args.event, speaker=args.speaker, speaker_name=args.speaker_name,
        date=args.date, place=args.place, audience=args.audience, highlights=args.highlights,
        length=args.length, requirements=args.requirements, rules=rules,
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        result = asyncio.run(_run(args))
    except deepseek.DeepSeekNotConfigured as exc:
        print(f"未配置模型密钥：{exc}", file=sys.stderr)
        return 2
    except deepseek.DeepSeekUnavailable as exc:
        print(f"模型调用失败：{exc}", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"参数不正确：{exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
