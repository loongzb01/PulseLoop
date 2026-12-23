"""tools/check_layers.py：对仓库本身 exit 0；最小骨架里植入一处违规就 exit 1，并点到那一行。"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.fast_contract
REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tools" / "check_layers.py"
HEADINGS = ["职责", "可以依赖", "不许做", "关键文件", "怎么验证", "改动规则", "现状"]
REGISTRY = """\
schema_version: 1
updated_on: 2026-11-01
layers:
  - id: kernel
    order: 1
    root: src/pulseloop/kernel
    role: 内核
    allowed: [contracts]
    agents_md: src/pulseloop/kernel/AGENTS.md
    required_headings: &seven [职责, 可以依赖, 不许做, 关键文件, 怎么验证, 改动规则, 现状]
  - id: runtime
    order: 2
    root: src/pulseloop/runtime
    role: 副作用
    allowed: [contracts, kernel.events]
    agents_md: src/pulseloop/runtime/AGENTS.md
    required_headings: *seven
other:
""" + "".join(f"  - id: {d}\n    root: {d}\n    role: 占位\n" for d in
              ["contracts", "tests", "evals", "skills", "tools", "docs", "tasks", ".agent"]) + """\
exceptions:
  - file: src/pulseloop/runtime/special.py
    imports: [kernel.state]
    reason: 测试用例外
"""


def run(root=None):
    env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
    argv = [sys.executable, str(SCRIPT)] + (["--root", str(root)] if root else [])
    return subprocess.run(argv, capture_output=True, text=True, env=env, timeout=120)


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def skeleton(tmp_path):
    for d in ["contracts", "tests", "evals", "skills", "tools", "docs", "tasks", ".agent"]:
        (tmp_path / d).mkdir()
    write(tmp_path, "docs/architecture/components.yaml", REGISTRY)
    agents = "# 层\n\n" + "".join(f"## {h}\n内容\n\n" for h in HEADINGS)
    for layer in ["kernel", "runtime"]:
        write(tmp_path, f"src/pulseloop/{layer}/AGENTS.md", agents)
        write(tmp_path, f"src/pulseloop/{layer}/__init__.py", "")
    write(tmp_path, "src/pulseloop/__init__.py", "")
    write(tmp_path, "src/pulseloop/kernel/events.py", "X = 1\n")
    write(tmp_path, "src/pulseloop/kernel/state.py", "Y = 1\n")
    write(tmp_path, "src/pulseloop/runtime/ok.py",
          "from pulseloop.kernel import events\nfrom pulseloop.kernel.events import X\nfrom . import special\n")
    write(tmp_path, "src/pulseloop/runtime/special.py", "from pulseloop.kernel import state as S\n")
    write(tmp_path, "AGENTS.md", "# 入口\n见 [STATUS.md](STATUS.md#现状)。\n")
    write(tmp_path, "STATUS.md", "# 现状\n")
    return tmp_path


def test_repo_itself_passes():
    proc = run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "check_layers: ok" in proc.stdout


def test_clean_skeleton_passes(skeleton):
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize("rel, source, line", [
    ("src/pulseloop/kernel/bad.py", "import json\nfrom pulseloop.runtime import ok\n", 2),
    ("src/pulseloop/kernel/bad.py", "import json\n\nfrom ..runtime import ok\n", 3),                # 相对 import 按所在包解析
    ("src/pulseloop/runtime/bad.py", "from pulseloop.kernel import state as S\n", 1),               # 例外只认登记的那个文件
    ("src/pulseloop/runtime/bad.py", "import pulseloop.kernel.state\n", 1),
])
def test_illegal_import_points_at_the_line(skeleton, rel, source, line):
    write(skeleton, rel, source)
    proc = run(skeleton)
    assert proc.returncode == 1
    assert f"{rel}:{line} — " in proc.stdout, proc.stdout


def test_unregistered_package(skeleton):
    write(skeleton, "src/pulseloop/extra/__init__.py", "")
    proc = run(skeleton)
    assert proc.returncode == 1
    assert "src/pulseloop/extra/__init__.py:1 — 包没有登记到任何层" in proc.stdout, proc.stdout


def test_unregistered_top_level_dir(skeleton):
    (skeleton / "frontend").mkdir()
    proc = run(skeleton)
    assert proc.returncode == 1
    assert "frontend/:1 — 仓库顶层目录没有登记" in proc.stdout, proc.stdout


def test_over_budget_agents_md(skeleton):
    path = skeleton / "src/pulseloop/kernel/AGENTS.md"
    path.write_text(path.read_text(encoding="utf-8") + "字" * 8001, encoding="utf-8")
    proc = run(skeleton)
    assert proc.returncode == 1
    assert "src/pulseloop/kernel/AGENTS.md:1 — " in proc.stdout and "超过预算 8000" in proc.stdout, proc.stdout


def test_missing_heading(skeleton):
    path = skeleton / "src/pulseloop/runtime/AGENTS.md"
    path.write_text(path.read_text(encoding="utf-8").replace("## 改动规则\n", "## 别的\n"), encoding="utf-8")
    proc = run(skeleton)
    assert proc.returncode == 1
    assert "src/pulseloop/runtime/AGENTS.md:1 — 缺少节标题：## 改动规则" in proc.stdout, proc.stdout


def test_status_line_budget(skeleton):
    write(skeleton, "STATUS.md", "行\n" * 41)
    proc = run(skeleton)
    assert proc.returncode == 1
    assert "STATUS.md:41 — 41 行，超过预算 40" in proc.stdout, proc.stdout


def test_broken_link_points_at_the_line(skeleton):
    write(skeleton, "STATUS.md", "# 现状\n见 [旧报告](docs/missing.md)，外链 [x](https://example.com) 不查。\n")
    proc = run(skeleton)
    assert proc.returncode == 1
    assert "STATUS.md:2 — 链接目标不存在：docs/missing.md" in proc.stdout, proc.stdout
    assert "example.com" not in proc.stdout


@pytest.mark.parametrize('source,root_source', [
    ('from pulseloop import workspace\n', 'from pulseloop.runtime import ok as workspace\n'),
    ('import pulseloop as p\np.workspace.f()\n', 'from pulseloop.runtime import ok as workspace\n'),
    ('import pulseloop\npulseloop.runtime.ok.f()\n', ''),
])
def test_m1_root_reexports_and_package_attributes(skeleton, source, root_source):
    """M1（F2）：根包再导出与模块属性访问按实际层判。"""
    write(skeleton, 'src/pulseloop/__init__.py', root_source)
    write(skeleton, 'src/pulseloop/kernel/bad.py', source)
    proc = run(skeleton)
    assert proc.returncode == 1
    assert 'src/pulseloop/kernel/bad.py:' in proc.stdout and '不许依赖 pulseloop.runtime' in proc.stdout


def test_m1_symlink_directory_is_explicitly_rejected(skeleton, tmp_path):
    target = tmp_path / 'outside'
    target.mkdir()
    write(target, 'bad.py', 'from pulseloop.runtime import ok\n')
    (skeleton / 'src/pulseloop/kernel/linked').symlink_to(target, target_is_directory=True)
    proc = run(skeleton)
    assert proc.returncode == 1
    assert 'src/pulseloop/kernel/linked:1 — src 下不许符号链接目录' in proc.stdout


@pytest.mark.parametrize('rel,source,rule', [
    ('runtime/bad.py', "def f(p):\n    (p/'events.jsonl').write_text('{}')\n", 'events_log_owner'),
    ('kernel/bad.py', "def f(p):\n    (p/'ledger.jsonl').write_text('{}')\n", 'ledger_io_owner'),
    ('runtime/bad.py', "open('ledger.jsonl', 'a')\n", 'ledger_io_owner'),
    ('runtime/bad.py', "from pathlib import Path\nPath('ledger.jsonl').open()\n", 'ledger_io_owner'),
    ('kernel/bad.py', "open('other')\n", 'kernel_io_owner'),
    ('kernel/bad.py', "p.write_bytes(b'x')\n", 'kernel_io_owner'),
    ('kernel/bad.py', "import os\nos.replace(a, b)\n", 'kernel_io_owner'),
])
def test_m2_io_ownership(skeleton, rel, source, rule):
    """M2（F3）：字面量与调用形状验证 IO 所有权。"""
    write(skeleton, 'src/pulseloop/' + rel, source)
    proc = run(skeleton)
    assert proc.returncode == 1 and rule in proc.stdout
    assert 'src/pulseloop/' + rel + ':' in proc.stdout


def test_m2_owners_and_documented_read_exception(skeleton):
    write(skeleton, 'src/pulseloop/kernel/store.py', "open('events.jsonl', 'a')\n")
    write(skeleton, 'src/pulseloop/runtime/ledger_io.py', "open('ledger.jsonl', 'a')\n")
    write(skeleton, 'src/pulseloop/runtime/reader.py', "NAME = 'events.jsonl'\n")
    registry = skeleton / 'docs/architecture/components.yaml'
    registry.write_text(registry.read_text() + '\nownership_exceptions:\n  - file: src/pulseloop/runtime/reader.py\n    rules: [events_log_owner]\n    reason: 只读探测\n')
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize('exists', [False, True])
def test_m3_angle_link_with_spaces(skeleton, exists):
    """M3（F4）：尖括号目标保留空格。"""
    write(skeleton, 'STATUS.md', '# 现状\n[x](<docs/no such file.md>)\n')
    if exists:
        write(skeleton, 'docs/no such file.md', '# 文件\n')
    proc = run(skeleton)
    assert proc.returncode == (0 if exists else 1), proc.stdout
    if not exists:
        assert 'STATUS.md:2 — 链接目标不存在：docs/no such file.md' in proc.stdout


def test_m6_declared_encoding_diagnostic_and_continued_scan(skeleton):
    """M6（F8）：不支持的合法编码有定位，其它文件继续检查。"""
    (skeleton / 'src/pulseloop/kernel/a.py').write_bytes(b'# coding: latin-1\nx="\xff"\n')
    write(skeleton, 'src/pulseloop/kernel/z.py', 'from pulseloop.runtime import ok\n')
    proc = run(skeleton)
    assert proc.returncode == 1 and 'Traceback' not in proc.stderr
    assert 'kernel/a.py:1 — 不支持的编码' in proc.stdout
    assert 'kernel/z.py:1 — kernel 不许依赖' in proc.stdout


@pytest.mark.parametrize('count,following', [(15, ''), (16, ''), (15, '## 后续\n' + '其它内容\n' * 20)])
def test_m7_status_section_budget(skeleton, count, following):
    """M7（F9）：现状正文最多 15 行；下一个二级标题结束计数。"""
    path = skeleton / 'src/pulseloop/kernel/AGENTS.md'
    path.write_text(path.read_text().split('## 现状')[0] + '## 现状\n' + '内容\n' * count + following)
    proc = run(skeleton)
    assert proc.returncode == (1 if count > 15 else 0), proc.stdout
    if count > 15:
        assert '现状节 16 行，超过预算 15' in proc.stdout


@pytest.mark.parametrize('source', [
    "import importlib\nx = importlib.import_module('pulseloop.runtime.ok')\n",
    "from importlib import import_module as load\nx = load('pulseloop.' + 'runtime.ok')\n",
    "x = __import__('pulseloop.runtime.ok')\n",
    "from importlib.metadata import EntryPoint as EP\nx = EP(name='x', value='pulseloop.runtime.ok:f', group='probe').load()\n",
    "from importlib.metadata import entry_points\nx = entry_points(group='pulseloop.' + name)\n",
])
def test_m10_dynamic_import_requires_registration(skeleton, source):
    """M10（F-S1）：动态调用、拼接和 entry point 都必须登记文件与理由。"""
    rel = 'src/pulseloop/kernel/dynamic.py'
    write(skeleton, rel, source)
    proc = run(skeleton)
    assert proc.returncode == 1 and 'dynamic_imports 未登记' in proc.stdout
    assert rel + ':' in proc.stdout
    registry = skeleton / 'docs/architecture/components.yaml'
    registry.write_text(registry.read_text() + '\ndynamic_imports:\n  - file: ' + rel + '\n    reason: 测试专用动态入口\n')
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout


def test_m10_stale_exception_rejected(skeleton):
    """M10（F-S2）：文件还在但 import 没了也属于过期登记。"""
    write(skeleton, 'src/pulseloop/runtime/special.py', 'X = 1\n')
    proc = run(skeleton)
    assert proc.returncode == 1
    assert '过期登记：src/pulseloop/runtime/special.py 的 import kernel.state 不存在' in proc.stdout


@pytest.mark.parametrize('fragment,ok', [('中文-标题', True), ('中文-标题-1', True), ('no-such', False), ('代码假标题', False)])
def test_m10_heading_anchors(skeleton, fragment, ok):
    """M10（F-S2）：锚点核对标题，支持中文与重复标题，忽略代码块。"""
    write(skeleton, 'docs/target.md', '# 中文 标题\n## 中文 标题\n```md\n# 代码假标题\n```\n')
    write(skeleton, 'STATUS.md', '# 现状\n[x](docs/target.md#' + fragment + ')\n')
    proc = run(skeleton)
    assert proc.returncode == (0 if ok else 1), proc.stdout
    if not ok:
        assert 'STATUS.md:2 — 链接锚点不存在' in proc.stdout


def test_m7_status_heading_with_trailing_spaces(skeleton):
    rel = "src/pulseloop/kernel/AGENTS.md"
    path = skeleton / rel
    content = path.read_text().split("## 现状")[0] + "## 现状   \n"
    write(skeleton, rel, content + "内容\n" * 16)
    proc = run(skeleton)
    assert proc.returncode == 1, proc.stdout
    assert f"{rel}:{len(content.splitlines()) + 16} — 现状节 16 行" in proc.stdout
    assert "缺少节标题" not in proc.stdout


def m1_package(root):
    write(root, "src/pulseloop/__init__.py", "from . import runtime\nfrom .runtime import workspace as decoder\n")
    write(root, "src/pulseloop/runtime/__init__.py", "from . import workspace\n")
    write(root, "src/pulseloop/runtime/workspace.py", "")


@pytest.mark.parametrize("source,line", [
    ("import pulseloop as pl\n\ndef access():\n    return pl.runtime.workspace\n\ndef unrelated():\n    import json as pl\n", 4),
    ("def access():\n    import pulseloop as pl\n    target = pl.runtime.workspace\n    import json as pl\n    return target\n", 3),
    ("import pulseloop as pl\n\ndef access():\n    return pl.runtime.workspace\n\ntarget = access()\nimport json as pl\n", 4),
    ("if True:\n    import pulseloop as pl\nelse:\n    import json as pl\ndef access():\n    return pl.runtime.workspace\n"
     "target = access()\nimport json as pl\n", 6),
    ("if flag:\n    import pulseloop as pl\nelse:\n    import json as pl\ndef access():\n    return pl.runtime.workspace\n"
     "target = access()\nimport json as pl\n", 6),
], ids=["sibling_rebind", "use_then_rebind", "call_before_rebind", "exclusive_branches", "exclusive_branches_unknown"])
def test_m1_union_catches_rebinds(skeleton, source, line):
    """M1：同名的任一 pulseloop 绑定都参与判层，别处的非 pulseloop 重绑不抵消；审计 M2–M5 的反例。"""
    m1_package(skeleton)
    rel = "src/pulseloop/kernel/access.py"
    write(skeleton, rel, source)
    proc = run(skeleton)
    assert proc.returncode == 1, proc.stdout
    assert f"{rel}:{line} — kernel 不许依赖 pulseloop.runtime.workspace" in proc.stdout


@pytest.mark.parametrize("source,line", [
    ("import pulseloop as pl\n\ndef access():\n    import json as pl\n    return pl.decoder\n\ndef unrelated():\n    import json as pl\n", 5),
    ("def access():\n    import pulseloop as pl\n    import json as pl\n    return pl.decoder\n", 4),
    ("import pulseloop as pl\n\ndef access():\n    return pl.decoder\n\nimport json as pl\ntarget = access()\n", 4),
], ids=["function_scope", "reference_order", "call_after_rebind"])
def test_m1_union_false_positive_exception(skeleton, source, line):
    """同一名字既绑 pulseloop 又绑别的模块、属性名碰巧是再导出名：判违例；登记例外后通过且不算过期。"""
    m1_package(skeleton)
    rel = "src/pulseloop/kernel/access.py"
    write(skeleton, rel, source)
    proc = run(skeleton)
    assert proc.returncode == 1, proc.stdout
    assert f"{rel}:{line} — kernel 不许依赖 pulseloop.runtime.workspace" in proc.stdout
    registry = skeleton / "docs/architecture/components.yaml"
    registry.write_text(registry.read_text() + f"  - file: {rel}\n    imports: [runtime.workspace]\n    reason: 别名同名误报\n")
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout


def test_m1_non_pulseloop_bindings_do_not_participate(skeleton):
    """只绑到非 pulseloop 模块的名字不参与判层，属性名是层名也不算。"""
    m1_package(skeleton)
    write(skeleton, "src/pulseloop/kernel/access.py",
          "if flag:\n    import json as pl\nelse:\n    import json.decoder as pl\n"
          "def access():\n    return pl.runtime.workspace\ntarget = access()\nimport json as pl\n")
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout


def test_m1_attribute_chain_as_whole(skeleton):
    """属性链整条解析：runtime 经 pulseloop 访问 kernel.events 合法，与 from pulseloop.kernel import events 一致。"""
    write(skeleton, "src/pulseloop/runtime/chain.py", "import pulseloop as p\nvalue = p.kernel.events.X\n")
    proc = run(skeleton)
    assert proc.returncode == 0, proc.stdout
    write(skeleton, "src/pulseloop/runtime/chain.py", "import pulseloop as p\nvalue = p.kernel.state.Y\n")
    proc = run(skeleton)
    assert proc.returncode == 1
    assert "src/pulseloop/runtime/chain.py:2 — runtime 不许依赖 pulseloop.kernel.state" in proc.stdout


STRESS = {
    "m6_equivalent_22": "if True:\n    import json as alias\nelse:\n    import json as alias\n" * 22,
    "m7_independent_22": "".join(f"if flag{i}:\n    import json as alias{i}\nelse:\n    import math as alias{i}\n"
                                 for i in range(22)),
    "independent_64": "".join(f"if flag{i}:\n    import json as alias{i}\nelse:\n    import math as alias{i}\n"
                              for i in range(64)),
}


@pytest.mark.parametrize("shape", list(STRESS))
def test_m1_union_stress(skeleton, shape):
    """M6/M7 压力形状：合法源码 exit 0，整条命令 < 2 秒。"""
    import time

    write(skeleton, "src/pulseloop/kernel/probe.py", STRESS[shape])
    start = time.monotonic()
    proc = subprocess.run([sys.executable, str(SCRIPT), "--root", str(skeleton)],
                          env=dict(os.environ, PYTHONPATH=str(REPO / "src")),
                          capture_output=True, text=True, timeout=8)
    elapsed = time.monotonic() - start
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert elapsed < 2, f"{shape}：{elapsed:.2f} 秒"


def test_m1_violation_inside_branch_arm(skeleton):
    """M6：两臂汇合时等价，违规只出现在 else 中间，仍定位到访问行。"""
    rel = "src/pulseloop/kernel/probe.py"
    write(skeleton, rel, STRESS["m6_equivalent_22"] + "if True:\n    import json as alias\nelse:\n"
          "    import pulseloop as alias\n    bad = alias.runtime.ok\n    import json as alias\n")
    proc = run(skeleton)
    assert proc.returncode == 1, proc.stdout
    assert f"{rel}:93 — kernel 不许依赖 pulseloop.runtime.ok" in proc.stdout
