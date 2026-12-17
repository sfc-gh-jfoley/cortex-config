# Cortex Agent Optimization — Optimize (One Iteration)

> Procedural reference for the `agent-optimizer` skill, loaded by the router in `SKILL.md`. Not independently invokable.

## Step 1: Read Context

Load project context:
- Read `metadata.yaml` to get all parameters (`<DATABASE>`, `<SCHEMA>`, `<AGENT_NAME>`, `<CONNECTION>`, `<CLI_TOOL>`, `<STAGE_PATH>`, `<DEV_DATASET_NAME>`, `<TEST_DATASET_NAME>`, `<DEV_SPLIT_VALUE>`, `<TEST_SPLIT_VALUE>`, `<EXECUTION_MODE>`, `<WORKSPACE_ROOT>`, `<AGENT_DIR>`, `<RUNS_PER_SPLIT>`).
- Read `optimization_log.md` — understand current scores, previous iterations, what's been tried, and the consecutive-rejection counter.
- Read `DEPLOYMENT_INSTRUCTIONS.md` (if it exists) for project-specific workflow details.
- Ask the user for the iteration name (`<ITER_NAME>`, e.g., `iter7`) or auto-increment from the last iteration in the log.
- **Check for unassigned feedback rows:** If `SELECT COUNT(*) FROM <EVAL_TABLE> WHERE SPLIT IS NULL` returns > 0, inform the user that promoted feedback rows exist but haven't been split-assigned yet. Suggest running `eval-data` Workflow A or C before proceeding, or acknowledge and continue.

**Open Snowflake run record** (load DDL from `../../../references/pattern-mining.md`):

```sql
CREATE TABLE IF NOT EXISTS <DATABASE>.<SCHEMA>.<AGENT_NAME>_OPT_RUNS ( ... );
CREATE TABLE IF NOT EXISTS <DATABASE>.<SCHEMA>.<AGENT_NAME>_OPT_CANDIDATES ( ... );
CREATE TABLE IF NOT EXISTS <DATABASE>.<SCHEMA>.<AGENT_NAME>_QUESTION_MANIFEST ( ... );

INSERT INTO <DATABASE>.<SCHEMA>.<AGENT_NAME>_OPT_RUNS
    (run_id, optimizer_type, agent_fqn, sv_fqn, baseline_score, status, started_at)
VALUES ('<run_id>', 'ITERATIVE', '<DATABASE>.<SCHEMA>.<AGENT_NAME>', '<SV_FQN>',
        <last_accepted_combined_mean>, 'IN_PROGRESS', CURRENT_TIMESTAMP());
```

Store `<run_id>` in session context for the duration of this iteration.

**If resuming an interrupted iteration:** See `references/resume-iteration.md` for checkpoint detection queries and resume workflow.

## Step 2: Pre-flight Validation and DEV Eval

<!-- agent-ground-truth-check -->
### Pre-flight: Ground-Truth Check, pre (agent-ground-truth-check)

**MANDATORY before firing any eval runs.** The initial ground-truth check ran before this loop (setup,
`gt_check_mode` in `metadata.yaml`). Each iteration only refreshes, from `../../agent-ground-truth-check`:

```bash
uv run python scripts/gt_check.py pre --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
  --mode skip --if-stale --views <DATABASE>.<SCHEMA>.AGENT_EVAL_DEV,<DATABASE>.<SCHEMA>.AGENT_EVAL_TEST
# AUTONOMOUS: add --auto-exclude
```

Exclusions from the initial check carry forward.

- `BLOCKED`: stop (`GT-CHECK-BLOCKER`). `ROW_FAILURES` (only a dynamic row that stopped resolving can
  cause it in skip mode): INTERACTIVE stops (`GT-CHECK-ROW-FAIL`); AUTONOMOUS uses `--auto-exclude`.
- `resolve.status: FRESH`: answers unchanged, so this iteration is comparable with the last one.
- `resolve.epoch_changed: true` (`GT-CHECK-EPOCH-CHANGE`): a dynamic answer, the eval table or the
  exclusion set moved. Previous scores were judged against other answers. Run a fresh DEV baseline (as
  in RESUME_AFTER_SV_CHANGE Step 4) before accepting or rejecting this iteration, and log both epochs.
- If `resolve.source_changed` is true (rows edited or promoted mid-loop), skip mode didn't validate
  them: re-ask `GT-CHECK-PRE-ASK` (AUTONOMOUS: `pre --mode standard --auto-exclude`) before
  continuing.
<!-- /agent-ground-truth-check -->

### Pre-flight: Ground Truth Completeness

**MANDATORY before firing any eval runs.** Run the GT completeness check from `references/eval-data.md` Workflow E against the DEV view:

```sql
SELECT 
    COUNT(*) AS TOTAL_QUESTIONS,
    COUNT_IF(GROUND_TRUTH IS NULL 
             OR TRY_PARSE_JSON(GROUND_TRUTH):ground_truth_output::STRING IS NULL
             OR LEN(TRIM(TRY_PARSE_JSON(GROUND_TRUTH):ground_truth_output::STRING)) = 0) AS MISSING_GT
FROM <DATABASE>.<SCHEMA>.AGENT_EVAL_DEV;
```

- If `MISSING_GT = 0`: proceed to fire eval runs.
- If `MISSING_GT > 0`: **HARD STOP**. List the questions with `references/eval-data.md` Workflow E Step 2 query. Do NOT fire eval runs — missing GT scores 0 and silently corrupts all metrics.

### Quick Iterate Mode (Optional)

If the question manifest exists and the previous iteration has scores, offer this mode when the user asks to "iterate quickly" or "run only failing questions". It replaces the full eval with a filtered subset to save ~70% of eval time when only a few questions are failing.

**Step QI-1** — Query failing questions from the last iteration:

```sql
SELECT INPUT_TEXT, MIN(SCORE) AS MIN_SCORE
FROM <DATABASE>.<SCHEMA>.<AGENT_NAME>_QUESTION_MANIFEST
WHERE SOURCE = 'optimize_dev'
  AND ITERATION = '<LAST_ITER>'
  AND METRIC_NAME = 'answer_correctness'
GROUP BY INPUT_TEXT
HAVING MIN_SCORE < 0.9;
```

If 0 rows: all questions passed — no quick iterate needed.

**Step QI-2** — Create a temporary filtered view:

```sql
CREATE OR REPLACE TEMPORARY VIEW <DATABASE>.<SCHEMA>.AGENT_EVAL_DEV_FAILING AS
SELECT * FROM <DATABASE>.<SCHEMA>.AGENT_EVAL_DEV
WHERE INPUT_QUERY IN (<comma-separated failing question strings from QI-1>);
```

**Step QI-3** — Fire eval runs against the filtered view only (same slot configs, same run naming convention, pointed at the filtered view).

**Mandatory gates — do not skip:**
- Before accepting any iteration as final, **always run the full DEV set** once.
- **Always force full set when SV changes** (not just agent instruction changes). SV changes affect all questions; instruction changes are lower regression risk.

> ⚠️ Quick iterate used. Run full eval before accepting this iteration as accepted.

---

### Fire DEV Eval Runs

Fire all `<RUNS_PER_SPLIT>` DEV runs simultaneously — each uses its own slot config:
```sql
-- Fire all simultaneously (do not wait between calls)
CALL EXECUTE_AI_EVALUATION(
  'START',
  OBJECT_CONSTRUCT('run_name', '<ITER_NAME>_dev_r1'),
  '<STAGE_PATH>/eval_config_dev_r1.yaml'
);
-- Repeat immediately for r2 through r<RUNS_PER_SPLIT>, using eval_config_dev_r2.yaml etc.
```

Then poll all runs in parallel using `references/eval-polling.md` until every slot reaches terminal COMPLETED and passes the canonical question/metric coverage check. Do not aggregate partial scores.

If "Dataset version already exists" error occurs on a slot:
- Wait 2-3 minutes and retry that slot.
- If persists 5+ min with no eval running on that slot, clear its stale lock:
  ```sql
  ALTER DATASET <DATABASE>.<SCHEMA>.<DEV_DATASET_NAME>_r<N>
  DROP VERSION 'SYSTEM_AI_OBS_CORTEX_AGENT_DATASET_VERSION_DO_NOT_DELETE';
  ```
- Other slots are unaffected — only clear the failing slot.
- **NEVER drop the dataset itself** — only the version lock.

## Step 3: Analyze DEV Failures

Query aggregate results across all `<RUNS_PER_SPLIT>` DEV runs. Build a UNION ALL query with one SELECT block per run (`<ITER_NAME>_dev_r1` through `<ITER_NAME>_dev_r<RUNS_PER_SPLIT>`):
```sql
SELECT METRIC_NAME,
       ROUND(AVG(EVAL_AGG_SCORE) * 100, 1) AS MEAN_SCORE_PCT,
       ROUND(STDDEV(EVAL_AGG_SCORE) * 100, 1) AS STDDEV_PCT,
       COUNT(*) AS N
FROM (
  SELECT * FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
    '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>', 'CORTEX AGENT', '<ITER_NAME>_dev_r1'
  ))
  UNION ALL
  SELECT * FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
    '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>', 'CORTEX AGENT', '<ITER_NAME>_dev_r2'
  ))
  -- ... add one UNION ALL block per run through r<RUNS_PER_SPLIT>
)
WHERE METRIC_NAME IS NOT NULL
GROUP BY METRIC_NAME;
```

<!-- agent-ground-truth-check -->
### Step 3 (post): Ground-Truth Check, post

Before analyzing any failure, run `post` over all DEV runs of this iteration
(`../../agent-ground-truth-check`). Pass every run so post can distinguish consistent from
intermittent failures:

```bash
uv run python scripts/gt_check.py post --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
  --run-name <ITER_NAME>_dev_r1 --run-name <ITER_NAME>_dev_r2 \
  [... through --run-name <ITER_NAME>_dev_r<RUNS_PER_SPLIT>] \
  [--auto-exclude] --report-file post_<ITER_NAME>_dev.json
```

Gate `GT-CHECK-POST-ASK`: INTERACTIVE asks once at the start of the first iteration and
reuses the answer for subsequent iterations. AUTONOMOUS: always run post.

- `decision: CLEAN` — no failing row's ground truth is wrong; proceed (Steps 3a–4 still use only
  `agent_wrong_test_ids`).
- `decision: GT_ISSUES` (`GT-CHECK-REPAIR`): INTERACTIVE repairs through
  `GT-INDEPENDENT-EVIDENCE` then `GT-FINAL-APPROVAL` (or `--exclude`) before analyzing.
  AUTONOMOUS: `--auto-exclude`, continue, list excluded rows in the final report.
  `--auto-exclude` changes the dataset epoch (`GT-CHECK-EPOCH-CHANGE`); take a fresh DEV
  baseline before the next accept/reject comparison (see the epoch-change baseline in Step 2).
- `decision: BLOCKED` (`GT-CHECK-BLOCKER`): stop.

Steps 3a, 3b, 3c, and 4.1 operate only on `agent_wrong_test_ids` from the post report.
`GT_WRONG` rows go to the final report's repair list, not into failure analysis.
<!-- /agent-ground-truth-check -->

### Step 3a: Correctness Comparison View

For the first DEV run (`<ITER_NAME>_dev_r1`), run the Correctness Comparison View from `references/eval-setup.md` to categorize each question. This separates real failures from format noise:

- **`BOTH_AGREE_WRONG` + `LENIENT_BUILTIN`** → Real failures. These drive instruction changes in Step 4-5.
- **`FALSE_NEGATIVE`** → Agent was actually correct. Do NOT try to fix these — instead consider updating the ground truth to be less prescriptive. Post's `JUDGE_FALSE_NEGATIVE` class covers the same case from the data side (agent and ground truth agree with the data, judge scored low); 3a's judge comparison stays as a second signal.
- **`BOTH_AGREE_CORRECT`** → No action needed.

Use the `verdict_reason` explanation from `factual_correctness_verdict` to understand exactly what was wrong or missing. This explanation is more actionable than the raw `answer_correctness` score for guiding instruction edits.

### Step 3b: Per-Question Failure Analysis

For per-question failure analysis, query individual question scores across all `<RUNS_PER_SPLIT>` runs. Filter to questions where the `factual_correctness_verdict` score is `0` (use this as the primary failure signal, not `answer_correctness < 1.0`).

Distinguish failure confidence:
- **High-confidence failures**: `factual_correctness_verdict = 0` in all `<RUNS_PER_SPLIT>` runs — these drive instruction changes.
- **Noise candidates**: Failed in only 1 of `<RUNS_PER_SPLIT>` runs — generally should not drive changes unless a clear pattern emerges across multiple questions. Post's `consistency` field (`consistent` / `intermittent`, with `failed_runs` / `runs`) maps directly to this high-confidence vs. noise distinction.
- **False negatives**: `factual_correctness_verdict = 1` but `answer_correctness < 1.0` — the agent was correct. Flag these for ground truth review but do NOT fix the agent.

**CRITICAL: Only analyze DEV failures. Do NOT examine TEST results at this stage.**

### Step 3c: Populate Question Manifest

INSERT DEV results per run using the pattern from `references/question-manifest.md` with `SOURCE='optimize_dev'`, `ITERATION='<ITER_NAME>'`, `VARIANT=NULL`. **Mandatory — create the table first if it does not exist.**

Also insert into the shared cross-agent history if `opt_history_fqn` is set in `metadata.yaml` (load INSERT pattern from `../../../references/pattern-mining.md`):

```sql
INSERT INTO <META_DB>.<META_SCHEMA>.OPT_QUESTION_HISTORY
    (agent_fqn, sv_fqn, optimizer_type, run_id, generation, operator,
     input_id, input_text, metric_name, score, delta_vs_baseline,
     source, run_label, test_category)
SELECT '<DATABASE>.<SCHEMA>.<AGENT_NAME>', '<SV_FQN>', 'ITERATIVE', '<run_id>',
    NULL, '<primary_operator_applied>',
    INPUT_ID, INPUT, METRIC_NAME, EVAL_AGG_SCORE,
    EVAL_AGG_SCORE - <baseline_score>,
    'iterative_dev', '<ITER_NAME>_dev_r<RUN>', TEST_CATEGORY
FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
    '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>', 'CORTEX AGENT', '<run_name>'))
WHERE METRIC_NAME IS NOT NULL;
```

## Step 4: Classify Failures

### Step 4.0: Transfer Opportunity Check

Before classifying, query the manifest for failing questions that passed under a different flag config:

```sql
SELECT INPUT_TEXT, VARIANT AS passing_variant, SCORE
FROM <AGENT_NAME>_QUESTION_MANIFEST
WHERE SOURCE = 'flag_sweep' AND METRIC_NAME = 'answer_correctness' AND SCORE >= 0.8
  AND INPUT_ID IN (<failing INPUT_IDs from Step 3>);
```

If results exist, present them as context: the flag config may handle these questions differently. This informs classification but is not a gate. If no manifest exists, skip.

### Step 4.1: Classification Tree

Classify each high-confidence failure using this ordered decision tree. Evaluate conditions top-to-bottom; the first match is the classification.

<!-- agent-ground-truth-check -->
0. **Ground-truth filter:** Only rows in `agent_wrong_test_ids` from the Step 3 post report
   enter this tree.
   - `GT_WRONG` → ground-truth repair, not an instruction fix.
   - `JUDGE_FALSE_NEGATIVE` → judge or format issue, not an agent fix.
   - Route `semantic_view` rows to Step 4.2 (SV escape valve) before instruction changes.
   - `UNVERIFIED`, `DRIFTED`, `UNSCORED` → cannot drive instruction changes; expert review or
     rerun.
<!-- /agent-ground-truth-check -->

1. **Routing Check:**
   
   **If `ground_truth_invocations` is provided (not NULL):**
   - Compare actual tool sequence to ground truth
   - If the first tool called differs from ground truth → **Routing error**
     - Fix: Add keyword triggers or negative routing rules to `orchestration_instructions.md`
   - If tools match → proceed to Step 2
   
   **If `ground_truth_invocations` is NULL:**
   - Ground truth does not specify expected tool sequence
   - Skip routing verification
   - Proceed directly to Step 2

2. **Check if any tool call returned an error/exception.** If yes → **Tool error.** Fix: add retry logic to `orchestration_instructions.md` ("retry up to 2x on transient errors before reporting failure").

3. **Compare answer structure to ground truth output.** If the facts are correct but the format/structure doesn't match → **Formatting error.** Fix: add explicit format templates to `response_instructions.md`.

4. **Compare answer content to ground truth output.** If facts are wrong, missing, or incomplete despite correct tool calls → **Content error.** Fix: add domain-specific rules or corrected examples to `response_instructions.md`.

4b. **SV data quality / schema gap**

   Trigger: `tool_selection_accuracy` is high (right tool called) but `tool_execution_accuracy`
   is low, OR Content errors cluster on the same TEST_CATEGORY across 2+ iterations.

   Before editing instructions, run the SV diagnostic:
   ```bash
   cortex analyst query "<failing_question>" --view=<SEMANTIC_VIEW_FQN>
   ```

   | SV result | Classification | Fix |
   |---|---|---|
   | Empty result or error | SV gap — SV doesn't have this data | Route to `sv-ddl` — add missing metrics/dimensions/tables |
   | Returns data but wrong/partial | SV quality issue — ambiguous descriptions or incorrect metric definitions | Route to `sv-iterative-optimizer` |
   | Returns correct data | Not an SV problem — this IS a Content error (category 4) | Proceed to Step 5 |

   **If routing to sv-toolkit: pause the optimization loop.** SV must be fixed and redeployed before instruction changes have effect. After SV fix, resume at Step 2 (re-run DEV eval baseline) — do not continue from the current iteration's scores.

4c. **Non-deterministic SQL**

   Trigger: Tool is called correctly, SQL executes without error, but the same question
   produces different answers across the `<RUNS_PER_SPLIT>` eval runs (high score variance
   on a single question). The agent isn't wrong — it's inconsistent.

   This is SQL generation variance, not an instruction problem. Instruction edits will not fix it.

   Fix: Route to `vqr-generator` with the affected questions as seeds. VQRs lock in the
   correct SQL for known patterns, bypassing generation variance entirely.

   Present to user:
   > "Questions [list] are generating valid but variable SQL across runs. This is non-determinism
   > in SQL generation, not a fixable instruction problem. Recommend adding Verified Query
   > Representations (VQRs) for these patterns — the agent will use the pre-verified SQL
   > directly instead of generating new SQL each time."

5. **Re-read the current instructions that should govern this behavior.** If the instructions can reasonably be interpreted to produce the agent's (wrong) behavior → **Instruction ambiguity.** Fix: rewrite the ambiguous rule with a concrete example showing expected behavior.

6. **Check the optimization log for this failure pattern.** If the same failure has persisted across 2+ prior iterations despite targeted fixes → **Model behavior limit.** Fix: consider architectural changes (tool guardrails, workflow restructuring) or document as a known limitation.

For questions that failed in only 1 of `<RUNS_PER_SPLIT>` runs: classify as **Intermittent** — noise that should not drive instruction changes unless a clear cross-question pattern emerges.

### Step 4.2: SV Escape Valve (check before escalating to GEPA)

If this is the **2nd consecutive rejection** and the same question cluster (3+ questions)
is classified as Content errors or SV gap across both rejected iterations:

Run `cortex analyst query` on those specific questions if not already done in 4b above.

Present the fork — do NOT route to GEPA until the user chooses:

```
Same questions have failed across 2 optimization iterations:
  [list the questions]

Before escalating to evolutionary optimization (GEPA), confirm these
questions are actually fixable at the instruction level.

SV diagnostic result: [PASS / FAIL / PARTIAL]

Options:
  (A) Fix the semantic view first → sv-ddl or sv-iterative-optimizer
      Then resume optimization — do not run GEPA on an SV problem
  (B) Add VQRs for the consistent patterns → vqr-generator
  (C) Remove these questions from the eval set (out of agent scope)
  (D) Confirmed SV is fine — escalate to GEPA
```

GEPA searches the instruction space. If the root cause is the SV, GEPA will exhaust
its budget finding no improvement. This gate prevents that.

**⚠️ STOP (INTERACTIVE mode):** Present failure analysis with classifications and proposed instruction changes to the user. In AUTONOMOUS mode: proceed if all failures have a single unambiguous classification; stop and ask if any failure has multiple plausible classifications or if the proposed change touches 3+ files.

**Optional: Deep-dive debugging**

For complex failures requiring detailed trace analysis, first discover whether `debug-single-query-for-cortex-agent` exists in the installed skill catalog and read its current instructions. This dependency was not present in the locally inspected bundled skills; do not claim it is available or duplicate it automatically.

If unavailable, offer a bounded read-only fallback: inspect one operator-selected request using the existing feedback analyzer observability queries and load-tester span interpretation, with explicit event/time scope and at most 100 events. Verify the current trace schema before constructing queries. Report tool inputs/results, span errors/timing, and synthesis discrepancies with evidence; unknown version stays unknown. Redacted or missing events are a limitation, not permission to grant privileges. No replay, dataset insertion, or production mutation without separate authorization.

Example handoff: "I've identified 3 routing failures. Would you like me to deep-dive into request_id X using the debug skill?"

## Step 5: Edit Instructions

Before making changes, verify a snapshot of the current `agent/*.md` state exists in `snapshots/` (either `baseline/` or the last accepted iteration). If not, create one now.

Modify the relevant `agent/*.md` files based on the failure analysis. Follow optimization patterns (load `references/optimization-patterns.md`):
- **Prefer examples over verbose procedural rules**
- **Fix buggy examples** — agents faithfully reproduce them
- **Small, targeted changes** — one pattern per iteration
- **Add "WRONG" examples** — showing what NOT to do is effective
- **Don't over-strengthen rules** that failed 2+ iterations — diminishing returns

**⚠️ STOP (INTERACTIVE mode):** Present the proposed instruction changes (diff) and get approval before building. In AUTONOMOUS mode: proceed.

**Viewing changes:**
If `show_diff.py` exists in scripts/:
```bash
python scripts/show_diff.py --from snapshots/<last_iteration>/ --to agent/
```
Otherwise, manually review changed files in `agent/` directory.

## Step 6: Build and Deploy

> **Rollback gate (once per session):** At the start of the first iteration, ask: "Want me to create a rollback clone first so we can undo optimization changes?" Execute on confirmation. This clone covers all subsequent ALTER AGENT calls in this optimization session — the prompt will not repeat each iteration to avoid prompt fatigue.

```bash
python <WORKSPACE_ROOT>/scripts/build_agent_spec.py
<CLI_TOOL> sql --connection <CONNECTION> --filename <WORKSPACE_ROOT>/<AGENT_DIR>/deploy.sql
```

Verify deployment:
```sql
DESCRIBE AGENT <AGENT_FQN>;
```

## Step 7: Re-run DEV Eval

Fire all `<RUNS_PER_SPLIT>` DEV runs simultaneously using the same slot configs as Step 2, with post-edit run names (e.g., `<ITER_NAME>_dev_post_r1` through `<ITER_NAME>_dev_post_r<RUNS_PER_SPLIT>`). Poll all in parallel until every slot reports completion.

Apply the paired t-test to check for regression vs the previous accepted iteration's DEV means (same formula as `references/review.md` Step 2, using DEV per-run means). If t < the critical value for `<RUNS_PER_SPLIT>` on any metric, the edit likely degraded performance — return to Step 5 and adjust. Otherwise proceed to TEST.

## Step 8: Run TEST Eval (only if DEV is satisfactory)

### Pre-flight: TEST Ground Truth Completeness

Run the same GT completeness check against the TEST view before firing TEST runs:
```sql
SELECT COUNT(*) AS TOTAL, 
       COUNT_IF(GROUND_TRUTH IS NULL 
                OR TRY_PARSE_JSON(GROUND_TRUTH):ground_truth_output::STRING IS NULL
                OR LEN(TRIM(TRY_PARSE_JSON(GROUND_TRUTH):ground_truth_output::STRING)) = 0) AS MISSING_GT
FROM <DATABASE>.<SCHEMA>.AGENT_EVAL_TEST;
```
If `MISSING_GT > 0`: **HARD STOP** — same as Step 2 pre-flight.

<!-- agent-ground-truth-check -->
Re-run the Step 2 `agent-ground-truth-check` `pre` (`--mode skip --if-stale`) before the TEST runs. If
the epoch changed since the DEV runs, re-run DEV on the new epoch first: an accept/reject decision
needs DEV and TEST judged against the same answers.
<!-- /agent-ground-truth-check -->

### Fire TEST Eval Runs

Fire all `<RUNS_PER_SPLIT>` TEST runs simultaneously — each uses its own slot config:
```sql
-- Fire all simultaneously (do not wait between calls)
CALL EXECUTE_AI_EVALUATION(
  'START',
  OBJECT_CONSTRUCT('run_name', '<ITER_NAME>_test_r1'),
  '<STAGE_PATH>/eval_config_test_r1.yaml'
);
-- Repeat immediately for r2 through r<RUNS_PER_SPLIT>, using eval_config_test_r2.yaml etc.
```

Poll all runs in parallel using the parallel polling pattern from `references/eval-polling.md` until every slot reports completion.

<!-- agent-ground-truth-check -->
Once all TEST runs complete, run `post` once over the baseline's TEST runs and this
iteration's, so both sides of the accept/reject comparison leave out the same rows
(`../../agent-ground-truth-check`):

```bash
uv run python scripts/gt_check.py post --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
  --run-name <BASELINE_ITER>_test_r1 [...] --run-name <ITER_NAME>_test_r1 \
  [... through <ITER_NAME>_test_r<RUNS_PER_SPLIT>] --report-file post_<ITER_NAME>_test.json
```

Use `scores.<run>.adjusted` (without rows whose ground truth is wrong or whose data drifted;
unscored records count in neither) for the accept/reject comparison in `references/review.md`.
Report both `raw` and `adjusted` scores.
TEST post findings are for scoring only — do not use them to drive instruction changes
(the "only analyze DEV failures" rule stands).
<!-- /agent-ground-truth-check -->

Handle dataset version lock errors per-slot per `references/eval-setup.md` lock troubleshooting.

### Step 8b: Populate Question Manifest (TEST)

INSERT TEST results per run using the pattern from `references/question-manifest.md` with `SOURCE='optimize_test'`, `ITERATION='<ITER_NAME>'`, `VARIANT=NULL`. **Mandatory — create the table first if it does not exist.**

Also insert into `OPT_QUESTION_HISTORY` with `source='iterative_test'` (same pattern as Step 3c with `source='iterative_test'`).

**Log the iteration as a candidate record:**

```sql
INSERT INTO <DATABASE>.<SCHEMA>.<AGENT_NAME>_OPT_CANDIDATES
    (candidate_id, run_id, generation, operator, target_file,
     mean_score, delta_vs_baseline, regression_count, accepted)
VALUES ('<ITER_NAME>', '<run_id>', NULL, '<primary_operator>', '<target_file>',
        <combined_mean>, <combined_mean> - <baseline_score>, <regression_count>, FALSE);
-- accepted is updated to TRUE in Step 9 if the iteration is accepted
```

## Step 9: Log Results

Append the iteration to `optimization_log.md` with: run names, changes made, files changed, score table (DEV Mean ± StdDev | TEST Mean ± StdDev | Combined Mean per metric), comparison delta vs previous accepted iteration, and `Decision: PENDING`.

Close the Snowflake run record (updated to ACCEPT or REJECT after `references/review.md` returns):

```sql
-- After ACCEPT:
UPDATE <DATABASE>.<SCHEMA>.<AGENT_NAME>_OPT_RUNS
SET final_score = <combined_mean>, delta = <combined_mean> - baseline_score,
    winner_operator = '<primary_operator>', generations_run = 1,
    status = 'CONVERGED', ended_at = CURRENT_TIMESTAMP()
WHERE run_id = '<run_id>';

UPDATE <DATABASE>.<SCHEMA>.<AGENT_NAME>_OPT_CANDIDATES
SET accepted = TRUE WHERE candidate_id = '<ITER_NAME>' AND run_id = '<run_id>';

-- After REJECT:
UPDATE <DATABASE>.<SCHEMA>.<AGENT_NAME>_OPT_RUNS
SET final_score = <combined_mean>, delta = <combined_mean> - baseline_score,
    generations_run = 1, status = 'BUDGET_EXHAUSTED', ended_at = CURRENT_TIMESTAMP()
WHERE run_id = '<run_id>';
```

Continue to `references/review.md` for the accept/reject decision.

## Step 10: Flag Re-validation Check (after review accepts)

**This step runs ONLY after `references/review.md` returns an ACCEPT decision.**

Check if a flag sweep baseline exists:
```bash
ls <WORKSPACE_ROOT>/flag_sweep_baseline.json 2>/dev/null && echo "EXISTS" || echo "NONE"
```

**If NONE:** Skip — no flag sweep was done, so no re-validation needed.

**If EXISTS:** Read `flag_sweep_baseline.json` and count accepted iterations since the last flag validation:

1. Parse `revalidation_interval` from the baseline file (default: 3)
2. Count accepted iterations in `optimization_log.md` since `sweep_date` (or last re-validation date)
3. If count >= `revalidation_interval`:

   Present to user:

   > "You've accepted {N} instruction iterations since the last flag validation on {DATE}.
   > Instruction changes can shift which flag config performs best.
   > Want to re-validate the flag choice now?"
   > 1. **Yes — run flag re-validation** (recommended)
   > 2. **Skip for now** — continue optimizing, ask again after next accept
   > 3. **Disable** — never auto-check (remove flag_sweep_baseline.json)

   If **Yes:** Route to `references/flag-sweep.md` with `mode=REVALIDATE`. That workflow will:
   - Re-use the existing variant agents (listed in `variant_agents_kept`)
   - Apply the CURRENT instructions to all variants (rebuild each variant with latest instructions + its flag config)
   - Run fresh evals and compare to the baseline scores
   - If the winner shifts or scores degrade >10%, HARD STOP for user decision
   - Update `flag_sweep_baseline.json` with new scores and reset the iteration counter

   If **Skip:** Increment a `deferred_count` in the baseline file. Ask again after the next accept.

   If **Disable:** Delete `flag_sweep_baseline.json`. No further auto-checks.
