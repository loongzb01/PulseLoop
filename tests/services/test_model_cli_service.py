"""U7 three independent entries, one real service run and one checker."""
import asyncio
from collections import Counter
from importlib.metadata import entry_points
import json
from pathlib import Path
import shutil

import pytest

from pulseloop.authoring.compile import verify
from pulseloop.interfaces.mcp import PulseLoopMCP
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.backends.claude import ClaudeBackend
from pulseloop.runtime.backends.codex import CodexBackend
from pulseloop.runtime.backends.opencode import OpencodeBackend
from pulseloop.services.run import RunOptions, run
from tests.services.services_helpers import git, read_events

pytestmark = pytest.mark.integration
FIXTURE = Path(__file__).parent / "fixtures" / "model_cli"
BACKENDS = {"claude": ClaudeBackend, "codex": CodexBackend, "opencode": OpencodeBackend}


@pytest.mark.parametrize("first_reply", [None, '{"proposal":', '{"proposal":17}'])
def test_u7_parallel_cli_proposals_and_check(tmp_path, repo, write_loop, monkeypatch, first_reply):
    """Three starters overlap, the isolated prompts and shared program receive the intended data."""
    spec = json.loads((FIXTURE / "design.json").read_text())
    folder = tmp_path / "loops"
    folder.mkdir()
    # Materialize the test manifest only in its temporary catalogue root.
    shutil.copyfile(FIXTURE / "join.yaml", folder / "join.node.yaml")
    shutil.copyfile(FIXTURE / "join_proposals.py", repo / "checks/join_proposals.py")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Install proposal checker")
    base = git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr("pulseloop.runtime.support.entry_points", entry_points)
    monkeypatch.setenv("PULSELOOP_DSH", str(tmp_path / "absent-dsh"))
    monkeypatch.chdir(folder)

    async def create_loop():
        server = PulseLoopMCP()
        checked = await server.execute("design_check", {"draft": spec, "notes": []})
        assert checked["ok"], checked
        confirmed = await server.execute("confirm_spec", {"digest": checked["result"]["digest"]})
        assert confirmed["ok"], confirmed
        for hole in list(server.holes):
            response = await server.execute("fill", {"node": hole["node"], "path": hole["path"],
                                                     "value": hole["prefill"]})
            assert response["ok"], response
        validated = await server.execute("validate", {})
        assert validated["ok"], validated
        return server.loop

    loop = asyncio.run(create_loop())
    assert not verify(spec, loop)
    if first_reply is not None:
        # Exercise retry on a stricter authored loop schema. The unmodified design uses a generic object.
        loop["nodes"]["codex_proposal"]["params"]["output_schema"] = {
            "type": "object", "required": ["proposal"], "properties": {"proposal": {"type": "string"}}}

    first_calls = asyncio.Event()
    calls = Counter()
    prompts = {backend: [] for backend in BACKENDS}

    class Fake:
        def __init__(self, backend):
            self.backend = backend
            self.META = BACKENDS[backend].META

        async def run(self, prompt, cwd, env, *, no_tools, model, session_id=None, **kwargs):
            assert no_tools and session_id is None
            prompts[self.backend].append(prompt)
            calls[self.backend] += 1
            if len(calls) == 3:
                first_calls.set()
            await asyncio.wait_for(first_calls.wait(), 8)
            content = json.dumps({"proposal": f"proposal-{self.backend}-verified"})
            if self.backend == "codex" and calls["codex"] == 1 and first_reply is not None:
                content = first_reply
            return BackendResult("fresh", content, {"total_tokens": 2}, 0, model=model)

    def fake_plugin(group, name):
        assert group == "backends"
        return Fake(name)

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", fake_plugin)
    options = RunOptions(repo=repo, run_root=tmp_path / "runs", run_id="u7", max_parallel=3)
    outcome = asyncio.run(run(write_loop(loop), options))
    assert outcome.status == "success", outcome
    events = read_events(outcome.run_dir)
    nodes = {f"{backend}_proposal" for backend in BACKENDS}
    starts = [e["seq"] for e in events if e["type"] == "node_started" and e["node"] in nodes and e["attempt"] == 1]
    finishes = [e["seq"] for e in events if e["type"] in ("node_finished", "node_failed") and e["node"] in nodes]
    assert len(starts) == 3 and max(starts) < min(finishes)
    for backend, seen in prompts.items():
        for prompt in seen:
            assert all(f"proposal-{other}-verified" not in prompt for other in BACKENDS if other != backend)
    checked = next(e["payload"]["result"] for e in events if e["type"] == "node_finished" and e["node"] == "verify")
    assert checked["output"] == {"verified": sorted(nodes)}
    assert checked["workspace"]["changed_files"] == ["accepted.json"]
    candidate = next(e["payload"]["tree"] for e in events if e["type"] == "round_candidate")
    assert git(repo, "diff", "--name-status", base, candidate) == "A\taccepted.json"
    assert calls == {"claude": 1, "codex": 1 + (first_reply is not None), "opencode": 1}
    retries = [e for e in events if e["type"] == "retry_scheduled"]
    failures = [e for e in events if e["type"] == "node_failed"]
    if first_reply is not None:
        assert len(retries) == len(failures) == 1
        assert retries[0]["node"] == failures[0]["node"] == "codex_proposal"
        assert failures[0]["payload"]["result"]["error"]["kind"] == "invalid_output"
    else:
        assert not retries and not failures
