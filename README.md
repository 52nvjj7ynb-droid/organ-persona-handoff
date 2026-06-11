# organ-persona-handoff

A **pure** inter-persona handoff-gate decider, extracted from the discovery-engine
service `app/services/persona_handoff.py::check_handoff_allowed`.

## What it decides

Stream 28 Phase 2 lets a persona's `spawn_task` carry a `chain` sub-object that
delegates work to another persona (creating a `LocalCronWorkItem` for the
target). This organ is the guardrail that runs **before** that work item is
created. A handoff is **allowed** iff:

1. the source persona has `handoff_enabled=True`, AND
2. when a `correlation_id` is present, the chain depth has not reached the
   per-persona `max_handoff_depth` (default `2`), AND
3. when the target is a dev-tier (code-writing) persona, the chain carries
   `operator_approved=True`.

Otherwise it returns `allowed=False` with the failing `reason`
(`handoff_disabled`, `max_handoff_depth_exceeded`, or
`dev_handoff_requires_approval`).

## Pure organ vs. spine

The source module composes the pure gate with two **fail-open IO reads**:

| Source helper                         | Becomes a `state` fact the spine supplies |
|---------------------------------------|-------------------------------------------|
| `compute_chain_depth(correlation_id)` | `chain_depth` (int)                       |
| `_is_dev_tier_persona(name, tenant)`  | `target_is_dev_tier` (bool)               |

The organ never touches the database — it is *handed* those facts. The spine
(`_enqueue_spawned_tasks` in `app/routes/api_v1.py`) performs the reads and the
effect (create the work item, or refuse it).

## Contract

`decide(state, context=None) -> {output, rationale, self_metric}`

### `state` (inputs)

| key                  | type            | required | meaning                              |
|----------------------|-----------------|----------|--------------------------------------|
| `persona_config`     | object \| null  | yes      | source persona's config JSON         |
| `correlation_id`     | string          | no       | chain id; `""`/absent ⇒ skip depth   |
| `chain_depth`        | integer         | no       | pre-counted hops (default `0`)       |
| `target_is_dev_tier` | boolean         | no       | does the target need a dev worker?   |
| `chain`              | object \| null  | no       | the spawn_task `chain` sub-object     |

### `output` (outputs)

| key       | type    | meaning                          |
|-----------|---------|----------------------------------|
| `allowed` | boolean | may the handoff proceed?         |
| `reason`  | string  | one of the reason strings above  |

Fail-safe: malformed/empty `state` returns `allowed=False`,
`reason="malformed_state"` at `confidence=0.5` — an un-evaluable handoff is
conservatively blocked, never confidently allowed.

The machine-readable port declaration lives in [`ports.json`](ports.json); the
type vocabulary in [`types.json`](types.json) is a **vendored** copy of the
orchestrator connection standard (the canonical
`Data-Flow-Advisory/orchestrator@feat/drift-gate/types.json` is unreachable at
authoring time). `check_ports.py` asserts ports.json parses, every declared
type is in the vocabulary, and `decide()` reads/writes exactly the declared
names.

## Run

```bash
python -m pytest test_organ.py -v          # unit tests
python3 check_ports.py                      # connection-standard ports check
echo '{"state": {"persona_config": {"handoff_enabled": true}, "correlation_id": "", "target_is_dev_tier": false}}' | python3 organ.py
```
