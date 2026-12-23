#!/usr/bin/env python3
"""services 测试用的离线 dsh：task 里每个 write:<路径> 往该文件追加一行随机内容（每次都改树），
py:<路径> 追加一行随机注释（Python 文件改完仍能导入），然后回放 tests/runtime/dsh.jsonl 的协议事件
（judge 的 task 带"只返回 JSON"时 final 换成 pass 判决）。"""
import json
import pathlib
import sys
import uuid

args = sys.argv[1:]
assert args[:2] == ["headless", "--json"], args
# 与 tests/runtime/fake_dsh.py 同：选项都必须在 -- 之前；task 前有 -- 分隔
options = args[2:args.index("--")]
parsed_opts = {}
i = 0
while i < len(options):
    flag = options[i]
    assert flag in ("--permission-mode", "--approval-policy", "--add-dir", "--session-id"), args
    assert i + 1 < len(options), args
    parsed_opts.setdefault(flag, []).append(options[i + 1])
    i += 2
assert parsed_opts.get("--permission-mode") in (["read-only"], ["workspace-write"]), args
assert parsed_opts.get("--approval-policy") == ["never"], args
assert len(args) == args.index("--") + 2, args
for word in args[-1].split():
    if word.startswith(("write:", "py:")):
        prefix, _, name = word.partition(":")
        path = pathlib.Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(("# " if prefix == "py" else "") + uuid.uuid4().hex + "\n")
fixture = pathlib.Path(__file__).resolve().parents[1] / "runtime" / "dsh.jsonl"
for raw in fixture.read_text(encoding="utf-8").splitlines():
    event = json.loads(raw)
    if event["type"] == "final" and "只返回 JSON" in args[-1]:   # judge：同 tests/runtime/fake_dsh.py 给 pass 判决
        event["text"] = '{"verdict":"pass","reasons":["已核对"]}'
    print(json.dumps(event), flush=True)
