"""ui-locate 离线确定性假程序；不截真实屏幕、不调用模型。"""
import json, sys
json.load(sys.stdin)
print(json.dumps({"image": "tmp/fake-screen.png", "frame": {"width": 1920, "height": 1080, "scale": 2.0}}))
