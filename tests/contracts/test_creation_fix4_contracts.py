"""I10: unimplemented loop nodes cannot enter the runnable contract."""
import json
from pathlib import Path

import pytest

from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract

def test_i10_supported_node_kind_positive_and_subloop_negative():
    root=Path(__file__).resolve().parents[2]
    for name,valid in [("loop_creation_fix4_supported.json",True),("loop_creation_fix4_subloop_invalid.json",False)]:
        value=json.loads((root/"tests/contracts/examples"/name).read_text())
        assert (not types.validate("loop",value)) is valid
    assert "loop" not in [v.value for v in types.Kind]
