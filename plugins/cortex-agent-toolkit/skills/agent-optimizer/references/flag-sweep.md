# Flag Sweep — Multi-Agent Flag Comparison Evaluation

> Procedural reference for the `agent-optimizer` skill, loaded by the router in `SKILL.md`. Not independently invokable.

## Purpose

Compare multiple Cortex Agent variants side-by-side using the same eval dataset.
Typical use case: comparing model variants (Claude vs OpenAI, heavy vs fast) and
conditional feature flags across agent clones to measure impact on correctness and latency.

This sub-skill can be invoked standalone OR as part of the feedback loop with
the optimize workflow (see "Re-validation After Instruction Changes" below).

## Prerequisites

- An eval dataset table with INPUT_QUERY (VARCHAR) and GROUND_TRUTH (VARIANT) columns
- Two or more agent variants deployed in the **same schema** as the eval table
- `snow` CLI installed with a named connection
- Role with: `SNOWFLAKE.CORTEX_USER`, `EXECUTE TASK ON ACCOUNT`, `USAGE`/`CREATE DATASET ON SCHEMA`

## Critical Constraint: Schema Co-location

The eval system's task DAG resolves agent names relative to the task's schema,
ignoring the fully-qualified name you provide. This means:

**Agents and the eval dataset table MUST be in the same Snowflake schema.**

If agents are in `DB.SCHEMA_A` and the eval table is in `DB.SCHEMA_B`, the
COMPUTE_METRICS tasks will fail with "Cortex Agent does not exist."

## Workflow

### Step 1: Define the Sweep Matrix

Ask the user (or read from a config) which flags to compare. Default matrix:

**Default sweep: Model comparison (always applicable)**

> Pick concrete model names from the Valid Model Names table in `reference/agent_spec_syntax.md` before building variant specs.

| Variant Suffix | Spec change | Description |
|---|---|---|
| `_MODEL_A` | `models.orchestration: claude-sonnet-4-6` | Baseline — balanced tier |
| `_MODEL_B` | `models.orchestration: openai-gpt-5.2` | Cross-family comparison — OpenAI heavy tier |
| `_MODEL_C` | `models.orchestration: claude-haiku-4-5` | Latency-optimized — fast tier |

**Conditional sweep: Flags (only if applicable to agent)**

| Variant Suffix | When to use | Flags |
|---|---|---|
| `_VQR` | Agent has VQRs defined in semantic views | `EnableVQRFastPath: true` vs baseline |
| `_CHART` | Agent has `data_to_chart` tool | `EnableUnrestrictedChartTool: true` vs baseline |
| `_BUDGET_HIGH` | Latency is a concern | `orchestration.budget.seconds` increased |

For a first sweep, always run the model comparison (3 variants). Add conditional flag variants only if the agent uses the relevant features. Skip flag variants if the feature isn't configured on the agent.

The user can select a subset or define custom variants.

**STOP GATE (INTERACTIVE):** Confirm the variant matrix with the user before proceeding. **AUTONOMOUS:** run the model comparison (3 variants) — the matrix's own stated default for a first sweep — and log the selection.

### Step 2: Deploy Agent Variants

For each row in the matrix, create (or verify) an agent in the target schema.

> **Rollback gate (INTERACTIVE):** Ask the user: "Want me to create a rollback clone first so we can undo this?" then execute on confirmation. **AUTONOMOUS:** create the rollback clone (the safer default for mutating DDL) and execute — no wait.

```sql
CREATE AGENT <DATABASE>.<SCHEMA>.<AGENT_NAME>_{SUFFIX}
FROM SPECIFICATION $$
<modified_spec_json>
$$;
```

If instruction text contains a literal `$$`, use a different dollar-quote tag, such as `$spec$ ... $spec$`.
Name convention: `{BASE_AGENT}_{VARIANT_SUFFIX}` (e.g., MY_AGENT_BASE, MY_AGENT_AGENTIC).

**STOP GATE (INTERACTIVE):** Show the deploy SQL for each variant and ask for confirmation. **AUTONOMOUS:** already covered by the rollback gate above — execute without a second wait.

### Step 3: Prepare Eval Dataset

Ensure the eval table exists in the same schema as the agents:
```sql
USE DATABASE <DATABASE>;
USE SCHEMA <SCHEMA>;
SELECT COUNT(*) FROM <EVAL_TABLE>;
```

Validate GROUND_TRUTH column format:
```sql
SELECT INPUT_QUERY,
       GROUND_TRUTH:ground_truth_output::STRING IS NOT NULL AS has_gt
FROM <EVAL_TABLE>
WHERE NOT has_gt;
-- Should return 0 rows
```

If ground truth validation fails, **HARD STOP** — list affected rows and require fixes.

<!-- agent-ground-truth-check -->
Then run the ground-truth check's pre branch (`../../agent-ground-truth-check/SKILL.md`): triage, ask
`GT-CHECK-PRE-ASK` once for the sweep, and `pre --mode <chosen> --views <EVAL_VIEW list>`.
`<EVAL_VIEW>` (DEV and TEST) must select from `<EVAL_TABLE>_RESOLVED`, never the source table, so
every variant is scored against the same current answers. Fire all variants within one epoch: if a
re-resolve reports `epoch_changed`, re-run every variant rather than mixing epochs.
<!-- /agent-ground-truth-check -->

### Step 4: Generate YAML Configs + Upload to Stage

Create a stage for configs:
```sql
CREATE STAGE IF NOT EXISTS <DATABASE>.<SCHEMA>.FLAG_SWEEP_CONFIGS
  ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE');
```

Load `references/eval-setup.md` for the YAML template. For each combination of:
- **Variant:** each selected variant
- **Split:** DEV, TEST
- **Run slot:** r1 through r`<RUNS_PER_SPLIT>`

Generate a YAML file: `config_{variant}_{split}_r{N}.yaml`

Substitutions per file:
- `table_name` → `<DATABASE>.<SCHEMA>.<EVAL_VIEW>` (DEV or TEST view)
- `dataset_name` → `<AGENT_NAME>_{variant}_{split}_ds_r{N}` (unique per slot)
- `agent_name` → `<DATABASE>.<SCHEMA>.<AGENT_NAME>_{SUFFIX}`
- `description` → `"Flag sweep: {VARIANT} variant, {SPLIT} split, run {N}"`

Upload each to the stage:
```sql
PUT 'file:///tmp/config_{variant}_{split}_r{N}.yaml'
    @<DATABASE>.<SCHEMA>.FLAG_SWEEP_CONFIGS/
    AUTO_COMPRESS=FALSE OVERWRITE=TRUE;
```

Verify:
```sql
LIST @<DATABASE>.<SCHEMA>.FLAG_SWEEP_CONFIGS/;
```

**STOP GATE (INTERACTIVE):** Show config summary (variants x splits x runs = total files). **AUTONOMOUS:** log the summary, fire evals — compute cost, not a judgment call.

### Step 5: Launch Evals

Fire all runs simultaneously via `snow` CLI (bypasses CoCo SQL timeout):

```bash
snow sql -c <CONNECTION> -q "
    USE DATABASE <DATABASE>;
    USE SCHEMA <SCHEMA>;
    CALL EXECUTE_AI_EVALUATION(
        'START',
        OBJECT_CONSTRUCT('run_name', '<RUN_PREFIX>_{variant}_{split}_r{N}'),
        '@<DATABASE>.<SCHEMA>.FLAG_SWEEP_CONFIGS/config_{variant}_{split}_r{N}.yaml'
    );
"
```

Fire all calls in rapid succession. Each returns immediately (async).

### Step 6: Poll for Completion

Poll every 60 seconds using `GET_AI_EVALUATION_DATA`:

```sql
SELECT COUNT(*) AS COMPLETED_METRICS
FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
    '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>_{SUFFIX}', 'CORTEX AGENT',
    '<RUN_PREFIX>_{variant}_{split}_r{N}'
))
WHERE METRIC_NAME IS NOT NULL;
```

Metric rows indicate progress only. Follow `../../agent-evaluation/references/completion-contract.md`: require terminal COMPLETED and validated question/metric coverage for each variant before comparison.

Alternative — use STATUS check:
```sql
CALL EXECUTE_AI_EVALUATION(
    'STATUS',
    OBJECT_CONSTRUCT('run_name', '<RUN_PREFIX>_{variant}_{split}_r{N}'),
    '@<DATABASE>.<SCHEMA>.FLAG_SWEEP_CONFIGS/config_{variant}_{split}_r{N}.yaml'
);
```

Handle "Dataset version already exists" per `references/eval-setup.md` lock troubleshooting.

Report progress:
```
Eval Runs: {COMPLETED}/{TOTAL} complete
  MODEL_A_DEV:  r1 done  r2 done  r3 done
  MODEL_A_TEST: r1 done  r2 running  r3 done
  ...
```

### Step 7: Extract Results + Populate Question Manifest

**7a: Create manifest table (if not exists)**

Load `references/question-manifest.md` for the DDL. Create the table:
```sql
CREATE TABLE IF NOT EXISTS <DATABASE>.<SCHEMA>.<AGENT_NAME>_QUESTION_MANIFEST (...);
-- Full DDL in references/question-manifest.md
```

**7b: INSERT per-question scores into manifest and cross-agent history**

For each variant x split x run, INSERT results using the pattern from `references/question-manifest.md`:
```sql
INSERT INTO <DATABASE>.<SCHEMA>.<AGENT_NAME>_QUESTION_MANIFEST
    (INPUT_ID, INPUT_TEXT, METRIC_NAME, SCORE, SOURCE, OPTIMIZER_TYPE, RUN_ID,
     RUN_LABEL, VARIANT, ITERATION, AGENT_FQN, DURATION_MS, LLM_CALL_COUNT, ERROR)
SELECT INPUT_ID, INPUT, METRIC_NAME, EVAL_AGG_SCORE,
    'flag_sweep',
    'FLAG_SWEEP',
    NULL,  -- flag sweeps are standalone; no OPT_RUNS entry
    '<RUN_PREFIX>_{variant}_{split}_r{N}',
    '<VARIANT>',
    NULL,
    '<DATABASE>.<SCHEMA>.<AGENT_NAME>_{SUFFIX}',
    DURATION_MS, LLM_CALL_COUNT, ERROR
FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
    '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>_{SUFFIX}', 'CORTEX AGENT',
    '<RUN_PREFIX>_{variant}_{split}_r{N}'
))
WHERE METRIC_NAME IS NOT NULL;
```

Also insert into cross-agent history if `opt_history_fqn` is set in `metadata.yaml`
(load INSERT pattern from `../../../references/pattern-mining.md`):
```sql
INSERT INTO <META_DB>.<META_SCHEMA>.OPT_QUESTION_HISTORY
    (agent_fqn, sv_fqn, optimizer_type, run_id, generation, operator,
     input_id, input_text, metric_name, score, delta_vs_baseline,
     source, run_label, test_category)
SELECT
    '<DATABASE>.<SCHEMA>.<AGENT_NAME>', '<SV_FQN>', 'FLAG_SWEEP', NULL,
    NULL, NULL,
    INPUT_ID, INPUT, METRIC_NAME, EVAL_AGG_SCORE,
    NULL,  -- no baseline_score for flag sweep
    'flag_sweep', '<RUN_PREFIX>_{variant}_{split}_r{N}', TEST_CATEGORY
FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
    '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>_{SUFFIX}', 'CORTEX AGENT',
    '<RUN_PREFIX>_{variant}_{split}_r{N}'
))
WHERE METRIC_NAME IS NOT NULL;
```

**7c: Aggregate scores per variant per metric**

For each variant x split, compute mean +/- stddev across all runs:

```sql
SELECT METRIC_NAME,
       ROUND(AVG(EVAL_AGG_SCORE) * 100, 1) AS MEAN_PCT,
       ROUND(STDDEV(EVAL_AGG_SCORE) * 100, 1) AS STDDEV_PCT,
       COUNT(*) AS N
FROM (
    SELECT * FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
        '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>_{SUFFIX}', 'CORTEX AGENT',
        '<RUN_PREFIX>_{variant}_{split}_r1'
    ))
    UNION ALL
    SELECT * FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
        '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>_{SUFFIX}', 'CORTEX AGENT',
        '<RUN_PREFIX>_{variant}_{split}_r2'
    ))
    -- ... repeat through r<RUNS_PER_SPLIT>
)
WHERE METRIC_NAME IS NOT NULL
GROUP BY METRIC_NAME;
```

**Per-question divergence analysis:**

<!-- agent-ground-truth-check -->
Before attributing any failure to a flag, run `post` once over every variant's sweep runs
(`../../agent-ground-truth-check`). Each variant is its own agent, so name it with `AGENT=RUN`:

```bash
uv run python scripts/gt_check.py post --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
  --run-name <AGENT_NAME>_{SUFFIX}=<RUN_PREFIX>_{variant}_{split}_r1 \
  [... one --run-name per variant and run] --report-file /tmp/gt_check_post.json
```

Compare `scores.adjusted` (per run label) across variants: the same rows sit out for every
variant. A row post marks `GT_WRONG` fails equally for every variant and must not shape the
comparison.
<!-- /agent-ground-truth-check -->

Find questions where variants diverge significantly on TEST correctness.
For each variant, get per-question scores from `GET_AI_EVALUATION_DATA` (column `INPUT` for question text,
`EVAL_AGG_SCORE` for score, `METRIC_NAME` to filter). Identify questions where
MAX(score) - MIN(score) > 0.3 across variants.

Present the top 10 most-divergent questions with per-variant scores.

### Step 8: Report and Recommend

Present a summary table:

| Variant | answer_correctness DEV | answer_correctness TEST | logical_consistency DEV | logical_consistency TEST |
|---|---|---|---|---|
| {VARIANT_1} | X% +/- S% | X% +/- S% | X% +/- S% | X% +/- S% |
| {VARIANT_2} | X% +/- S% | X% +/- S% | X% +/- S% | X% +/- S% |
| {VARIANT_N} | X% +/- S% | X% +/- S% | X% +/- S% | X% +/- S% |

Bold the **winner per metric** (highest TEST mean).

Scoring logic:
1. **Primary:** Highest `answer_correctness` on TEST (mean across runs)
2. **Tiebreaker 1:** Highest `logical_consistency` on TEST
3. **Tiebreaker 2:** Lowest stddev (most consistent)

**STOP GATE (INTERACTIVE):** Ask the user which variant to promote (or none).

**AUTONOMOUS:** promote the Step 4/scoring-logic recommended winner above (primary +
tiebreakers already produce a deterministic pick) unless the margin over the original
is negligible, in which case promote none and log "no clear winner — kept original."

If promoting:
1. Apply winning flags to the original agent
2. Drop the variant agents
3. Record the winning flags and scores in `flag_sweep_baseline.json` (if it exists)
4. Clean up stage configs

## Re-validation After Instruction Changes

This sub-skill supports a feedback loop with the optimize workflow:

**When to re-validate:** After every 3 accepted optimization iterations (or on user request),
the optimize workflow should trigger a flag re-validation to confirm the current flag choice
still holds under the updated instructions.

**Re-validation flow:**
1. The optimize workflow calls this sub-skill with `mode=REVALIDATE`
2. Skip Steps 1-3 (variants and dataset already exist from initial sweep)
3. Generate fresh YAML configs pointing at the current (instruction-modified) variant agents
4. Run Steps 5-8 as normal
5. Compare new scores to the **initial sweep baseline** (stored in `flag_sweep_baseline.json`)
6. If the winner changes:
   - **HARD STOP** — present the shift to the user
   - Apply new winning variant config (model or flags) to the original agent
   - Resume optimization with the new variant config
7. If the winner holds: log confirmation and continue optimization

**Detecting flag/instruction interaction:**
- If a metric drops >10% from the initial sweep baseline on the current winner, flag it even if the winner doesn't change — the instructions may be degrading the flag config's strengths.
- If stddev increases significantly (>2x initial), the instructions may be introducing inconsistency.

## Key Learnings from Flag Sweep Testing

- As of April 2026, EnableAgenticAnalyst is now the default — model comparison (Claude vs OpenAI, heavy vs fast) is the primary sweep axis
- Multi-hop questions (spanning 2+ semantic views) show the biggest divergence between variants
- EXECUTE_AI_EVALUATION requires YAML config on a stage — no inline metric specification
- Agent and eval dataset MUST be in the same schema (task DAG resolves names relative to schema)
- GET_AI_EVALUATION_DATA score column is `EVAL_AGG_SCORE` (not `score` or `metric_value`)
- GET_AI_EVALUATION_DATA input column is `INPUT` (not `INPUT_QUERY`)
- Fire all eval runs simultaneously — they're async and independent
- Each run slot needs its own unique `dataset_name` to avoid version lock conflicts
