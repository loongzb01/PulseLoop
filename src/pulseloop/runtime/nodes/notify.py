"""按 entry point 选择通知通道。"""
from .base import node
from ..support import plugin, redact, as_text


@node("notify")
async def run(ctx, attempt):
    name = ctx.params.get("channel", "stdout")
    return await plugin("channels", name).send(redact(as_text(ctx.params["message"]), ctx.environment),
                                               args=ctx.params.get("args", {}), env=ctx.environment)
