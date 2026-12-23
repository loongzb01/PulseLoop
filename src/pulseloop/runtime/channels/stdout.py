"""打印到终端（stderr），不占 CLI/MCP 的 stdout；也可使用宿主提供的文本 sink。"""
import asyncio
import sys


class StdoutChannel:
    META = {"help": "打印到标准输出", "args": []}

    def __init__(self, sink=None):
        self.sink = sink

    async def send(self, message, *, args, env):
        sink = self.sink if self.sink is not None else sys.stderr
        def write():
            sink.write(message + "\n")
            sink.flush()
        await asyncio.get_running_loop().run_in_executor(None, write)
        return {"delivered": True, "channel": "stdout"}
