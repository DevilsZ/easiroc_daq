import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_next_port = [31000]


@pytest.fixture
def free_ports():
    """テストごとに別のポート番号を使う (前のテストのソケットと衝突しないように)。"""
    def allocate(n: int) -> list[int]:
        ports = list(range(_next_port[0], _next_port[0] + n))
        _next_port[0] += n
        return ports
    return allocate
