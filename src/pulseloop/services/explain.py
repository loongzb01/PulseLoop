"""explain：把 loop 定义翻成人话。措辞复用 kernel/events.py 的句式表（暂停原因、停止原因、结果、人工动作）。
节点按拓扑波次编号（同一波加 a b c）；boundary、budget、iteration 各一段；verbose 附编译后的边与 retry 原文。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from pulseloop.kernel import driver, graph, scheduler
from pulseloop.kernel.events import CONTINUE_WORDS, OUTCOME_LABEL, PAUSE_REASON_LABEL, STOP_REASON_LABEL

from .common import Outcome, read_loop

KIND_LABEL = {"agent": "智能体", "model": "模型调用", "program": "程序", "check": "检查", "judge": "评审",
              "gate": "关卡", "notify": "通知"}
FAIL_MEANS = {"agent": "backend 报错", "model": "调用失败或输出不合 schema", "program": "退出码非零或输出不合法",
              "check": "status=fail", "judge": "verdict=block", "gate": "verdict=fail", "notify": "发送失败"}
BUSINESS_FAIL_MEANS = {**FAIL_MEANS, "agent": "on_fail.when 命中", "model": "on_fail.when 命中",
                       "program": "退出码非零", "notify": "on_fail.when 命中"}
# retry.when 与该种类的默认失败定义相同时不重复说"也算失败"
DEFAULT_FAIL_WHEN = {"check": ("status", "fail"), "judge": ("verdict", "block"), "gate": ("verdict", "fail")}
SELECT_LABEL = {"best": "前沿里最好的一条", "all": "前沿全部", "ask": "暂停等人选（{}）".format(PAUSE_REASON_LABEL["select_frontier"])}
RESTART_FROM_LABEL = {"best": "账本最优", "seed": "初始种子"}   # = loop.schema restart.from 的字符串闭集（human 已删）
VIOLATION_POLICY = {"ask": "越界时暂停等人裁决", "revert": "越界的文件直接回滚、继续跑"}
# 与 runtime/nodes/base.py 的种类默认时限同一套规则（这里手抄一份、测试钉住两边一致）：explain 只在节点引用 node_file、
# 要读它自带的时限时才按需加载 runtime（program.load_node），其余路径不加载 runtime。只念非默认值。
DEFAULT_TIMEOUT = {"agent": 4 * 3600, "judge": 3600, "check": 3600, "program": 3600}
OTHER_TIMEOUT = 120
DEFAULT_IDLE = 15 * 60   # 只给 agent 与带 backend 的 CLI judge；其余默认等于总时限

def _value(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v

def cond_text(cond: Mapping | None, has_retry: bool = True) -> str:
    if cond is None: return "通过"
    if "on_failure" in cond: return "重试用完仍失败" if has_retry else "失败时"
    if "else" in cond: return "其余情况"
    if "equals" in cond: return f"{cond['field']} = {_value(cond['equals'])}"
    return f"{cond['field']} ∈ {{{'、'.join(_value(v) for v in cond['in'])}}}"

def rule_text(rule: Any) -> str:
    if isinstance(rule, Mapping):
        if "judge" in rule: return f"由评审节点 {rule['judge']} 判断"
        prog = rule["program"]
        return f"由程序 {prog.get('node_file') or ' '.join(prog['argv'])} 判断"
    r = driver.parse_rule(rule)
    if r.kind == "improve":
        return f"{r.metric} 比上次接纳的更好" + (f"至少 {r.min_delta:g}" if r.min_delta else "")
    if r.kind == "reached": return f"{r.metric} 达到 {r.value:g}"
    if r.kind in ("rounds", "stall"):
        return f"跑满 {r.n} 轮" if r.kind == "rounds" else f"连续 {r.n} 轮没有进展"
    return "所有指标都不退步" if r.kind == "no_regress" else "预算用完"

def who(p: Mapping, cli: bool) -> str:
    """执行者带模型与强度："codex（gpt-6.1-sol，强度 high）"。缺省值与运行层一致（agent=dsh、judge=deepseek）；
    没写 model 时 CLI 后端随本机配置，API provider 用它自己的默认；没写 effort 不念（由后端默认）。"""
    name = p.get("backend", "dsh") if cli else p.get("provider", "deepseek")
    model = p.get("model") or ("未写 model，随本机 CLI 配置" if cli else "未写 model，用 provider 默认")
    effort = f"，强度 {p['effort']}" if p.get("effort") else ""
    return f"{name}（{model}{effort}）"

def member(e: Mapping) -> str:
    """池成员念成 "opencode（opencode/deepseek-v4.1-flash-free，强度 high）"，与 who() 同一写法。"""
    return f"{e['backend']}（{e['model']}{'，强度 ' + e['effort'] if e.get('effort') else ''}）"

def pool_text(p: Mapping) -> str:
    """params.executors（池在编译时展开冻结的候选，按优先级）→ 一句话：谁先做、额度用完换谁、全用完怎样。"""
    rest = p["executors"][1:]
    named = f"执行者池 {p['pool']}" if p.get("pool") else "候选执行者"
    swap = f"额度用完依次换 {'、'.join(member(e) for e in rest)}" if rest else "只有这一个候选"
    return f"；{named}：{swap}；候选全部不可用会暂停（有恢复时间就等最早恢复，否则等人处理）；换执行者不消耗重试次数"


def _open_end(text: Any) -> Any:
    """hole 文本后面还要接"；执行者池…"：去掉末尾的句末标点，免得拼出"。；"。"""
    return text.rstrip("。．.！!") if isinstance(text, str) else text

def model_extras(p: Mapping) -> str:
    """API model 步骤的可选能力念出来：强度、联网搜索（及上限）。都没写时为空，旧 loop 的说明不变。"""
    parts = []
    if p.get("effort") and "backend" not in p:
        parts.append(f"强度 {p['effort']}")
    if isinstance(p.get("web_search"), Mapping):
        n = p["web_search"].get("max_calls")
        parts.append(f"联网搜索，服务商托管，{'每次调用最多 ' + str(n) + ' 次' if n else '不设次数上限'}")
    return f"（{'；'.join(parts)}）" if parts else ""

def executors_who(p: Mapping, cli: bool) -> str:
    """执行者：有冻结的候选就念第一个，否则照旧念 backend/provider 与 model。"""
    return member(p["executors"][0]) if p.get("executors") else who(p, cli)

def what(nd: Mapping) -> str:
    kind, p = nd["kind"], nd.get("params") or {}
    pool = pool_text(p) if p.get("executors") else ""
    if kind == "agent":
        scope = f"，只许写 {'、'.join(p['write_paths'])}" if p.get("write_paths") else ""
        task = _open_end(p['task']) if pool else p['task']
        return f"让 {executors_who(p, cli=True)}做：{task}{scope}{pool}"
    if kind == "model": return f"问模型：{p['prompt']}{model_extras(p)}"
    if kind == "program":
        if "builtin" in p:
            return f"把本轮被接纳的支线合到 {p['args']['to']}"
        return f"跑程序 {p['node_file']}" if "node_file" in p else f"跑命令 {argv_text(p['argv'])}"
    if kind == "check": return f"用 {p['provider']} 检查" + check_target(p.get("args") or {})
    if kind == "judge":
        prompt = _open_end(p['prompt']) if pool else p['prompt']
        return f"让 {executors_who(p, cli='backend' in p)}评审：{prompt}{pool}"
    if kind == "gate":
        if p.get("mode") == "human":
            reason = PAUSE_REASON_LABEL[p.get("reason", "action_permission")]
            return f"暂停等人（{reason}）：{p.get('prompt', '等人批准')}"
        return "上游没有 fail 或 block 才放行（warn 默认放行）" + (
            "，有 warn 时也算不放行" if p.get("on_warn") == "fail"
            else "，有 warn 时暂停等人判断" if p.get("on_warn") == "needs_human" else "")
    if kind == "notify": return f"通知（{p.get('channel', 'stdout')}）：{p['message']}"
    raise RuntimeError(f"未知节点 kind：{kind}")

def check_target(args: Mapping) -> str:
    """check 实际跑什么：node_file 写程序文件名，command/argv 写命令；aig 这类没有就不写。"""
    if args.get("node_file"):
        return f"（程序：{Path(str(args['node_file'])).name}）"
    command = args.get("command") or args.get("argv")
    if isinstance(command, list):
        command = argv_text(command)
    return f"（命令：{command}）" if command else ""

def argv_text(argv: Any) -> str:
    """argv 念给人读，不是 shell 转义：参数原样空格连接，含空白或引号的（及空串）用双引号包住、内部双引号前加反斜杠。"""
    def one(x: str) -> str:
        if x and not any(c.isspace() or c in "\"'" for c in x):
            return x
        return '"' + x.replace('"', '\\"') + '"'
    return " ".join(one(str(x)) for x in argv)

def _is_default_when(kind: str, when: Any) -> bool:
    """retry.when 是否就是该种类的默认失败定义（check status=fail、judge verdict=block、gate verdict=fail）。"""
    default = DEFAULT_FAIL_WHEN.get(kind)
    if not default or not isinstance(when, Mapping):
        return False
    field, value = default
    return when.get("field") == field and (when.get("equals") == value or when.get("in") == [value])

def duration(seconds: int) -> str:
    """7200 → "2 小时"，5400 → "1 小时 30 分钟"，90 → "1 分钟 30 秒"。"""
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    return " ".join(f"{v} {u}" for v, u in ((h, "小时"), (m, "分钟"), (s, "秒")) if v) or "0 秒"

def default_idle(kind: str, params: Mapping, timeout: int | None) -> int | None:
    """idle 的种类默认：agent 与带 backend 的 CLI judge 15 分钟（不超过总时限），其余等于总时限。"""
    if kind == "agent" or (kind == "judge" and ("backend" in params or "executors" in params)):
        return DEFAULT_IDLE if timeout is None else min(DEFAULT_IDLE, timeout)
    return timeout

def limits_text(nd: Mapping, program_timeout: int | None = None) -> str:
    """非默认的时限念出来；node_file 程序的默认来自程序文件，节点上写了就照念。"""
    kind, p = nd["kind"], nd.get("params") or {}
    own = "node_file" in p or (kind == "check" and "node_file" in (p.get("args") or {}))
    timeout = nd.get("timeout_seconds")
    shorter = program_timeout is not None and (timeout is None or program_timeout < timeout)
    if shorter:
        timeout = program_timeout
    default = None if own else DEFAULT_TIMEOUT.get(kind, OTHER_TIMEOUT)
    out = []
    if timeout is not None and timeout != default:
        out.append(f"最长跑 {duration(timeout)}" + ("（来自程序定义）" if shorter else "") + "，超时算失败")
    idle = nd.get("idle_timeout_seconds")
    effective = timeout if timeout is not None else default
    idle_default = None if own else default_idle(kind, p, effective)
    if idle is not None and idle != idle_default:
        out.append(f"{duration(idle)}没有输出算卡死")
    return "，".join(out)

def node_line(loop: Mapping, node: str, program_timeout: int | None = None) -> str:
    nd = loop["nodes"][node]
    parts = [f"{KIND_LABEL[nd['kind']]}，{what(nd)}"]
    if nd["kind"] == "judge":
        parts.append("verdict 为 needs_human 时在该节点原地暂停问人，放行当 pass、驳回当 block")
    limits = limits_text(nd, program_timeout)
    if limits:
        parts.append(limits)
    retry = nd.get("retry")
    infra = nd.get("infra_retries", 1) if nd["kind"] != "gate" else 0
    if retry:
        condition = BUSINESS_FAIL_MEANS[nd["kind"]]
        custom = retry.get("when") and not _is_default_when(nd["kind"], retry["when"])
        extra = ""
        if custom:
            if nd["kind"] in ("agent", "model", "notify"):
                condition = cond_text(retry["when"])
            else:
                extra = f"（{cond_text(retry['when'])} 也算失败）"
        blocked = ("" if retry["from"] == node
                   else f"（若 {retry['from']} 本轮被跳过则不重试、直接按失败处理）")
        how = (f"让 {retry['from']} {CONTINUE_WORDS}" if retry.get("mode") == "continue" else f"回到 {retry['from']} 重做")
        parts.append(f"判 {condition} 时{how}，最多重试 {retry['max']} 次{blocked}{extra}")
    if infra:   # 原地重跑占尝试号但不占业务重试配额，所以不写"共几次尝试"
        apart = ("" if not retry else "（不占上面的重试次数" + ("" if retry["from"] == node else f"，也不回到 {retry['from']}") + "）")
        parts.append(f"它自己后端或输出出错则原地重跑 {infra} 次{apart}")
    if (infra or retry) and nd["kind"] in ("agent", "judge", "model", "program") and not (nd.get("params") or {}).get("executors"):
        parts.append("额度用完或被限流时不重跑，直接按失败处理")   # 有池的节点由执行者池那句交代：换下一个，全用完暂停
    outs = [e for e in loop["edges"] if e["from"] == node]
    if outs:
        parts.append("；".join(f"{cond_text(e.get('when'), has_retry=bool(retry or infra))} → {e['to']}" for e in outs))
    elif not nd.get("ends"):
        parts.append("没有下游")
    failure_outputs = []
    if nd["kind"] in DEFAULT_FAIL_WHEN:
        field, value = DEFAULT_FAIL_WHEN[nd["kind"]]
        failure_outputs.append({field: value})
    when = (retry or {}).get("when", {})
    if "field" in when:
        failure_outputs.extend({when["field"]: value} for value in
                               ([when["equals"]] if "equals" in when else when.get("in", [])))
    def failure_route(edge):
        cond = edge.get("when") or {}
        if "on_failure" in cond:
            return True
        return any(scheduler.cond_holds(cond, output) if "field" in cond else
                   (bool(cond.get("else")) and not any(
                       scheduler.cond_holds(other["when"], output) for other in outs
                       if "field" in other.get("when", {}))) for output in failure_outputs)
    crash = [e for e in outs if "on_failure" in (e.get("when") or {})]
    biz = [e for e in outs if "on_failure" not in (e.get("when") or {}) and failure_route(e)]
    if crash or biz:
        segs = []
        if biz:
            segs.append(f"输出 {'、'.join(cond_text(e.get('when')) for e in biz)} 时 → "
                        + "、".join(e["to"] for e in biz))
        if crash:
            when_txt = ("重试配额用完仍失败时" if retry or infra
                        else "节点自身出错时" if biz else "失败时")
            segs.append(f"{when_txt} → {'、'.join(e['to'] for e in crash)}（on_failure 边）")
        parts.append("失败分流：" + "；".join(segs))
        parts.append("走过失败分流的这一轮仍按失败收尾，除非分流链到达 ends=success 的节点")
    elif retry or infra:
        parts.append("重试配额用完仍失败则本轮失败")
    else:
        parts.append(f"失败（{FAIL_MEANS[nd['kind']]}）则本轮失败")
    incoming = [e for e in loop["edges"] if e["to"] == node]
    join = nd.get("join", "all")
    policy = "等待所有入边来源终结，且至少一条入边被选中" if join == "all" else "任一入边被选中即可开始"
    parts.append(f"join={join}：{policy}" if len(incoming) > 1 else f"join={join}")
    if nd.get("ends"):
        parts.append(f"成功即本轮{OUTCOME_LABEL[nd['ends']]}")
    return "；".join(parts)

def boundary_lines(b: Mapping) -> list[str]:
    out = []
    if b.get("write_paths"):
        out.append(f"只许写 {'、'.join(b['write_paths'])}")
    if b.get("forbid_paths"):
        out.append(f"禁止碰 {'、'.join(b['forbid_paths'])}，写了直接回滚")
    cmds = b.get("commands") or {}
    if cmds.get("allow"):
        out.append(f"程序只许用 {'、'.join(cmds['allow'])}")
    if cmds.get("forbid"):
        out.append(f"命令里不许出现 {'、'.join(cmds['forbid'])}")
    out.append("节点可以联网" if b.get("network", True) else "节点不许联网")
    out.append(VIOLATION_POLICY[b.get("on_violation", "ask")])
    if b.get("human_required_before"):
        out.append(f"{'、'.join(b['human_required_before'])} 之前必须有人批准")
    return out

def budget_lines(budget: Mapping) -> list[str]:
    out = []
    if "cost" in budget:
        out.append(f"花费不超过 {budget['cost']:g} {budget.get('currency', 'USD')}")
    if "tokens" in budget:
        out.append(f"token 不超过 {budget['tokens']}")
    if "minutes" in budget:
        out.append(f"挂钟时间不超过 {budget['minutes']:g} 分钟")
    if "rounds" in budget:
        out.append(f"不超过 {budget['rounds']} 轮")
    if out:
        out.append(f"超了就停（{STOP_REASON_LABEL['budget']}）")
    return out

def iteration_lines(it: Mapping) -> list[str]:
    out = [f"最多跑 {it.get('max_rounds', 1)} 轮（{STOP_REASON_LABEL['rounds']}即停）",
           f"{STOP_REASON_LABEL['rounds']}或{STOP_REASON_LABEL['budget']}时看全程：有一轮被接纳就算成功，一轮都没接纳算失败"]
    for m in it.get("metrics", []):
        out.append(f"指标 {m['name']} 取自 {m['from']}，越{'大' if m.get('goal', 'max') == 'max' else '小'}越好")
    acc = it.get("accept")
    if acc is None:
        out.append("所有节点成功即接纳本轮产出")
    else:
        rules = acc if isinstance(acc, list) else [acc]
        out.append("接纳本轮产出需要：" + "，并且".join(rule_text(r) for r in rules))
    for r in it.get("exit", []):
        reason = STOP_REASON_LABEL[driver.STOP_REASON[driver.parse_rule(r).kind]] if isinstance(r, str) else "按程序或模型"
        out.append(f"{rule_text(r)} → 停止（{reason}）")
    for r in it.get("pause", []):
        reason = driver.PAUSE_REASON.get(driver.parse_rule(r).kind, "plan_review") if isinstance(r, str) else "plan_review"
        out.append(f"{rule_text(r)} → 暂停（{PAUSE_REASON_LABEL[reason]}）")
    if it.get("review_every"):
        out.append(f"每 {it['review_every']} 轮暂停一次（{PAUSE_REASON_LABEL['plan_review']}）")
    restart = it.get("restart") or {}
    for r in restart.get("when", []):
        origin = restart.get("from", "best")
        label = RESTART_FROM_LABEL.get(origin, "程序给的起点") if isinstance(origin, str) else "程序给的起点"
        out.append(f"{rule_text(r)} → 重启，起点{label}，轮次不归零")
    if "decide" in it:
        out.append("以上都没命中时由 decide 程序决定继续、暂停、停止或重启")
    sel = it.get("select", "best")
    out.append("下一轮从" + (SELECT_LABEL[sel] if isinstance(sel, str) else
                         f"前 {sel['top']} 条" if "top" in sel else f"指定支线 {'、'.join(sel['ids'])}") + "继续")
    if (it.get("prune") or {}).get("stall"):
        out.append(f"某条支线连续 {it['prune']['stall']} 轮没进展就剪掉它")
    pre = (it.get("reentry") or {}).get("precondition")
    if pre:   # D-10：重入条件真跑会执行（rounds._reentry），这里同样说出来
        out.append(f"重入条件：第 2 轮起每轮开始前先在新一轮的基线上跑检查 {pre}，结果为 fail、检查本身失败或改了工作树就不开这一轮，"
                   f"整个运行以失败收尾（{STOP_REASON_LABEL['unrecoverable']}）")
    return out

async def explain(source: str | Path | Mapping, *, verbose: bool = False, node: str | None = None,
                  clock: Callable | None = None, hooks: Any = None, program_dir: Path | None = None) -> Outcome:
    """node 给了就只解释这个节点（lines 只有它那一行）。"""
    loop, where, errors = read_loop(source)
    if errors:
        return Outcome("invalid", errors=errors)
    if node is not None and node not in loop["nodes"]:
        return Outcome("invalid", errors=[{"code": "UNKNOWN_NODE", "message": f"节点 {node} 不存在", "at": f"/nodes/{node}",
                                           "fix": "explain（不带 id 解释整个 loop）"}])
    nodes = []
    for w, wave in enumerate(graph.topological_waves(loop), 1):
        for i, n in enumerate(wave):
            num = f"{w}" if len(wave) == 1 else f"{w}{chr(ord('a') + i)}"
            nd = loop["nodes"][n]
            p = nd.get("params") or {}
            ref = p.get("node_file") if nd["kind"] == "program" else (p.get("args") or {}).get("node_file") if nd["kind"] == "check" else None
            own_timeout = None
            if ref:
                # Read the same strict definition as execution; never execute the program.
                from ..runtime.nodes.program import load_node
                from ..runtime.support import RuntimeFailure
                try:
                    definition = await load_node((program_dir or where or Path.cwd()) / ref)
                    own_timeout = definition.get("timeout_seconds")
                except (OSError, ValueError, RuntimeFailure):
                    pass  # Explain remains best effort; validate owns bad definitions.
            nodes.append({"num": num, "node": n, "text": f"{num}. {n}：{node_line(loop, n, own_timeout)}"})
    sections = {"title": loop.get("title") or loop["name"], "description": loop.get("description", ""),
                "nodes": nodes, "boundary": boundary_lines(loop.get("boundary") or {}),
                "budget": budget_lines((loop.get("boundary") or {}).get("budget") or {}),
                "iteration": iteration_lines(loop.get("iteration") or {})}
    pub = loop.get("publish")
    sections["publish"] = [] if not pub else [
        f"每轮被接纳后发布到 {pub['to']}（{'只许快进' if pub.get('fast_forward_only', True) else '允许合并，合并结果不经本轮检查'}）",
        "发布前这一轮必须有人在关卡上批准" if pub.get("require_human", True) else "发布不要求人批准",
        f"发布失败就停（{STOP_REASON_LABEL['unrecoverable']}）"]
    if verbose:
        sections["edges"] = [json.dumps(e, ensure_ascii=False, sort_keys=True) for e in loop["edges"]]
        sections["retry"] = {n: nd["retry"] for n, nd in loop["nodes"].items() if "retry" in nd}
    lines = [sections["title"] + (f"：{sections['description']}" if sections["description"] else "")]
    lines += [n["text"] for n in nodes]
    for key, head in (("boundary", "边界"), ("budget", "预算"), ("iteration", "迭代"), ("publish", "发布")):
        if sections[key]:
            lines.append(f"{head}：" + "；".join(sections[key]) + "。")
    if verbose:
        lines += ["编译后的边："] + sections["edges"]
        lines += [f"retry {n}：{json.dumps(r, ensure_ascii=False, sort_keys=True)}" for n, r in sections["retry"].items()]
    sections["lines"] = [n["text"] for n in nodes if n["node"] == node] if node else lines
    return Outcome("success", data=sections)
