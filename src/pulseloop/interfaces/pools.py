"""把本机执行者配置读成 catalog["executors"]：创建流程（CLI create / MCP / recompile）共用。

authoring 不读文件也不碰 runtime，所以读配置（runtime.executors_config.load_config，内含 kernel.executors.check_config）
在这里做，结果 {path, pools?, error?} 作为 catalog 的一个键传给 compile / verify：
- 没有配置文件：只有 path（用到池的设计稿报 UNKNOWN_POOL，消息里带这个路径）；
- 配置存在但不能用：error 写原因，pools 缺失（用到池的设计稿报 EXECUTORS_CONFIG；没用池的设计稿不受影响）；
- 配置可用：pools 是 池名 → 有序候选。
这里不 import services，也不加载后端，所以 catalog 命令仍只读 runtime 的静态信息。
"""
from __future__ import annotations

from pulseloop.authoring import catalog as C

ERROR_LIMIT = 1000


def context() -> dict:
    from pulseloop.runtime import executors_config as E
    path = E.config_path()
    try:
        config = E.load_config(path)
    except E.ExecutorsConfigError as e:
        return {"path": str(path), "error": "；".join(e.problems)[:ERROR_LIMIT]}
    if config is None:
        return {"path": str(path)}
    return {"path": str(path), "pools": config.get("pools") or {}}


def build_catalog(installed: dict, programs: list[dict], **kw) -> dict:
    """C.build 加上本机的池定义。"""
    return C.build(installed, programs, executors=context(), **kw)
