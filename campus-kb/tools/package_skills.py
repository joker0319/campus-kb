#!/usr/bin/env python3
"""把三个 skill 打成一个可给别人的独立安装包（zip）。

包内自带精简运行核心（api、rules、语料文本、对标卡），别人不需要本仓库，
只要能跑 SKILL.md 的智能体（Claude Code / Codex / Cursor 等）+ Python 环境。

用法：
    uv run python tools/package_skills.py
    uv run python tools/package_skills.py --out dist/campus-skills.zip
"""

from __future__ import annotations

import argparse
import shutil
import tempfile
import zipfile
from pathlib import Path

KB = Path(__file__).resolve().parent.parent
REPO = KB.parent
SKILLS_SRC = REPO / ".workbuddy" / "skills"
SKILL_NAMES = ("campus-content-plan", "campus-news-release", "campus-principal-speech")

PYPROJECT = """[project]
name = "campus-skills-runtime"
version = "0.1.0"
description = "校园内容三个 skill 的运行核心"
requires-python = ">=3.11"
dependencies = [
    "httpx>=0.28.1",
    "pydantic-settings>=2.16.3",
]
"""

ENV_EXAMPLE = """# 填入自己的 DeepSeek API 密钥（https://platform.deepseek.com）
DEEPSEEK_API_KEY=sk-your-key-here

# 可选：模型名与接口地址，保持默认即可
DEEPSEEK_MODEL=deepseek-chat
DEEPSEEK_BASE_URL=https://api.deepseek.com

# 只走关键词检索，不下载本地向量模型（独立包默认）
CAMPUS_EMBEDDING=off
"""

INSTALL_SH = r"""#!/usr/bin/env bash
# 校园内容三个 skill 一键安装（macOS / Linux）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
KB_HOME="$HOME/.campus-skills/campus-kb"
SKILLS_DIR=""

while [ $# -gt 0 ]; do
  case "$1" in
    --skills-dir) SKILLS_DIR="$2"; shift 2 ;;
    *) echo "未知参数：$1"; exit 2 ;;
  esac
done

echo "==> 1/4 安装运行核心到 $KB_HOME"
mkdir -p "$HOME/.campus-skills"
OLD_ENV=""
if [ -f "$KB_HOME/.env" ]; then
  OLD_ENV="$(mktemp)"
  cp "$KB_HOME/.env" "$OLD_ENV"
fi
rm -rf "$KB_HOME"
cp -R "$SCRIPT_DIR/campus-kb" "$KB_HOME"

if [ -n "$OLD_ENV" ]; then
  cp "$OLD_ENV" "$KB_HOME/.env"
  rm -f "$OLD_ENV"
else
  cp "$KB_HOME/.env.example" "$KB_HOME/.env"
  printf "请输入 DeepSeek API Key（直接回车则稍后手动填 %s/.env）：" "$KB_HOME"
  read -r KEY || true
  if [ -n "${KEY:-}" ]; then
    python3 - "$KB_HOME/.env" "$KEY" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
key = sys.argv[2].strip()
lines = p.read_text(encoding="utf-8").splitlines()
lines = [f"DEEPSEEK_API_KEY={key}" if l.startswith("DEEPSEEK_API_KEY=") else l for l in lines]
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
  fi
fi

echo "==> 2/4 检查 uv"
if ! command -v uv >/dev/null 2>&1; then
  if [ -x "$HOME/.local/bin/uv" ]; then
    export PATH="$HOME/.local/bin:$PATH"
  else
    echo "未检测到 uv，正在安装（astral.sh 官方脚本）…"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
fi

echo "==> 3/4 预装运行依赖"
(cd "$KB_HOME" && uv run python tools/skill_cli.py --help >/dev/null)

echo "==> 4/4 安装三个 skill"
TARGET="${SKILLS_DIR:-$HOME/.claude/skills}"
mkdir -p "$TARGET"
for name in campus-content-plan campus-news-release campus-principal-speech; do
  rm -rf "$TARGET/$name"
  cp -R "$SCRIPT_DIR/skills/$name" "$TARGET/$name"
done

echo ""
echo "✅ 安装完成"
echo "  运行核心：$KB_HOME"
echo "  三个 skill 已放到：$TARGET"
echo "  如果用的是 Claude Code，直接重启后说「用 campus-news-release 写一篇新闻稿」即可。"
echo "  其他工具请把这 3 个文件夹复制到它的 skills 目录，或重跑：bash install.sh --skills-dir <目录>"
echo "  还没填密钥的话：编辑 $KB_HOME/.env 的 DEEPSEEK_API_KEY。"
"""

README = """# 校园内容 skills 独立安装包

给没有本项目仓库 / 平台的人使用：三个 skill 加一份精简运行核心，装好就能让支持 SKILL.md 的 AI 智能体写稿。

## 包含什么

- `skills/campus-content-plan/`：内容策划（按节点出选题清单）
- `skills/campus-news-release/`：新闻稿（谁、何时、何地、做了什么）
- `skills/campus-principal-speech/`：校长致辞（绑定具体活动内容）
- `campus-kb/`：运行核心（语料文本、写作规范、成稿流水线、对标写法卡；不含图片和网页）
- `install.sh`：一键安装脚本（macOS / Linux）

## 使用前提

1. 一个会读 `SKILL.md` 的 AI 智能体：Claude Code、Codex CLI、Cursor 等（WorkBuddy 也行）。
2. 有 `uv`（脚本会自动安装；它会在需要时自动下载 Python 3.11+）和网络（调用 DeepSeek 接口）。
3. 自己的 DeepSeek API Key（在 https://platform.deepseek.com 申请）。

## 安装（macOS / Linux）

```bash
unzip campus-skills.zip
cd campus-skills
bash install.sh
```

脚本会：
1. 把运行核心放到 `~/.campus-skills/campus-kb`（首次会让你填 DeepSeek API Key，可跳过）；
2. 装好运行依赖（`uv`）；
3. 把三个 skill 复制到 `~/.claude/skills`（Claude Code 的个人技能目录）。

如果用的是别的智能体（技能目录不是 `~/.claude/skills`）：

```bash
bash install.sh --skills-dir /你的智能体的/skills目录
```

## 安装（Windows）

1. 先装 uv：`powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`（或 `pip install uv`）。
2. 把压缩包里的 `campus-kb` 复制到 `%USERPROFILE%\\.campus-skills\\campus-kb`。
3. 复制里面的 `.env.example` 为 `.env`，填上 `DEEPSEEK_API_KEY=sk-...`。
4. 把 `skills` 下的三个文件夹复制到你的智能体的 skills 目录（Claude Code 是 `%USERPROFILE%\\.claude\\skills`）。
5. 验证：`cd %USERPROFILE%\\.campus-skills\\campus-kb` 然后 `uv run python tools/skill_cli.py --help`。

## 怎么用

装好后，在智能体对话里直接说需求即可（它会自动选中对应 skill）：

- 「按开学节点做 5 个公众号选题」
- 「写一篇新闻稿：香港城市大学（东莞）2026 年 12 月 18 日在松山湖举行招生宣讲会，吸引 300 多名学生和家长参加」
- 「帮我写一篇 2027 年开学典礼的校长致辞，面向新生，要提到学校科研进展」

每次生成都会把草稿保存为 Markdown：
`~/.campus-skills/campus-kb/data/skill-drafts/plan|news|speech-<时间>.md`

## 手动运行（排查用）

```bash
cd ~/.campus-skills/campus-kb
uv run python tools/skill_cli.py plan --node 开学 --period 2026-09 --count 5
uv run python tools/skill_cli.py news --who "香港城市大学（东莞）" --what "举行××论坛"
uv run python tools/skill_cli.py speech --occasion 开学典礼 --event "2027 年开学典礼"
```

失败排查：
- `未配置模型密钥`：检查 `~/.campus-skills/campus-kb/.env` 的 `DEEPSEEK_API_KEY`。
- `模型调用失败`：网络或 DeepSeek 服务问题，重试一次。
- 没生成文件 / 提示找不到 uv：重跑 `bash install.sh`。

## 说明

- 事实只来自包内本校语料 + 你给的要素；缺依据的会写成泛化表述，重要人名、职务、数字请生成后人工核对。
- 对标文章只用于学写法，不会在成稿里出现对标学校名称或数据。
- 包内只有文本语料，不含配图、网页前端、校稿台界面。
"""


def _rewrite_skill(text: str) -> str:
    """把仓库内路径/WorkBuddy 专属工具的说法改写成独立安装包可用的。"""
    text = text.replace(
        "在仓库根目录执行",
        "在运行核心目录执行（独立安装包默认 `~/.campus-skills/campus-kb`，也可用环境变量 `CAMPUS_KB` 指定）",
    )
    text = text.replace(
        "cd campus-kb && uv run python tools/skill_cli.py",
        'cd "${CAMPUS_KB:-$HOME/.campus-skills/campus-kb}" && uv run python tools/skill_cli.py',
    )
    text = text.replace("`campus-kb/data/skill-drafts/", "`data/skill-drafts/")
    text = text.replace("`campus-kb/.env`", "`~/.campus-skills/campus-kb/.env`")
    text = text.replace(
        "- 用 `present_files` 展示 `draftPath` 草稿文件。",
        "- 告诉用户 `draftPath` 指向的草稿文件（能展示文件就展示）。",
    )
    text = text.replace(
        "- `present_files` 展示 `draftPath`。",
        "- 把 `draftPath` 指向的草稿文件交给用户（能展示文件就展示）。",
    )
    if "present_files" in text or "cd campus-kb" in text:
        raise ValueError("SKILL.md 里还有未替换的仓库/平台专属写法")
    return text


def build(out: Path) -> Path:
    stage = Path(tempfile.mkdtemp(prefix="campus-skills-"))
    try:
        root = stage / "campus-skills"
        kb = root / "campus-kb"
        kb.mkdir(parents=True)

        # 运行核心
        shutil.copytree(
            KB / "api", kb / "api", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
        )
        (kb / "tools").mkdir()
        shutil.copy2(KB / "tools" / "skill_cli.py", kb / "tools" / "skill_cli.py")
        shutil.copy2(KB / "checker.py", kb / "checker.py")
        shutil.copytree(KB / "rules", kb / "rules")
        (kb / "corpus").mkdir()
        shutil.copytree(KB / "corpus" / "text", kb / "corpus" / "text")
        shutil.copytree(
            KB / "corpus" / "benchmark" / "13",
            kb / "corpus" / "benchmark" / "13",
            ignore=shutil.ignore_patterns("inbox.txt", "tag_overrides.json"),
        )
        for name in ("style_profiles.json", "authority.json", "xhs_account.json"):
            src = KB / name
            if src.exists():
                shutil.copy2(src, kb / name)
        (kb / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
        (kb / ".env.example").write_text(ENV_EXAMPLE, encoding="utf-8")
        (kb / "data").mkdir()

        # 三个 skill
        for name in SKILL_NAMES:
            src = SKILLS_SRC / name / "SKILL.md"
            dst = root / "skills" / name / "SKILL.md"
            dst.parent.mkdir(parents=True)
            dst.write_text(_rewrite_skill(src.read_text(encoding="utf-8")), encoding="utf-8")

        (root / "install.sh").write_text(INSTALL_SH, encoding="utf-8")
        (root / "install.sh").chmod(0o755)
        (root / "README.md").write_text(README, encoding="utf-8")

        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            out.unlink()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    zf.write(p, p.relative_to(stage))
        return out
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="打包三个 skill 为独立安装包")
    ap.add_argument("--out", default=str(REPO / "dist" / "campus-skills.zip"))
    args = ap.parse_args()
    path = build(Path(args.out))
    mb = path.stat().st_size / 1024 / 1024
    print(f"已生成 {path}（{mb:.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
