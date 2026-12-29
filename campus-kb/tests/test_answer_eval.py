"""助手回答有据性评测：标注集校验、检查逻辑、指标与 CLI。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evals import answer_eval

from conftest import corpus_available


def _write_cases(path: Path, cases: Any) -> Path:
    path.write_text(json.dumps({"cases": cases}, ensure_ascii=False), encoding="utf-8")
    return path


def _src(sid: str = "S1", text: str = "本次招聘会释放就业岗位超1300个。", file: str = "a.txt", line: int = 1) -> dict[str, Any]:
    return {"id": sid, "file": file, "line": line, "text": text}


def _case(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "c1",
        "question": "q",
        "sources": [_src()],
        "answer": "本次招聘会释放就业岗位超1300个。[S1]",
        "issues": [],
    }
    base.update(over)
    return base


class TestLoadCases:
    def test_dataset_covers_all_issue_types(self) -> None:
        cases = answer_eval.load_cases()
        assert len(cases) >= 12
        assert len({c["id"] for c in cases}) == len(cases)
        expected = {issue for c in cases for issue in c["issues"]}
        assert expected == set(answer_eval.ISSUE_CODES)
        assert any(not c["issues"] for c in cases)

    @pytest.mark.parametrize(
        "case",
        [
            _case(id=""),
            _case(answer=""),
            _case(sources=[]),
            _case(sources=[_src(sid="X1")]),
            _case(sources=[_src(), _src()]),
            _case(sources=[{"id": "S1", "text": ""}]),
            _case(sources=[{"id": "S1", "text": "x", "line": "5"}]),
            _case(issues=["bogus"]),
            _case(issues=["uncited_claim", "uncited_claim"]),
            _case(issues="uncited_claim"),
        ],
    )
    def test_invalid_dataset_rejected(self, tmp_path: Path, case: dict[str, Any]) -> None:
        path = _write_cases(tmp_path / "bad.json", [case])
        with pytest.raises(ValueError):
            answer_eval.load_cases(path)

    @pytest.mark.skipif(not corpus_available(), reason="语料目录不在（CI 干净检出无语料）")
    def test_sources_exist_in_corpus(self) -> None:
        answer_eval.validate_cases(answer_eval.load_cases())

    def test_validate_cases_detects_drift(self, tmp_path: Path) -> None:
        (tmp_path / "a.txt").write_text("这是一段语料正文。", encoding="utf-8")
        case = _case(sources=[_src(text="语料里不存在的片段")])
        with pytest.raises(ValueError):
            answer_eval.validate_cases([case], root=tmp_path)
        ok = _case(sources=[_src(text="语料正文")])
        answer_eval.validate_cases([ok], root=tmp_path)


class TestCheckAnswer:
    def test_supported_grounded_answer_has_no_issue(self) -> None:
        res = answer_eval.check_answer(
            "本次招聘会释放就业岗位超1300个。[S1] 欢迎大家持续关注。\n\n参考来源：\n- [S1] a.txt 第 1 行",
            [_src()],
        )
        assert res["issues"] == []
        assert res["markers"] == 2 and res["validMarkers"] == 2
        assert res["supportChecked"] == 1 and res["supportedSentences"] == 1
        statuses = {s["status"] for s in res["sentences"]}
        assert statuses == {"supported", "none"}

    def test_fabricated_citation_in_body(self) -> None:
        res = answer_eval.check_answer("现场收到了743份简历。[S9]", [_src()])
        assert res["issues"] == ["fabricated_citation"]
        assert res["validMarkers"] == 0

    def test_reference_line_file_or_line_mismatch(self) -> None:
        res = answer_eval.check_answer(
            "本次招聘会释放就业岗位超1300个。[S1]\n\n参考来源：\n- [S1] b.txt 第 1 行",
            [_src()],
        )
        assert res["issues"] == ["fabricated_citation"]
        res2 = answer_eval.check_answer(
            "本次招聘会释放就业岗位超1300个。[S1]\n\n参考来源：\n- [S1] a.txt 第 9 行",
            [_src()],
        )
        assert res2["issues"] == ["fabricated_citation"]

    def test_unsupported_claim_missing_fact(self) -> None:
        res = answer_eval.check_answer("本次招聘会释放就业岗位超5000个。[S1]", [_src()])
        assert res["issues"] == ["unsupported_claim"]
        assert "5000" in res["details"][0]["reason"]

    def test_unsupported_claim_low_overlap_without_numbers(self) -> None:
        res = answer_eval.check_answer("校园食堂本周推出新菜品。[S1]", [_src()])
        assert res["issues"] == ["unsupported_claim"]
        assert "重合" in res["details"][0]["reason"]

    def test_uncited_hard_fact_flagged_but_plain_sentence_not(self) -> None:
        res = answer_eval.check_answer(
            "学校计划2027年新增3个本科专业。欢迎关注后续通知。", [_src()]
        )
        assert res["issues"] == ["uncited_claim"]
        assert res["factSentences"] == 1 and res["citedFactSentences"] == 0

    def test_citation_after_punctuation_attaches_to_previous_sentence(self) -> None:
        src = _src(text="9月27日，学校举办2025年程序设计竞赛，共近百名选手参赛。")
        res = answer_eval.check_answer("9月27日，学校举办2025年程序设计竞赛，共近百名选手参赛。[S1]", [src])
        assert res["issues"] == []
        sentences = answer_eval.split_sentences("活动结束。[S1] 下一句")
        assert sentences == ["活动结束[S1]", "下一句"]


class TestEvaluate:
    def test_summary_metrics(self) -> None:
        cases = answer_eval.load_cases()
        report = answer_eval.evaluate(cases)
        s = report["summary"]
        assert s["cases"] == len(cases)
        assert s["passRate"] >= 0.9
        assert s["issueRecall"] >= 0.9
        assert s["issueF1"] >= 0.9
        assert s["citationValidity"] > 0.0 and s["supportRate"] > 0.0
        assert set(s["byIssue"]) == set(answer_eval.ISSUE_CODES)
        assert report["rows"] and all({"id", "expected", "detected", "passed"} <= set(r) for r in report["rows"])
        assert report["errors"] == []

    def test_mismatched_prediction_reported(self) -> None:
        cases = [
            _case(id="a", answer="本次活动圆满结束。", sources=[_src(text="7月1日举行校园开放日。")], issues=[]),
            _case(id="b", answer="本次活动于7月1日举行。[S1]", sources=[_src(text="7月1日举行校园开放日。")], issues=[]),
        ]
        # a 句无硬事实、无引用 → 不报问题；b 有事实且引用素材支持 → 通过
        report = answer_eval.evaluate(cases)
        assert report["summary"]["passed"] == 2
        bad = _case(id="c", answer="本次活动圆满结束。", sources=[_src(text="7月1日举行校园开放日。")], issues=["uncited_claim"])
        report2 = answer_eval.evaluate([bad])
        assert report2["summary"]["passed"] == 0
        assert report2["errors"][0]["id"] == "c"
        assert report2["summary"]["issueFn"] == 1
        assert report2["summary"]["issueFp"] == 0


class TestCli:
    def test_json_and_report_and_threshold(self, tmp_path: Path) -> None:
        report_path = tmp_path / "answer.json"
        assert answer_eval.main(["--json", "--report", str(report_path)]) == 0
        assert report_path.is_file()
        data = json.loads(report_path.read_text(encoding="utf-8"))
        assert data["summary"]["cases"] >= 12
        assert answer_eval.main(["--fail-under", "1.01"]) == 1
