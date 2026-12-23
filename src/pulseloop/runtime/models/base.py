"""模型 provider 接收已展开的 prompt，返回原始内容和实际用量。"""
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class ModelResult:
    content: str | dict
    usage: dict
    warnings: tuple[str, ...] = ()
    call: dict = field(default_factory=dict)   # 合进结果 call 的额外字段（如 openai 的 web_search 痕迹）


class Model(Protocol):
    default_model: str

    async def complete(self, prompt, *, env, model=None, system=None,
                       temperature=1, output_schema=None, timeout=120) -> ModelResult: ...
    # 可选关键字 effort、web_search：provider 在 complete 上声明了才传（META 的 efforts、web_search 同时登记给目录），
    # 没声明却写了就 provider_error，不静默忽略。
