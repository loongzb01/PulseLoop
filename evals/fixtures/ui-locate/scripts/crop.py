"""ui-locate 离线确定性假程序；不截真实屏幕、不调用模型。"""
import json, sys
request = json.load(sys.stdin)
coarse = next(value for value in request["inputs"].values() if "point" in value and "frame" in value)
frame, point = coarse["frame"], coarse["point"]
size = request["params"].get("size", 512)
width, height = min(size, frame["width"]), min(size, frame["height"])
x = max(0, min(frame["width"] - width, point["x"] * frame["width"] / 1000 - width / 2))
y = max(0, min(frame["height"] - height, point["y"] * frame["height"] / 1000 - height / 2))
print(json.dumps({"image": "tmp/fake-crop.png", "crop": {"x": x, "y": y, "width": width, "height": height}, "scale": frame["scale"]}))
