#!/usr/bin/env python3
"""persona_handoff organ — a pure inter-persona handoff-gate decider.

Implements the organ contract (orchestrator CONTRACT.md): reads
``{state, context}`` JSON on stdin (or the file named by ``$ORGAN_INPUT``),
writes ``{output, rationale, self_metric}`` JSON on stdout. Pure: no network,
no DB, no side effects, deterministic. Fails safe to the **conservative**
verdict — "block the handoff" — on malformed/empty state.

WHY THIS ORGAN EXISTS
---------------------
Stream 28 Phase 2 introduced inter-persona handoffs: a persona's ``spawn_task``
can carry a ``chain`` sub-object that delegates work to another persona,
creating a ``LocalCronWorkItem`` for the target. Left unguarded, those chains
can run away — autonomous code-writing handoffs without sign-off, infinite
Research ↔ DataArchitect ping-pong, or handoffs from personas the operator
never enabled for delegation. ``app/services/persona_handoff.py`` exists in
discovery-engine to enforce three guardrails before any cross-persona
``LocalCronWorkItem`` is created:

  1. a per-persona enable/disable kill switch,
  2. a chain-depth ceiling, and
  3. a dev-tier approval gate (handoffs to code-writing personas need an
     explicit ``operator_approved`` flag on the chain).

This organ is the **pure decision core** re-extracted from that module's
``check_handoff_allowed()``. The original composes a pure gate with two
fail-open IO reads — ``compute_chain_depth()`` (counts rows by correlation_id)
and ``_is_dev_tier_persona()`` (resolves the target persona + its worker tier).
Per the contract, the organ is *handed* those two IO facts in ``state`` as
``chain_depth`` (int) and ``target_is_dev_tier`` (bool) — it never queries the
database. The spine (``_enqueue_spawned_tasks`` in ``app/routes/api_v1.py``)
performs the reads and the effect (create the work item vs refuse).

DECISION
--------
A handoff from the source persona to the target is **allowed** iff ALL hold:

1. The source persona has ``handoff_enabled=True`` in its config, AND
2. If a ``correlation_id`` is present, the chain depth has not reached the
   per-persona ``max_handoff_depth`` (default 2), AND
3. If the target is a dev-tier (code-writing) persona, the chain carries
   ``operator_approved=True``.

Any check failing → ``allowed=False`` with the failing ``reason``. Reason
strings are byte-faithful to the source:

  * ``"handoff_disabled"``               — config ``handoff_enabled`` falsey.
  * ``"max_handoff_depth_exceeded"``     — depth ≥ ``max_handoff_depth``.
  * ``"dev_handoff_requires_approval"``  — dev-tier target, chain not approved.
  * ``"allowed"``                        — the handoff may proceed.

STATE SCHEMA
------------
    {
      "persona_config":     dict | None,   # source persona's config JSON
      "correlation_id":     str,           # chain correlation id ("" = no chain)
      "chain_depth":        int,           # pre-counted hops (spine-supplied)
      "target_is_dev_tier": bool,          # target needs a dev worker?
      "chain":              dict | None     # the spawn_task 'chain' sub-object
    }

OUTPUT
------
    {
      "output": {
        "allowed": bool,                   # may the handoff proceed?
        "reason":  str                     # one of the reason strings above
      },
      "rationale": str,                     # human-readable, derivable from state
      "self_metric": {"confidence": float, ...}
    }
"""
from __future__ import annotations

import json
import os
import sys

# Default chain-depth ceiling, faithful to
# ``persona_handoff.check_handoff_allowed`` (``cfg.get("max_handoff_depth", 2)``).
_DEFAULT_MAX_HANDOFF_DEPTH = 2


def _coerce_int(value, default: int) -> int:
    """Best-effort int coercion. Returns *default* on anything non-numeric
    (None, str that isn't an int, etc.) so a malformed spine-supplied depth
    never crashes the gate. Bools are rejected (``True``/``False`` are ints in
    Python but never a meaningful depth)."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def decide(state: dict, context: dict | None = None) -> dict:
    """Decide whether an inter-persona handoff may proceed.

    See the module docstring for the state schema and decision logic. Pure,
    deterministic, fail-safe: malformed/empty state yields the conservative
    "block the handoff" verdict (``allowed=False``) at reduced confidence —
    never a confident-wrong "allow", because an un-evaluable handoff must not
    autonomously create cross-persona work.
    """
    context = context or {}

    # Fail-safe: a non-dict state cannot prove a handoff is safe. The
    # conservative verdict is "block" — refusing an un-evaluable handoff is
    # always recoverable; allowing one can spawn unreviewed work.
    if not isinstance(state, dict):
        return {
            "output": {"allowed": False, "reason": "malformed_state"},
            "rationale": "Malformed state (not an object); conservatively block handoff.",
            "self_metric": {"confidence": 0.5, "checks_evaluated": 0},
        }

    persona_config = state.get("persona_config")
    correlation_id = state.get("correlation_id")
    chain = state.get("chain")
    cfg = persona_config if isinstance(persona_config, dict) else {}

    # 1. Per-persona kill switch — absent/falsey config blocks (default False),
    #    faithful to ``cfg.get("handoff_enabled", False)``.
    if not cfg.get("handoff_enabled", False):
        return {
            "output": {"allowed": False, "reason": "handoff_disabled"},
            "rationale": (
                "Source persona does not have handoff_enabled=True; "
                "block handoff."
            ),
            "self_metric": {"confidence": 1.0, "checks_evaluated": 1},
        }

    # 2. Depth ceiling — only consulted when a correlation_id is present
    #    (truthy), faithful to ``if correlation_id:`` in the source.
    max_depth = _coerce_int(cfg.get("max_handoff_depth", _DEFAULT_MAX_HANDOFF_DEPTH),
                            _DEFAULT_MAX_HANDOFF_DEPTH)
    if correlation_id:
        depth = _coerce_int(state.get("chain_depth", 0), 0)
        if depth >= max_depth:
            return {
                "output": {"allowed": False, "reason": "max_handoff_depth_exceeded"},
                "rationale": (
                    f"Chain depth {depth} has reached max_handoff_depth "
                    f"{max_depth}; block handoff."
                ),
                "self_metric": {"confidence": 1.0, "checks_evaluated": 2},
            }

    # 3. Dev-tier gate — handoffs to code-writing personas require an explicit
    #    operator_approved flag on the chain. ``is True`` strictness is faithful
    #    to the source (a truthy non-True value does NOT approve).
    target_is_dev_tier = bool(state.get("target_is_dev_tier", False))
    if target_is_dev_tier:
        approved = isinstance(chain, dict) and chain.get("operator_approved") is True
        if not approved:
            return {
                "output": {"allowed": False, "reason": "dev_handoff_requires_approval"},
                "rationale": (
                    "Target is a dev-tier persona but the chain is not "
                    "operator_approved; block handoff."
                ),
                "self_metric": {"confidence": 1.0, "checks_evaluated": 3},
            }

    # All checks passed — the handoff may proceed.
    return {
        "output": {"allowed": True, "reason": "allowed"},
        "rationale": (
            "Handoff enabled, within depth ceiling, and (if dev-tier) "
            "operator-approved; allow handoff."
        ),
        "self_metric": {"confidence": 1.0, "checks_evaluated": 3},
    }


def _load_input() -> dict:
    path = os.environ.get("ORGAN_INPUT")
    raw = open(path).read() if path else sys.stdin.read()
    return json.loads(raw)


def main() -> int:
    try:
        payload = _load_input()
        state = payload.get("state")
        if not isinstance(state, dict):
            raise ValueError("input must contain a 'state' object")
        context = payload.get("context") or {}
    except Exception as e:  # malformed input == the organ itself failed
        print(json.dumps({"error": f"invalid input: {e}"}), file=sys.stderr)
        return 1
    print(json.dumps(decide(state, context), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
