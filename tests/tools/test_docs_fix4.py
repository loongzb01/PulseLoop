"""docs-fix4 的规则与文档回归；不改运行行为。"""
import ast
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.fast_contract
REPO = Path(__file__).resolve().parents[2]


def read(rel):
    return (REPO / rel).read_text(encoding='utf-8')


def rule(number):
    return next(line for line in read('ARCHITECTURE.md').splitlines() if line.startswith(f'| R{number} |'))


def test_m4_kernel_has_no_thread_dispatch():
    """M4（F5）：grep kernel 的线程入口；R75 保留宿主阻塞 IO 例外。"""
    forbidden = re.compile(r'\b(?:threading|concurrent|run_in_executor|to_thread)\b')
    hits = [(str(p.relative_to(REPO)), n) for p in (REPO / 'src/pulseloop/kernel').rglob('*.py')
            for n, line in enumerate(p.read_text().splitlines(), 1) if forbidden.search(line)]
    assert hits == []
    assert '宿主阻塞 IO' in rule(75) and '内核与日志写入不跨线程' in rule(75)
    assert '内核调度、状态折叠与日志写入不跨线程' in read('src/pulseloop/runtime/AGENTS.md')


def test_m5_reader_serialization_matches_contract_docs():
    """M5（F7）：两个就绪读树节点只放行一个，文档也必须串行。"""
    code = """
from tests.kernel.kernel_helpers import Sim
from pulseloop.kernel import scheduler
loop={'schema':'pulseloop.loop/2','name':'readers','nodes':{'a':{'kind':'check','params':{'provider':'script'}},'b':{'kind':'judge','params':{'backend':'fake','prompt':'p'}}},'edges':[]}
sim=Sim(loop).start()
assert [x.node for x in scheduler.plan(loop,sim.s,max_parallel=10).ready] == ['a']
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(REPO/'src'), str(REPO)]))
    proc = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert 'check/judge 彼此也串行' in read('contracts/AGENTS.md')
    assert 'check/judge 之间可并行' not in read('contracts/AGENTS.md')


def test_m8_current_key_files_exist():
    """M8（F10）：当前关键文件表只能列实际文件；计划放在表外。"""
    text = read('src/pulseloop/interfaces/AGENTS.md')
    section = text.partition('## 关键文件')[2].split('\n## ', 1)[0]
    for line in section.splitlines():
        if line.startswith('|'):
            for name in re.findall(r'[\w./-]+\.py', line.split('|')[1]):
                assert (REPO/'src/pulseloop/interfaces'/name).is_file(), name
    assert 'watcher' not in text and 'watcher' not in read('AGENTS.md')
    assert '计划：server.py' in text


def test_m9_r52_points_to_both_exercised_drift_cases():
    """M9（C-S1）：规则写出两个时点，验证列绑定已有行为回归。T 线（smallfix6，T12）随新口径改：M 线实现了
    "响应说明回答已应用"（test_resume_fix6.py 的 D-05 用例），R52 加回这句；验证列两个文件里三条具名用例都存在。"""
    named = {'tests/services/test_engine_fix3.py': {'test_drift_during_pause_with_answer_does_not_fake_resumed',
                                                    'test_drift_after_recorded_answer_still_resumes_before_failing'},
             'tests/services/test_resume_fix6.py': {'test_d05_drift_after_recorded_answer_says_applied_for_both_entries'}}
    for path, names in named.items():
        tree = ast.parse(read(path))
        functions = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assert names <= functions, path
        assert path.rpartition('/')[2] in rule(52) and all(name in rule(52) for name in names)
    assert '回答落盘前' in rule(52) and '回答已落盘后的漂移先 resumed' in rule(52)
    assert '响应说明回答已应用' in rule(52)


def test_m11_entry_scopes_and_layer_commands():
    """M11（F-S3/S5）：运行与创建入口分清，验收命令按层。"""
    for number in (11, 65):
        assert 'services' in rule(number) and 'authoring' in rule(number)
        assert 'CLI 创建子命令是合法入口' in rule(number)
    runtime = read('src/pulseloop/runtime/AGENTS.md')
    assert 'tests/<层> -q' in runtime
    assert 'pytest -m "not external" tests -q' not in runtime
    assert 'tests/<层> -q' in read('docs/architecture/layers/runtime.md')
