"""任何输出 CheckerResult 的程序。"""
from ..nodes.program import execute_program


class ScriptProvider:
    META = {"help": "任何输出 CheckerResult 的程序", "args": [
        {"name": "argv", "required": False, "type": "list", "help": "程序命令；与 node_file 二选一"},
        {"name": "node_file", "required": False, "type": "string", "help": ".node.yaml 路径；与 argv 二选一"},
        {"name": "args", "required": False, "type": "object", "help": "进 stdin 的 params"}]}

    async def check(self, ctx, attempt):
        params = {**ctx.params.get("args", {})}
        params.setdefault("cwd", ctx.params.get("cwd", "."))
        return await execute_program(ctx, attempt, params)
