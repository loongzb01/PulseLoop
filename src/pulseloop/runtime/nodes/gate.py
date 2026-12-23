"""无副作用聚合；暂停和人工回答由 services/kernel 处理。"""
from .base import node


@node("gate")
async def run(ctx, attempt):
    p = ctx.params
    if p.get("mode", "all_pass") == "human":
        return {"verdict": "needs_human", "by": "auto"}
    verdicts = []
    for name, output in ctx.inputs.items():
        kind = ctx.loop.get("nodes", {}).get(name, {}).get("kind")
        if kind not in ("check", "judge", "gate"):
            continue
        value = output.get("status" if kind == "check" else "verdict")
        if value not in {"pass", "warn", "fail", "block", "needs_human"}:
            raise ValueError("上游判决缺失或不合法")
        verdicts.append(p.get("on_warn", "pass") if value == "warn" else value)
    verdict = "fail" if any(v in ("block", "fail") for v in verdicts) else "needs_human" if "needs_human" in verdicts else "pass"
    return {"verdict": verdict, "by": "auto"}
