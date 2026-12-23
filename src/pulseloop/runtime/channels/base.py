"""通知通道契约。"""
from typing import Protocol


class Channel(Protocol):
    async def send(self, message, *, args, env) -> dict: ...
