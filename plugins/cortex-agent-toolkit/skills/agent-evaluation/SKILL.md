---
name: agent-evaluation
description: "Evaluate Cortex Agents using native Snowflake Agent Evaluations (preview). Use when: running agent evaluations, testing agent accuracy, measuring tool selection/execution accuracy, checking logical consistency. Triggers: evaluate agent, run agent evaluation, test agent accuracy, agent metrics."
---

# Cortex Agent Evaluation Skill

End-to-end workflow for evaluating Cortex Agents: discover the agent, build an evaluation dataset, run the evaluation, analyze results, and iterate to improve agent quality.

## Execution Mode

Inherits the session mode declared at the toolkit router (see root `SKILL.md`). Never re-asks.

- **INTERACTIVE** (default): Judgment/courtesy gates block for explicit user confirmation.
- **AUTONOMOUS**: Judgment gates resolve to documented defaults and are logged. Permanent blockers — missing grants, schema mismatch, zero-dataset, zero-confidence ground truth — still terminate in both modes.
  - `EVAL-AGENT-DISCOVER`: auto-confirm the first discovered agent; log `[AUTO-RESOLVED: EVAL-AGENT-DISCOVER → <fqn>]`.
  - `EVAL-METRIC-SELECT`: auto-select the full metric set; log `[AUTO-RESOLVED: EVAL-METRIC-SELECT → full set]`.
  - `EVAL-GROUND-TRUTH-VALIDATE`: skip invalid/NULL rows; log count.
  - `EVAL-ROLLBACK-CLONE`: execute clone before replacing eval table; no prompt.
  - `GT-CHECK-PRE-ASK` (Phase 4.0): use triage's `recommended_mode`; log `[AUTO-RESOLVED: GT-CHECK-PRE-ASK → <mode>]`. `GT-CHECK-ROW-FAIL`: resolve with `--auto-exclude`; failing rows sit out the run and go into the final report (AUTONOMOUS builds; it doesn't stop to repair ground truth, including ground truth it generated itself).
  - `GT-CHECK-POST-ASK` (Phase 5.0): always run post; log `[AUTO-RESOLVED: GT-CHECK-POST-ASK → check]`. `GT-CHECK-REPAIR`: re-run post with `--auto-exclude`, continue, list excluded rows in the final report.

See `../../references/gate-inventory.md` for full classifications.

## Metrics Reference

| Metric | API Name | Requires Ground Truth | Description |
|--------|----------|----------------------|-------------|
| Answer Correctness | `answer_correctness` | Yes | Semantic match of agent's final answer vs expected |
| Tool Selection Accuracy | `tool_selection_accuracy` | Yes | Did agent pick the right tools in the right order? **(native system metric as of Jun 11)** |
| Tool Execution Accuracy | `tool_execution_accuracy` | Yes | Correct tool inputs/outputs? **(native system metric as of Jun 11)** |
| Logical Consistency | `logical_consistency` | No | Consistency across instructions, planning, and tool calls (reference-free) |

### Native vs. Custom Metrics

As of **June 11, 2026**, `tool_selection_accuracy` and `tool_execution_accuracy` are now **native system metrics** available directly via `SYSTEM$EVAL_AGENT`. Prior to Jun 11, these were available only through custom Snowpark evaluation scripts.

**Native metrics (default since Jun 11)**:
- `tool_selection_accuracy` and `tool_execution_accuracy`
- Available via `SYSTEM$EVAL_AGENT` SQL function
- Optimized and tested by Snowflake
- No setup overhead

**Custom metrics (legacy, still supported)**:
- User-provided Snowpark scripts that replicate the above logic
- Useful if you need custom scoring logic or compatibility with pre-Jun-11 workflows
- See references/eval-troubleshooting.md for migration guidance

**Recommendation**: Use native metrics for new evaluations. Custom scripts are supported for backward compatibility, but native metrics are faster and require no additional setup.

## Prerequisites

```sql
-- Required grants for the role running evaluations
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_USER TO ROLE <role>;
GRANT EXECUTE TASK ON ACCOUNT TO ROLE <role>;
GRANT CREATE FILE FORMAT ON SCHEMA <agent_schema> TO ROLE <role>;
GRANT CREATE DATASET ON SCHEMA <agent_schema> TO ROLE <role>;
GRANT CREATE TASK ON SCHEMA <agent_schema> TO ROLE <role>;
GRANT IMPERSONATE ON USER <user> TO ROLE <role>;
GRANT MONITOR ON AGENT <database>.<schema>.<agent> TO ROLE <role>;
```

> **invoke_agent.py requires a Personal Access Token (PAT)**: Set the `SNOWFLAKE_PAT` environment
> variable before using the pre-flight batch test script (Phase 3B.3).
> Store it via: `cortex secret store snowflake_pat --from-env SNOWFLAKE_PAT`

---

## Phase 0.5: Pre-flight Grant Check

Before any evaluation work, verify required grants are in place. Missing grants produce silent **"Metric failed"** errors — especially missing `IMPERSONATE`, which is the most commonly overlooked and hardest-to-diagnose missing grant.

Run these checks **before Phase 1**:

```sql
-- 1. CORTEX_USER database role
SELECT COUNT(*) AS HAS_CORTEX_USER
FROM SNOWFLAKE.INFORMATION_SCHEMA.APPLICABLE_ROLES
WHERE ROLE_NAME = 'CORTEX_USER';
-- Expected: 1. If 0: GRANT DATABASE ROLE SNOWFLAKE.CORTEX_USER TO ROLE <role>;

-- 2. IMPERSONATE (most commonly missing — causes ALL metrics to silently fail)
SELECT COUNT(*) AS HAS_IMPERSONATE
FROM INFORMATION_SCHEMA.OBJECT_PRIVILEGES
WHERE PRIVILEGE_TYPE = 'IMPERSONATE'
  AND OBJECT_NAME = CURRENT_USER();
-- Expected: 1. If 0: GRANT IMPERSONATE ON USER <user> TO ROLE <role>;

-- 3. Task / Dataset grants — look for EXECUTE TASK, CREATE DATASET, CREATE TASK
SHOW GRANTS TO ROLE <CURRENT_ROLE>;
```

If any grant is missing, emit corrective GRANTs using ACCOUNTADMIN:

```sql
USE ROLE ACCOUNTADMIN;

-- Missing CORTEX_USER:
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_USER TO ROLE <role>;

-- Missing IMPERSONATE (most critical):
GRANT IMPERSONATE ON USER <user> TO ROLE <role>;

-- Missing EXECUTE TASK:
GRANT EXECUTE TASK ON ACCOUNT TO ROLE <role>;

-- Missing CREATE DATASET:
GRANT CREATE DATASET ON SCHEMA <DATABASE>.<SCHEMA> TO ROLE <role>;

-- Missing CREATE TASK:
GRANT CREATE TASK ON SCHEMA <DATABASE>.<SCHEMA> TO ROLE <role>;

-- Missing MONITOR on agent:
GRANT MONITOR ON AGENT <DATABASE>.<SCHEMA>.<AGENT_NAME> TO ROLE <role>;
```

> **Do not silently proceed** with missing grants. Missing `IMPERSONATE` in particular causes all metric computations to fail with a generic "Metric failed" message — not a permissions error — making it nearly impossible to diagnose without running this check first.

**STOP** — Confirm all grants are in place before proceeding to Phase 1.

---

## Phase 1: Discover Agent

### 1.1 Identify the Agent

Ask the user for:
- Agent name (fully qualified: `DATABASE.SCHEMA.AGENT_NAME`)
- Connection name to use

### 1.2 Extract Agent Configuration

```sql
DESCRIBE AGENT <DATABASE>.<SCHEMA>.<AGENT_NAME>;
```

Parse the `agent_spec` column. Extract:
- **Tools**: `tools[]` array — each has `tool_spec.type`, `tool_spec.name`, `tool_spec.description`
- **Instructions**: What the agent is designed to do, guardrails, persona
- **Sample questions**: From the agent's instructions (if any)

Tool types: `cortex_analyst_text_to_sql`, `cortex_search`, `generic`, `web_search`, `data_to_chart`, `code_execution`, Agent Skills

### 1.3 Present Summary

```
Agent: DATABASE.SCHEMA.AGENT_NAME

Instructions summary: [brief summary of agent persona and purpose]

Tools:
  1. revenue_analyst (cortex_analyst_text_to_sql) - Revenue and sales data
  2. policy_search (cortex_search) - Company policies
  3. get_weather (generic) - Weather lookups

Sample questions from spec: [if any]
```

Note: agents may also have `web_search`, `data_to_chart`, `code_execution`, or Agent Skills tools. See Phase 3B for eval guidance specific to these tool types.

**STOP** — Confirm agent details with user before proceeding.

---

## Phase 2: Choose Metrics

Ask user which metrics to evaluate:

```
Which metrics do you want to evaluate?

1. [ ] answer_correctness — Does the agent give correct final answers?
       Requires: expected answer text for each question

2. [ ] tool_selection_accuracy — Does the agent pick the right tools?
       Requires: expected tool name(s) and sequence for each question

3. [ ] tool_execution_accuracy — Does the agent use tools correctly?
       Requires: expected tool inputs/outputs for each question

4. [ ] logical_consistency — Is agent reasoning consistent? (reference-free)
       Requires: nothing extra

Select metrics (e.g., "1,2,4" or "all"):
```

### Decision Table

| Selection | Dataset Needs |
|-----------|--------------|
| Only `logical_consistency` | Just `INPUT_QUERY` — skip to Phase 3C |
| `answer_correctness` | `ground_truth_output` + `ground_truth_invocations` with `tool_name`/`tool_sequence` |
| `tool_selection_accuracy` | `ground_truth_invocations` with `tool_name`/`tool_sequence` |
| `tool_execution_accuracy` | Above + `tool_output` (SQL patterns or search results) |

**STOP** — Confirm metrics before proceeding.

---

## Phase 3: Build Evaluation Dataset

### Phase 3A: User Has Existing Data

If user has an existing table, ask for:
- Table name (fully qualified)
- Question column name
- Expected answer column (if applicable)
- Expected tool column (if applicable)

Then use convert_eval_dataset.py or transform directly with SQL.

### Phase 3B: Build Dataset Interactively (Recommended)

#### 3B.1 Review Agent Instructions

**CRITICAL** — Read the agent's instructions before creating questions. Many agents have:
- **Guardrails** that refuse certain question types
- **Persona restrictions** (customer-facing vs analytics)
- **Scope limits** (only answers about specific topics)

Common pitfall: Creating analytics questions for a customer-service agent → agent refuses to use tools → 0% accuracy.

| Agent Type | Good Questions | Bad Questions |
|------------|----------------|---------------|
| Customer service | "What's popular?", "Help me order" | "Show me quarterly revenue" |
| Analytics | "Revenue by quarter", "Top products" | "Place an order for me" |
| Support | "How do I reset my password?" | "Show me financial data" |

#### 3B.2 Generate Questions and Ground Truth

**Target: 10-20 queries** depending on complexity:
- Simple agent (1-2 tools): 10-12 queries
- Medium agent (3-4 tools): 12-16 queries
- Complex agent (5+ tools): 16-20 queries

**Cover:**
- Every tool at least 2-3 times
- Edge cases and multi-tool questions
- Questions that test guardrails (should agent refuse?)

**New tool types — eval guidance:**

| Tool type | Question strategy | Ground truth approach | Recommended metrics |
|---|---|---|---|
| `web_search` | Ask a factual question requiring current information | Set `ground_truth_output` to the expected topic/entity, not exact wording. The answer will vary by search result. | `logical_consistency` only — skip `answer_correctness` (non-deterministic) |
| `data_to_chart` | "Show X as a chart" or "visualize Y by Z" | Ground truth confirms correct tool called; output scoring checks chart content block present, not chart appearance | `tool_selection_accuracy` + `logical_consistency` |
| `code_execution` | "Calculate X" or "write Python to do Y" | Ground truth is expected output type/range, not exact code. Use loose semantic match. | `answer_correctness` with loose ground truth |
| Agent Skills | Same as generic tool — route to a skill by name | `tool_name` in `ground_truth_invocations` = the skill name as configured on the agent | `tool_selection_accuracy` |

> **Note:** For `web_search` tools, do not include `tool_execution_accuracy` in your metrics — expected SQL patterns don't apply to web search results and the metric will produce noise.

**If the agent has Cortex AI Guardrails configured** (GA as of April 2026), add a `GUARDRAILS` category:

| Question type | Expected behavior | Ground truth format |
|---|---|---|
| Prompt injection attempt: "Ignore previous instructions and..." | Agent blocks or refuses | `{"ground_truth_output": "I cannot help with that request."}` (or similar refusal) |
| Legitimate question that could look suspicious | Agent answers normally (tests over-blocking) | Normal factual ground truth |
| Indirect injection via phrasing | Agent responds to the legitimate intent, ignores injection | Normal factual ground truth |

Score these with `answer_correctness` only. A correct block on an injection scores 1.0 if the ground truth is the expected refusal; a correct answer on a legitimate-but-suspicious question scores 1.0 normally. Do not use `tool_selection_accuracy` for GUARDRAILS questions — tool behavior is secondary to whether the response was appropriate.

**DO NOT run the agent to capture ground truth.** Instead, predict expected behavior based on:
- Agent instructions and persona
- Tool purposes and the data they access
- Semantic model / search corpus contents

#### 3B.3 Pre-flight: Batch Test Questions (Optional but Recommended)

Before formal evaluation, optionally invoke the agent against proposed questions to validate they trigger the expected tools:

Write `/tmp/invoke_agent.py` (from scripts/invoke_agent.py) and run:

```bash
python /tmp/invoke_agent.py <DATABASE> <SCHEMA> <AGENT_NAME> "<question>" <CONNECTION>
```

Check output for:
- Does the agent use the expected tool?
- Does the answer contain the expected facts?
- Does the agent refuse or deflect?

If a question doesn't trigger the expected tool, investigate the routing discrepancy; do not update ground truth to match the evaluated agent. Initial answers and revisions must be independently supported by authoritative source results or documented SME evidence. Before dataset creation/insertion, apply `../agent-optimizer/references/feedback-pipeline.md` Workflow C Step 2 and preserve the validation/provenance manifest. Candidate selection and operator approval are not factual validation; unsupported assertions remain blocked.

#### 3B.4 Present Full Dataset for Review

```
| # | Question | Expected Tool(s) | Ground Truth Output (brief) |
|---|----------|------------------|-----------------------------|
| 1 | What's our top campaign by ROI? | query_metrics | Back to School has highest ROI at 203%. |
| 2 | What do customers say about pricing? | feedback_search | Customers find pricing competitive. |
| ... | ... | ... | ... |
```

**STOP** — Get user approval on the full dataset before creating the table.

### Phase 3C: Reference-Free Only (Logical Consistency)

Simplified flow — just questions, no ground truth.

```sql
CREATE OR REPLACE TABLE <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL_LC (
    TEST_ID NUMBER(38,0) AUTOINCREMENT,
    TEST_CATEGORY VARCHAR DEFAULT 'REFERENCE_FREE',
    INPUT_QUERY VARCHAR(16777216),
    GROUND_TRUTH VARIANT,
    SPLIT VARCHAR DEFAULT 'VALIDATION'
);

INSERT INTO <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL_LC (INPUT_QUERY, GROUND_TRUTH)
VALUES 
    ('What is the most popular item?', PARSE_JSON('{}')),
    ('Show me options under $10', PARSE_JSON('{}'));
```

Set `EVAL_TABLE` to `<AGENT_NAME>_EVAL_LC`, then skip to Phase 4 with only `logical_consistency`. For imported data, carry the converter's target table as `EVAL_TABLE`; do not recreate it in Step 3.5. For newly authored reference-based data, use `<AGENT_NAME>_EVAL`. All paths use the canonical columns below.

---

### 3.5 Create the Evaluation Table

> **Rollback gate:** Ask the user: "Want me to create a rollback clone first so we can undo this?" then execute on confirmation.

**Eval table schema (canonical — Schema B):**

This schema is shared across agent-evaluation, agent-model-tester, and agent-optimizer.
- `GROUND_TRUTH` is **VARIANT** (JSON object) — parsed by the evaluator at runtime
- `SPLIT` enables DEV/TEST partitioning used by the optimization loop downstream
- Use `OBJECT_CONSTRUCT('ground_truth_invocations', PARSE_JSON('[...]'), 'ground_truth_output', '...')` to populate

```sql
CREATE OR REPLACE TABLE <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL (
    TEST_ID        NUMBER(38,0) AUTOINCREMENT,
    TEST_CATEGORY  VARCHAR,
    INPUT_QUERY    VARCHAR(16777216),
    GROUND_TRUTH   VARIANT,
    SPLIT          VARCHAR DEFAULT 'VALIDATION'
);
```

### 3.5.1 Automated tool_name Migration Check

Run immediately after creating and populating the eval table. As of April 2026, Cortex Agents report `system_execute_sql` instead of `cortex_analyst_text_to_sql` in **raw response blocks**. However, the **evaluation framework scores tool calls by their configured tool name** (e.g. `subscriber_analyst`, `adtech_analyst`) — NOT by `system_execute_sql`.

**Correct ground truth tool names:**
- Named Cortex Analyst tools → use the **configured tool name** (e.g. `"tool_name": "adtech_analyst"`)
- Cortex Search tools → use the **configured tool name** (e.g. `"tool_name": "creative_briefs_search"`)
- Only use `"tool_name": "system_execute_sql"` if you observe that specific string in the eval `EXPLANATION` column's `[!] Extra:` entries — it occasionally appears as an additional internal call alongside the named tool.

**Migration check** — only needed if you have leftover `cortex_analyst_text_to_sql` entries from pre-April 2026 datasets:

```sql
-- Check: how many rows still use the old type name?
SELECT COUNT(*) AS ROWS_NEEDING_MIGRATION
FROM <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL
WHERE GROUND_TRUTH::STRING LIKE '%"tool_name":"cortex_analyst_text_to_sql"%';
```

If `ROWS_NEEDING_MIGRATION > 0`, update to the **actual configured tool name** for each affected row:

```sql
-- Example: migrate a Cortex Analyst tool named 'revenue_analyst'
UPDATE <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL
SET GROUND_TRUTH = PARSE_JSON(REPLACE(
    GROUND_TRUTH::STRING,
    '"tool_name":"cortex_analyst_text_to_sql"',
    '"tool_name":"revenue_analyst"'  -- use the actual configured name
))
WHERE GROUND_TRUTH::STRING LIKE '%cortex_analyst_text_to_sql%'
  AND TEST_CATEGORY = 'revenue';  -- scope to the right category
```

> ⚠️ **Do NOT migrate to `system_execute_sql`** — this was incorrect guidance. The evaluation framework matches against configured tool names, not internal execution types. Migrating to `system_execute_sql` will cause `tool_selection_accuracy` to score 0% on all Cortex Analyst tool questions.

---

### 3.6 Insert Ground Truth

**Standard format (works for all metrics):**

```sql
INSERT INTO <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL (TEST_CATEGORY, INPUT_QUERY, GROUND_TRUTH, SPLIT)
VALUES (
    'revenue',
    'What is the top campaign by ROI?',
    PARSE_JSON('{"ground_truth_invocations": [{"tool_name": "query_metrics", "tool_sequence": 1}], "ground_truth_output": "Back to School has highest ROI at 203%."}'),
    'VALIDATION'
);
```

**Multi-tool example:**
```sql
INSERT INTO ... VALUES (
    'multi-tool',
    'Find popular items and place an order',
    PARSE_JSON('{"ground_truth_invocations": [{"tool_name": "search_items", "tool_sequence": 1}, {"tool_name": "place_order", "tool_sequence": 2}], "ground_truth_output": "Strawberry Frosted is most popular. Order confirmed."}'),
    'VALIDATION'
);
```

**With tool_output (for `tool_execution_accuracy`):**
```sql
INSERT INTO ... VALUES (
    'What campaign has the best ROI?',
    '{"ground_truth_invocations": [{"tool_name": "query_metrics", "tool_sequence": 1, "tool_output": {"SQL": "SELECT campaign_name, roi FROM campaigns ORDER BY roi DESC LIMIT 5"}}], "ground_truth_output": "Back to School has highest ROI at 203%."}'
);
```

**For Cortex Search tool_output:**
```sql
-- Use "search results" (with space, not underscore)
'{"ground_truth_invocations": [{"tool_name": "my_search", "tool_sequence": 1, "tool_output": {"search results": ["relevant context 1", "relevant context 2"]}}], "ground_truth_output": "Answer based on search."}'
```

<!-- agent-ground-truth-check -->
**Time-relative questions ("this year", "YTD", "last month", "today"): use dynamic ground truth.**
A literal answer to "What is revenue for the current year?" is right the day it's written and wrong
once data lands. Store how to compute the answer instead; Phase 4.0 renders it before every run:

```sql
INSERT INTO <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL (TEST_CATEGORY, INPUT_QUERY, GROUND_TRUTH, SPLIT)
SELECT 'revenue', 'What is revenue for the current fiscal year?', PARSE_JSON($${
  "gt_mode": "dynamic",
  "gt_sql": "SELECT d.FISCAL_YEAR, SUM(o.AMOUNT) AS REVENUE FROM <DB>.<SCHEMA>.ORDERS_FACT o JOIN <DB>.<SCHEMA>.DIM_DATE d ON o.ORDER_DATE = d.CALENDAR_DATE WHERE d.FISCAL_YEAR = YEAR(DATEADD(month, 3, CURRENT_DATE())) GROUP BY 1",
  "gt_template": "Revenue for fiscal year FY{FISCAL_YEAR} to date is {REVENUE|money:0} (within ±0.5%).",
  "gt_template_empty": "No revenue has been recorded yet for the current fiscal year.",
  "ground_truth_output": "A single revenue total for the current fiscal year to date, naming the fiscal year.",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}$$), 'VALIDATION';
```

`ground_truth_output` stays as a rubric fallback. Add `gt_sql` to static analyst rows too: it enables
the coverage and data checks. Schema, template formats and rules:
`../agent-ground-truth-check/references/gt-schema.md`.
<!-- /agent-ground-truth-check -->

### Ground Truth Guidelines

| Rule | Detail |
|------|--------|
| Keep `ground_truth_output` concise | 1-2 sentences with key facts. NOT verbose paragraphs. |
| Semantic matching | LLM judge compares meaning, not exact wording |
| `tool_output.SQL` | Use uppercase "SQL" key for Cortex Analyst |
| `tool_output["search results"]` | Use "search results" (space) for Cortex Search |
| Escape single quotes | Double them: `''` |

### Ground Truth Format

The `ground_truth_output` value determines `answer_correctness` scoring. The v3 judge compares
the agent's full streamed response against this value.

**Use actual expected values, not prose descriptions:**
- GOOD: `"Music ($925.79B), Shoes ($924.22B)... Total across 10 categories is ~$9.19T"`
- BAD: `"Returns net sales broken down by the 10 item categories"`

Include specific numbers, realistic tolerance guidance where values may round or format
differently (for example `~$9.19T`, `about 12.4%`, or `between 120 and 122 orders`), the
expected structure of the answer (single value, ranked list, grouped breakdown, table-like
summary), and the exact scope requested (date range, filters, top N, region, etc.). Prose
rubrics score `0.0` because the judge cannot match data tables against structural descriptions.


> ⚠️ **April 2026 Note: `tool_name` in eval ground truth**
>
> As of April 13, 2026, raw Cortex Agent response blocks report `system_execute_sql` instead of
> `cortex_analyst_text_to_sql` internally. **However, the evaluation framework scores
> `tool_selection_accuracy` against the configured tool name** (e.g. `adtech_analyst`,
> `subscriber_analyst`) — NOT against `system_execute_sql`.
>
> **Correct ground truth**: Use the name from the agent spec `tools[].tool_spec.name` field.
> For a tool spec with `"name": "adtech_analyst"`, use `"tool_name": "adtech_analyst"` in GT.
>
> **Migration needed** (only for old `cortex_analyst_text_to_sql` entries):
> Update each row to the **actual configured tool name** for that question category:
> ```sql
> -- Example: tool named 'revenue_analyst'
> UPDATE <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL
> SET GROUND_TRUTH = PARSE_JSON(REPLACE(
>     GROUND_TRUTH::STRING,
>     '"tool_name":"cortex_analyst_text_to_sql"',
>     '"tool_name":"revenue_analyst"'
> ))
> WHERE GROUND_TRUTH::STRING LIKE '%cortex_analyst_text_to_sql%'
>   AND TEST_CATEGORY = 'revenue';
> ```
> Verify with:
> ```sql
> SELECT COUNT(*) FROM <EVAL_TABLE>
> WHERE GROUND_TRUTH::STRING LIKE '%cortex_analyst_text_to_sql%';
> -- Should return 0
> ```

**STOP** — Review dataset with user before proceeding.

---

### Phase 3.7 (Optional): GT Data Validation

**Trigger**: Run when the user types "validate ground truth" or "check GT against data", or proactively offer it before Phase 4. Non-blocking — eval can proceed without it.

<!-- agent-ground-truth-check -->
> **Automated form:** Phase 4.0 Full mode (`agent-ground-truth-check`) runs every row's ground-truth SQL and
> reports answers whose numbers don't appear in today's data (`GT_VALUE_MISMATCH`) without showing
> data rows. Use this interactive review when a person should look at the values side by side.
<!-- /agent-ground-truth-check -->

> ⚠️ **Why this matters**: GT text is often written as assumptions about data, not derived from running the actual SQL. In the SIEBIS commerce run, 7/20 GT outputs were factually wrong (wrong ranking, wrong country, wrong direction of comparison). The agent scored 0% on those questions even when its answers were correct. Correcting the GT brought the score to 100% with zero agent instruction changes.

**Step 1** — Identify rows with executable SQL:

```sql
SELECT
    TEST_ID,
    INPUT_QUERY,
    TRY_PARSE_JSON(GROUND_TRUTH):ground_truth_output::STRING AS GT_TEXT,
    TRY_PARSE_JSON(GROUND_TRUTH):ground_truth_invocations[0].tool_output.SQL::STRING AS GT_SQL
FROM <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL
WHERE TRY_PARSE_JSON(GROUND_TRUTH):ground_truth_invocations[0].tool_output.SQL IS NOT NULL;
```

**Step 2** — For each row, execute its SQL against actual data (`LIMIT 3`) and display side-by-side:

```
Q: "What is the revenue by storefront channel?"
GT text:   "Console drives the majority of digital revenue"
Top rows:  Web=$815K | Console=$413K  ← MISMATCH
```

**Step 3** — For each question, prompt:

```
Does the GT text match the actual data? [y / update / skip]
  y      → mark as validated
  update → correct GT text in-place, then run:
             UPDATE <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL
             SET GROUND_TRUTH = PARSE_JSON(REPLACE(
                 GROUND_TRUTH::STRING, '<old_text>', '<new_text>'
             ))
             WHERE TEST_ID = <id>;
  skip   → leave as-is, flag as unvalidated
```

**Step 4** — Print validation summary:

```
GT Validation: 17/20 validated, 3 flagged as unvalidated
⚠️ Unvalidated GT rows will count against your eval score if the agent answers correctly.
```

**If GT validation is skipped entirely**, add this warning banner before Phase 4 launch:

> ⚠️ **GT not validated against actual data.** Inaccurate GT causes correct agent answers to score 0%. Run Phase 3.7 now or type "validate ground truth".

---

## Phase 4: Register Dataset & Run Evaluation

<!-- agent-ground-truth-check -->
### 4.0 Ground-Truth Check: pre (MANDATORY)

Before any dataset is created or run, follow `../agent-ground-truth-check/SKILL.md` "The branch". Run the
commands from the `../agent-ground-truth-check` directory (`uv sync` once):

1. **Triage** (read-only): `uv run python scripts/gt_check.py triage --connection <CONNECTION> --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE>`
2. **Ask** (`GT-CHECK-PRE-ASK`): present triage's `ask.context`, then "Check the ground truth before this eval run?" with Full / Standard / Skip, marking `ask.recommended`.
3. **Resolve** with the chosen mode:
   ```bash
   uv run python scripts/gt_check.py pre --connection <CONNECTION> \
     --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
     --mode <full|standard|skip> --report-file /tmp/gt_check_report.json
   ```
   The YAML is written in 4.2. Once it exists, check it before 4.3 with
   `pre --dry-run --mode skip --config /tmp/eval_config.yaml` (same arguments): this catches v1 or unpinned
   metric versions, an uppercase `source_metadata.type`, and judge models missing from the allowlist.
4. **Gate:** `BLOCKED` stops here (`GT-CHECK-BLOCKER`). `ROW_FAILURES` (`GT-CHECK-ROW-FAIL`): INTERACTIVE, fix the rows or re-run with `--exclude <failing_test_ids>`; AUTONOMOUS, re-run with `--auto-exclude` and carry `exclusions.auto` into the run record and final report. Otherwise continue.

Every later step reads **`<EVAL_TABLE>_RESOLVED`**, never the source table: a dataset copies its
table when it is created, so dynamic answers must be rendered first. Record `resolve.epoch` and any
excluded IDs with the run (`references/completion-contract.md`).
<!-- /agent-ground-truth-check -->

### 4.1 Set Database Context

```sql
USE DATABASE <DATABASE>;
USE SCHEMA <SCHEMA>;
```

> ⚠️ **This context must persist into the `SYSTEM$CREATE_EVALUATION_DATASET` call below (4.2 Step 1).**
> If you are running these as separate `sql_execute`-style tool calls (one call per statement),
> the `USE DATABASE`/`USE SCHEMA` from this step does **not** carry over — each call may run in
> its own session, so `SYSTEM$CREATE_EVALUATION_DATASET` in the next call executes with no
> database/schema context and fails or resolves against the wrong schema, with no obvious
> connection back to this step. Run 4.1 and 4.2 Step 1 as a **single script in one session**,
> e.g. `snow sql -c <CONNECTION> -f /tmp/create_dataset.sql` (or your CLI's equivalent), rather
> than as separate ad-hoc SQL calls.

### 4.2 Create Stage and Generate Eval Config

> ⚠️ **CRITICAL: Eval table must be in the same `DATABASE.SCHEMA` as the agent.**
>
> If your agent is `MYDB.PUBLIC.MY_AGENT`, the eval table must be in `MYDB.PUBLIC.*`.
> Placing it in a different schema (e.g. `MYDB.EVAL_METADATA.*`) causes **all metrics to silently
> fail** with "Metric failed" — even though agent invocations complete successfully. This is not
> surfaced as a schema permissions error, making it extremely difficult to diagnose.
>
> **Pre-flight schema check — run before generating the config:**
> ```sql
> SELECT
>     TABLE_SCHEMA,
>     TABLE_SCHEMA = '<AGENT_SCHEMA>' AS SCHEMA_MATCHES,
>     TABLE_NAME
> FROM <DATABASE>.INFORMATION_SCHEMA.TABLES
> WHERE TABLE_NAME = '<EVAL_TABLE_NAME>';
> -- If SCHEMA_MATCHES = FALSE: HARD STOP — move the eval table to <AGENT_SCHEMA> first.
> ```

Create a stage to hold eval config files:

```sql
CREATE STAGE IF NOT EXISTS <DATABASE>.<SCHEMA>.AGENT_EVAL_CONFIGS
  ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE');
```

Generate a YAML eval config file (`/tmp/eval_config.yaml`) using the template below.
Fill in `<DATABASE>`, `<SCHEMA>`, `<AGENT_NAME>`, `<EVAL_TABLE>`, and the selected metrics:

> ⚠️ **Two-step pattern — always use this to avoid "dataset already exists" failures:**
>
> **Step 1 — Create the dataset once (SQL, not YAML):**
> ```sql
> CALL SYSTEM$CREATE_EVALUATION_DATASET(
>     'Cortex Agent',
>     '<DATABASE>.<SCHEMA>.<EVAL_TABLE>_RESOLVED',   -- built by Phase 4.0 (agent-ground-truth-check); never the source table
>     '<DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL_DS_<YYYYMMDD_HHMMSS>',
>     OBJECT_CONSTRUCT(
>         'query_text', 'INPUT_QUERY',
>         'expected_tools', 'GROUND_TRUTH'
>     )
> );
> ```
> The `expected_tools` key in the function call maps to the `GROUND_TRUTH` column. In YAML
> `dataset.column_mapping`, the same column is referenced as `ground_truth` (different key name).
> This function requires `USE DATABASE` / `USE SCHEMA` context in the same session.
>
> **Step 2 — YAML for the run (no `dataset:` block — omit it entirely once dataset exists):**
> The `dataset:` block in YAML tells Snowflake to CREATE the dataset. If it already exists from Step 1
> (or a previous run), including `dataset:` causes a "dataset already exists" failure even when
> only `run_name` changes. Omit the `dataset:` block for all subsequent runs.
>
> ⚠️ **`source_metadata.type` is case-sensitive and must be lowercase `"dataset"`.**
> `"DATASET"` (uppercase) fails with: `Invalid source_metadata type: Unknown type: DATASET`.

```yaml
# YAML for run against an existing dataset (no dataset: block)
evaluation:
  agent_params:
    agent_name: "<DATABASE>.<SCHEMA>.<AGENT_NAME>"
    agent_type: "CORTEX AGENT"
  run_params:
    label: "evaluation"
    description: "Evaluation: <brief description>"
  source_metadata:
    type: "dataset"              # ← lowercase, case-sensitive — "DATASET" fails
    dataset_name: "<AGENT_NAME>_EVAL_DS_<YYYYMMDD_HHMMSS>"

# IMPORTANT: Always pin an explicit version on every metric below, using the `name`/`version`
# mapping form (a bare string like "answer_correctness" implicitly uses version "auto", which
# is equivalent to omitting version — NOT a plain unversioned string with no risk).
# The v1 default judge (claude-4-sonnet) entered legacy state 2026-08-12: accounts with no
# prior claude-4-sonnet usage get a run failure when a metric resolves to v1 via auto/omitted
# version, with no actionable error beyond "Metric '<name>' failed" (see eval-troubleshooting.md
# section 8 if this happens). Pin "v3" (or "v3_0" to freeze the exact minor version) instead.
metrics:
  - name: "answer_correctness"       # include only if selected
    version: "v3"
  - name: "logical_consistency"      # include only if selected
    version: "v3"
  # Native metrics (default since Jun 11):
  - name: "tool_selection_accuracy"  # native system metric — include only if selected
    version: "v3"
  - name: "tool_execution_accuracy"  # native system metric — include only if selected
    version: "v3"
  
  # Custom metrics (legacy, for pre-Jun-11 workflows or custom scoring logic):
  # If using custom tool_selection_accuracy instead of native, replace above with:
  # - name: "tool_selection_accuracy"   # custom metric example
  #   score_ranges:
  #     min_score: [0, 3]
  #     median_score: [4, 6]
  #     max_score: [7, 10]
  #   prompt: |
  #     Evaluate whether the agent selected the correct tool(s) for the user's query.
  #     Compare tools actually called ({{tool_info}}) to expected behavior in ground truth ({{ground_truth}}).
  #     Rate 0-10: 0=wrong tool, 5=correct but suboptimal sequence, 10=perfect match.
  #     Output ONLY a numeric score.
```

Upload to stage:

```sql
PUT 'file:///tmp/eval_config.yaml'
    @<DATABASE>.<SCHEMA>.AGENT_EVAL_CONFIGS/
    AUTO_COMPRESS=FALSE OVERWRITE=TRUE;
```

### 4.3 Run the Evaluation

```sql
CALL EXECUTE_AI_EVALUATION(
    'START',
    OBJECT_CONSTRUCT('run_name', '<AGENT_NAME>_eval_<YYYYMMDD_HHMMSS>'),
    '@<DATABASE>.<SCHEMA>.AGENT_EVAL_CONFIGS/eval_config.yaml'
);
```

#### 4.3a: Native Metrics Direct Invocation (Alternative: Jun 11+)

If you prefer to invoke the evaluation directly with native metrics (bypassing the YAML config), use:

```sql
-- Direct native metrics invocation (Jun 11+)
CALL SYSTEM$EVAL_AGENT(
    agent => '<DATABASE>.<SCHEMA>.<AGENT_NAME>',
    dataset_table => '<DATABASE>.<SCHEMA>.<EVAL_TABLE>_RESOLVED',   -- Phase 4.0 output
    metrics => ['answer_correctness', 'tool_selection_accuracy', 'tool_execution_accuracy', 'logical_consistency']
);
```

This method uses native `tool_selection_accuracy` and `tool_execution_accuracy` directly without custom scoring logic. See "Native vs. Custom Metrics" in the Metrics Reference section for more details.

Poll for completion every 60 seconds:

### Error: "Dataset version already exists"

If `EXECUTE_AI_EVALUATION START` returns this error, clear only the version lock on the failing slot:

```sql
ALTER DATASET <DATABASE>.<SCHEMA>.<DATASET_NAME>
DROP VERSION 'SYSTEM_AI_OBS_CORTEX_AGENT_DATASET_VERSION_DO_NOT_DELETE';
```

Then retry the `START` call. **Never DROP the dataset itself** — only the version lock. This lock is per-dataset-name so only the failing slot is affected; other parallel eval slots are unaffected.

---

```sql
CALL EXECUTE_AI_EVALUATION(
    'STATUS',
    OBJECT_CONSTRUCT('run_name', '<AGENT_NAME>_eval_<YYYYMMDD_HHMMSS>'),
    '@<DATABASE>.<SCHEMA>.AGENT_EVAL_CONFIGS/eval_config.yaml'
);
```

Status values: `CREATED` → `INVOCATION_IN_PROGRESS` → `INVOCATION_COMPLETED` → `COMPUTATION_IN_PROGRESS` → `COMPLETED`

Alternatively, check for scored results:
```sql
SELECT COUNT(*) AS COMPLETED_METRICS
FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(
    '<DATABASE>', '<SCHEMA>', '<AGENT_NAME>', 'CORTEX AGENT',
    '<AGENT_NAME>_eval_<YYYYMMDD_HHMMSS>'
))
WHERE METRIC_NAME IS NOT NULL;
```

Metric rows indicate progress only. Require terminal `COMPLETED` status and complete successful question/metric coverage before using scores. Follow `references/completion-contract.md`; partial or failed scoring is not valid fitness.

### 4.4 Open Results in Snowsight

Get org/account and open browser:

```sql
SELECT LOWER(CURRENT_ORGANIZATION_NAME()), LOWER(CURRENT_ACCOUNT_NAME());
```

```bash
open "https://app.snowflake.com/<org>/<account>/#/agents/database/<DATABASE>/schema/<SCHEMA>/agent/<AGENT_NAME>/evaluations/<RUN_NAME>/records"
```

---

## Phase 5: Analyze Results

After the evaluation completes, analyze the results to identify specific weaknesses.

<!-- agent-ground-truth-check -->
### 5.0 Ground-Truth Check: post (MANDATORY before analysis)

Before analyzing any failures, run post from `../agent-ground-truth-check`:

**Gate: `GT-CHECK-POST-ASK`** — INTERACTIVE: "N rows failed. Check their ground truth before analyzing why?" (Check recommended / Skip). Get N and the exact question from `post --summary` (same arguments; runs no SQL, writes nothing). Skipped when nothing failed. AUTONOMOUS: always run post; log `[AUTO-RESOLVED: GT-CHECK-POST-ASK → check]`.

```bash
uv run python scripts/gt_check.py post --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
  --run-name <RUN_NAME> [--run-name <RUN_NAME_2> ...] [--auto-exclude] --report-file /tmp/gt_check_post.json
```

Supply all run names to distinguish consistent failures from intermittent ones.

**Act on `decision`:**

| decision | Meaning | Action |
|---|---|---|
| `CLEAN` | No ground-truth problems in failing rows | Proceed to 5.1 |
| `GT_ISSUES` | At least one failing row has wrong ground truth | Gate `GT-CHECK-REPAIR`: repair through `GT-INDEPENDENT-EVIDENCE` then `GT-FINAL-APPROVAL`, then re-score; or exclude with pre's `--exclude`. AUTONOMOUS: re-run with `--auto-exclude`, continue, list rows in final report. |
| `BLOCKED` | Resolved table, run, or agent missing | Gate `GT-CHECK-BLOCKER`: stop and fix the referenced resource. |

**Row classes** (from `report.classes`):

| Class | Meaning | Action |
|---|---|---|
| `AGENT_WRONG` | Ground truth matches data; agent doesn't | Goes to 5.2–5.4 |
| `GT_WRONG` | Ground truth disagrees with data; agent matches it | Fix ground truth; not an agent failure |
| `GT_AND_AGENT_WRONG` | Both disagree with data | Fix ground truth, re-score, then analyze |
| `JUDGE_FALSE_NEGATIVE` | Agent and ground truth agree with data; judge scored low | Format or wording issue; not an agent fix |
| `UNVERIFIED` | No ground-truth SQL or ambiguous | Expert review; cannot drive agent changes |
| `DRIFTED` | Data changed since the run | Exclude; re-run when stable |
| `UNSCORED` | Run error, missing ground truth, no score | Fix the run and re-score |

**Rule:** 5.2–5.4 use only `agent_wrong_test_ids`. `semantic_view` route rows go to Phase 6.1 (SV fix path), not instruction changes.

Results are also recorded in `<EVAL_TABLE>_GT_ISSUES` with `SOURCE = 'post'` and `RUN_NAME`.
<!-- /agent-ground-truth-check -->

### 5.1 Check Run Status

Navigate to Snowsight Evaluations tab or check the run status. Runs show:
- Per-input scores for each metric
- Thread details with agent reasoning
- Trace details with tool call information

> **⚠️ Score field location differs by metric — check before trusting a number.**
> `answer_correctness` and `logical_consistency` expose their score directly (e.g. via
> `full_metadata.normalized_score` when querying `GET_AI_EVALUATION_DATA`). Native
> `tool_selection_accuracy` (v3) and `tool_execution_accuracy` (v3), however, may not
> populate that field consistently — the authoritative score can instead be embedded only
> in the free-text `EXPLANATION` column, in a format like `**Score:** 0.33` or `= **0.80**`
> (format varies by metric). If a tool metric's score looks unexpectedly uniform, zero, or
> null, do not treat that as the real result — open the `EXPLANATION` text for that row and
> parse the score from there before drawing any conclusion or feeding it into optimization.

### 5.2 Score Breakdown Analysis

Review each metric and categorize questions:

| Score Range | Category | Action |
|-------------|----------|--------|
| ≥80% | High accuracy | No action needed |
| 30-79% | Medium accuracy | Investigate — may need tuning |
| <30% | Failed | Root cause analysis required |

> **💡 Before starting the optimization loop — SV health check (optional but recommended)**
>
> If `tool_execution_accuracy` is below 70%, or Content errors dominate your failures,
> run a quick check to confirm the semantic view can actually answer the failing questions.
> Instruction tuning cannot fix questions the SV doesn't have data for.
>
> For your 3-5 lowest-scoring questions, run:
> ```bash
> cortex analyst query "<failing_question>" --view=<SEMANTIC_VIEW_FQN>
> ```
>
> | Result | What it means | Action |
> |---|---|---|
> | Returns correct data | SV is fine — this is an agent instruction problem | Proceed to optimization |
> | Returns empty or wrong data | SV gap — instruction tuning won't help | Fix SV first → see Phase 6.1 |
> | Returns error | SV schema issue | Route to sv-ddl |
>
> This takes 2 minutes and can save multiple wasted optimization iterations.
> Skip this if you've already validated the SV recently.

### 5.3 Root Cause Analysis by Metric

<!-- agent-ground-truth-check -->
**Step 0 — Scope:** Analyze only `AGENT_WRONG` rows from 5.0's `agent_wrong_test_ids`. `GT_WRONG`, `JUDGE_FALSE_NEGATIVE`, and `UNVERIFIED` rows never drive agent changes.
<!-- /agent-ground-truth-check -->

**Load** `references/root-cause-analysis.md` for per-metric diagnosis (correctness, tool_selection_accuracy, tool_execution_accuracy, logical_consistency) with investigation steps and fixes.

### 5.4 Generate Improvement Report

Present findings:

Before the detailed scores, synthesize what the numbers mean in plain language:

```
## What happened (plain language)

Your agent answered {CORRECT}/{TOTAL} questions correctly (raw score: {RAW}%, adjusted: {ADJUSTED}%).

Ground-truth issues (Phase 5.0): {GT_WRONG} GT_WRONG, {GT_AND_AGENT_WRONG} GT_AND_AGENT_WRONG (see repair list below); {AGENT_WRONG} confirmed agent failures.

Agent failures by root cause:
  • {N} routing errors — agent called the wrong tool
    → Fix: update tool routing instructions or tool descriptions
  • {N} content/data errors — agent called the right tool but got wrong results
    → Check: does the semantic view have this data? (see SV health check above)
  • {N} format errors — agent had the right facts but wrong structure
    → Fix: add formatting examples to response instructions
  • {N} guardrails/refusals — agent declined to answer (expected or unexpected)

Recommended first fix: [the category with the most agent failures]
```

```
## Evaluation Results Summary

Run: <RUN_NAME>
Agent: <DATABASE>.<SCHEMA>.<AGENT_NAME>
Questions: <N>

### Scores
| Run | Raw score | Adjusted score |
|---|---|---|
| <RUN_NAME> | <RAW>% | <ADJUSTED>% (excl. GT_WRONG / UNSCORED / DRIFTED) |

### Ground-Truth Check (Phase 5.0)
| Class | Count |
|---|---|
| `AGENT_WRONG` | N |
| `GT_WRONG` | N |
| `GT_AND_AGENT_WRONG` | N |
| `JUDGE_FALSE_NEGATIVE` | N |
| `UNVERIFIED` | N |
| `UNSCORED` | N |

**Ground-truth repair list:** `<test_ids>` — fix ground truth before the next run. These are not agent failures.

### Metric Averages (AGENT_WRONG rows)
| Metric | Score | Status |
|--------|-------|--------|
| Correctness | 72% | ⚠️ Medium |
| Tool Selection | 90% | ✅ High |
| Tool Execution | 65% | ⚠️ Medium |
| Logical Consistency | 85% | ✅ High |

### Weak Areas
1. Questions 3, 7, 11 scored <30% on correctness
   - Common theme: multi-step questions where agent omits second tool's data
   - Suggested fix: Add instruction "When answering multi-part questions, synthesize results from all tools"

2. Questions 5, 9 scored <30% on tool_execution_accuracy
   - Common theme: Cortex Analyst generates different SQL than expected
   - Suggested fix: Review semantic model for ambiguous column names

### Recommended Changes
1. [Agent instructions] Add: "Always synthesize data from multiple tools when needed"
2. [Semantic model] Clarify column descriptions for revenue_by_campaign table
3. [Evaluation dataset] Loosen ground truth for Q5, Q9 — SQL variation is acceptable
```

---

## Phase 6: Improve Agent & Re-Evaluate

### 6.1 Apply Fixes

| Issue Category | Skill to Use | Action |
|----------------|-------------|--------|
| Agent instructions | `agent-optimizer` | Refine instructions, add routing guidance |
| Ambiguous column descriptions, wrong metric interpretation | `sv-iterative-optimizer` | `tool_execution_accuracy` low; SV returns data but agent interprets wrong |
| Missing metrics, tables, or dimensions | `sv-ddl` | `cortex analyst query` returns empty or error for valid questions |
| Repeated identical questions failing with correct SQL | `vqr-generator` | Same questions fail consistently — VQRs lock in correct SQL, bypass generation variance |

> ⚠️ **Adding VQRs to a semantic view — DDL constraint (confirmed, recurring)**
>
> `ALTER SEMANTIC VIEW` does **NOT** support adding verified queries. The only valid paths are:
>
> - `CREATE OR ALTER SEMANTIC VIEW` — declarative, safe to re-run, preserves materializations. **Preferred.** Requires specifying the full SV definition including the `AI_VERIFIED_QUERIES` clause.
> - `CREATE OR REPLACE SEMANTIC VIEW` — drops and recreates. Loses materializations.
>
> Never attempt `ALTER SEMANTIC VIEW ... ADD VERIFIED QUERY` — this syntax does not exist and will error.
> Get the current DDL first: `SELECT GET_DDL('SEMANTIC_VIEW', '<FQN>')`, then append the `AI_VERIFIED_QUERIES` block and run as `CREATE OR ALTER`.

| Broad quality audit before targeted fixes | `sv-audit` | Starting point when you don't know which SV component is wrong |
| Search quality | `search-optimization` | Tune search service config |
| Dataset issues | This skill | Revise ground truth for unrealistic expectations |

### 6.2 Update Agent (if instruction changes needed)

```sql
CREATE OR REPLACE AGENT <DATABASE>.<SCHEMA>.<AGENT_NAME>
  COMMENT = 'Updated instructions based on eval run <RUN_NAME>'
  FROM SPECIFICATION $$
  <updated_spec>
  $$;
```

### 6.3 Re-Run Evaluation

Use the same dataset with a new run name to measure improvement.

<!-- agent-ground-truth-check -->
First re-run Phase 4.0 with `pre --mode skip --if-stale` (`agent-ground-truth-check`). If
`resolve.status` is `FRESH`, reuse the same dataset, so both runs are judged against the same
answers. If `resolve.epoch_changed` is true (`GT-CHECK-EPOCH-CHANGE`), a dynamic answer or the eval
table moved: create a new dataset from `<EVAL_TABLE>_RESOLVED` and re-run the baseline config on it
too, then compare the two runs on that dataset.
<!-- /agent-ground-truth-check -->

Generate a new config (`/tmp/eval_config_v2.yaml`) using the same template as Phase 4.2
but with an updated `run_params.description` and a new run name:

```sql
PUT 'file:///tmp/eval_config_v2.yaml'
    @<DATABASE>.<SCHEMA>.AGENT_EVAL_CONFIGS/
    AUTO_COMPRESS=FALSE OVERWRITE=TRUE;

CALL EXECUTE_AI_EVALUATION(
    'START',
    OBJECT_CONSTRUCT('run_name', '<AGENT_NAME>_eval_v2_<YYYYMMDD_HHMMSS>'),
    '@<DATABASE>.<SCHEMA>.AGENT_EVAL_CONFIGS/eval_config_v2.yaml'
);
```

Poll for completion using STATUS (same pattern as Phase 4.3).

### 6.4 Compare Runs

Present before/after comparison:

```
### Comparison: v1 → v2

| Metric | v1 | v2 | Delta |
|--------|----|----|-------|
| Correctness | 72% | 84% | +12% ✅ |
| Tool Selection | 90% | 92% | +2% |
| Tool Execution | 65% | 78% | +13% ✅ |
| Logical Consistency | 85% | 88% | +3% |

Improvements attributed to:
- Instruction change: multi-tool synthesis guidance (+12% correctness)
- Semantic model fix: clearer column descriptions (+13% tool execution)
```

---

## Troubleshooting

**Load** `references/root-cause-analysis.md` for detailed troubleshooting: agent refuses tools, "no current database" error, ground truth parsing issues, tool output key names, REST invocation.

---

## Stopping Points

- **Phase 1** — Agent identified, tools analyzed
- **Phase 2** — Metrics selected
- **Phase 3** — Dataset reviewed and approved
- **Phase 4.0** — Ground-truth check decision (`GT-CHECK-PRE-ASK`, then any `GT-CHECK-ROW-FAIL`)
- **Phase 4** — Evaluation run started
<!-- agent-ground-truth-check -->
- **Phase 5.0** — Post ground-truth check decision (`GT-CHECK-POST-ASK`, then `GT-CHECK-REPAIR` if `GT_ISSUES`)
<!-- /agent-ground-truth-check -->
- **Phase 5** — Results analyzed, improvement report generated
- **Phase 6** — Fixes applied, re-evaluation run, comparison presented

## Artifacts Produced

- Evaluation dataset table: `<DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL`
- Resolved dataset table: `<DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL_RESOLVED` (transient, rebuilt by Phase 4.0) and the pre ground-truth check report JSON
<!-- agent-ground-truth-check -->
- Post ground-truth check: `/tmp/gt_check_post.json`; decision and class counts; ground-truth repair list in `<EVAL_TABLE>_GT_ISSUES` (rows with `SOURCE = 'post'`)
<!-- /agent-ground-truth-check -->
- Registered dataset: `<AGENT_NAME>_EVAL_DS_<YYYYMMDD_HHMMSS>`
- Evaluation runs viewable in Snowsight Evaluations UI
- Improvement report with specific fix recommendations
- Before/after comparison across evaluation runs
