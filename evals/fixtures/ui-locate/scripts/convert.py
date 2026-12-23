"""ui-locate 离线确定性假程序；不截真实屏幕、不调用模型。"""
import json, sys
request = json.load(sys.stdin)
fine = next(value for value in request["inputs"].values() if "found" in value and (not value["found"] or "crop" in value))
if not fine["found"]:
    result = {"found": False, "confidence": 0, "reason": fine["reason"]}
else:
    point, crop, scale = fine["point"], fine["crop"], fine["scale"]
    result = {"found": True, "x": (crop["x"] + point["x"] * crop["width"] / 1000) / scale,
              "y": (crop["y"] + point["y"] * crop["height"] / 1000) / scale, "confidence": 1, "reason": ""}
print(json.dumps(result, ensure_ascii=False))
