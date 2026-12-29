"""CI 用固定小语料检索回归：不依赖本地真实语料（corpus/ 被 gitignore）。

语料（evals/mini_corpus）与用例（evals/rag_mini_cases.json）都在仓库内、全部人工合成，
干净检出也能跑；锁住 BM25 召回与排序基线，改分块 / 打分 / 问句清洗后一旦退化立即失败。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from api import rag
from evals.rag_eval import evaluate, load_cases, validate_cases

KB = Path(__file__).resolve().parent.parent
MINI_CORPUS = KB / "evals" / "mini_corpus"
MINI_CASES = KB / "evals" / "rag_mini_cases.json"


@pytest.fixture(autouse=True)
def offline_rag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("CAMPUS_EMBEDDING", "off")
    monkeypatch.setenv("CAMPUS_INDEX_DIR", str(tmp_path / "idx"))
    rag.clear_caches()
    yield
    rag.clear_caches()


def test_mini_corpus_is_committed_and_public() -> None:
    files = sorted(MINI_CORPUS.glob("*.txt"))
    assert len(files) >= 10
    # 内部档案后缀不进公开小语料（真实内部档案不入库）
    assert not any(p.name.endswith("_DOCUMENT.txt") for p in files)


def test_mini_cases_are_valid() -> None:
    cases = load_cases(MINI_CASES)
    assert len(cases) >= 10
    validate_cases(cases, str(MINI_CORPUS))


def test_mini_corpus_keyword_baseline_does_not_regress() -> None:
    cases = load_cases(MINI_CASES)
    report = evaluate(cases, mode="keyword", k=5, root=str(MINI_CORPUS))
    summary = report["summary"]
    assert summary["cases"] == len(cases)
    assert summary["degraded"] is True
    assert summary["hit_at_k"] >= 0.95
    assert summary["mrr"] >= 0.9
