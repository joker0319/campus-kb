"""测试全局默认：关闭本地 embedding 模型。

单测不应依赖 95MB 模型下载或本机缓存；纯 BM25 降级路径已能覆盖绝大多数逻辑。
需要验证稠密路的用例（tests/test_rag.py 的 fake_model 夹具）会自行覆盖为 auto，
并用假向量注入，避免真实推理。

语料隔离：`corpus/` 被 .gitignore（真实推文与内部档案只存本地），所以干净的
CI 检出里没有语料。依赖语料的测试（检索基线、裁决证据文件等）在没有语料时
应 skip 而不是失败——本地照常跑，CI 上跳过。
"""

from pathlib import Path

import pytest

_KB_ROOT = Path(__file__).resolve().parent.parent
_CORPUS_DIR = _KB_ROOT / "corpus" / "text"


def corpus_available() -> bool:
    """语料目录存在且有内容（本地有、CI 干净检出无）。"""
    return _CORPUS_DIR.is_dir() and any(_CORPUS_DIR.glob("*.txt"))


@pytest.fixture(autouse=True)
def embedding_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_EMBEDDING", "off")
