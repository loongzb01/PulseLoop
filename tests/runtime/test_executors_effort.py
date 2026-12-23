"""候选的强度能力：后端类的 efforts(model) 与 executors_config.incapable 的 effort 参数。不做真实调用。"""
from pulseloop.kernel import executors as kx
from pulseloop.runtime import executors_config as ec


def test_backend_classes_declare_their_efforts():
    from pulseloop.runtime.backends import claude, codex, commandcode, dsh, kimi, opencode
    assert dsh.DshBackend.efforts("x") == ()
    assert codex.CodexBackend.efforts("gpt-6.1-sol") == claude.ClaudeBackend.efforts("m") == ("low", "medium", "high", "max")
    assert kimi.KimiBackend.efforts("k3") == ("low", "high", "max")
    assert commandcode.CommandCodeBackend.efforts("deepseek/x") == commandcode.EFFORTS
    oc = opencode.OpencodeBackend
    assert oc.efforts("opencode-go/kimi-k3") == ("max",)                     # 登记过的按登记
    assert oc.efforts("opencode/mimo-v2.6-flash-free") == ()                 # 没有强度变体
    assert oc.efforts("some/unregistered") == opencode.EFFORT_VARIANTS       # 没登记的按通用档位


def test_incapable_effort_node_level_uses_plain_key_and_candidate_level_uses_at_key():
    cands = [{"backend": "dsh", "model": "deepseek-v4-flash"}, {"backend": "codex", "model": "gpt-6.1-sol"},
             {"backend": "opencode", "model": "opencode-go/kimi-k3", "effort": "high"},
             {"backend": "opencode", "model": "opencode-go/kimi-k3", "effort": "max"}]
    out = ec.incapable(cands, read_only=False, effort="high")
    at_high = "opencode:opencode-go/kimi-k3@high"
    assert out == {"dsh:deepseek-v4-flash": "dsh（deepseek-v4-flash）不支持 effort=high",
                   at_high: "opencode（opencode-go/kimi-k3）不支持 effort=high"}
    assert ec.incapable(cands, read_only=False) == {at_high: out[at_high]}   # 节点没写 effort 时，只剩候选自带的
    # kernel select 按 label 先匹配：带 @high 的 key 只拦 high 那个候选，max 那个照用
    config = {"subscriptions": {"s": {"backend": "opencode", "models": ["*"]}}}
    sel = kx.select(cands[2:], config, kx.fold([]), kx.parse_time("2026-10-18T12:00:00Z"),
                    {"read_only": False, "effort": None}, ec.incapable(cands[2:], read_only=False))
    assert sel["chosen"] == cands[3] and sel["skipped"][0]["reason"] == "capability_mismatch"


def test_incapable_effort_not_judged_when_backend_has_no_efforts_method(monkeypatch):
    class Fake:
        META = {"read_only_capable": True}

    monkeypatch.setattr("pulseloop.runtime.support.entry_points",
                        lambda *, group, name: [type("EP", (), {"load": lambda self: Fake})()])
    assert ec.incapable([{"backend": "x", "model": "m"}], read_only=False, effort="high") == {}
