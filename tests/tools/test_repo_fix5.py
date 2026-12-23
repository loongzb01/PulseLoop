"""repo-fix5（S 线）直接回归：整棵收集、marker、隔离、检查器形状、夹具 id 清单、仓库清理与文档。"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.tools.test_check_layers import REGISTRY, run, skeleton, write  # noqa: F401 - skeleton 是夹具

pytestmark = pytest.mark.fast_contract
REPO = Path(__file__).resolve().parents[2]
PY_LAYERS = ["contracts", "kernel", "authoring", "runtime", "services", "interfaces", "tools"]


def child_env(env=None, **extra):
    """子 pytest 的环境：摘掉 xdist 工作进程带来的 PYTEST_XDIST_*（W5），免得子进程误以为自己也是工作进程。"""
    return {k: v for k, v in {**(os.environ if env is None else env), **extra}.items() if not k.startswith("PYTEST_XDIST")}


def pytest_run(*args, cwd=REPO, env=None):
    env = child_env(env, PYTHONPATH=str(REPO / "src"))
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
                          cwd=cwd, env=env, capture_output=True, text=True, timeout=300)


def read(rel):
    return (REPO / rel).read_text(encoding="utf-8")


# ---- S1–S4 测试结构 ----

def test_s1_whole_tree_collects_without_errors():
    """S1：整棵 tests 一次收集零错误（七个层目录都是包，辅助导入按 tests.<层>.<模块>）。"""
    proc = pytest_run("-m", "not external", "tests", "--collect-only", "-q")
    tail = proc.stdout.strip().splitlines()[-1]
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    assert "error" not in tail.lower() and "collected" in tail, tail
    for layer in PY_LAYERS:
        assert (REPO / "tests" / layer / "__init__.py").is_file(), layer


def test_s1_no_bare_test_helper_imports():
    """S1：测试之间不按裸名导入辅助模块或别的测试模块（conftest、kernel_helpers、test_*）。"""
    import ast
    local = {p.stem for p in (REPO / "tests").rglob("*.py") if "fixtures" not in p.parts} - {"tests", "__init__"}
    bad = []
    for path in (REPO / "tests").rglob("*.py"):
        if "__pycache__" in path.parts or "fixtures" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = ([node.module] if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
                     else [a.name for a in node.names] if isinstance(node, ast.Import) else [])
            names += [node.args[0].value] if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "__import__"
                                              and node.args and isinstance(node.args[0], ast.Constant)) else []
            bad += [f"{path.relative_to(REPO)}:{node.lineno} {n}" for n in names if n.split(".")[0] in local]
    assert bad == []


def test_s2_pure_layers_are_all_fast_contract():
    """S2：contracts、kernel、authoring 里没有漏标 fast_contract 的用例。"""
    proc = pytest_run("-m", "not fast_contract", "tests/contracts", "tests/kernel", "tests/authoring", "--collect-only", "-q")
    assert proc.returncode == 5, proc.stdout[-2000:] + proc.stderr[-2000:]  # 5 = 没有收集到用例
    assert "no tests collected" in proc.stdout


ENV_PROBE = """\
import inspect, json, os


def pytest_collection_modifyitems(config, items):
    # 只留第一个不带参数的用例：它能拿到的环境只来自 autouse 夹具，测试自己的夹具不会改写这两个变量。
    plain = [i for i in items if not inspect.signature(i.function).parameters]
    items[:] = plain[:1]


def pytest_runtest_call(item):
    with open(os.environ["S3_PROBE_OUT"], "w", encoding="utf-8") as f:
        json.dump({"node": item.nodeid, **{k: os.environ.get(k) for k in ("PULSELOOP_EXECUTORS", "PULSELOOP_LEDGER")}}, f)
"""


@pytest.mark.parametrize("layer", ["runtime", "services", "interfaces"])
def test_s3_conftest_isolates_host_executors(layer, tmp_path):
    """S3/H-06：在子 pytest 里真的执行该层一个最小用例，读出用例运行时生效的 PULSELOOP_EXECUTORS/LEDGER，
    断言它们落在子进程的临时目录下、不是继承来的本机配置（坏的本机配置不进测试）。"""
    home = tmp_path / "home"
    (home / ".pulseloop" / "quota").mkdir(parents=True)
    host_config = home / ".pulseloop" / "executors.json"
    host_ledger = home / ".pulseloop" / "quota" / "ledger.jsonl"
    host_config.write_text('{"broken": ', encoding="utf-8")
    host_ledger.write_text("not json\n", encoding="utf-8")
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "s3_env_probe.py").write_text(ENV_PROBE, encoding="utf-8")
    out, basetemp = tmp_path / "probe.json", tmp_path / "basetemp"
    env = child_env(HOME=str(home), PYTHONPATH=os.pathsep.join([str(REPO / "src"), str(plugin)]),
                    PULSELOOP_EXECUTORS=str(host_config), PULSELOOP_LEDGER=str(host_ledger), S3_PROBE_OUT=str(out))
    # 样本文件自己不碰这两个变量（不 delenv、不 setenv、没有模块级 autouse），生效值只能来自层 conftest。
    sample = {"runtime": "tests/runtime/test_effort.py", "services": "tests/services/test_explain_pool.py",
              "interfaces": "tests/interfaces/test_commands.py"}[layer]
    proc = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "s3_env_probe", "-q",
                           "--basetemp", str(basetemp), sample], cwd=REPO, env=env, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0 and "1 passed" in proc.stdout, proc.stdout[-2000:] + proc.stderr[-2000:]
    seen = json.loads(out.read_text(encoding="utf-8"))
    assert seen["node"].startswith(sample + "::"), seen
    for key in ("PULSELOOP_EXECUTORS", "PULSELOOP_LEDGER"):
        assert seen[key], (key, seen)
        effective = Path(seen[key]).resolve()
        assert effective.is_relative_to(basetemp.resolve()), (key, seen[key], str(basetemp))
        assert not effective.exists(), (key, seen[key])  # 指向不存在的文件，而不是任何现成配置


def test_s4_subprocess_pythonpath_is_absolute_and_fake_dsh_is_shared():
    """S4/T7：整棵 tests 无相对 PYTHONPATH 字面量；opencode 用共享 fake_dsh。"""
    text = read("tests/services/test_graceful_interrupt.py")
    for path in (REPO / "tests").rglob("*.py"):
        if path.resolve() == Path(__file__).resolve():
            continue
        source = path.read_text(encoding="utf-8")
        assert '"PYTHONPATH": "src"' not in source and "'PYTHONPATH': 'src'" not in source, path
    assert 'Path(__file__).resolve().parents[2] / "src"' in text
    assert "def fake_dsh" not in read("tests/runtime/test_opencode_backend.py")
    assert "def fake_dsh" in read("tests/runtime/conftest.py")


# ---- S5–S7 检查器 ----

def agents_without_status():
    from tests.tools.test_check_layers import HEADINGS
    return "# 层\n\n" + "".join(f"## {h}\n内容\n\n" for h in HEADINGS if h != "现状")


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_s5_fenced_status_heading_does_not_satisfy_requirement(skeleton, fence):
    """S5 反例 1：围栏里的 ## 现状 不算必需标题。"""
    write(skeleton, "src/pulseloop/kernel/AGENTS.md", agents_without_status() + f"{fence}\n## 现状\n{fence}\n")
    proc = run(skeleton)
    assert proc.returncode == 1 and "src/pulseloop/kernel/AGENTS.md:1 — 缺少节标题：## 现状" in proc.stdout


def test_s5_fenced_heading_does_not_cut_status_budget(skeleton):
    """S5 反例 2：围栏里的 ## x 不截断"现状不超过 15 行"的计数。"""
    body = "行\n" * 10 + "```\n## x\n```\n" + "行\n" * 10
    write(skeleton, "src/pulseloop/kernel/AGENTS.md", agents_without_status() + "## 现状\n" + body)
    proc = run(skeleton)
    assert proc.returncode == 1 and "现状节 23 行，超过预算 15" in proc.stdout


def test_s5_real_heading_with_fenced_copy_passes(skeleton):
    """S5 正例 1：真标题在围栏外，围栏里另有一份同名标题，照常通过且不重复计。"""
    text = agents_without_status() + "## 现状\n内容\n" + "```\n## 现状\n## 关键文件\n```\n"
    write(skeleton, "src/pulseloop/kernel/AGENTS.md", text)
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout


def test_s5_short_status_with_fenced_heading_passes(skeleton):
    """S5 正例 2：现状里含围栏（内有 ## y），总行数不超 15，之后的真标题照常结束本节。"""
    text = agents_without_status() + "## 现状\n" + "行\n" * 5 + "~~~\n## y\n~~~\n" + "行\n" * 5 + "## 附录\n" + "其它\n" * 30
    write(skeleton, "src/pulseloop/kernel/AGENTS.md", text)
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout


def test_s6a_exception_without_reason_rejected(skeleton):
    """S6(a)：exceptions 每条必须有非空 reason。"""
    write(skeleton, "docs/architecture/components.yaml", REGISTRY.replace("    reason: 测试用例外\n", "    reason: '  '\n"))
    proc = run(skeleton)
    assert proc.returncode == 1 and "exceptions 必须登记理由：src/pulseloop/runtime/special.py" in proc.stdout


@pytest.mark.parametrize("rel, why", [
    ("src/pulseloop/stray.py", "包根下的顶层模块不属于任何登记层"),
    ("src/pulseloop/newlayer/mod.py", "所在目录没有 __init__.py，模块不属于任何登记层"),
    ("src/pulseloop/newlayer/deep/mod.py", "所在目录没有 __init__.py，模块不属于任何登记层"),
])
def test_s6b_module_outside_registered_layers(skeleton, rel, why):
    """S6(b)：src/pulseloop/ 下不属于任何登记层的 .py 报错并定位到文件。"""
    write(skeleton, rel, "from pulseloop.kernel import state\n")
    proc = run(skeleton)
    assert proc.returncode == 1 and f"{rel}:1 — {why}" in proc.stdout


def test_s6b_namespace_dir_inside_layer_still_passes(skeleton):
    """S6(b) 正例：层根之下没有 __init__.py 的子目录仍属于该层（依赖检查照常覆盖），不报。"""
    write(skeleton, "src/pulseloop/runtime/assets/helper.py", "from pulseloop.kernel import events\n")
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize("exists", [False, True])
def test_s6c_readme_links_are_checked(skeleton, exists):
    """S6(c)：链接核对含根 README.md。"""
    if exists:
        write(skeleton, "docs/real.md", "# 真\n")
    write(skeleton, "README.md", "# 读我\n\n见 [文档](docs/real.md)。\n")
    proc = run(skeleton)
    assert (proc.returncode == 0) is exists, proc.stdout
    if not exists:
        assert "README.md:3 — 链接目标不存在：docs/real.md" in proc.stdout


def test_s6_repo_check_stays_fast():
    """S6：整仓库跑一次不超过 2 秒。"""
    import time
    start = time.monotonic()
    proc = run()
    assert proc.returncode == 0, proc.stdout
    assert time.monotonic() - start < 2


ID_FIXTURES = ["tests/contracts/examples/events_coding.jsonl", "tests/contracts/examples/events_fix6_fields.jsonl",
               "tests/kernel/fixtures/coding_events.jsonl",
               "evals/fixtures/coding_loop/events.jsonl", "evals/fixtures/coding_loop/real_run/events.jsonl"]


def fixture_copy(base: Path) -> Path:
    (base / "tools").mkdir()
    shutil.copy(REPO / "tools/refresh_fixture_ids.py", base / "tools/refresh_fixture_ids.py")
    for rel in ID_FIXTURES:
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, base / rel)
    return base / "tools/refresh_fixture_ids.py"


def refresh_check(script, *args):
    env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
    return subprocess.run([sys.executable, str(script), "--check", *args], capture_output=True, text=True, env=env, timeout=60)


@pytest.mark.parametrize("bad", ID_FIXTURES)
def test_s7_no_arg_check_covers_all_fixtures(tmp_path, bad):
    """S7：无参 --check 查全部登记的事件夹具，改坏任意一份的一个 id 就报错并点名该文件。"""
    script = fixture_copy(tmp_path)
    assert refresh_check(script).returncode == 0
    lines = (tmp_path / bad).read_text(encoding="utf-8").splitlines(keepends=True)
    event = json.loads(lines[1])
    event["id"] = "sha256:" + "0" * 64
    lines[1] = json.dumps(event, ensure_ascii=False) + "\n"
    (tmp_path / bad).write_text("".join(lines), encoding="utf-8")
    proc = refresh_check(script)
    assert proc.returncode == 1 and bad in proc.stderr, proc.stderr
    assert sum(rel in proc.stderr for rel in ID_FIXTURES) == 1
    others = [rel for rel in ID_FIXTURES if rel != bad]
    assert refresh_check(script, *[str(tmp_path / rel) for rel in others]).returncode == 0  # 带参数的用法不变


def test_s7_repo_constant_matches_fixtures():
    """S7：清单以改写模式的默认文件开头，按登记顺序覆盖五份夹具。"""
    sys.path.insert(0, str(REPO / "tools"))
    try:
        import refresh_fixture_ids as R
    finally:
        sys.path.remove(str(REPO / "tools"))
    assert [p.relative_to(REPO).as_posix() for p in R.CHECKED] == ID_FIXTURES
    assert R.DEFAULT == R.CHECKED[0]


def test_s8_docs_test_does_not_pin_status_todo():
    """S8：文档回归不钉 STATUS.md 待办原文（覆盖式文档）；R52 规则文本断言仍在。"""
    text = read("tests/tools/test_docs_fix4.py")
    assert "read('STATUS.md')" not in text and 'read("STATUS.md")' not in text
    assert "rule(52)" in text


# ---- S9 仓库清理 ----

def tracked():
    return subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, text=True, check=True).stdout.split("\0")


def test_s9_no_gitkeep_and_no_dead_fixture_files():
    """S9：不再跟踪 .gitkeep、零引用的三个夹具文件与只写不读的 failed 记录；*.failed.jsonl 被忽略。"""
    files = tracked()
    assert [f for f in files if f.endswith(".gitkeep")] == []
    assert [f for f in files if f.endswith(".failed.jsonl")] == []
    for rel in ["evals/fixtures/coding_loop/built_by_model.json",
                "evals/fixtures/coding_loop/creator_transcript.deepseek-v4-flash.jsonl",
                "evals/fixtures/coding_loop/real_run/repo.gitignore"]:
        assert rel not in files
    ignored = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "--no-index",
                              "evals/fixtures/lean-proof/creator_transcript.failed.jsonl"])
    assert ignored.returncode == 0
    assert "evals/fixtures/general-parallel-change/expected.json" in files
    assert "evals/fixtures/coding_loop/creator_transcript.jsonl" in files
    assert not any(p.endswith(".original.jsonl") for p in files)


def test_s9_record_command_has_no_dead_env_prefix():
    """S9/H-13：run_eval 不读 PULSELOOP_RUN_EXTERNAL；evals/AGENTS.md 的录制命令分三件事验：命令本身（按词元，不看空白）、
    注释表达"会调真实模型"、命令前没有无效的环境前缀。"""
    assert "PULSELOOP_RUN_EXTERNAL" not in read("evals/run_eval.py")
    text = read("evals/AGENTS.md")
    lines = [line for line in text.splitlines() if "evals/run_eval.py" in line and "--record" in line.split("#")[0]]
    assert len(lines) == 1, lines
    command, sep, comment = lines[0].partition("#")
    # 1. 命令本身
    assert command.split() == ["PYTHONPATH=src", ".venv/bin/python", "evals/run_eval.py", "--model", "deepseek-v4-flash",
                               "--fixture", "coding_loop", "--record"], command
    # 2. 注释的含义：会调真实模型
    assert sep and ("真调模型" in comment or "真实模型" in comment), lines[0]
    # 3. 没有无效的环境前缀（PULSELOOP_RUN_EXTERNAL 只守 pytest，不守 run_eval）
    assert [t for t in command.split() if "=" in t] == ["PYTHONPATH=src"], command
    assert "PULSELOOP_RUN_EXTERNAL" not in text


def test_s13_no_stale_conftest_collision_claim():
    """S13：S1 之后不再声称"同跑多层会撞 conftest"；tests/AGENTS.md 不重复各层数字。"""
    for rel in ("AGENTS.md", "tests/AGENTS.md", "docs/architecture/layers/tests.md"):
        assert "撞 conftest" not in read(rel) and "撞各层 conftest" not in read(rel), rel
    status = read("tests/AGENTS.md").partition("## 现状")[2]
    assert "14 skipped" not in status and "passed" not in status
