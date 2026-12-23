"""把事件夹具里的 id 换成按内容算出的真 id（pulseloop.kernel.events.event_id）。

用法：
    python3 tools/refresh_fixture_ids.py [文件 ...]          # 改写，默认 tests/contracts/examples/events_coding.jsonl
    python3 tools/refresh_fixture_ids.py --check [文件 ...]  # 只比对 id（不比排版），有不符退出码 1；默认查 CHECKED

只改 id，其余字段和键序原样保留。改了夹具内容（payload、node、attempt…）后重跑一次。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pulseloop.kernel.events import event_id  # noqa: E402

DEFAULT = ROOT / "tests" / "contracts" / "examples" / "events_coding.jsonl"
# 无参 --check 查的全部含事件 id 的夹具。改写模式的默认仍只是 DEFAULT：
# 改写会按本工具的排版重写整份，录下来的 golden 不能被顺手改排版。
CHECKED = [
    DEFAULT,
    ROOT / "tests" / "contracts" / "examples" / "events_fix6_fields.jsonl",
    ROOT / "tests" / "kernel" / "fixtures" / "coding_events.jsonl",
    ROOT / "evals" / "fixtures" / "coding_loop" / "events.jsonl",
    ROOT / "evals" / "fixtures" / "coding_loop" / "real_run" / "events.jsonl",
]


def refresh(text: str) -> str:
    out = []
    for line in text.splitlines():
        ev = json.loads(line)
        ev["id"] = event_id(ev["run_id"], ev["type"], ev["round"], ev["branch"], ev.get("node"), ev.get("attempt"),
                            ev["payload"])
        out.append(json.dumps(ev, ensure_ascii=False))
    return "".join(line + "\n" for line in out)


def stale_lines(text: str) -> list[int]:
    """id 与内容不符的行号。只比 id，不比排版：store 写的规范 JSON 和本工具写的带空格 JSON 都算一致。"""
    return [i for i, (old, new) in enumerate(zip(text.splitlines(), refresh(text).splitlines()), 1)
            if json.loads(old)["id"] != json.loads(new)["id"]]


def main(argv: list[str]) -> int:
    check = "--check" in argv
    files = [Path(a) for a in argv if a != "--check"] or (CHECKED if check else [DEFAULT])
    stale = False
    for path in files:
        old = path.read_text(encoding="utf-8")
        new = refresh(old)
        if check:
            if stale_lines(old):
                print(f"{path} 的 id 与内容不符，运行 python3 tools/refresh_fixture_ids.py", file=sys.stderr)
                stale = True
        elif new != old:
            path.write_text(new, encoding="utf-8")
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
