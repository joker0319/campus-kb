"""对标库采集工具（13 校公众号）的单元测试。

不联网：用构造的公众号文章 HTML 验证学校识别、节点打标、落盘与去重。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tools import fetch_benchmark as fb

PAGE = """<html><head>
<meta property="og:title" content="从湾区而来，向世界进发：港城大（东莞）举行2026年开学典礼" />
<meta property="og:site_name" content="香港城市大学（东莞）" />
</head><body>
<div class="rich_media_area">
  <em id="publish_time" class="rich_media_meta">2026-09-02</em>
  <div class="rich_media_content" id="js_content">
    <p>点击上方蓝字关注我们</p>
    <p>9月2日，香港城市大学（东莞）2026年开学典礼在松山湖举行。</p>
    <p>1301名新生参加开学典礼。</p>
    <p>长按识别二维码关注</p>
  </div>
  <div class="recommend">推荐位不该出现</div>
</div></body></html>"""


def _fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    bench = tmp_path / "bench"
    text_dir = bench / "text"
    monkeypatch.setattr(fb, "BENCH", bench)
    monkeypatch.setattr(fb, "TEXT_DIR", text_dir)
    monkeypatch.setattr(fb, "SOURCES", bench / "sources.json")
    monkeypatch.setattr(fb, "TAG_OVERRIDES", bench / "tag_overrides.json")
    return bench, text_dir


class TestMatchSchool:
    def test_全名与括号差异都能识别(self) -> None:
        assert fb.match_school("清华大学")["slug"] == "tsinghua"  # type: ignore[index]
        assert fb.match_school("香港中文大学(深圳)")["slug"] == "cuhk-sz"  # type: ignore[index]
        assert fb.match_school("香港中文大学深圳")["slug"] == "cuhk-sz"  # type: ignore[index]
        assert fb.match_school("北师港浸大")["slug"] == "uic"  # type: ignore[index]

    def test_未知公众号返回空(self) -> None:
        assert fb.match_school("某培训机构") is None
        assert fb.match_school("") is None

    def test_长短名不要误伤(self) -> None:
        # 短英文别名 UIC 只做精确匹配，不能把含 uic 子串的奇怪名字当成 UIC
        assert fb.match_school("MUSICAL HOUSE") is None


class TestAutoNodes:
    def test_标题命中优先并按节点顺序返回(self) -> None:
        assert fb.auto_nodes("2026年开学典礼举行", "正文无关") == ["开学"]
        assert fb.auto_nodes("五一假期怎么过", "一起劳动最光荣") == ["五一"]

    def test_标题没中就从正文里找(self) -> None:
        assert fb.auto_nodes("无题", "学校举行毕业典礼，校长致辞") == ["毕业"]

    def test_都没命中归其他(self) -> None:
        assert fb.auto_nodes("无题", "一些普通文字") == ["其他"]

    def test_十一不误伤第十一届与十一月(self) -> None:
        assert fb.auto_nodes("第十一届研究生毕业典礼", "典礼于11月22日举行") == ["毕业"]
        assert fb.auto_nodes("国庆假期校园开放", "欢迎参观") == ["十一"]

    def test_正文零散词不误打科研活动(self) -> None:
        # 「合作」在正文出现一次不该标活动，「院士」一次不该标科研
        nodes = fb.auto_nodes("与某市签订合作协议", "双方将开展合作，院士出席")
        assert "活动" in nodes  # 标题命中签约/合作类
        assert fb.auto_nodes("校园随手拍", "合作一次，院士一位") == ["其他"]

    def test_正文只认导语_长文后半段不误打(self) -> None:
        # 长文主题词在导语：算；只在正文深处（如往期回顾、背景段）：不算
        assert fb.auto_nodes("无题", "学校举行毕业典礼，校长致辞") == ["毕业"]
        far = "无关开头。" + "校园生活记录。" * 60 + "科研团队发布研究成果。"
        assert fb.auto_nodes("西浦羽绒服来了", far) == ["其他"]

    def test_导语里的泛词不误打(self) -> None:
        # 「学术/成果/排名」这类泛词不再作为导语兜底词
        assert fb.auto_nodes("校园随手拍", "校园学术氛围浓厚，成果展示与排名说明") == ["其他"]

    def test_假子串不误伤(self) -> None:
        # 「创新生态」含「新生」，「迎新春」含「迎新」，都不该标开学
        assert fb.auto_nodes("看见AI时代的创新生态", "无") == ["其他"]
        assert fb.auto_nodes("马年迎新春", "骏马迎春") == ["其他"]

    def test_导语泛词不误标校友故事(self) -> None:
        # 校友故事导语里提到「20周年校庆系列活动」不标校庆；「科研团队」等明确词才标
        body = "西交利物浦大学20周年校庆系列活动走进欧洲，校友们分享求学回忆。"
        assert fb.auto_nodes("校友故事｜那些后来才明白的事", body) == ["其他"]

    def test_假子串不误伤(self) -> None:
        # 「创新生态」含「新生」，「迎新春」含「迎新」，都不该标开学
        assert fb.auto_nodes("看见AI时代的创新生态", "无") == ["其他"]
        assert fb.auto_nodes("马年迎新春", "骏马迎春") == ["其他"]

    def test_导语泛词不误标校友故事(self) -> None:
        # 校友故事导语里提到「20周年校庆系列活动」不标校庆；「科研团队」等明确词才标
        body = "西交利物浦大学20周年校庆系列活动走进欧洲，校友们分享求学回忆。"
        assert fb.auto_nodes("校友故事｜那些后来才明白的事", body) == ["其他"]

    def test_追加标签去重保序(self) -> None:
        assert fb.merge_nodes(["开学"], ["开学", "活动"]) == ["开学", "活动"]


class TestSafeFilename:
    def test_去非法字符带日期后缀(self) -> None:
        assert fb.safe_filename("标题:有/斜杠", "2026-09-02") == "标题有斜杠_20260902_BENCH.txt"

    def test_同名冲突用链接哈希区分(self) -> None:
        taken = {"标题_20260902_BENCH.txt"}
        name = fb.safe_filename("标题", "2026-09-02", "https://mp.weixin.qq.com/s/x", taken)
        assert name.startswith("标题_20260902_") and name.endswith("_BENCH.txt")
        assert name != "标题_20260902_BENCH.txt"


class TestBuildEntry:
    def test_从页面产出元数据与正文(self) -> None:
        entry, text = fb.build_entry("https://mp.weixin.qq.com/s/demo", PAGE)
        assert entry["school"] == "香港城市大学（东莞）"
        assert entry["slug"] == "cityu-dg"
        assert entry["published"] == "2026-09-02"
        assert entry["nodes"] == ["开学"]
        assert entry["file"] == (
            "text/cityu-dg/从湾区而来，向世界进发：港城大（东莞）举行2026年开学典礼_20260902_BENCH.txt"
        )
        assert "1301名新生" in text
        assert "推荐位不该出现" not in text

    def test_手工覆盖标签优先(self) -> None:
        overrides = {"https://mp.weixin.qq.com/s/demo": ["科研", "活动"]}
        entry, _text = fb.build_entry("https://mp.weixin.qq.com/s/demo", PAGE, overrides=overrides)
        assert entry["nodes"] == ["科研", "活动"]
        # 覆盖为空时归其他，不退回自动标签
        entry2, _ = fb.build_entry("https://mp.weixin.qq.com/s/demo", PAGE, overrides={"https://mp.weixin.qq.com/s/demo": []})
        assert entry2["nodes"] == ["其他"]

    def test_手工覆盖标签优先(self) -> None:
        overrides = {"https://mp.weixin.qq.com/s/demo": ["科研", "活动"]}
        entry, _text = fb.build_entry("https://mp.weixin.qq.com/s/demo", PAGE, overrides=overrides)
        assert entry["nodes"] == ["科研", "活动"]
        # 覆盖为空时归其他，不退回自动标签
        entry2, _ = fb.build_entry("https://mp.weixin.qq.com/s/demo", PAGE, overrides={"https://mp.weixin.qq.com/s/demo": []})
        assert entry2["nodes"] == ["其他"]

    def test_未识别学校直接报错(self) -> None:
        page = PAGE.replace("香港城市大学（东莞）", "某未知账号")
        with pytest.raises(RuntimeError, match="无法从公众号名"):
            fb.build_entry("https://mp.weixin.qq.com/s/x", page)

    def test_显式指定学校可覆盖自动识别(self) -> None:
        page = PAGE.replace("香港城市大学（东莞）", "某未知账号")
        school = fb.resolve_school("清华大学")
        entry, _text = fb.build_entry("https://mp.weixin.qq.com/s/x", page, school_override=school)
        assert entry["slug"] == "tsinghua"

    def test_图片型推文跳过(self) -> None:
        imgs = "".join(
            '<p><img data-src="https://mmbiz.qpic.cn/mmbiz_jpg/a/%d" /></p>' % i for i in range(6)
        )
        page = (
            '<html><head><meta property="og:title" content="图" />'
            '<meta property="og:site_name" content="清华大学" /></head><body>'
            f'<div id="js_content"><p>短</p>{imgs}</div></body></html>'
        )
        with pytest.raises(RuntimeError, match="图片型推文"):
            fb.build_entry("https://mp.weixin.qq.com/s/img", page)


class TestFetchOne:
    def _client(self) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            if "bad" in str(request.url):
                return httpx.Response(200, text="<html>环境异常，去验证</html>")
            return httpx.Response(200, text=PAGE)

        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_抓取落盘后同链接跳过_force才替换(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bench, text_dir = _fixture(tmp_path, monkeypatch)
        known: list[dict[str, object]] = []
        url = "https://mp.weixin.qq.com/s/demo"

        with self._client() as client:
            entry = fb.fetch_one(client, url, school_override=None, extra_nodes=["活动"], known=known, force=False)
            assert entry is not None
            target = bench / str(entry["file"])
            assert target.exists()
            assert target.parent == text_dir / "cityu-dg"
            assert entry["nodes"] == ["开学", "活动"]
            assert len(known) == 1

            # 同链接不重复抓
            assert fb.fetch_one(client, url, school_override=None, extra_nodes=[], known=known, force=False) is None
            assert len(known) == 1

            # force 替换旧记录且不产生两条
            replaced = fb.fetch_one(client, url, school_override=None, extra_nodes=[], known=known, force=True)
            assert replaced is not None and known[0]["nodes"] == ["开学"]
            assert len(known) == 1

    def test_风控页面报错不落盘(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _fixture(tmp_path, monkeypatch)
        known: list[dict[str, object]] = []
        with self._client() as client, pytest.raises(RuntimeError, match="风控"):
            fb.fetch_one(
                client, "https://mp.weixin.qq.com/s/bad",
                school_override=None, extra_nodes=[], known=known, force=False,
            )
        assert known == []
