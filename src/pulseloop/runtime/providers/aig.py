"""AIG 原生 JSON 报告适配；只搬运判决，不执行其建议命令。"""
import os
import sys
from pathlib import Path

from ..supervisor import run_process
from ..support import check_process, object_output, RuntimeFailure


class AigProvider:
    META = {"help": "agent-impact-graph 报告，pass/warn/block 转 pass/warn/fail", "args": [
        {"name": "check", "required": False, "type": "string", "help": "scope/layer/pre_impact 分别运行 scope-guard/layer-guard/pre-impact；省略时 validate-map"},
        {"name": "cli_args", "required": False, "type": "list", "help": "agent_impact_graph.cli 的参数，默认 validate-map"},
        {"name": "argv", "required": False, "type": "list", "help": "完整命令，覆盖默认"}]}

    async def check(self, ctx, attempt):
        args = ctx.params.get("args", {})
        root = Path(os.environ.get("PULSELOOP_AIG_ROOT", str(Path.home() / ".pulseloop/agent-impact-graph")))
        checks = {"scope": "scope-guard", "layer": "layer-guard", "pre_impact": "pre-impact"}
        if "check" in args:
            check = args["check"]
            if not isinstance(check, str) or check not in checks:
                raise RuntimeFailure("provider_error", "未知 AIG check；只支持 scope/layer/pre_impact")
            if "argv" in args or "cli_args" in args:
                raise RuntimeFailure("provider_error", "AIG check 不能与 argv/cli_args 同时指定")
            cli_args = ["run", "--intent", checks[check], "--repo-root", str(ctx.workspace),
                        "--output", str(Path(ctx.node_dir) / "aig"), "--working-tree"]
        else:
            cli_args = args.get("cli_args", ["validate-map", "--map", str(Path(ctx.workspace) / ".agent/repository-map.yaml"),
                                             "--repo-root", str(ctx.workspace)])
        # 本机项目以 python -m 暴露 CLI，没有名为 aig 的 console_script。
        argv = args.get("argv", [sys.executable, "-m", "agent_impact_graph.cli", *cli_args])
        try:
            # JSON 报告从 stdout 读，与 program 同口径（R18）：非法 UTF-8 是 invalid_output，不替换成 U+FFFD 后照常解析。
            proc = await run_process(argv, ctx.workspace if "argv" in args else root,
                                     env=ctx.environment, timeout=ctx.timeout, idle_timeout=ctx.idle_timeout, on_line=attempt.line,
                                     stdout_errors="strict")
        except FileNotFoundError:
            raise RuntimeFailure("provider_error", "找不到 AIG CLI") from None
        except UnicodeDecodeError as exc:
            failure = RuntimeFailure("invalid_output", "AIG JSON 报告 stdout 不是有效 UTF-8 编码")
            failure.stdout, failure.stderr = exc.stdout, exc.stderr
            raise failure from None
        attempt.record("stdout", proc.stdout)
        attempt.record("stderr", proc.stderr)
        if proc.timed_out or proc.idle_timed_out or proc.killed or proc.exit_code < 0:
            check_process(proc)
        try:
            report = object_output(proc.stdout)
        except (ValueError, RuntimeFailure):
            raise RuntimeFailure("provider_error", "AIG 不可用或未返回 JSON 报告") from None
        status = report.get("status")
        if status not in {"pass", "warn", "fail", "block"}:
            raise RuntimeFailure("invalid_output", "AIG 报告缺少有效 status")
        if proc.exit_code and status in {"pass", "warn"}:
            check_process(proc, "provider_error")
        findings = [{"severity": "error", "message": item["message"], **({"code": item["code"]} if "code" in item else {})}
                    for item in report.get("errors", [])]
        if not findings and status != "pass":
            findings = [{"severity": "warn" if status == "warn" else "error", "message": f"AIG 判决：{status}，详情见 data"}]
        return {"status": "fail" if status == "block" else status, "findings": findings,
                "checker": {"name": "aig"}, "data": report}
