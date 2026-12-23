"""轮末判定、接纳、发布与下一轮选择、定局后的清理；供 Runner 共用。"""
import os
from pathlib import Path
import re
import shutil
import stat
from shlex import quote
from typing import Callable, Mapping

from pulseloop.kernel import driver, scheduler, template
from pulseloop.kernel import events as E
from pulseloop.kernel.events import PAUSE_REASON_LABEL, digest
from pulseloop.kernel.state import EMPTY, State, reduce, run_totals, thaw
from pulseloop.runtime import workspace
from pulseloop.runtime.nodes import base as nodes

from .common import definition_identity

class Unrecoverable(Exception):
    """业务不可恢复：driver 记录 failure/unrecoverable。"""


DRIFT_REASON = "工作树或提交树与 round_candidate.tree 不符"
BRANCH_OCCUPIED = "分支名已被占用，不覆盖已有成果分支："


def drift_node(loop: Mapping) -> str:
    """漂移越界借用第一个未在定义中使用的 candidate_<i>。"""
    nodes_in_loop = loop["nodes"]
    return next(f"candidate_{i}" for i in range(len(nodes_in_loop) + 1) if f"candidate_{i}" not in nodes_in_loop)


def drift_kept(loop: Mapping, state: State) -> bool:
    """R40：终态和定义外的漂移记录（或轮间漂移终态原因）共同标识需要保全的工作树。"""
    if state.status != "finished" or state.result["stop_reason"] != "unrecoverable":
        return False
    node = drift_node(loop)
    if any(v["node"] == node for v in state.violations):
        return True
    return (state.run.get("reason") or "").startswith(DRIFT_REASON)


class TargetRewritten(ValueError):
    """无改动的轮发布核对：目标分支已不包含被接纳的提交（D-03）。"""

RESTORE_ROUNDS = 4   # _restore 最多几轮：先恢复 .gitignore 再重算，被忽略/不被忽略的边界随之变化

ROUND_OPTIONS = [{"key": key, "label": E.HUMAN_ACTION_LABEL[action], "action": action}
                 for key, action in (("c", "continue"), ("r", "restart"), ("s", "stop"))]

def best_round(loop: Mapping, rounds) -> Mapping | None:
    """在已接纳（且有提交）的轮里选最优，真跑（Rounds._best_commit）与 simulate 的 restart from best 共用这一个纯函数：
    按 iteration.metrics 的第一个指标取最好的（goal 缺省 max；同值取后者）；没有指标或没有一轮带这个指标时取最近接纳的；
    一轮都没接纳返回 None（调用方各自取种子）。"""
    accepted = [r for r in rounds if r["accepted"] and r["commit"]]
    if not accepted:
        return None
    ms = (loop.get("iteration") or {}).get("metrics") or []
    best = accepted[-1]
    if ms:
        name, sign = ms[0]["name"], (1 if ms[0].get("goal", "max") == "max" else -1)
        scored = [r for r in accepted if name in (r["metrics"] or EMPTY)]
        best = max(reversed(scored), key=lambda r: sign * r["metrics"][name], default=best)
    return best


def select_options(frontier):
    return [{"key": str(i), "label": b, "action": "select"} for i, b in enumerate(frontier, 1)] + [
        {"key": "s", "label": "停止运行", "action": "stop"}]

class Rounds:
    _opening_branch: str | None = None   # 已检出、还没有 round_started 的本次支线

    async def _local_ref(self, ref: str) -> str | None:
        try:
            return await workspace.git(self.ws, "rev-parse", "--verify", "-q", ref)
        except workspace.RuntimeFailure as e:
            if e.error.get("exit_code") != 1:
                raise
            return None

    @staticmethod
    def _node_tip_ref(event: Mapping) -> str:
        return "refs/worktree/pulseloop/node-tip/" + event["id"].removeprefix("sha256:")

    async def _record_node_tip(self, branch: str, base: str, event: Mapping) -> None:
        """节点结果落盘前记录本工作树观察到的支线 tip，绑定到该条结果的事件 id。"""
        ref = f"refs/heads/{self.git_branch(branch)}"
        tip = await self._local_ref(ref)
        if tip is None or tip == base:
            return
        if await workspace.worktree_for_branch(self.ws, self.git_branch(branch)) != str(self.ws):
            return
        if tip != await workspace.git(self.ws, "reflog", "show", "-1", "--format=%H", "HEAD"):
            return  # 引用可能从另一个工作区被移动，不能认领
        receipt = self._node_tip_ref(event)
        if await self._local_ref(receipt) is None:
            await workspace.git(self.ws, "update-ref", "--stdin", stdin=f"verify {ref} {tip}\ncreate {receipt} {tip}\n")

    async def _rejected_tip(self, branch: str, round_number: int) -> str | None:
        node_result = next((event for event in reversed(self._round_events(branch, round_number))
                            if event["type"] in ("node_finished", "node_failed")
                            and event["payload"]["result"].get("workspace")), None)
        return await self._local_ref(self._node_tip_ref(node_result)) if node_result is not None else None

    async def _start_round(self, branch: str, rnd: int, base: str, parent: int | None) -> None:
        name = self.git_branch(branch)
        ref = f"refs/heads/{name}"
        previous = next((r for r in reversed(self.state.rounds) if r["branch"] == branch), None)
        tip = await self._local_ref(ref)
        if previous is None and tip is not None:
            # 创建已完成、round_started 尚未落盘的窗口：只有本运行自己的工作树已经检出这个基线，才可续用。
            if tip != base or await workspace.worktree_for_branch(self.ws, name) != str(self.ws):
                raise Unrecoverable(f"{BRANCH_OCCUPIED}{name}")
        elif previous is not None and tip != base:
            if (tip is None or previous["accepted"]
                    or tip != await self._rejected_tip(branch, previous["round"])):
                raise Unrecoverable(f"支线 {name} 当前提交与本运行日志不符，保留现有引用")
        await workspace.git(self.ws, "reset", "-q", "--hard")
        await workspace.git(self.ws, "clean", "-q", "-ffdx")  # 被忽略的产物也不跨轮：不接纳的轮整轮丢掉
        if tip is None:
            try:
                # -c 原子要求引用不存在，预检之后遇到另一运行创建同名引用也不会覆盖它。
                await workspace.git(self.ws, "switch", "-q", "-c", name, base)
            except workspace.RuntimeFailure as e:
                try:
                    await workspace.git(self.ws, "rev-parse", "--verify", "-q", ref)
                except workspace.RuntimeFailure:
                    raise e from None
                raise Unrecoverable(f"{BRANCH_OCCUPIED}{name}") from None
        else:
            await workspace.git(self.ws, "switch", "-q", "--no-guess", name)
            if await workspace.git(self.ws, "rev-parse", "HEAD") != tip:
                raise Unrecoverable(f"支线 {name} 当前提交与开轮核对不符，保留现有引用")
            if tip != base:
                try:
                    await workspace.git(self.ws, "update-ref", "-m", "pulseloop: discard rejected round", ref, base, tip)
                except workspace.RuntimeFailure as exc:
                    raise Unrecoverable(f"支线 {name} 的旧值核对失败，保留现有引用：{exc}") from exc
                await workspace.git(self.ws, "read-tree", "--reset", "-u", base)
                if await workspace.git(self.ws, "rev-parse", "HEAD") != base:
                    raise Unrecoverable(f"支线 {name} 在开轮时已改变，保留现有引用")
        self._opening_branch = name
        tree = await workspace.git(self.ws, "rev-parse", f"{base}^{{tree}}")
        if rnd > 1 and not await self._reentry(branch, rnd, base, tree):
            return
        await self.emit(E.round_started(**self.c(branch, rnd), base_commit=base, base_tree=tree, parent_round=parent))
        self._opening_branch = None

    async def _reentry(self, branch, rnd, base, tree):
        """新轮开始前运行指定 check；判定记在上一轮，重入不伪造新轮或节点生命周期。"""
        node = ((self.loop.get("iteration") or {}).get("reentry") or {}).get("precondition")
        if node is None:
            return True
        last = self.state.rounds[-1]
        key = "/iteration/reentry/precondition"
        identity = {"node": node, "branch": branch, "round": rnd, "base": base}
        output = next((thaw(r["output"]) for r in reversed(last["rules"])
                       if r["key"] == key and all(r["output"].get(k) == v for k, v in identity.items())), None)
        if output is None:
            nd = self.loop["nodes"][node]
            values = thaw(self.state.run["vars"])
            inputs = thaw(scheduler.current_outputs(self.loop, self.state, last["branch"]))
            params = self._resolve_files(template.expand(nd.get("params") or {}, {
                "vars": values, "inputs": inputs, "workspace": str(self.ws), "run_dir": str(self.store.dir)}), "check")
            prog, definition = await self._program_def("check", params)
            env, env_values = self._env(list(params.get("env", [])) + list((definition or {}).get("env", [])))
            ctx = nodes.NodeContext(loop=self.loop, node_id=node, node_def=nd, attempt=1,
                params=params, inputs=inputs, vars=values,
                input_digest=template.input_digest(nd, {**params, **definition_identity(definition)}, inputs, values,
                                                   tree, env_values),
                workspace=self.ws, run_dir=self.store.dir,
                node_dir=self.store.dir / "programs" / f"reentry.{rnd}.{self.state.last_seq}", env=env)
            bad = await self._precheck(ctx, prog, definition)
            result = self._synth(node, "check", 1, ctx.input_digest, params,
                error={"kind": "boundary_violation", "message": f"跑前被边界拒绝：{bad}"}) if bad else (await nodes.run(ctx))[0]
            touched = await workspace.tree_hash(self.ws) != tree
            if touched:
                await self._restore(tree, ignored=True)   # 轮开始前：被忽略的产物同 clean -ffdx 一样不留
            passed = not touched and result["status"] == "ok" and result["output"]["status"] != "fail"
            output = {**identity, "passed": passed, "result": result}
            await self.emit(E.rule_evaluated(**self.c(last["branch"], last["round"]),
                after_seq=self.state.last_seq, slot="decide", key=key, output=output, usage=result.get("usage")))
        if not output["passed"]:
            result = output["result"]
            why = (result.get("error") or {}).get("message") or (result.get("output") or {}).get("status", "fail")
            await self._finish_run("unrecoverable", status="failure",
                reason=f"reentry.precondition {node} 未通过：{why}；第 {rnd} 轮未开始")
            return False
        return True

    async def _candidate(self, branch: str, *, refresh=False) -> None:
        rec = scheduler.active_round(self.state, branch)
        if rec and (refresh or rec["candidate_tree"] is None):
            tree = await workspace.tree_hash(self.ws)
            if tree == rec["candidate_tree"]:
                return
            await self._emit_candidate(branch, tree, await workspace.changed_files(self.ws, rec["base_tree"]))

    async def _emit_candidate(self, branch: str, tree: str, files: list[str]) -> None:
        """事件 id 不含 seq：重试恢复工作树后候选可能回到本轮先前出现过的树（A→B→A），同内容会被 store 去重吞掉，
        这时带 after_seq 让它成为新的一条。"""
        ev = E.round_candidate(**self.c(branch), tree=tree, changed_files=files)
        if any(e["id"] == ev["id"] for e in self._round_events(branch, ev["round"])):
            ev = E.round_candidate(**self.c(branch), tree=tree, changed_files=files, after_seq=self.state.last_seq)
        await self.emit(ev)

    def _round_events(self, branch: str, rnd: int) -> list:
        return [e for e in self.store.read_history() if e["branch"] == branch and e["round"] == rnd]

    async def refresh_candidate_window(self, branch: str) -> None:
        """仅从已落盘的树身份补候选；gate 不产生树身份，外来磁盘修改留给漂移核对。树身份按日志顺序取最后一个：
        结果的 workspace.tree_after（interrupted 的是中断恢复回滚到的树，旧日志没有就用该尝试的 tree_before），
        以及 retry_scheduled.restored_tree——重试前已恢复好的树晚于被否尝试的结果，崩在它落盘之后、重跑开始之前时
        工作树就是它，不是漂移。"""
        rec = scheduler.active_round(self.state, branch)
        if rec is None:
            return
        events = self._round_events(branch, rec["round"])
        candidate_seq = max((e["seq"] for e in events if e["type"] == "round_candidate"), default=0)
        tree = rec["candidate_tree"] or rec["base_tree"]
        changed = False
        for ev in events:
            if ev["seq"] <= candidate_seq:
                continue
            if ev["type"] == "retry_scheduled":
                identity = ev["payload"].get("restored_tree")
            elif ev["type"] in ("node_finished", "node_failed"):
                result = ev["payload"]["result"]
                identity = (result.get("workspace") or {}).get("tree_after")
                if not identity and (result.get("error") or {}).get("kind") == "interrupted":
                    identity = next((e["payload"].get("tree_before") for e in reversed(events)
                        if e["type"] == "node_started" and e["node"] == ev["node"] and e["attempt"] == ev["attempt"]), None)
            else:
                continue
            if identity:
                tree, changed = identity, True
        if (changed and tree != rec["candidate_tree"]) or not rec["candidate_tree"]:
            files = (await workspace.git(self.ws, "diff", "--name-only", "--no-renames", "-z",
                                        rec["base_tree"], tree, "--")).split("\0")
            await self._emit_candidate(branch, tree, [p for p in files if p])

    def _ended_by(self, branch: str, outcome: str, rnd: int) -> str | None:
        """收尾只认 scheduler 的 ends 判定；普通失败和拒收没有 ended_by。"""
        rec = scheduler.active_round(self.state, branch)
        if rec is None or rec["round"] != rnd:
            return None
        plan = scheduler.plan(self.loop, self.state, branch=branch)
        return plan.ended_by if plan.round_outcome == outcome else None

    def _drift_recorded(self, branch: str, rnd: int) -> bool:
        node = drift_node(self.loop)
        return any(v["node"] == node and v["round"] == rnd and v["branch"] == branch
                   for v in self.state.violations)

    async def _is_clean_next_round_base(self, last: Mapping, tree: str) -> bool:
        """无暂停的轮间崩溃窗口：仅在已发出 continue/restart 决定后、工作树已被 _start_round 重置到下一轮合法基线时放行。"""
        if self.state.pause is not None:
            return False
        dec = self.state.last_decision
        if dec is None or (dec["round"], dec["branch"]) != (last["round"], last["branch"]):
            return False
        if dec["action"] not in ("continue", "restart"):
            return False
        try:
            head_tree = await workspace.git(self.ws, "rev-parse", "HEAD^{tree}")
            if head_tree != tree:
                return False
            head = await workspace.git(self.ws, "rev-parse", "HEAD")
        except (workspace.RuntimeFailure, OSError):
            return False
        bases = {self._branch_base(b) for b in self.state.frontier}
        bases.add(self.state.run["baseline_commit"])
        bases.add(self._best_commit())
        return head in bases

    async def _check_between_rounds_drift(self, last: Mapping) -> bool:
        """轮间暂停恢复或开下一轮 reset --hard && clean -ffdx 前核对上一轮记录的工作树身份。"""
        lbranch, lround = last["branch"], last["round"]
        lreason = (f"{DRIFT_REASON}；工作树 {self.ws} 与分支 {self.git_branch(lbranch)} 已保留，里面有不属于本运行的外来改动，"
                   "取走外来改动后用 gc 清理")
        expected = last.get("tree")
        if not expected:
            return True
        tree = await workspace.tree_hash(self.ws)
        if tree == expected or await self._is_clean_next_round_base(last, tree):
            return True
        pause = self.state.pause
        if pause is not None and pause["answer"] is None:
            await self._finish_run("unrecoverable", status="failure", reason=lreason)
            return False
        if pause is not None:
            await self.resolve_boundary(drift=True)
            await self.emit(E.resumed(**self.c(pause["branch"], pause["round"]), pause_seq=pause["seq"]))
        await self._finish_run("unrecoverable", status="failure", reason=lreason)
        return False

    async def _check_candidate(self, branch: str, commit=None) -> bool:
        rec = scheduler.active_round(self.state, branch)
        reason = (f"{DRIFT_REASON}；工作树 {self.ws} 与分支 {self.git_branch(branch)} 已保留，里面有不属于本运行的外来改动，"
                  "取走外来改动后用 gc 清理")
        if not rec:
            last = self.state.rounds[-1] if self.state.rounds else None
            if last is None:
                return True
            lbranch, lround = last["branch"], last["round"]
            lreason = (f"{DRIFT_REASON}；工作树 {self.ws} 与分支 {self.git_branch(lbranch)} 已保留，里面有不属于本运行的外来改动，"
                       "取走外来改动后用 gc 清理")
            if self._drift_recorded(lbranch, lround):
                # 崩在漂移轮结束之后、运行定局之前；不能再进入下一轮。
                await self._finish_run("unrecoverable", status="failure", reason=lreason)
                return False
            if self.state.pause is not None:
                return await self._check_between_rounds_drift(last)
            return True
        if not rec["candidate_tree"]:
            return True
        candidate, tree = rec["candidate_tree"], await workspace.tree_hash(self.ws)
        committed = await workspace.git(self.ws, "rev-parse", f"{commit}^{{tree}}") if commit else tree
        prior = self._drift_recorded(branch, rec["round"])
        if tree == committed == candidate and not prior:
            return True
        if not prior:
            changed = [p for p in (await workspace.git(self.ws, "diff", "--name-only", "--no-renames", "-z", candidate,
                                                       tree if tree != candidate else committed, "--")).split("\0") if p]
            await self.emit(E.boundary_violation(**self.c(branch), node=drift_node(self.loop), attempt=1,
                diff_digest=digest([candidate, tree, committed]),
                violations=[{"rule": "write_paths", "path": changed[0] if changed else ".", "action": "flagged"}]))
        pause = self.state.pause
        if pause is not None and pause["answer"] is None:
            # 没有 human_action 就不能发 resumed；暂停中直接定局。
            await self._finish_run("unrecoverable", status="failure", reason=reason)
            return False
        if pause is not None:
            await self.resolve_boundary(drift=True)
            await self.emit(E.resumed(**self.c(branch), pause_seq=pause["seq"]))
        ev = E.round_finished(**self.c(branch), outcome="failure", tree=tree, accepted=False, accepted_by="none")
        ev["because"] += f"；{reason}"
        await self.emit(ev)
        await self._finish_run("unrecoverable", status="failure", reason=reason)
        return False

    async def _finish_round(self, branch: str, outcome: str) -> None:
        if self._rejected(branch):
            outcome = "failure"
        c = self.c(branch)
        await self._candidate(branch)
        if not await self._check_candidate(branch):
            return
        metrics = driver.collect_metrics(self.loop, self.state, branch)
        try:
            accepted, by, _ = await self._programs(lambda r: driver.evaluate_accept(
                self.loop, self.state, metrics, r, outcome=outcome, branch=branch, now=self.clock()), branch, c["round"])
        except Unrecoverable:
            await self.emit(E.round_finished(**c, outcome=outcome, tree=await workspace.tree_hash(self.ws),
                                             accepted=False, accepted_by="none", metrics=metrics or None))
            raise
        if not await self._check_candidate(branch):
            return
        commit = None
        if accepted:
            head = await workspace.git(self.ws, "rev-parse", "HEAD")
            # 接纳的提交只以本轮基线（run 的基线或本支线上次接纳的提交）为父：节点自己 commit 挪过的 HEAD 不可信，
            # 回滚过的越界内容还在那条历史里，不能随发布进目标分支的祖先
            base = scheduler.active_round(self.state, branch)["base_commit"]
            try:
                commit = await workspace.commit(self.ws, self.git_branch(branch),
                                                f"pulseloop {self.run_id} 第 {c['round']} 轮（{by} 接纳）", parent=base)
            except workspace.RuntimeFailure:
                commit = await workspace.git(self.ws, "rev-parse", "HEAD")
                if await self._check_candidate(branch, commit if commit != head else None):
                    raise
                return
            if not await self._check_candidate(branch, commit):
                return
        await self.emit(E.round_finished(**c, outcome=outcome, tree=await workspace.tree_hash(self.ws), accepted=accepted,
                                         accepted_by=by if accepted else "none", commit=commit, metrics=metrics or None,
                                         ended_by=None if self._rejected(branch) else self._ended_by(branch, outcome, c["round"])))

    async def _publish(self, last: Mapping) -> None:
        """先预演发布门禁；runtime 在仓库锁内完成发布或恢复，服务只核对提交身份。
        候选 0 改动的轮不动目标分支，核对目标包含被接纳的提交后只记 published(commit=previous=source)，because 写"无改动"；
        不包含就按发布失败（带手工发布提示的不可恢复），不写 published（D-03）。"""
        pub = self.loop["publish"]
        try:
            current = await workspace.git(self.ws, "rev-parse", "--verify", f"refs/heads/{pub['to']}")
        except workspace.RuntimeFailure:
            raise Unrecoverable(f"目标分支 {pub['to']} 不存在；{await self._manual_publish(last, pub['to'])}") from None
        unchanged = last["tree"] == last["base_tree"]
        try:
            ev = E.published(**self.c(last["branch"], last["round"]), to=pub["to"],
                             source=last["commit"], commit=last["commit"], previous=last["commit"] if unchanged else current)
            reduce(self.state, {**ev, "seq": self.state.last_seq + 1}, loop=self.loop)
            if unchanged:
                # 无改动的轮不动目标分支，但发布凭据要成立：目标此刻必须包含被接纳的提交，不然（目标被改写、换了历史）
                # 记 published 就是假凭据，按发布失败处理（D-03）
                try:
                    await workspace.git(self.ws, "merge-base", "--is-ancestor", last["commit"], current)
                except workspace.RuntimeFailure:
                    raise TargetRewritten(f"目标分支 {pub['to']} 不包含本轮接纳的提交 {last['commit'][:7]}"
                                          "（无改动的轮也要求目标包含它）") from None
                result = {"commit": last["commit"], "previous": last["commit"]}
            else:
                result = await workspace.publish(self.ws, last["commit"], pub["to"],
                                                 ff_only=pub.get("fast_forward_only", True))
                result = {"commit": result["commit"], "previous": result["previous"]}
                await workspace.git(self.ws, "merge-base", "--is-ancestor", result["previous"], result["commit"])
                if result["commit"] == last["commit"] == last["base_commit"]:
                    result["previous"] = last["commit"]  # 无改动接纳没有移动目标分支。
                # 锁释放后分支可以合法前进，不能再拿易变的 ref 或锁外 previous 否定已完成的发布。
                if result["commit"] != last["commit"]:
                    parents = (await workspace.git(self.ws, "show", "-s", "--format=%P", result["commit"])).split()
                    if pub.get("fast_forward_only", True) or parents != [result["previous"], last["commit"]]:
                        raise ValueError("publish 返回的 commit/previous 与接纳的 commit 不符")
        except Exception as e:
            advanced = current if str(e) == "目标分支不能快进到待发布提交" or isinstance(e, TargetRewritten) else None
            raise Unrecoverable(f"发布到 {pub['to']} 失败：{e}；{await self._manual_publish(last, pub['to'], current=advanced)}") from None
        await self.emit(E.published(**self.c(last["branch"], last["round"]), to=pub["to"], source=last["commit"], **result))

    async def _manual_publish(self, last: Mapping, to: str, *, current: str | None = None) -> str:
        """发布失败时给出提交位置；目标已前进时给 rebase 或基于新目标重跑两条路。"""
        branch, repo = self.git_branch(last["branch"]), self.repo
        try:
            checked = await workspace.worktree_for_branch(repo, to)
            target_tip = await workspace.git(repo, "rev-parse", f"refs/heads/{to}")
            contained = await self._contained(last["commit"], [target_tip])
        except (workspace.RuntimeFailure, OSError):
            checked, contained = None, False
        if checked and contained:
            cmd = f"git -C {quote(checked)} restore --source={quote(target_tip)} --staged --worktree -- ."
            return (f"目标分支 {to} 已指向 {target_tip}，检出 {checked} 的工作树未同步；已接纳的提交 "
                    f"{last['commit'][:7]} 在分支 {branch}。先备份目标工作树的本地改动，再同步：{cmd}")
        if current is not None:
            target = checked or str(repo)
            rebase = f"git -C {quote(target)} rebase {quote(to)} {quote(branch)}"
            switch = f"git -C {quote(target)} switch {quote(to)}"
            merge = f"git -C {quote(target)} merge --ff-only {quote(branch)}"
            return (f"{to} 现在是 {current[:7]}，本次基线是 {last['base_commit'][:7]}；已接纳的提交 "
                    f"{last['commit'][:7]} 在分支 {branch}。两条出路：1) 执行 {rebase}，再执行 {switch} && {merge}；"
                    f"2) 直接再跑一次同一个 loop，让它基于新的 {to}")
        cmd = (f"git -C {quote(checked)} merge --ff-only {quote(branch)}" if checked
               else f"git -C {quote(str(repo))} fetch . {quote(branch)}:{quote(to)}")
        return f"已接纳的提交 {last['commit'][:7]} 在分支 {branch}，处理好原因后手动快进：{cmd}"

    async def _between_rounds(self) -> None:
        s = self.state
        last = s.rounds[-1]
        if (last["accepted"] and self.loop.get("publish")
                and not any(p["round"] == last["round"] and p["branch"] == last["branch"] for p in s.published)):
            await self._publish(last)
            return
        dec = s.last_decision
        if dec is None or (dec["round"], dec["branch"]) != (last["round"], last["branch"]):
            for b in driver.prune(self.loop, s):
                await self.emit(E.branch_pruned(**self.c(b, last["round"])))
            self.decision = await self._programs(lambda r: driver.decide(
                self.loop, self.state, self.state.round_record(last["round"], last["branch"]), r, now=self.clock()),
                last["branch"], last["round"])
            await self.emit(self.decision.event(run_id=self.run_id, ts=self.clock(), round=last["round"],
                                                branch=last["branch"]))
            dec = self.state.last_decision
        action = dec["action"]
        if action == "stop":
            await self._finish_run(dec["stop_reason"])
        elif action == "continue":
            if not await self._check_between_rounds_drift(last):
                return
            await self._next_round(last, dec["seq"])
        elif action == "restart":
            if not await self._check_between_rounds_drift(last):
                return
            await self._restart(dec["restart_from"], last)
        else:
            answer = self._answer_after(dec["seq"])
            if answer is None:
                why = self.decision.reason if self.decision and self.decision.action == "pause" else ""
                await self.emit(E.paused(**self.c(last["branch"], last["round"]), after_seq=self.state.last_seq,
                                         reason=dec["pause_reason"], options=ROUND_OPTIONS,
                                         prompt=why or f"{PAUSE_REASON_LABEL[dec['pause_reason']]}，等人决定下一步"))
            elif answer["action"] == "restart":
                if not await self._check_between_rounds_drift(last):
                    return
                origin = await self._human_restart_target(answer.get("restart_from") or "best")
                await self._restart(origin, last)
            else:
                if not await self._check_between_rounds_drift(last):
                    return
                await self._next_round(last, dec["seq"])

    def _answer_after(self, seq: int, actions=("continue", "restart", "select")) -> Mapping | None:
        return next((h for h in reversed(self.state.human) if h["seq"] > seq and h["action"] in actions), None)

    async def _human_restart_target(self, reference: str) -> str:
        if not reference.startswith("sha256:"):
            return reference
        # Git 对象是规范 commit ID 的来源，也包含不在任何分支上的有效 commit。
        objects = await workspace.git(self.ws, "cat-file", "--batch-all-objects", "--unordered",
                                      "--batch-check=%(objecttype) %(objectname)")
        for line in objects.splitlines():
            kind, _, oid = line.partition(" ")
            if kind == "commit" and digest(oid) == reference:
                return oid
        raise Unrecoverable("人工重启目标对应的 Git 提交已不可用")

    async def _next_round(self, last: Mapping, after_seq: int) -> None:
        s = self.state
        sel = driver.select_frontier(self.loop, s)
        if sel == "ask":
            answer = self._answer_after(after_seq, ("select",))
            if answer is None:
                await self.emit(E.paused(**self.c(last["branch"], last["round"]), after_seq=s.last_seq,
                                         reason="select_frontier", prompt="下一轮从哪条支线继续",
                                         options=select_options(s.frontier), frontier=list(s.frontier)))
                return
            sel = list(answer["selection"])
        if not sel:
            await self._finish_run("no_progress")
            return
        b = sel[0]
        parent = next((r["round"] for r in reversed(s.rounds) if r["branch"] == b), None)
        await self._start_round(b, driver.finished_rounds(s) + 1, self._branch_base(b), parent)

    def _branch_base(self, branch: str) -> str:
        """支线最近被接纳的 commit；没有就是它创建时的 commit（main 是 run 的基线）。"""
        s = self.state
        return next((r["commit"] for r in reversed(s.rounds) if r["branch"] == branch and r["accepted"]),
                    (s.branches.get(branch) or EMPTY).get("created_commit") or s.run["baseline_commit"])

    def _best_commit(self) -> str:
        """restart from best 的起点：best_round 选中那轮的提交；一轮都没接纳取种子。"""
        best = best_round(self.loop, self.state.rounds)
        return best["commit"] if best is not None else self.state.run["baseline_commit"]

    async def _restart(self, origin: str, last: Mapping) -> None:
        """restart：保留账本，按起点新建支线、剪掉其余支线，轮次不归零。支持 best、seed 和 commit。"""
        s = self.state
        if origin == "seed":
            commit = s.run["baseline_commit"]
        elif origin == "best":
            commit = self._best_commit()
        else:
            commit = await workspace.git(self.ws, "rev-parse", "--verify", f"{origin}^{{commit}}")
        fresh = [b for b in s.frontier if not any(r["branch"] == b for r in s.rounds)]
        new = fresh[0] if fresh else f"b{len(s.frontier) + len(s.pruned) + 1}"
        if not fresh:
            await self.emit(E.branch_created(**self.c(new, last["round"]), from_branch=last["branch"], commit=commit,
                                             from_round=last["round"]))
        for b in list(self.state.frontier):
            if b != new:
                await self.emit(E.branch_pruned(**self.c(b, last["round"])))
        await self._start_round(new, driver.finished_rounds(self.state) + 1, self._branch_base(new), None)

    async def _finish_run(self, stop_reason: str, status: str | None = None, *, reason: str | None = None) -> None:
        s = self.state
        last = s.rounds[-1] if s.rounds else None
        if status is None:   # 轮次/预算用完按全程接纳判，其余按末轮（kernel.driver.conclusion）
            status, why = driver.conclusion(self.loop, s, stop_reason)
            reason = "；".join(x for x in (reason, why) if x) or None
        outcome = None
        if last is not None and last.get("ended_by") is not None:  # outcome 取真正收尾节点的输出，不按定义顺序猜
            outs = scheduler.current_outputs(self.loop, s, last["branch"])
            outcome = thaw(outs[last["ended_by"]]) if last["ended_by"] in outs else None
        branch = last["branch"] if last else (s.branch or "main")
        await self.emit(E.run_finished(**self.c(branch, last["round"] if last else 1), status=status,
                                       stop_reason=stop_reason, totals=run_totals(s), outcome=outcome, reason=reason))

    async def _worktrees(self) -> list[dict[str, str]]:
        raw = await workspace.git(self.repo, "worktree", "list", "--porcelain", "-z")
        result = []
        for block in raw.split("\0\0"):
            fields = dict(part.partition(" ")[::2] for part in block.split("\0") if part)
            if "worktree" in fields:
                result.append(fields)
        return result

    @staticmethod
    def _same_path(a: str | os.PathLike, b: str | os.PathLike) -> bool:
        return os.path.realpath(a) == os.path.realpath(b)

    def _ws_worktree(self, trees: list[dict[str, str]]) -> dict[str, str] | None:
        return next((t for t in trees if self._same_path(t["worktree"], self.ws)), None)

    def _occupied_branch(self) -> str | None:
        reason = (self.state.run or EMPTY).get("reason") or ""
        return reason.removeprefix(BRANCH_OCCUPIED) if reason.startswith(BRANCH_OCCUPIED) else None

    def _branch_owned_commits(self, branch: str | None, rejected_tips: Mapping[str, str | None] | None = None) -> set[str]:
        s = self.state
        commits: set[str] = set()
        if (branch is None or branch == "main") and s.run and s.run.get("baseline_commit"):
            commits.add(s.run["baseline_commit"])
        branches_map = getattr(s, "branches", None) or EMPTY
        if branch is not None:
            created = (branches_map.get(branch) or EMPTY).get("created_commit")
            if created:
                commits.add(created)
            for r in s.rounds:
                if r.get("branch") != branch:
                    continue
                if r.get("base_commit"):
                    commits.add(r["base_commit"])
                if r.get("commit"):
                    commits.add(r["commit"])
                if rejected_tips is not None and r.get("round") is not None:
                    tip = rejected_tips.get(f"{branch}:{r['round']}")
                    if tip:
                        commits.add(tip)
        return commits

    async def cleanup(self) -> str | None:
        """定局后删工作树与本 run 的 pl/ 分支；运行目录里的日志、产物不动。因漂移不可恢复定局时工作树与它的分支保留（裁定 8）。
        遵守 git worktree lock 拒绝结果，不再强行 shutil.rmtree；删分支前核对归属且排除被其他 worktree 检出的引用。
        分支上有基线与发布目标都不含的提交（没发布出去的接纳结果，无 publish 的 loop 就是产物本身）时保留，
        返回一句提醒；删不掉也只提醒，不改运行结论。"""
        notes = []
        rejected_tips: dict[str, str | None] = {}
        if self.ws.exists():
            for r in self.state.rounds:
                if not r.get("accepted") and r.get("round") is not None:
                    try:
                        rejected_tips[f"{r['branch']}:{r['round']}"] = await self._rejected_tip(r["branch"], r["round"])
                    except (workspace.RuntimeFailure, OSError):
                        pass
        try:
            trees = await self._worktrees()
        except (workspace.RuntimeFailure, OSError):
            trees = []
        ws_entry = self._ws_worktree(trees)
        if drift_kept(self.loop, self.state):
            # 漂移拒收：工作树里有人在暂停期间放进去的东西，删了就找不回（D-02）；分支由终态提示引用而保留
            if self.ws.exists():
                notes.append(f"保留工作树 {self.ws}：运行因漂移拒收，里面有外来改动，取走后用 gc 清理")
        elif ws_entry is not None and "locked" in ws_entry:
            notes.append(f"保留工作树 {self.ws}：Git worktree 已锁定，需手动处理")
        else:
            remove_failed = False
            try:
                await workspace.git(self.repo, "worktree", "remove", "--force", str(self.ws))
            except (workspace.RuntimeFailure, OSError):
                remove_failed = True
            if remove_failed:
                try:
                    trees_now = await self._worktrees()
                except (workspace.RuntimeFailure, OSError):
                    trees_now = trees
                entry_now = self._ws_worktree(trees_now)
                if entry_now is not None and "locked" in entry_now:
                    notes.append(f"保留工作树 {self.ws}：Git worktree 已锁定，需手动处理")
                elif entry_now is not None:
                    notes.append(f"保留工作树 {self.ws}：git worktree remove 拒绝删除，需手动处理")
                else:
                    shutil.rmtree(self.ws, ignore_errors=True)
                    try:
                        await workspace.git(self.repo, "worktree", "prune")
                    except (workspace.RuntimeFailure, OSError) as e:
                        notes.append(f"git worktree prune 失败：{e}")
                    if self.ws.exists():
                        notes.append(f"工作树 {self.ws} 没删掉")
            else:
                shutil.rmtree(self.ws, ignore_errors=True)
                try:
                    await workspace.git(self.repo, "worktree", "prune")
                except (workspace.RuntimeFailure, OSError) as e:
                    notes.append(f"git worktree prune 失败：{e}")
                if self.ws.exists():
                    notes.append(f"工作树 {self.ws} 没删掉")
        try:
            trees_after = await self._worktrees()
        except (workspace.RuntimeFailure, OSError):
            trees_after = trees
        checked_out_refs = {t["branch"] for t in trees_after if "branch" in t}
        async for name, ref, tip, deletable, keep_reason in self._run_branches(
                checked_out_refs=checked_out_refs, rejected_tips=rejected_tips):
            if not deletable:
                notes.append(f"保留分支 {name}：{keep_reason}")
                continue
            try:
                await workspace.git(self.repo, "update-ref", "-d", ref, tip)
            except (workspace.RuntimeFailure, OSError) as e:
                notes.append(f"分支 {name} 没删掉：{e}")
        return "；".join(notes) or None

    def _reason_mentions_branch(self, name: str) -> bool:
        reason = self.state.run.get("reason") or ""
        # 本轮生成的 Git 分支名只含 ASCII 标识符字符和路径分隔符。
        return re.search(r"(?<![A-Za-z0-9_./-])" + re.escape(name) + r"(?![A-Za-z0-9_./-])", reason) is not None

    async def _run_branches(self, *, checked_out_refs: set[str] | None = None,
                            rejected_tips: Mapping[str, str | None] | None = None):
        """本 run 还在的 pl/ 分支：(名字, ref, tip, 能不能删, 保留原因)。
        删前核对分支归属、排除被其他 worktree 检出的引用，且 tip 须已在基线或发布目标里。"""
        s = self.state
        keep = [s.run["baseline_commit"]] + ([f"refs/heads/{self.loop['publish']['to']}"] if self.loop.get("publish") else [])
        # 只要本运行已经开过轮，第一轮就已在 main 开出；未开过轮则不能推定同名引用归本运行。
        branches = ["main", *(r["branch"] for r in s.rounds)] if s.rounds else []
        branch_map: dict[str, str | None] = {}
        for branch in branches:
            branch_map.setdefault(self.git_branch(branch), branch)
        if self._opening_branch is not None:
            branch_map.setdefault(self._opening_branch, None)
        occupied = self._occupied_branch()
        for name, logical_branch in branch_map.items():
            ref = f"refs/heads/{name}"
            try:
                tip = await workspace.git(self.repo, "rev-parse", "--verify", "-q", ref)
            except (workspace.RuntimeFailure, OSError):
                continue   # 没建过或已删
            if self._reason_mentions_branch(name):
                yield name, ref, tip, False, "终态处理提示引用了它"
                continue
            if occupied and name == occupied:
                yield name, ref, tip, False, "分支归属不属于本运行"
                continue
            if checked_out_refs is not None and ref in checked_out_refs:
                yield name, ref, tip, False, "正被其他 worktree 检出"
                continue
            owned = self._branch_owned_commits(logical_branch, rejected_tips)
            if tip not in owned:
                yield name, ref, tip, False, f"当前提交 {tip[:7]} 与本运行记录不符，无法确认归属"
                continue
            if not await self._contained(tip, keep):
                yield name, ref, tip, False, f"上面的提交 {tip[:7]} 没进基线也没发布"
                continue
            yield name, ref, tip, True, None

    async def leftovers(self) -> bool:
        """定局后 cleanup 还有活可干：工作树还在（且未锁定、未因漂移保留），或有能删的本 run pl/ 分支。"""
        try:
            trees = await self._worktrees()
        except (workspace.RuntimeFailure, OSError):
            trees = []
        ws_entry = self._ws_worktree(trees)
        ws_locked = ws_entry is not None and "locked" in ws_entry
        if self.ws.exists() and not drift_kept(self.loop, self.state) and not ws_locked:
            return True
        checked_out_refs = {t["branch"] for t in trees if "branch" in t}
        try:
            return any([deletable async for *_, deletable, _ in self._run_branches(checked_out_refs=checked_out_refs)])
        except (workspace.RuntimeFailure, OSError):
            return False

    async def _contained(self, tip: str, refs: list[str]) -> bool:
        for ref in refs:
            try:
                await workspace.git(self.repo, "merge-base", "--is-ancestor", tip, ref)
                return True
            except (workspace.RuntimeFailure, OSError):
                continue
        return False

    async def _programs(self, fn: Callable, branch: str, rnd: int):
        """复用本轮有效判定；缺失的按 key 执行。作废判定不可恢复，执行前核对候选树。"""
        rec = self.state.round_record(rnd, branch)
        if rec["invalidated_rules"]:
            raise Unrecoverable(f"第 {rnd} 轮的判定已作废（第 {rec['invalidated_rules'][0]} 号事件）")
        results = {r["key"]: thaw(r["output"]) for r in rec["rules"] if not r["invalidated"]}
        while True:
            value = fn(results)
            if not isinstance(value, list):
                return value
            if not value or value[0].key in results:
                raise RuntimeError("用户程序请求没有收敛")
            results[value[0].key] = await self._user_program(value[0], branch, rnd)

    def _check_path_conflicts(self, batch: list[str], known: set[str], path_set: set[str]) -> None:
        """按路径回滚时检测文件与目录的双向祖先路径冲突；无法无损恢复时安全停止而不删保留目录/文件。"""
        for p in batch:
            disk = self._disk_path(p)
            if disk is not None:
                try:
                    mode = disk.lstat().st_mode
                except FileNotFoundError:
                    mode = 0
                if stat.S_ISDIR(mode):
                    for top, dirs, files in os.walk(disk, followlinks=False):
                        top_path = Path(top)
                        for name in files:
                            rel = (top_path / name).relative_to(self.ws).as_posix()
                            if rel not in path_set:
                                raise Unrecoverable(
                                    f"按路径回滚冲突：恢复 {p} 需要覆盖保留目录内的 {rel}，无法无损恢复"
                                )
                        kept_dirs = []
                        for name in dirs:
                            child = top_path / name
                            rel = child.relative_to(self.ws).as_posix()
                            try:
                                cmode = child.lstat().st_mode
                            except FileNotFoundError:
                                continue
                            if stat.S_ISLNK(cmode):
                                if rel not in path_set:
                                    raise Unrecoverable(
                                        f"按路径回滚冲突：恢复 {p} 需要覆盖保留目录内的 {rel}，无法无损恢复"
                                    )
                            else:
                                kept_dirs.append(name)
                        dirs[:] = kept_dirs
            if p in known:
                parts = self.ws.joinpath(p).relative_to(self.ws).parts
                for i in range(1, len(parts)):
                    anc = "/".join(parts[:i])
                    parent = self.ws.joinpath(*parts[:i])
                    try:
                        pmode = parent.lstat().st_mode
                    except FileNotFoundError:
                        break
                    if not stat.S_ISDIR(pmode):
                        if anc not in path_set:
                            raise Unrecoverable(
                                f"按路径回滚冲突：恢复 {p} 需要删除保留路径 {anc}，无法无损恢复"
                            )
                        break

    async def _restore(self, tree: str, paths=None, *, ignored: bool = False) -> list[str]:
        """把工作区恢复成 tree：和它不一样的路径（已跟踪的改动、未跟踪且不被忽略的文件），tree 里有的取回，没有的删掉；
        paths 给了就只动这些路径。被忽略的文件不动（2026-10-29，bughunt3-restore B5）：上游节点装的 .venv/、
        node_modules/、构建产物在原地重跑、业务重跑、中断回滚后都还在；被否尝试新建的被忽略文件也留着，
        整轮的清理归轮开始的 clean -ffdx。ignored=True（只给轮开始前的 reentry 检查）照旧先 clean -ffdX。
        .gitignore 先恢复再重算：被否尝试改了 .gitignore 时，原先被忽略的文件不会被当成多出来的删掉，它借新规则藏起来的
        文件也会冒出来被撤回；最多 RESTORE_ROUNDS 轮。最后删掉恢复后留下的空目录（树里没有空目录，B6）。
        返回恢复过的路径。"""
        if ignored:
            await workspace.git(self.ws, "clean", "-q", "-ffdX")
        path_set = set(paths) if paths is not None else None
        done: list[str] = []
        known: set | None = None
        for _ in range(RESTORE_ROUNDS):
            changed = [p for p in await workspace.changed_files(self.ws, tree) if path_set is None or p in path_set]
            if not changed:
                break
            batch = [p for p in changed if p.rsplit("/", 1)[-1] == ".gitignore"] or changed
            if known is None:
                known = set((await workspace.git(self.ws, "ls-tree", "-r", "--name-only", "-z", tree)).split("\0"))
            if path_set is not None:
                self._check_path_conflicts(batch, known, path_set)
            # 先删新增路径，再取回目标；文件/目录替换后旧的子路径列表可能已失效。
            for p in sorted((p for p in batch if p not in known), key=lambda p: p.count("/"), reverse=True):
                await workspace.git(self.ws, "rm", "-q", "-r", "-f", "--cached", "--ignore-unmatch", "--", f":(literal){p}")
                self._remove_path(p)
            for p in (p for p in batch if p in known):
                parts = self.ws.joinpath(p).relative_to(self.ws).parts
                for i in range(1, len(parts)):
                    parent = self.ws.joinpath(*parts[:i])
                    try:
                        mode = parent.lstat().st_mode
                    except FileNotFoundError:
                        break
                    if not stat.S_ISDIR(mode):
                        self._remove_path(str(parent.relative_to(self.ws)))
                        break
                self._remove_path(p)
                await workspace.git(self.ws, "checkout", tree, "--", f":(literal){p}")
            done += [p for p in batch if p not in done]
        remaining = [p for p in await workspace.changed_files(self.ws, tree) if path_set is None or p in path_set]
        if remaining:
            raise Unrecoverable(f"工作区恢复 {RESTORE_ROUNDS} 轮后仍有残余：{'、'.join(remaining[:5])}")
        await self._prune_empty_dirs(None if path_set is None else {os.path.dirname(p) for p in done})
        return done

    def _disk_path(self, name):
        """只认工作区内的实际路径；不沿祖先符号链接碰外部文件。"""
        path = self.ws / name
        for parent in reversed(path.relative_to(self.ws).parents):
            if str(parent) == ".":
                continue
            try:
                if not stat.S_ISDIR((self.ws / parent).lstat().st_mode):
                    return None
            except FileNotFoundError:
                return None
        return path

    def _remove_path(self, name):
        path = self._disk_path(name)
        if path is None:
            return
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return
        if stat.S_ISDIR(mode):
            shutil.rmtree(path)
        else:
            path.unlink()

    async def _prune_empty_dirs(self, under: set | None) -> None:
        """删掉工作区里的空目录（树里不会有空目录）。under=None 查整个工作区；否则只查这些目录及其上级（按路径回滚时
        只收拾被撤回文件留下的空壳，不碰别人的目录）。被忽略的目录（含空的）与 .git 不动。"""
        listed = await workspace.git(self.ws, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
        skip = {p.rstrip("/") for p in listed.split("\0") if p.endswith("/")} | {".git"}
        def skipped(rel: str) -> bool:
            return any(rel == x or rel.startswith(x + "/") for x in skip)
        if under is None:
            dirs = []
            for top, names, _ in os.walk(self.ws):
                rel = os.path.relpath(top, self.ws)
                names[:] = [n for n in names if not skipped(n if rel == "." else f"{rel}/{n}")]
                if rel != ".":
                    dirs.append(rel)
        else:
            dirs = set()
            for x in under:
                while x:
                    dirs.add(x)
                    x = os.path.dirname(x)
            dirs = [d for d in dirs if not skipped(d)]
        for rel in sorted(dirs, key=lambda d: d.count("/"), reverse=True):
            try:
                path = self._disk_path(rel)
                if path is not None:
                    path.rmdir()
            except OSError:
                pass   # 不空、不存在或不是目录

    async def _rule(self, req, slot: str, branch: str, rnd: int, output: dict, usage=None, invalidated=False) -> None:
        await self.emit(E.rule_evaluated(run_id=self.run_id, ts=self.clock(), round=rnd, branch=branch,
                                         after_seq=self.state.last_seq, slot=slot, key=req.key, output=output,
                                         usage=usage, invalidated=invalidated))

    async def _user_program(self, req: driver.ProgramRequest, branch: str, rnd: int) -> dict:
        """用户程序也核对边界；写树先回滚，失败或越界的判定作废且不可恢复。"""
        prog, stdin = thaw(req.program), thaw(req.stdin)
        parts = req.key.strip("/").split("/")
        slot = ("restart_from" if parts[2:3] == ["from"] else "restart") if parts[1] == "restart" else parts[1]
        if "node_file" in prog:
            params = {"node_file": str((self.loop_dir / prog["node_file"]).resolve()), "args": prog.get("args", {})}
            nd: dict = {"kind": "program"}
        else:
            params = {k: prog[k] for k in ("argv", "cwd", "args", "env") if k in prog}
            nd = {"kind": "program", "timeout_seconds": prog["timeout_seconds"]}
        _, definition = await self._program_def("program", params)
        env, _ = self._env(list(params.get("env", [])) + list((definition or {}).get("env", [])))
        ctx = nodes.NodeContext(loop=self.loop, node_id="iteration_program", node_def=nd, attempt=1, params=params,
                                inputs=stdin, vars=thaw(self.state.run["vars"]), input_digest=digest([req.key, prog, stdin]),
                                workspace=self.ws, run_dir=self.store.dir,
                                node_dir=self.store.dir / "programs" / f"{slot}.{rnd}.{self.state.last_seq}", env=env)
        bad = await self._precheck(ctx, params, definition)
        if bad:
            await self._rule(req, slot, branch, rnd, {"error": "boundary_violation", "message": f"跑前被边界拒绝：{bad}"}, invalidated=True)
            raise Unrecoverable(f"用户程序 {req.key} 跑前被边界拒绝：{bad}")
        result, _ = await nodes.run(ctx)
        rec = result.get("workspace") or {}
        touched = rec.get("tree_before") != rec.get("tree_after")
        if touched:  # 先回滚，再记账；若中断，恢复会先核对磁盘与候选树
            await self._restore(rec["tree_before"])
        if result["status"] == "ok":
            output = result["output"]
            try:
                driver._check_result(req.key, slot, output)
            except driver.RuleError as e:
                result = {**result, "status": "failed", "error": {"kind": "invalid_output", "message": str(e)}}
        if result["status"] != "ok":
            output = {"error": result["error"]["kind"], "message": result["error"]["message"]}
        await self._rule(req, slot, branch, rnd, output, result.get("usage"), invalidated=touched or result["status"] != "ok")
        if touched:
            raise Unrecoverable(f"用户程序 {req.key} 改了工作区（{len(rec.get('changed_files') or [])} 个文件），结果作废")
        if result["status"] != "ok":
            raise Unrecoverable(f"用户程序 {req.key} 失败：{output['error']} {output['message']}")
        return output
