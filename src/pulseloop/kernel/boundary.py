"""边界核对：路径、命令、联网。纯函数，输入是 boundary 定义和运行时交回的数据（diff 出的文件、argv、声明）。

返回的 Violation 就是 boundary_violation 事件 payload.violations[] 的一项：{rule, path?|command?, action}。
内核不是沙箱：这里只核对，回滚和裁决由 services 按 resolve_policy 执行。

路径规则（按路径分量前缀匹配，src 匹配 src/a.py，不匹配 srcx/a.py；"." 和 "" 是 workspace 根，长度 0 的前缀，
匹配所有路径）：
- 取 forbid_paths 里最长的匹配前缀和 boundary.write_paths 里最长的匹配前缀，长的赢，同长 forbid 赢。
  forbid 赢 → action=reverted（硬禁区，直接回滚）。所以 write_paths 能给 forbid 下的某个文件开例外。
- 否则若写的范围有限制（boundary.write_paths 存在，或给了 agent_write_paths）而路径不在范围内
  → rule=write_paths，action=flagged（等解决者）。agent_write_paths 给出时它就是范围（它 ⊆ boundary.write_paths）。
"""
from __future__ import annotations

from typing import Iterable, Mapping

Violation = dict


def _parts(path: str) -> list[str]:
    return [p for p in path.split("/") if p not in ("", ".")]


def _longest(path: str, roots: Iterable[str]) -> int:
    """path 落在哪个前缀下，返回最长匹配前缀的分量数（根是 0）；都不匹配返回 -1。"""
    parts = _parts(path)
    best = -1
    for root in roots:
        r = _parts(root)
        if parts[:len(r)] == r:
            best = max(best, len(r))
    return best


def check_paths(boundary: Mapping, changed_files: Iterable[str],
                agent_write_paths: Iterable[str] | None = None) -> list[Violation]:
    forbid = list(boundary.get("forbid_paths", []))
    write = boundary.get("write_paths")
    scope = list(agent_write_paths) if agent_write_paths is not None else write
    out: list[Violation] = []
    for path in changed_files:
        lf = _longest(path, forbid)
        lw = _longest(path, write or [])
        if lf >= 0 and lf >= lw:
            out.append({"rule": "forbid_paths", "path": path, "action": "reverted"})
        elif scope is not None and _longest(path, scope) < 0:
            out.append({"rule": "write_paths", "path": path, "action": "flagged"})
    return out


def check_argv(boundary: Mapping, argv: list[str]) -> list[Violation]:
    """跑前核对 program 的 argv：有 allow 时 argv[0] 必须与 allow 某一项逐字相等（不按 basename 放行，
    /tmp/python3 不等于 python3）；拼起来不含 forbid 任一项。"""
    commands = boundary.get("commands") or {}
    out: list[Violation] = []
    allow = commands.get("allow")
    if allow is not None and argv and argv[0] not in allow:
        out.append({"rule": "commands", "command": argv[0], "action": "flagged"})
    joined = " ".join(argv)
    for bad in commands.get("forbid", []):
        if bad in joined:
            out.append({"rule": "commands", "command": bad, "action": "flagged"})
    return out


def check_network(boundary: Mapping, declared: bool) -> Violation | None:
    """节点声明要联网而 boundary.network 为 false（默认 true）。"""
    if declared and boundary.get("network", True) is False:
        return {"rule": "network", "action": "flagged"}
    return None


def resolve_policy(boundary: Mapping) -> str:
    """flagged 的越界交给谁：ask 暂停等人；revert 只回滚越界文件继续。"""
    return boundary.get("on_violation", "ask")


def reverted_paths(violations: Iterable[Violation]) -> list[str]:
    """需要立即回滚的路径（forbid 命中）。"""
    return [v["path"] for v in violations if v["action"] == "reverted" and "path" in v]
