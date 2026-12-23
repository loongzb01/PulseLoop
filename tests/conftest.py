"""全树共用的 pytest 钩子。目前只做一件事：把 serial 标记接到 xdist 的分组机制上（W5）。

并行跑法：`pytest -n <路数> --dist loadgroup tests/<层>`；不带 -n 时 serial 标记无任何作用，行为与以前相同。
标 serial 的用例都归到同一个 xdist 组，loadgroup 保证同组用例落在同一个工作进程里顺序跑。
"""
import pytest

SERIAL_GROUP = "serial"


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    for item in items:
        if item.get_closest_marker("serial") and not item.get_closest_marker("xdist_group"):
            item.add_marker(pytest.mark.xdist_group(SERIAL_GROUP))
