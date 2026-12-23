"""T9：JSON 投影可序列化，且与不可变 State 独立。"""
import json
import pytest
from pulseloop.kernel import state
from tests.kernel.test_state import _built, CODING_LOOP
pytestmark = pytest.mark.fast_contract


def test_t9_to_plain_is_detached_json_projection():
    current = state.fold(_built(), loop=CODING_LOOP)
    plain = state.to_plain(current)
    assert json.loads(json.dumps(plain)) == plain
    plain['nodes']['main']['engineer']['status'] = 'changed'
    assert current.nodes['main']['engineer']['status'] != 'changed'
