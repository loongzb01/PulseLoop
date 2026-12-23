#!/usr/bin/env python3
"""services 测试用的假程序：stdin 的 params.outputs 是输出序列，第 n 次调用吐第 n 个（用完重复最后一个）。
计数存在 params.counter 指向的文件里（放在工作树外，不改树）。"""
import json
import pathlib
import sys

params = json.load(sys.stdin)["params"]
outputs = params["outputs"]
counter = pathlib.Path(params["counter"]) if params.get("counter") else None
n = int(counter.read_text()) if counter and counter.exists() else 0
if counter:
    counter.write_text(str(n + 1))
print(json.dumps(outputs[min(n, len(outputs) - 1)]))
