"""I14: explanation uses min(step timeout, program definition), retaining source."""
import asyncio
from copy import deepcopy
import json
import pytest
from pulseloop.services.explain import explain
from tests.authoring.test_creation_fix4 import LEAF

@pytest.mark.parametrize("program_timeout,step_timeout,source",[(1,5,True),(5,5,False),(10,5,False)])
def test_i14_explain_file_reports_effective_program_timeout(tmp_path,program_timeout,step_timeout,source):
    (tmp_path/"p.node.yaml").write_text(json.dumps({**LEAF,"timeout_seconds":program_timeout}))
    lp={"schema":"pulseloop.loop/2","name":"timeouts","nodes":{"p":{"kind":"program","timeout_seconds":step_timeout,"params":{"node_file":"p.node.yaml"}}},"edges":[]}
    original=deepcopy(lp);path=tmp_path/"loop.json";path.write_text(json.dumps(lp))
    out=asyncio.run(explain(path))
    assert not out.errors
    text="\n".join(out.data["lines"])
    assert f"{min(program_timeout,step_timeout)} 秒" in text
    assert ("来自程序定义" in text) is source
    assert lp==original and json.loads(path.read_text())==original
