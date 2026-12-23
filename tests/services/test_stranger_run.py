"""陌生人测试的运行层回归（表二 #2、时间线 14–19）：用陌生人保存的 loop 与设计记录。

engineer 换成写同样两个文件的程序（不调模型），其余节点、边、重试、审批与原件一致。
"""
import asyncio
import json
import shutil
import sys
from pathlib import Path

import pytest

from pulseloop.services.common import CHANGED_AFTER_SAVE, design_warning
from pulseloop.services.resume import resume
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git

FIXTURE = Path(__file__).parents[1] / "fixtures" / "stranger"
CALC = "def add(a, b):\n    return a + b\n\n\ndef power(a, b):\n    return a ** b\n"
TEST = ("import unittest\nfrom calc import power\n\n\nclass T(unittest.TestCase):\n"
        "    def test_power(self):\n        self.assertEqual(power(2, 3), {want})\n")


def place(tmp_path, loop_name):
    """把夹具 loop 和设计记录按 save 的命名放进 loops/。"""
    d = tmp_path / "loops"
    d.mkdir(exist_ok=True)
    shutil.copy(FIXTURE / loop_name, d / "loop.json")
    shutil.copy(FIXTURE / "loop.json.design.json", d / "loop.json.design.json")
    return d / "loop.json"


@pytest.mark.fast_contract
def test_warning_tells_changed_after_save_from_never_designed(tmp_path):
    saved = place(tmp_path, "loop.as-saved.json")
    assert design_warning(saved, json.loads(saved.read_text())) is None
    edited = place(tmp_path, "loop.json")   # 存完用 CLI set 改了执行者
    assert design_warning(edited, json.loads(edited.read_text())) == CHANGED_AFTER_SAVE
    assert CHANGED_AFTER_SAVE == "这个 loop 保存后被改过（与设计记录不一致），用 recompile 重编或在 Claude Code 里 revise_spec"
    (tmp_path / "loops" / "loop.json.design.json").unlink()
    assert design_warning(edited, json.loads(edited.read_text())) == "这个 loop 没走过设计和回读"


def stranger_loop(tmp_path, tests_pass):
    path = place(tmp_path, "loop.json")
    loop = json.loads(path.read_text())
    code = (f"from pathlib import Path; Path('calc.py').write_text({CALC!r});"
            f" Path('test_calc.py').write_text({TEST.format(want=8 if tests_pass else 9)!r}); print('{{}}')")
    loop["nodes"]["engineer"] = {"kind": "program", "timeout_seconds": 20, "retry": loop["nodes"]["engineer"]["retry"],
                                 "params": {"argv": [sys.executable, "-c", code]}}
    loop["nodes"]["tests"]["params"]["args"] = {"argv": [sys.executable, "-B", "-m", "unittest"]}
    path.write_text(json.dumps(loop, ensure_ascii=False))
    return path


@pytest.fixture(scope="session")
def calc_repo_template(tmp_path_factory):
    path = tmp_path_factory.mktemp("calc-template") / "calc"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "测试")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init")
    return path


@pytest.fixture
def calc_repo(tmp_path, calc_repo_template):
    return shutil.copytree(calc_repo_template, tmp_path / "calc", symlinks=True)


@pytest.mark.integration
def test_released_tests_are_flagged_on_approve_and_resume_keeps_the_warning(tmp_path, calc_repo):
    path = stranger_loop(tmp_path, tests_pass=False)
    out = asyncio.run(run(path, RunOptions(repo=calc_repo, run_root=tmp_path / "root", run_id="r1", env={})))
    assert out.status == "paused" and out.pause["node"] == "ask_tests", out
    assert out.warning == CHANGED_AFTER_SAVE
    out = asyncio.run(resume(out.run_dir, {"action": "approve", "by": "stranger", "pause_seq": out.pause["seq"]}))
    assert out.pause["node"] == "approve"
    # 模型填的提问写死了“测试已通过”，卡片补一行说明真相
    assert out.pause["prompt"] == "测试已通过。是否批准合并到 main？\n注意：tests 是人工放行的"
    assert out.warning == CHANGED_AFTER_SAVE   # resume 也提醒（原来这里是 null）


@pytest.mark.integration
def test_passing_tests_reach_approve_without_the_note(tmp_path, calc_repo):
    path = stranger_loop(tmp_path, tests_pass=True)
    out = asyncio.run(run(path, RunOptions(repo=calc_repo, run_root=tmp_path / "root", run_id="r1", env={})))
    assert out.pause["node"] == "approve" and "注意" not in out.pause["prompt"], out
    out = asyncio.run(resume(out.run_dir))
    assert out.status == "paused" and out.warning == CHANGED_AFTER_SAVE
