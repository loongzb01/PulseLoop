"""任务变量、本轮 agent 总结、上游输出与实际 diff 加入提示；CLI 修改工作树由公共入口报告。"""
import json

from pulseloop.kernel.events import digest
from pulseloop.kernel.types import SCHEMAS
from .agent import _relay_enabled, _upstream_agent_remote_ref
from .base import call_backend, keep_reported_model, node
from .model import complete
from .. import workspace
from ..backends import cloud_git
from ..support import plugin, object_output, RuntimeFailure, redact, as_text, final_json_object


def _upstream_remote_ref(ctx):
    if not _relay_enabled(ctx):
        return None
    direct = cloud_git.normalize_remote_ref(ctx.prior_remote_ref)
    if direct is not None:
        return direct
    return _upstream_agent_remote_ref(ctx)


@node("judge")
async def run(ctx, attempt):
    cli = "backend" in ctx.params
    relay_active = _relay_enabled(ctx)
    remote_ref = _upstream_remote_ref(ctx) if (cli and relay_active) else None
    prompt = as_text(ctx.params["prompt"]) + "\n任务变量：\n" + json.dumps(ctx.vars, ensure_ascii=False)
    prompt += "\n本轮 agent 总结：\n" + json.dumps(ctx.agent_summaries, ensure_ascii=False)
    prompt += "\n上游输出：\n" + json.dumps(ctx.inputs, ensure_ascii=False)
    if cli:
        if remote_ref is not None:
            prompt += (
                f"\n远端提交接力（纯云端只读模式）：分支 refs/heads/{remote_ref['branch']}，"
                f"基线提交 {remote_ref['base_sha']}，待审提交 {remote_ref['commit_sha']}；"
                f"在云端容器直接拉取该提交并以 git diff {remote_ref['base_sha']}..{remote_ref['commit_sha']} 审查（不要修改任何文件、不要推送）。"
            )
        else:
            # 契约：CLI 型 backend 自己看工作区，diff 不进 argv（大 diff 会撞 ARG_MAX）。
            base = ctx.base_tree or await workspace.git(ctx.workspace, "rev-parse", "HEAD^{tree}")
            prompt += f"\n工作树改动：当前目录就是工作区，本轮基线树 {base}，用 git 自行查看（不要修改任何文件）。"
    else:
        prompt += "\n工作树 diff：\n" + await workspace.diff(ctx.workspace, ctx.base_tree or "HEAD")
    prompt += '\n只返回 JSON 对象：{"verdict":"pass|block|needs_human","reasons":["理由"]}'
    prompt = redact(prompt, ctx.environment)
    system_raw = as_text(ctx.params["system"]) if ctx.params.get("system") is not None else None
    system = redact(system_raw, ctx.environment) if system_raw is not None else None
    if system is not None:
        attempt.result["call"]["system_digest"] = digest(system)
    attempt.result["call"]["prompt_digest"] = digest(prompt)
    schema = SCHEMAS["result"]["$defs"]["out_judge"]
    if not cli:
        return await complete(ctx, attempt, prompt, schema)
    backend = plugin("backends", ctx.params["backend"])
    # judge 一律只读：能只读的后端收窄工具/沙箱，不能的（dsh）靠公共入口的改树检查兜底。
    response = await call_backend(backend, prompt, ctx.workspace, ctx.environment, system=system,
                                  model=ctx.params.get("model"), on_event=attempt.event,
                                  timeout=ctx.timeout, idle_timeout=ctx.idle_timeout, read_only=True,
                                  effort=ctx.params.get("effort"),
                                  network=(ctx.loop.get("boundary") or {}).get("network", True),
                                  cloud_relay=relay_active, remote_ref=remote_ref)
    keep_reported_model(attempt, response)
    attempt.usage(response.usage)
    attempt.record("stdout", response.stdout)
    attempt.record("stderr", response.stderr)
    attempt.reasoning(getattr(response, "reasoning", ""))
    if response.exit_code:
        raise RuntimeFailure("killed" if response.exit_code < 0 else "backend_error", "judge backend 执行失败", exit_code=response.exit_code)
    attempt.record("response", response.summary)
    verdict, broken = final_json_object(response.summary)
    if broken:
        raise RuntimeFailure("invalid_output", f"judge 最后的 JSON 判决不完整或写坏了（不取前面的旧对象）：{response.summary[-200:]}")
    if verdict is None:
        raise RuntimeFailure("invalid_output", f"judge 输出不是 JSON 对象：{response.summary[:200]}")
    return object_output(verdict, schema)
