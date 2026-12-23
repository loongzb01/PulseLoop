"""prompt 已由调用方展开；输出对象直接供下游读取。"""
import inspect
import json
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from pulseloop.kernel.events import digest
from .base import call_backend, keep_reported_model, node
from ..supervisor import baseline_env
from ..support import RuntimeFailure, as_text, final_json_object, object_output, plugin, redact


def _prepare_call(ctx, attempt, prompt):
    call = attempt.result["call"]
    prompt = redact(as_text(prompt), ctx.environment)
    system = redact(ctx.params.get("system"), ctx.environment)
    call["prompt_digest"] = digest(prompt)
    if system is not None:
        call["system_digest"] = digest(system)
    return prompt, system


def _provider_options(ctx, call, provider):
    """effort、web_search 只交给在 complete 上声明了它们的 provider；写了却不支持就 provider_error，不降级。
    声明了强度（META.efforts）的 provider 每次都在 call.effort 记下实际发送的强度，没发送记 default。"""
    accepted = inspect.signature(provider.complete).parameters
    meta = getattr(provider, "META", None)
    meta = meta if isinstance(meta, dict) else {}
    options = {}
    for key in ("effort", "web_search"):
        if ctx.params.get(key) is None:
            continue
        declared = meta.get("efforts") if key == "effort" else meta.get("web_search") is True
        if key not in accepted or not declared:
            raise RuntimeFailure("provider_error", f"provider {call['provider']} 不支持 {key}")
        options[key] = ctx.params[key]
    if meta.get("efforts"):
        call["effort"] = options.get("effort", "default")
    return options


async def complete(ctx, attempt, prompt, schema):
    call = attempt.result["call"]
    prompt, system = _prepare_call(ctx, attempt, prompt)
    provider = plugin("models", call["provider"])
    call["model"] = call["model"] or provider.default_model
    options = _provider_options(ctx, call, provider)
    try:
        response = await provider.complete(prompt, env=ctx.environment, model=call["model"],
                                           system=system, temperature=call["temperature"],
                                           output_schema=schema, timeout=ctx.timeout, **options)
    except RuntimeFailure as failure:
        call.update(getattr(failure, "call", None) or {})
        for warning in getattr(failure, "warnings", ()):
            attempt.emit({"note": warning})
        if hasattr(failure, "usage"):
            attempt.usage(failure.usage)
        raise
    call.update(getattr(response, "call", None) or {})
    for warning in getattr(response, "warnings", ()):
        attempt.emit({"note": warning})
    attempt.usage(response.usage)
    attempt.record("response", response.content if isinstance(response.content, str) else json.dumps(response.content))
    return object_output(response.content, schema)


def _temp_parent(ctx):
    roots = (Path(ctx.workspace).resolve(), Path(ctx.run_dir).resolve())
    for candidate in (gettempdir(), "/tmp"):
        parent = Path(candidate).resolve()
        if not any(parent.is_relative_to(root) for root in roots):
            return parent
    raise RuntimeFailure("provider_error", "没有位于工作区与运行目录之外的临时目录")


def _subscription_usage(usage):
    return {k: v for k, v in usage.items() if k not in ("cost", "currency")}


async def _complete_cli(ctx, attempt, prompt, schema):
    params = ctx.params
    task = f"{as_text(prompt)}\n\n只返回一个 JSON 对象，须符合以下 JSON Schema：\n{json.dumps(schema, ensure_ascii=False)}"
    task, system = _prepare_call(ctx, attempt, task)
    effort = params.get("effort")
    if effort is not None:
        attempt.emit({"note": f"model CLI effort={effort}"})
    backend = plugin("backends", params["backend"])
    model_reported = False

    def on_event(event):
        nonlocal model_reported
        if event.get("type") == "model" and isinstance(event.get("model"), str) and event["model"]:
            model_reported = True
        if isinstance(event.get("usage"), dict):
            event = {**event, "usage": _subscription_usage(event["usage"])}
        attempt.event(event)

    with TemporaryDirectory(prefix="pulseloop-model-", dir=_temp_parent(ctx)) as cwd:
        # 只传宿主运行基线（含 CLI 登录目录），节点放行的变量仍照常用于提示词脱敏。
        env = {**baseline_env(ctx.environment), "TMPDIR": cwd}
        response = await call_backend(backend, task, Path(cwd), env, system=system,
                                      model=params.get("model"), effort=effort, on_event=on_event,
                                      timeout=ctx.timeout, idle_timeout=ctx.idle_timeout, no_tools=True)
    if not model_reported and response.exit_code == 0:
        attempt.result["call"]["model"] = ""
    keep_reported_model(attempt, response)
    attempt.usage(_subscription_usage(response.usage or {}))
    attempt.record("stdout", response.stdout)
    attempt.record("stderr", response.stderr)
    attempt.reasoning(getattr(response, "reasoning", ""))
    if response.exit_code:
        raise RuntimeFailure("killed" if response.exit_code < 0 else "backend_error",
                             "model backend 执行失败", exit_code=response.exit_code)
    attempt.record("response", response.summary)
    value, broken = final_json_object(response.summary, top_level_only=True)
    if broken:
        raise RuntimeFailure("invalid_output", "model 最后的 JSON 对象不完整或写坏了")
    return object_output(value, schema)


@node("model")
async def run(ctx, attempt):
    if "backend" in ctx.params:
        return await _complete_cli(ctx, attempt, ctx.params["prompt"], ctx.params["output_schema"])
    return await complete(ctx, attempt, ctx.params["prompt"], ctx.params["output_schema"])
