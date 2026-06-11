"""Tests for the persona_handoff organ.

Pins the pure decision core re-extracted from discovery-engine
``app/services/persona_handoff.py::check_handoff_allowed``. Run with:

    python -m pytest test_organ.py -v
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from organ import decide

HERE = Path(__file__).parent


# --------------------------------------------------------------------------- #
# Output contract                                                             #
# --------------------------------------------------------------------------- #

def _assert_envelope(result):
    assert isinstance(result, dict)
    for key in ("output", "rationale", "self_metric"):
        assert key in result, f"missing {key!r}"
    out = result["output"]
    assert isinstance(out, dict), "output must be an object"
    assert set(out.keys()) == {"allowed", "reason"}, out.keys()
    assert isinstance(out["allowed"], bool)
    assert isinstance(out["reason"], str) and out["reason"]
    assert isinstance(result["rationale"], str) and result["rationale"]
    sm = result["self_metric"]
    assert isinstance(sm, dict) and "confidence" in sm
    c = sm["confidence"]
    assert isinstance(c, (int, float)) and 0.0 <= c <= 1.0


def test_envelope_shape_on_allowed():
    _assert_envelope(decide({
        "persona_config": {"handoff_enabled": True},
        "correlation_id": "",
        "target_is_dev_tier": False,
    }))


def test_envelope_shape_on_every_branch():
    for state in (
        {},
        {"persona_config": {"handoff_enabled": True}},
        {"persona_config": {"handoff_enabled": True, "max_handoff_depth": 2},
         "correlation_id": "x", "chain_depth": 5},
        {"persona_config": {"handoff_enabled": True}, "target_is_dev_tier": True},
    ):
        _assert_envelope(decide(state))


# --------------------------------------------------------------------------- #
# 1. handoff_disabled                                                         #
# --------------------------------------------------------------------------- #

def test_absent_config_blocks_disabled():
    r = decide({"persona_config": None})
    assert r["output"] == {"allowed": False, "reason": "handoff_disabled"}


def test_empty_config_blocks_disabled():
    r = decide({"persona_config": {}})
    assert r["output"]["allowed"] is False
    assert r["output"]["reason"] == "handoff_disabled"


def test_enabled_false_blocks_disabled():
    r = decide({"persona_config": {"handoff_enabled": False}})
    assert r["output"]["reason"] == "handoff_disabled"


def test_non_dict_config_blocks_disabled():
    # A string config is coerced to {} → disabled (matches source's
    # `cfg = persona.persona_config_json or {}` defensive handling).
    r = decide({"persona_config": "not-a-dict"})
    assert r["output"]["reason"] == "handoff_disabled"


# --------------------------------------------------------------------------- #
# 2. max_handoff_depth_exceeded                                               #
# --------------------------------------------------------------------------- #

def test_depth_at_ceiling_blocks():
    r = decide({
        "persona_config": {"handoff_enabled": True, "max_handoff_depth": 2},
        "correlation_id": "c1",
        "chain_depth": 2,
    })
    assert r["output"] == {"allowed": False, "reason": "max_handoff_depth_exceeded"}


def test_depth_over_ceiling_blocks():
    r = decide({
        "persona_config": {"handoff_enabled": True, "max_handoff_depth": 2},
        "correlation_id": "c1",
        "chain_depth": 9,
    })
    assert r["output"]["reason"] == "max_handoff_depth_exceeded"


def test_depth_below_ceiling_allows():
    r = decide({
        "persona_config": {"handoff_enabled": True, "max_handoff_depth": 2},
        "correlation_id": "c1",
        "chain_depth": 1,
    })
    assert r["output"]["allowed"] is True
    assert r["output"]["reason"] == "allowed"


def test_default_max_depth_is_two():
    # No max_handoff_depth in config → default 2. depth 2 → blocked.
    r = decide({
        "persona_config": {"handoff_enabled": True},
        "correlation_id": "c1",
        "chain_depth": 2,
    })
    assert r["output"]["reason"] == "max_handoff_depth_exceeded"


def test_empty_correlation_id_skips_depth_check():
    # No correlation_id → depth check skipped even with a huge chain_depth.
    r = decide({
        "persona_config": {"handoff_enabled": True, "max_handoff_depth": 2},
        "correlation_id": "",
        "chain_depth": 99,
    })
    assert r["output"]["allowed"] is True


def test_missing_correlation_id_skips_depth_check():
    r = decide({
        "persona_config": {"handoff_enabled": True},
        "chain_depth": 99,
    })
    assert r["output"]["allowed"] is True


def test_missing_chain_depth_defaults_zero():
    r = decide({
        "persona_config": {"handoff_enabled": True},
        "correlation_id": "c1",
    })
    assert r["output"]["allowed"] is True


def test_non_numeric_chain_depth_defaults_zero():
    r = decide({
        "persona_config": {"handoff_enabled": True},
        "correlation_id": "c1",
        "chain_depth": "garbage",
    })
    assert r["output"]["allowed"] is True


# --------------------------------------------------------------------------- #
# 3. dev_handoff_requires_approval                                            #
# --------------------------------------------------------------------------- #

def test_dev_tier_without_approval_blocks():
    r = decide({
        "persona_config": {"handoff_enabled": True},
        "target_is_dev_tier": True,
        "chain": {"operator_approved": False},
    })
    assert r["output"] == {"allowed": False, "reason": "dev_handoff_requires_approval"}


def test_dev_tier_no_chain_blocks():
    r = decide({
        "persona_config": {"handoff_enabled": True},
        "target_is_dev_tier": True,
    })
    assert r["output"]["reason"] == "dev_handoff_requires_approval"


def test_dev_tier_truthy_non_true_approval_blocks():
    # `is True` strictness: a truthy non-True value (1, "yes") does NOT approve.
    for truthy in (1, "yes", "true"):
        r = decide({
            "persona_config": {"handoff_enabled": True},
            "target_is_dev_tier": True,
            "chain": {"operator_approved": truthy},
        })
        assert r["output"]["reason"] == "dev_handoff_requires_approval", truthy


def test_dev_tier_with_approval_allows():
    r = decide({
        "persona_config": {"handoff_enabled": True},
        "target_is_dev_tier": True,
        "chain": {"operator_approved": True},
    })
    assert r["output"]["allowed"] is True
    assert r["output"]["reason"] == "allowed"


def test_non_dev_tier_ignores_chain_approval():
    # Non-dev target → approval irrelevant, handoff allowed.
    r = decide({
        "persona_config": {"handoff_enabled": True},
        "target_is_dev_tier": False,
        "chain": {"operator_approved": False},
    })
    assert r["output"]["allowed"] is True


# --------------------------------------------------------------------------- #
# Ordering: disabled beats depth beats dev-tier                               #
# --------------------------------------------------------------------------- #

def test_disabled_precedes_depth_and_dev():
    r = decide({
        "persona_config": {"handoff_enabled": False, "max_handoff_depth": 1},
        "correlation_id": "c1",
        "chain_depth": 99,
        "target_is_dev_tier": True,
    })
    assert r["output"]["reason"] == "handoff_disabled"


def test_depth_precedes_dev():
    r = decide({
        "persona_config": {"handoff_enabled": True, "max_handoff_depth": 1},
        "correlation_id": "c1",
        "chain_depth": 5,
        "target_is_dev_tier": True,
    })
    assert r["output"]["reason"] == "max_handoff_depth_exceeded"


# --------------------------------------------------------------------------- #
# Fail-safe + determinism                                                     #
# --------------------------------------------------------------------------- #

def test_malformed_state_blocks_conservatively():
    r = decide(None)
    assert r["output"]["allowed"] is False
    assert r["output"]["reason"] == "malformed_state"
    assert r["self_metric"]["confidence"] == 0.5


def test_malformed_state_list():
    assert decide([1, 2, 3])["output"]["allowed"] is False


def test_determinism():
    s = {
        "persona_config": {"handoff_enabled": True, "max_handoff_depth": 3},
        "correlation_id": "c1",
        "chain_depth": 1,
        "target_is_dev_tier": True,
        "chain": {"operator_approved": True},
    }
    assert decide(dict(s)) == decide(dict(s))


def test_context_is_optional():
    assert decide({"persona_config": {"handoff_enabled": True}}) == \
        decide({"persona_config": {"handoff_enabled": True}}, None)


# --------------------------------------------------------------------------- #
# CLI entrypoint + samples                                                    #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("sample", sorted((HERE / "samples").glob("*.json")))
def test_samples_run_through_cli(sample):
    out = subprocess.run(
        [sys.executable, str(HERE / "organ.py")],
        env={"ORGAN_INPUT": str(sample), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout)
    assert set(result["output"].keys()) == {"allowed", "reason"}


def test_sample_expected_verdicts():
    expected = {
        "allowed_simple_handoff.json": (True, "allowed"),
        "blocked_handoff_disabled.json": (False, "handoff_disabled"),
        "blocked_depth_exceeded.json": (False, "max_handoff_depth_exceeded"),
        "blocked_dev_needs_approval.json": (False, "dev_handoff_requires_approval"),
        "allowed_dev_approved.json": (True, "allowed"),
    }
    for name, (allowed, reason) in expected.items():
        payload = json.loads((HERE / "samples" / name).read_text())
        out = decide(payload["state"], payload.get("context"))["output"]
        assert out == {"allowed": allowed, "reason": reason}, name
