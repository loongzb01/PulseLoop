"""W2：repo 夹具是会话级模板的拷贝；拷贝完整独立，模板在整个会话里不被动过。"""
import shutil
import subprocess

import pytest

from tests.services.services_helpers import git

pytestmark = pytest.mark.integration


def test_copy_is_a_complete_independent_repo(repo):
    assert repo.name == "repo"
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(repo, "status", "--porcelain") == ""
    assert git(repo, "config", "user.name") == "测试" and git(repo, "config", "user.email") == "test@example.invalid"
    assert (repo / "src" / "app.py").read_text() == "print('hi')\n"
    assert (repo / "params.yaml").read_text() == "a: 1\n" and (repo / "checks" / "pass_check.py").is_file()
    assert git(repo, "log", "--format=%s") == "初始"
    subprocess.run(["git", "-C", str(repo), "fsck", "--strict"], check=True, capture_output=True)


def test_work_in_a_copy_does_not_touch_the_template_or_other_copies(repo, repo_template, tmp_path_factory):
    other = tmp_path_factory.mktemp("other") / "repo"
    shutil.copytree(repo_template, other, symlinks=True)
    head = git(repo_template, "rev-parse", "HEAD")
    git(repo, "branch", "side")
    git(repo, "worktree", "add", "-q", str(repo.parent / "wt"), "-b", "side2")
    (repo / "new.txt").write_text("x\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "改")
    for untouched in (repo_template, other):
        assert git(untouched, "rev-parse", "HEAD") == head
        assert git(untouched, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
        assert git(untouched, "worktree", "list", "--porcelain").count("worktree ") == 1
        assert git(untouched, "status", "--porcelain") == ""
        assert not (untouched / "new.txt").exists()


def test_template_is_clean_and_on_the_initial_commit(repo_template):
    # 会话级 repo_template 夹具在会话结束时再核对一遍；这里核对"此刻"，两处合起来守住整个会话。
    assert git(repo_template, "log", "--format=%s") == "初始"
    assert git(repo_template, "status", "--porcelain") == ""
    assert git(repo_template, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
