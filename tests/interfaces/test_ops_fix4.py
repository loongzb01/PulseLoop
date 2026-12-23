"""J5（F6）：无位置参数的子命令不生成挪值的不可执行 fix。"""
import pytest
from tests.services.services_helpers import repo  # noqa: F401

pytestmark=pytest.mark.fast_contract


@pytest.mark.parametrize('args', [('boundary','--network','nope'),('boundary','--network=nope'),('publish','--off','nope'),('gc','--repo','.','--apply','nope')])
def test_j5_switch_without_positional_has_empty_fix(cli, args):
    result=cli(*args)
    assert result.code==1
    error=result.json['errors'][0]
    assert error['code']=='BAD_VALUE'
    assert error['fix']==''
    assert '单写为真，或跟 true/false、yes/no、1/0、on/off' in error['hint']   # F-12：列全兼容拼法


@pytest.mark.integration
def test_j3_gc_keeps_unsearchable_child_and_deletes_safe_candidate(cli, repo):
    """J3: directory enumeration can succeed even when child lstat fails."""
    from tests.services.test_gc_services import make_run

    blocked = make_run(repo, "old")
    safe = make_run(repo, "safe", loop="other")
    blocked.parent.chmod(0o400)
    try:
        assert list(blocked.parent.iterdir()) == [blocked]
        with pytest.raises(PermissionError):
            blocked.lstat()
        result = cli("gc", "--repo", repo, "--days", "0", "--keep", "0", "--apply")
    finally:
        blocked.parent.chmod(0o755)

    assert result.code == 0, result.json
    items = {item["path"]: item for item in result.json["result"]["items"]}
    assert items[str(blocked)]["action"] == "keep"
    assert str(blocked) in items[str(blocked)]["reason"]
    assert "Permission denied" in items[str(blocked)]["reason"]
    assert items[str(safe / "nodes" / "r1")]["action"] == "deleted"
    assert (blocked / "nodes" / "r1").is_dir()
    assert (safe / "events.jsonl").is_file()
