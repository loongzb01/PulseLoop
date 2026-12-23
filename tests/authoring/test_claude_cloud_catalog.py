"""claude-cloud 目录登记、强度、编译校验与三段目录 ≤2000 token 门禁测试。"""
import importlib.metadata as im

import pytest

from pulseloop.authoring import catalog

pytestmark = pytest.mark.fast_contract


def test_claude_cloud_registered_in_entry_points_and_catalog():
    eps = {ep.name: ep for ep in im.entry_points(group="pulseloop.backends")}
    assert "claude-cloud" in eps
    cls = eps["claude-cloud"].load()
    assert cls.META["read_only_capable"] is True
    assert cls.META["no_tools_capable"] is False
    assert cls.efforts("claude-opus-5-5") == ("low", "medium", "high", "max")

    assert catalog.BACKEND_MODELS["claude-cloud"]["default_model"] == "claude-opus-5-5"
    assert "claude-fable-5-2" in catalog.BACKEND_MODELS["claude-cloud"]["models"]
    assert catalog.efforts_for("claude-cloud", "claude-opus-5-5") == ("low", "medium", "high", "max")
