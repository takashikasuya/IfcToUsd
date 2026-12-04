"""convert の出力が決定的であること（Issue #87）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from pxr import Usd

from ifc2usd import convert
from ifc2usd.usd import create_materials

FIXTURE = Path(__file__).parent / "fixtures" / "minimal.ifc"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_convert_twice_gives_identical_usdc(tmp_path):
    a, b = tmp_path / "a.usdc", tmp_path / "b.usdc"
    convert(FIXTURE, a)
    convert(FIXTURE, b)
    assert _sha(a) == _sha(b)


def test_materials_written_in_name_order_regardless_of_insertion():
    spec = ((0.5, 0.5, 0.5), None)
    stage = Usd.Stage.CreateInMemory()
    create_materials(stage, {"Zeta": spec, "Alpha": spec, "Mid": spec})
    names = [c.GetName() for c in stage.GetPrimAtPath("/Materials").GetChildren()]
    assert names == ["Alpha", "Mid", "Zeta"]
