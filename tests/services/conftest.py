"""services 测试注册共用夹具，构造器和夹具统一在 services_helpers.py。"""
import pytest

from tests.services.services_helpers import fake_dsh, registered_plugins, repo, repo_template, write_loop  # noqa: F401


@pytest.fixture(autouse=True)
def _no_host_executors(tmp_path_factory, monkeypatch):
    """S3：与 interfaces/conftest 同口径——不许读宿主真实的执行者配置与额度账本，
    默认指向一个不存在的文件；要测池或账本的用例自己 monkeypatch.setenv 覆盖。"""
    empty = tmp_path_factory.mktemp("no-executors")
    monkeypatch.setenv("PULSELOOP_EXECUTORS", str(empty / "executors.json"))
    monkeypatch.setenv("PULSELOOP_LEDGER", str(empty / "ledger.jsonl"))
