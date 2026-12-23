"""ui-locate 离线确定性假程序；不截真实屏幕、不调用模型。"""
import json, sys
request = json.load(sys.stdin)
zoom = next(value for value in request["inputs"].values() if "crop" in value)
found = "保存" in request["params"]["instruction"]
result = {"found": found, "crop": zoom["crop"], "scale": zoom["scale"], "reason": "" if found else "精定位未找到目标"}
if found:
    result["point"] = {"x": 500, "y": 500}
print(json.dumps(result, ensure_ascii=False))
