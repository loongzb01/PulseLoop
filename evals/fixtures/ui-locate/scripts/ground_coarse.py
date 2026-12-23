"""ui-locate 离线确定性假程序；不截真实屏幕、不调用模型。"""
import json, sys
request = json.load(sys.stdin)
frame = next(value["frame"] for value in request["inputs"].values() if "frame" in value)
found = "保存" in request["params"]["instruction"]
result = {"found": found, "frame": frame, "reason": "" if found else "未找到目标"}
if found:
    result["point"] = {"x": 750, "y": 250}
print(json.dumps(result, ensure_ascii=False))
