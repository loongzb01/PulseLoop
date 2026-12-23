"""契约校验：out_agent 可选 remote_ref 的合法与非法形状。"""
import copy

import pytest

from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract

SHA1 = "1" * 40
SHA2 = "2" * 40
DIGEST = "sha256:" + "a" * 64


def _base_agent_result():
    return {
        "schema": "pulseloop.result/2",
        "node": "implement",
        "kind": "agent",
        "attempt": 1,
        "status": "ok",
        "started_at": "2026-12-17T00:00:00+00:00",
        "finished_at": "2026-12-17T00:01:00+00:00",
        "input_digest": DIGEST,
        "output_digest": DIGEST,
        "call": {
            "provider": "agy-cloud",
            "model": "gemini-4-neon-xhigh",
            "temperature": None,
            "prompt_digest": DIGEST,
        },
        "workspace": {
            "tree_before": SHA1,
            "tree_after": SHA1,
            "changed_files": [],
        },
        "output": {
            "summary": "done",
            "changed_files": [],
            "session_id": "conv-1",
        },
    }


def test_out_agent_remote_ref_optional_and_valid():
    r = _base_agent_result()
    assert types.validate("result", r) == []

    r["output"]["remote_ref"] = {
        "origin": "https://github.com/org/repo.git",
        "branch": "pl-cloud/run-1",
        "base_sha": SHA1,
        "commit_sha": SHA2,
    }
    assert types.validate("result", r) == []


def test_out_agent_remote_ref_rejects_bad_sha_or_extra_key():
    bad_sha = copy.deepcopy(_base_agent_result())
    bad_sha["output"]["remote_ref"] = {"branch": "pl-cloud/run-1", "base_sha": "short", "commit_sha": SHA2}
    assert types.validate("result", bad_sha) != []

    extra_key = copy.deepcopy(_base_agent_result())
    extra_key["output"]["remote_ref"] = {
        "branch": "pl-cloud/run-1",
        "base_sha": SHA1,
        "commit_sha": SHA2,
        "unknown": 1,
    }
    assert types.validate("result", extra_key) != []
