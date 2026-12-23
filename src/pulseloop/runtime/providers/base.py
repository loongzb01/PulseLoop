"""check provider 返回 CheckerResult；运行故障抛 RuntimeFailure。"""
from typing import Protocol


class Provider(Protocol):
    async def check(self, ctx, attempt) -> dict: ...
