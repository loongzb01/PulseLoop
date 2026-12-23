"""Verify three independent proposals and write the sole worktree change."""
import json
from pathlib import Path
import sys

inputs = json.load(sys.stdin)["inputs"]
assert inputs == {f"{name}_proposal": {"proposal": f"proposal-{name}-verified"}
                  for name in ("claude", "codex", "opencode")}
Path("accepted.json").write_text(json.dumps(inputs), encoding="utf-8")
print(json.dumps({"verified": sorted(inputs)}))
