"""检查运行成功与业务判决分开：fail 仍是合法 CheckerResult。"""
from .base import node
from ..support import plugin, validate


@node("check")
async def run(ctx, attempt):
    output = await plugin("providers", ctx.params["provider"]).check(ctx, attempt)
    validate("checker", output)
    return output
