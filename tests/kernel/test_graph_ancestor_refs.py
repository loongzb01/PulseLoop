"""graph-fix（bughunt2 G1–G8）：模板引用祖先的静态判定与真实调度穷举对齐。

每个形状都用 _hazards 穷举真实 scheduler.plan + reduce（并发交错、崩溃、业务结果、人批准/驳回）作为真值，
静态 graph.check 报不报必须与"引用者就绪时祖先有没有输出"一致。"""
import copy
import json
import re
import time

import pytest

from tests.kernel.kernel_helpers import D0, OID, result
from pulseloop.kernel import events as E
from pulseloop.kernel import graph, scheduler, template
from pulseloop.kernel.driver import pause_event
from pulseloop.kernel.events import digest
from pulseloop.kernel.state import State, reduce, to_plain

pytestmark = pytest.mark.fast_contract

CRASH = object()


def program(**kw):
    params = kw.pop("params", {})
    return {"kind": "program", "timeout_seconds": 5, "params": {"argv": ["true"], **params}, **kw}


def notify(message="m", **kw):
    return {"kind": "notify", "params": {"message": message}, **kw}


def loop(nodes, edges=()):
    return {"schema": "pulseloop.loop/2", "name": "refs", "nodes": nodes, "edges": list(edges)}


def edge(a, b, when=None):
    return {"from": a, "to": b, **({"when": when} if when else {})}


def refs(definition, owner, src, field="value"):
    """让 owner 引用 src：gate 写进 prompt，其余写进 args/message。"""
    node, ref = definition["nodes"][owner], "{{inputs.%s.%s}}" % (src, field)
    if node["kind"] == "gate":
        node["params"]["prompt"] = f"看 {ref}"
    elif node["kind"] == "notify":
        node["params"]["message"] = f"看 {ref}"
    elif node["kind"] == "judge":
        node["params"]["prompt"] = f"看 {ref}"
    else:
        node["params"]["args"] = {"v": ref}
    return definition


def codes(definition):
    return [e["code"] for e in graph.check(definition)]


# ---- 真值：真实调度穷举 ----

def _outcomes(definition, n):
    kind = definition["nodes"][n]["kind"]
    outs = {"check": [{"status": s, "summary": "s", "findings": []} for s in ("pass", "warn", "fail")],
            "judge": [{"verdict": v, "reasons": ["r"]} for v in ("pass", "block")],
            "agent": [{"summary": "s", "changed_files": [], "session_id": "x"}],
            "notify": [{"delivered": True}]}.get(kind)
    if outs is None:  # program：按出边字段条件造输出，另加一份都不满足的
        outs = [{}] + [{c["field"]: v} for e in definition["edges"] if e["from"] == n
                       for c in [e.get("when") or {}] if "field" in c
                       for v in ([c["equals"]] if "equals" in c else c["in"])]
        outs = [{**o, "value": 1} for o in outs]
    return outs + [CRASH]


def _key(s):
    nodes = to_plain(s)["nodes"].get("main", {})
    seqs = sorted({v for ns in nodes.values() for k, v in ns.items()
                   if k in ("since", "retry_seq", "finished_seq") and isinstance(v, int)})
    rank = {v: i for i, v in enumerate(seqs)}
    norm = {n: {k: (rank.get(v) if k in ("since", "retry_seq", "finished_seq")
                    else (v or {}).get("output") if k == "last_result" else v)
                for k, v in ns.items() if k not in ("usage", "input_digest", "tree_before", "session_id")}
            for n, ns in nodes.items()}
    return json.dumps([norm, s.pause is not None], sort_keys=True, default=str)


def _hazards(definition, owner, src, *, writers=8, crash=True, limit=20000):
    """穷举一轮：owner 就绪（或 gate 暂停展开 prompt）时 inputs 里没有 src，就是运行期炸点。返回炸点个数。"""
    c = {"run_id": "r", "ts": "2026-10-14T00:00:00Z", "branch": "main", "round": 1}
    add = lambda s, ev: reduce(s, {**ev, "seq": s.last_seq + 1}, loop=definition)  # noqa: E731
    s = add(State(), E.run_started(run_id="r", ts=c["ts"], loop_name="refs", loop_digest=digest(definition),
                                   vars={}, workspace="/w/ws", baseline_commit=OID["a"]))
    s = add(s, E.round_started(**c, base_commit=OID["a"], base_tree=OID["b"]))
    seen, hits, steps = set(), [0], [0]

    def dfs(s):
        steps[0] += 1
        assert steps[0] < limit, "穷举超限"
        k = _key(s)
        if k in seen:
            return
        seen.add(k)
        try:
            p = scheduler.plan(definition, s, max_parallel_writers=writers)
        except template.TemplateError:
            hits[0] += 1  # gate prompt 展开失败
            return
        for sk in p.skip:
            s = add(s, E.node_skipped(**c, node=sk.node, attempt=max(1, (s.node(sk.node) or {}).get("attempts", 0))))
        if p.retry:
            for r in p.retry:
                s = add(s, E.retry_scheduled(**c, node=r.target, attempt=s.node(r.target)["attempts"],
                                             trigger=r.trigger, remaining=r.remaining))
            return dfs(s)
        if p.pause:
            if p.pause.node == owner and src not in scheduler._View(definition, s, "main").inputs(owner):
                hits[0] += 1
            paused = add(s, pause_event(p.pause, run_id="r", ts=c["ts"], round=1, after_seq=s.last_seq))
            for answer in ("approve", "reject"):
                s2 = add(paused, E.human_action(**c, after_seq=paused.last_seq, action=answer, by="t",
                                                pause_seq=paused.last_seq))
                dfs(add(s2, E.resumed(**c, pause_seq=paused.last_seq)))
            return
        if p.round_outcome:
            return
        for rd in p.ready:
            if rd.node == owner and src not in rd.inputs:
                hits[0] += 1
            s = add(s, E.node_started(**c, node=rd.node, attempt=rd.attempt, input_digest=D0))
        running = [n for n, ns in s.nodes.get("main", {}).items() if ns["status"] == "running"]
        if not running:
            return dfs(s) if p.ready or p.skip else None
        for n in running:
            kind, att = definition["nodes"][n]["kind"], s.node(n)["attempts"]
            opts = [scheduler.gate_output(definition, s, n, "main")] if kind == "gate" else _outcomes(definition, n)
            for o in opts:
                if o is CRASH and not crash:
                    continue
                ev = (E.node_failed(**c, result=result(n, kind, att, status="failed")) if o is CRASH
                      else E.node_finished(**c, result=result(n, kind, att, output=o)))
                dfs(add(s, ev))

    # 静态检查不依赖当前的派发策略：运行时写者串行（MAX_WRITERS=1，2026-10-29），穷举时临时放开上限，
    # 仍按"写者可以并行"的图语义找炸点，免得串行把真实的祖先引用缺口藏起来
    cap = scheduler.MAX_WRITERS
    scheduler.MAX_WRITERS = writers
    try:
        dfs(s)
    finally:
        scheduler.MAX_WRITERS = cap
    return hits[0]


def assert_matches_runtime(definition, owner, src, **kw):
    """静态报 *_ANCESTOR_REF ⇔ 穷举有炸点。"""
    flagged = [c for c in codes(definition) if c.endswith("ANCESTOR_REF")]
    assert bool(flagged) == bool(_hazards(definition, owner, src, **kw)), flagged
    return flagged


# ---- G1：join=any 的中间节点让引用者不等祖先 ----

def any_race(owner_kind="program", join="any"):
    """e→n、e→b→w、n→w（w 是 join=any），w→owner，owner 引用 n。"""
    owner = {"kind": "gate", "params": {"mode": "human"}} if owner_kind == "gate" else program()
    w = program(join=join) if join == "any" else program()
    return refs(loop({"e": program(), "n": program(), "b": program(), "w": w, "owner": owner},
                     [edge("e", "n"), edge("e", "b"), edge("b", "w"), edge("n", "w"), edge("w", "owner")]),
                "owner", "n")


@pytest.mark.parametrize("owner_kind", ["program", "gate"])
def test_any_join_in_between_does_not_wait_for_ancestor(owner_kind):
    """G1 复现：原来 validate 干净，真跑 b 先完成、w 经 b→w 就绪、owner 在 n 还在跑时派发；gate 版 plan 抛 TemplateError。"""
    definition = any_race(owner_kind)
    errors = graph.check(definition)
    assert [e["code"] for e in errors] == ["SKIPPED_ANCESTOR_REF"]
    assert "join=any" in errors[0]["message"] and "w" in errors[0]["message"]
    assert assert_matches_runtime(definition, "owner", "n")


def test_all_join_in_between_waits_for_ancestor():
    """对照：w 改成 join=all，owner 一定等到 n 跑完——合法，穷举也没有炸点。"""
    assert assert_matches_runtime(any_race(join="all"), "owner", "n") == []


# ---- G2：失败分流的扇出源之后并行再汇合 ----

def test_fanout_source_with_failure_branch_still_lets_join_read_sibling():
    """G2 最小形状：w→a、w→b、a→o、b→o 加 w 的 on_failure→h；o 引用 a。w 失败时 a、b 都不走，o 被跳过。"""
    definition = refs(loop({"w": program(), "a": program(), "b": program(), "o": program(), "h": notify()},
                           [edge("w", "a"), edge("w", "b"), edge("a", "o"), edge("b", "o"),
                            edge("w", "h", {"on_failure": True})]), "o", "a")
    assert assert_matches_runtime(definition, "o", "a") == []


def readme_variant():
    """用户 README 设计稿的变体（编译产物）：write(agent, exhausted=ask) 后 lines/lint 并行（exhausted=failure），
    purpose 汇合并引用 lines；ask_write 批准时两条 pass 边一起接回 lines、lint。"""
    retry = {"from": "write", "max": 1}
    nodes = {"write": {"kind": "agent", "params": {"task": "写 README"}, "retry": retry},
             "lines": {"kind": "check", "params": {"provider": "tests"}, "retry": retry, "join": "any"},
             "lint": {"kind": "check", "params": {"provider": "tests"}, "retry": retry, "join": "any"},
             "purpose": {"kind": "judge", "params": {"prompt": "p"}, "retry": retry},
             "ask_write": {"kind": "gate", "params": {"mode": "human", "reason": "plan_review"}},
             "approve": {"kind": "gate", "params": {"mode": "human", "reason": "merge_review"}, "ends": "success"}}
    passed, warn = {"field": "status", "equals": "pass"}, {"field": "status", "equals": "warn"}
    edges = [edge("write", "lines"), edge("write", "lint"), edge("lines", "purpose", passed),
             edge("lint", "purpose", passed), edge("write", "ask_write", {"on_failure": True}),
             edge("ask_write", "lines", {"field": "verdict", "equals": "pass"}),
             edge("ask_write", "lint", {"field": "verdict", "equals": "pass"}),
             edge("lines", "approve", warn), edge("lint", "approve", warn),
             edge("purpose", "approve", {"field": "verdict", "equals": "pass"})]
    return refs(loop(nodes, edges), "purpose", "lines", "summary")


def test_readme_variant_join_after_ask_fanout_is_readable():
    """G2 复现：fill purpose.prompt="{{inputs.lines.summary}}" 被误拒 SKIPPED_ANCESTOR_REF。
    报告的真实调度穷举（39912 个状态，写者 1 与 8）purpose 从未在缺 lines 输出时就绪；这里重跑同一穷举。"""
    definition = readme_variant()
    assert codes(definition) == []
    assert _hazards(definition, "purpose", "lines", writers=1, limit=200000) == 0


# ---- G8：gate 的失败总有输出；失败分流先经 ends 节点 ----

def test_gate_ancestor_failure_branch_to_owner_is_readable():
    """G8(a)：gate 失败结果由内核算出（verdict=fail），一定有输出。"""
    definition = refs(loop({"g": {"kind": "gate", "params": {"mode": "human"}}, "owner": notify()},
                           [edge("g", "owner", {"on_failure": True})]), "owner", "g", "verdict")
    assert assert_matches_runtime(definition, "owner", "g") == []


def test_failure_branch_through_failure_end_never_reaches_owner():
    """G8(b)：n 的分流先到 x(ends=failure)，x 一完成本轮定局，owner 不会再派发。"""
    definition = refs(loop({"n": program(), "x": notify(ends="failure"), "owner": program()},
                           [edge("n", "owner"), edge("n", "x", {"on_failure": True}), edge("x", "owner")]),
                      "owner", "n")
    assert assert_matches_runtime(definition, "owner", "n") == []


# ---- G6：两种原因同时成立都报 ----

def test_skip_and_failure_causes_are_both_reported():
    """G6 ②：route 按 found 到 n、else 到 owner，n 的 on_failure→h→owner。只报 FAILED 时删分流后才冒出 SKIPPED。"""
    definition = refs(loop({"route": program(), "n": program(), "h": notify(), "owner": program(join="any")},
                           [edge("route", "n", {"field": "found", "equals": True}),
                            edge("route", "owner", {"else": True}),
                            edge("n", "h", {"on_failure": True}), edge("h", "owner"), edge("n", "owner")]),
                      "owner", "n")
    assert codes(definition) == ["SKIPPED_ANCESTOR_REF", "FAILED_ANCESTOR_REF"]
    assert _hazards(definition, "owner", "n", crash=False)  # 不崩溃也会炸：条件跳过是真原因
    for err in graph.check(definition):
        assert "remove" not in err["fix"]  # 不指向删了也消不掉的边


def test_readme_purpose_skip_masked_by_failure_branch():
    """G6 ①：approve 引用 purpose；lines=warn 直连 approve 时 purpose 被跳过（不需要任何崩溃），同时 purpose 有 ask 分流。"""
    definition = readme_variant()
    definition["nodes"]["purpose"]["params"]["prompt"] = "p"
    definition["nodes"]["ask_purpose"] = {"kind": "gate", "params": {"mode": "human", "reason": "plan_review"}}
    definition["edges"] += [edge("purpose", "ask_purpose", {"on_failure": True}),
                            edge("ask_purpose", "approve", {"field": "verdict", "equals": "pass"})]
    definition["nodes"]["approve"]["join"] = "any"
    refs(definition, "approve", "purpose", "reasons")
    assert codes(definition) == ["SKIPPED_ANCESTOR_REF", "FAILED_ANCESTOR_REF"]


# ---- G3/G4/G5：FAILED_ANCESTOR_REF 的 fix ----

def k4(retry=None):
    src = program(**({"retry": {"from": "src", "max": retry}} if retry else {}))
    return refs(loop({"e": program(), "src": src, "o": program(), "h": notify()},
                     [edge("e", "src"), edge("e", "o"), edge("src", "o"), edge("src", "h", {"on_failure": True})]),
                "o", "src")


def two_hop():
    """G4：n→owner，n 的 on_failure→x("通知值班")→y→owner。旧 fix "remove n x" 让 x 成了入口、每轮都发通知。"""
    return refs(loop({"n": program(), "x": notify("n 失败了，通知值班"), "y": notify(), "owner": program()},
                     [edge("n", "owner"), edge("n", "x", {"on_failure": True}), edge("x", "y"), edge("y", "owner")]),
                "owner", "n")


COMMANDS = {"explain", "remove", "then", "set", "add", "retry", "branch", "var", "boundary"}


@pytest.mark.parametrize("make", [k4, two_hop], ids=["k4", "two_hop"])
def test_failed_ancestor_fix_is_explain_not_remove(make):
    """G3/G5：fix 是"命令，解释"——命令可直接执行（explain 不改结构，MCP 填空段也允许），不建议删用户确认过的分流；
    G4：执行后不留下新错误（照 test_doctor 的 _run_full_fix 口径：取第一个"，；（"之前的命令）。"""
    definition = make()
    before = graph.check(definition)
    err = next(e for e in before if e["code"] == "FAILED_ANCESTOR_REF")
    command, _, why = err["fix"].partition("，")
    assert command == "explain " + err["at"].split("/")[2]
    assert command == re.split(r"[，；（]", err["fix"])[0].strip()
    assert "remove" not in err["fix"] and "失败即本轮失败" not in err["fix"]
    assert "不引用" in why and "加条件" in why
    assert assert_matches_runtime(definition, err["at"].split("/")[2], "src" if make is k4 else "n")
    assert graph.check(copy.deepcopy(definition)) == before  # explain 是只读的，执行后错误不变多


def test_failed_ancestor_fix_names_readable_upstream():
    """fix 给出引用者一定读得到的上游，供"把引用改到"选择。"""
    err = next(e for e in graph.check(k4()) if e["code"] == "FAILED_ANCESTOR_REF")
    assert "把引用改到 o 一定读得到的上游（e）" in err["fix"]


# ---- G7：必经分析是多项式的 ----

def lattice(depth):
    nodes = {"r": program(params={"output_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}})}
    edges = [edge("r", f"{x}0", {"field": "ok", "equals": True}) for x in "ab"]
    for k in range(depth):
        nodes.update({f"{x}{k}": notify() for x in "ab"})
        if k:
            edges += [edge(f"{x}{k - 1}", f"{y}{k}") for x in "ab" for y in "ab"]
    nodes["owner"] = notify("{{inputs.a%d.delivered}}" % (depth - 1))
    return loop(nodes, edges + [edge(f"{x}{depth - 1}", "owner") for x in "ab"])


def test_lattice_ancestor_check_is_fast():
    """G7 复现：宽 2 的菱形格子 D=20（42 节点）原来 8.2s、每加 2 层 ×4。"""
    t = time.perf_counter()
    assert graph.check(lattice(20)) == []
    assert time.perf_counter() - t < 1.0
