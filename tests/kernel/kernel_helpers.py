"""kernel 测试共用的构造器（不是测试文件）：读 contracts 正例、用 events.py 构造一段合法的运行。"""
import json
from pathlib import Path

from pulseloop.kernel import events as E
from pulseloop.kernel.events import digest

EXAMPLES = Path(__file__).resolve().parents[1] / "contracts" / "examples"
OID = {c: c * 40 for c in "abcdef"}
D0 = "sha256:" + "0" * 64


def example(name: str):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def fixture_events() -> list[dict]:
    """内核合法回放样例：补齐 engineer 结束事件和真实 loop_digest；契约原始样例保留为拒绝反例。"""
    path = Path(__file__).parent / "fixtures" / "coding_events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def numbered(evs: list[dict], start: int = 1) -> list[dict]:
    """模拟 store 分配 seq。"""
    return [{**ev, "seq": start + i} for i, ev in enumerate(evs)]


def result(node, kind, attempt=1, *, status="ok", output=None, usage=None, error=None):
    r = {"node": node, "kind": kind, "attempt": attempt, "status": status, "started_at": "2026-10-09T10:00:00Z",
         "finished_at": "2026-10-09T10:01:00Z", "input_digest": D0}
    if status == "ok":
        r["output"] = output or {}
        r["output_digest"] = digest(r["output"])
    else:
        r["error"] = error or {"kind": "exit_code", "message": "退出码 1", "exit_code": 1}
    if kind in ("agent", "model", "judge"):
        r["call"] = {"provider": "dsh", "model": "m", "temperature": None, "prompt_digest": D0}
    if kind in ("agent", "program", "check") and status == "ok":
        r["workspace"] = {"tree_before": OID["b"], "tree_after": OID["c"]}
    if usage:
        r["usage"] = usage
    return r


def coding_run(loop: dict) -> list[dict]:
    """coding_loop 的一次完整运行（seq 未分配）：engineer → tests 失败 → 重试 → 人批准 → 合并。"""
    c = {"run_id": "r9", "round": 1, "branch": "main"}
    ts = "2026-10-09T10:00:00Z"
    agent_out = {"summary": "改了 parser", "changed_files": ["src/p.py"], "session_id": "s1"}
    return [
        E.run_started(run_id="r9", ts=ts, loop_name=loop["name"], loop_digest=digest(loop), vars={"task": "x"},
                      workspace="/tmp/ws", baseline_commit=OID["a"]),
        E.round_started(**c, ts=ts, base_commit=OID["a"], base_tree=OID["b"]),
        E.node_started(**c, ts=ts, node="engineer", attempt=1, input_digest=D0),
        E.node_progress(**c, ts=ts, node="engineer", attempt=1, usage={"input_tokens": 100, "output_tokens": 10}),
        E.node_progress(**c, ts=ts, node="engineer", attempt=1, usage={"input_tokens": 300, "output_tokens": 30}),
        E.node_finished(**c, ts=ts, result=result("engineer", "agent", output=agent_out,
                                                  usage={"input_tokens": 400, "output_tokens": 40, "cost": 0.5,
                                                         "currency": "USD"})),
        E.node_started(**c, ts=ts, node="tests", attempt=1, input_digest=D0),
        E.node_finished(**c, ts=ts, result=result("tests", "check", output={"status": "fail", "findings": []})),
        E.retry_scheduled(**c, ts=ts, node="engineer", attempt=1, trigger="tests", remaining=1, note="先看测试"),
        E.node_started(**c, ts=ts, node="engineer", attempt=2, input_digest=D0),
        E.node_finished(**c, ts=ts, result=result("engineer", "agent", 2, output=agent_out,
                                                  usage={"input_tokens": 50, "cost": 2, "currency": "CNY"})),
        E.node_started(**c, ts=ts, node="tests", attempt=2, input_digest=D0),
        E.node_finished(**c, ts=ts, result=result("tests", "check", 2, output={"status": "pass", "findings": []})),
        E.node_started(**c, ts=ts, node="review", attempt=1, input_digest=D0),
        E.node_finished(**c, ts=ts, result=result("review", "judge", output={"verdict": "pass", "reasons": []})),
        E.paused(**c, ts=ts, after_seq=15, reason="merge_review", prompt="合并到 main 吗",
                 options=[{"key": "y", "label": "合并", "action": "approve"},
                          {"key": "n", "label": "不合并", "action": "reject"}]),
        # seq 16 是上面的 paused
        E.human_action(**c, ts=ts, after_seq=16, action="approve", by="demo-user", via="tui", pause_seq=16),
        E.resumed(**c, ts=ts, pause_seq=16),
        E.node_started(**c, ts=ts, node="approve", attempt=1, input_digest=D0),
        E.node_finished(**c, ts=ts, result=result("approve", "gate", output={"verdict": "pass", "by": "human",
                                                                           "decided_by": "demo-user"})),
        E.round_finished(**c, ts=ts, outcome="success", tree=OID["c"], accepted=True, accepted_by="builtin",
                         commit=OID["d"]),
        E.decision(**c, ts=ts, action="stop", by="builtin", rule="builtin:rounds 1", stop_reason="rounds"),
        E.run_finished(**c, ts=ts, status="success", stop_reason="rounds",
                       totals={"rounds": 1, "usage": {"input_tokens": 450, "output_tokens": 40}}),
    ]


class Sim:
    """测试里扮演 services：按 plan 发事件、折叠状态。outputs[node] 是每次尝试的输出列表（或单个），
    值为 FAIL 表示 node_failed。gate 的输出由 scheduler.gate_output 算。"""

    def __init__(self, loop, run_id="r", branch="main"):
        from pulseloop.kernel.state import State
        self.loop, self.s, self.trace, self.events = loop, State(), [], []
        self.c = {"run_id": run_id, "ts": "2026-10-09T10:00:00Z", "branch": branch}

    def add(self, ev):
        from pulseloop.kernel.state import reduce
        ev = {**ev, "seq": self.s.last_seq + 1}
        self.s = reduce(self.s, ev, loop=self.loop)
        self.events.append(ev)
        return ev["seq"]

    def start(self, round=1, *, vars=None):
        if self.s.run is None:
            self.add(E.run_started(run_id=self.c["run_id"], ts=self.c["ts"], loop_name=self.loop["name"],
                                   loop_digest=digest(self.loop), vars=vars or {}, workspace="/w", baseline_commit=OID["a"]))
        self.add(E.round_started(**self.c, round=round, base_commit=OID["a"], base_tree=OID["b"]))
        return self

    def run_node(self, node, attempt, output, error=None):
        """error 只对 FAIL 有用：给 node_failed 的 error（如 INFRA），不给是退出码 1 的业务失败。"""
        kind = self.loop["nodes"][node]["kind"]
        c = {**self.c, "round": self.s.round}
        self.add(E.node_started(**c, node=node, attempt=attempt, input_digest=D0))
        if output is FAIL:
            self.add(E.node_failed(**c, result=result(node, kind, attempt, status="failed", error=error)))
        else:
            self.add(E.node_finished(**c, result=result(node, kind, attempt, output=output)))

    def step(self, outputs, answer="approve"):
        """执行一次 plan，返回 plan。"""
        from pulseloop.kernel import scheduler
        p = scheduler.plan(self.loop, self.s)
        c = {**self.c, "round": self.s.round}
        for sk in p.skip:
            self.add(E.node_skipped(**c, node=sk.node, attempt=max(1, (self.s.node(sk.node) or {}).get("attempts", 0))))
            self.trace.append(("skip", sk.node))
        for r in p.retry:
            att = self.s.node(r.target)["attempts"]
            note = (E.infra_retry_note(r.trigger, self.loop["nodes"][r.trigger].get("infra_retries", 1) - r.remaining)
                    if r.infrastructure else None)
            self.add(E.retry_scheduled(**c, node=r.target, attempt=att, trigger=r.trigger, remaining=r.remaining, note=note,
                                       switch=r.switch))
            self.trace.append(("retry", r.target, r.trigger, r.remaining))
        if p.pause:
            from pulseloop.kernel.driver import pause_event
            seq = self.add(pause_event(p.pause, run_id=self.c["run_id"], ts=self.c["ts"], round=self.s.round,
                                       after_seq=self.s.last_seq))
            self.trace.append(("pause", p.pause.reason, p.pause.node))
            if answer:
                self.add(E.human_action(**c, after_seq=seq, action=answer, by="demo-user", pause_seq=seq))
                self.add(E.resumed(**c, pause_seq=seq))
        for rd in p.ready:
            if self.loop["nodes"][rd.node]["kind"] == "gate":
                out = scheduler.gate_output(self.loop, self.s, rd.node)
            else:
                outs = outputs.get(rd.node, {})
                outs = outs if isinstance(outs, list) else [outs]
                out = outs[min(rd.attempt, len(outs)) - 1]
            self.run_node(rd.node, rd.attempt, out)
            self.trace.append(("run", rd.node, rd.attempt))
        if p.round_outcome:
            self.trace.append(("outcome", p.round_outcome))
        return p

    def drive(self, outputs, answer="approve", limit=40):
        for _ in range(limit):
            p = self.step(outputs, answer)
            if p.round_outcome or (p.pause and not answer) or p == type(p)():
                return p
        raise AssertionError("没收敛：" + repr(self.trace))

    def settle(self, outputs=None, branch=None, round=None):
        """T1（smallfix6）造数：把支线本轮 scheduler 给的可派发节点按 outputs 跑完（gate 用 gate_output，
        没给输出的节点输出 {}），直到没有可派发的节点。只发 node_started/node_finished，不排重试、不暂停；
        供"直接手写带接纳的一轮"的测试在 round_finished 之前让节点先跑完。"""
        from pulseloop.kernel import scheduler
        outputs = outputs or {}
        b = branch or self.c["branch"]
        c = {**self.c, "branch": b, "round": self.s.round if round is None else round}
        for _ in range(40):
            ready = scheduler.plan(self.loop, self.s, branch=b).ready
            if not ready:
                return self
            for rd in ready:
                kind = self.loop["nodes"][rd.node]["kind"]
                out = (scheduler.gate_output(self.loop, self.s, rd.node, b) if kind == "gate"
                       else outputs.get(rd.node, {}))
                self.add(E.node_started(**c, node=rd.node, attempt=rd.attempt, input_digest=D0))
                self.add(E.node_finished(**c, result=result(rd.node, kind, rd.attempt, output=out)))
        raise AssertionError("settle 没收敛")

    def finish_round(self, outcome="success", accepted=None, metrics=None, ended_by=None):
        accepted = (outcome == "success") if accepted is None else accepted
        c = {**self.c, "round": self.s.round}
        self.add(E.round_finished(**c, outcome=outcome, tree=OID["c"], accepted=accepted,
                                  accepted_by="builtin" if accepted else "none",
                                  commit=OID["d"] if accepted else None, metrics=metrics, ended_by=ended_by))


FAIL = object()
# 基础设施失败的 error（T2 造数：原地重跑自身的 retry_scheduled 要求触发者真的以基础设施错误失败）
INFRA = {"kind": "backend_error", "message": "后端断开"}
AGENT_OK = {"summary": "改了", "changed_files": ["src/a.py"], "session_id": "s"}
