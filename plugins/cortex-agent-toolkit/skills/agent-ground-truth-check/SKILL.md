---
name: agent-ground-truth-check
description: >
  Ground-truth check for Cortex Agent evaluations, run at two points. Pre (before every eval launch)
  asks whether to check the ground truth, then checks every row against the agent (tool names, MCP
  tools, session-dependent SQL), its semantic views (EXPLAIN-based coverage via sv-coverage-checker),
  time sensitivity (fixed answers to "this year" / "YTD" questions), the live data, duplicates and
  DEV/TEST leakage, and the eval config (metric versions, judge model access); it resolves dynamic
  ground truth (gt_sql + gt_template) into <EVAL_TABLE>_RESOLVED. Post (after a run, before any
  failure analysis) checks what failed and why: unscored records, ground truth vs data, agent answer
  and agent SQL vs data, drift, consistency across runs, semantic-view gaps; only rows where the
  agent is actually wrong go on to root-cause analysis. Use when: check ground truth, validate eval
  dataset, eval preflight, can my agent answer the eval, stale ground truth, current year / YTD /
  time-relative ground truth, dynamic ground truth, before running an agent evaluation, why did my
  eval fail, is the ground truth wrong, analyze eval failures.
---

# Agent Ground-Truth Check

One check, run at two points. **Pre** runs before every evaluation launch and checks every row: it
answers **can this dataset produce a score you can trust today?** before any agent invocation is
paid for. **Post** runs after the run, before anyone diagnoses a failure: for each failing row it
answers **is the ground truth wrong, or the agent?**

Two failure classes motivate it, both seen in real runs: ground truth that was wrong when written
(one commerce eval: 7 of 20 answers wrong; fixing them took the score to 100% with no agent change),
and ground truth or SQL that rotted later (one production agent: 15% of eval SQL failed with
`invalid identifier`).
Time-relative questions ("revenue for the current year") rot by design: a literal answer is right
on the day it is written and wrong once data lands or the period rolls over.

## Execution Mode

Inherits the session mode from the toolkit router; never re-asks.

- **INTERACTIVE:** asks `GT-CHECK-PRE-ASK` before each standalone eval launch (once per loop
  for the optimizers) and pauses on `GT-CHECK-ROW-FAIL` so the operator can fix or exclude rows.
  After a run with failures it asks `GT-CHECK-POST-ASK`, and pauses on `GT-CHECK-REPAIR` when
  post finds ground truth that is wrong.
- **AUTONOMOUS builds; it doesn't stop to repair ground truth.** `GT-CHECK-PRE-ASK` resolves to
  triage's `recommended_mode`, and every `pre` runs with `--auto-exclude`: rows with FAIL findings
  sit out the run, are recorded in `<EVAL_TABLE>_GT_ISSUES`, and must appear in the final
  report for ground-truth repair. After every run, `post --auto-exclude` runs before any failure
  analysis: rows whose ground truth is wrong sit out later runs the same way. This applies to
  datasets the toolkit generated itself: self-written ground truth gets the same check. Blockers
  still terminate, and `TOO_MANY_EXCLUSIONS` (more than 25% of rows would sit out) is a blocker,
  because an eval on what's left says little.

See `../../references/gate-inventory.md` (Ground-Truth Check Gates).

## Prerequisites

- A named connection whose role is the role that will run the evaluation. Coverage, compile and
  data checks run with that role's rights, so what fails here fails in the run.
- `uv`: `cd <skill_dir> && uv sync`, then `uv run python scripts/gt_check.py ...`
- Optional: the sibling `semantic-view-toolkit` for structural coverage (`sv-coverage-checker`). It
  is imported in-process; nothing is deployed. Without it, ground-truth SQL is only compiled.

## Pre: before every eval launch

### Step 1: Triage (read-only, seconds)

```bash
uv run python scripts/gt_check.py triage --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> [--sv-changed]
```

Reports row counts (dynamic rows, rows with ground-truth SQL, time-relative rows with fixed answers),
the last ground-truth check and current exclusions, whether the eval table changed since that check,
a `recommended_mode`, and an `ask` block with the exact question and options.

### Step 2: Ask whether to check the ground truth (`GT-CHECK-PRE-ASK`)

INTERACTIVE: present `ask.context`, then ask `ask.question` with the three options, marking
`ask.recommended` as recommended:

| Option | Runs | Recommended when |
|---|---|---|
| **Full check** | Every layer below, including each static row's ground-truth SQL against live data | No full or standard check on record yet, or the eval table or a semantic view changed since it |
| **Standard check** | Every layer except running static rows' SQL | Never recommended by triage; pick it to re-validate structure without running data queries |
| **Skip** | Setup checks and dynamic resolution; earlier exclusions are kept | The ground truth was checked and nothing changed since: the usual case for model tests and optimizer loops, which run after the initial check |

Log `[OPERATOR-DECISION: GT-CHECK-PRE-ASK → <mode>]`. AUTONOMOUS: log
`[AUTO-RESOLVED: GT-CHECK-PRE-ASK → <recommended_mode>]`. Skip does not skip dynamic rows:
they are always re-resolved, because the run needs today's answer.

### Step 3: Resolve

```bash
uv run python scripts/gt_check.py pre --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
  --mode <full|standard|skip> [--auto-exclude] [--config <local eval_config.yaml>] \
  [--views <DB.S.VIEW1,DB.S.VIEW2>] [--if-stale] [--exclude <id,id>] [--report-file <path>]
```

`pre` runs the checks, then (only if nothing blocks) builds `<EVAL_TABLE>_RESOLVED`:
static rows copied, dynamic rows given `ground_truth_output` rendered from their SQL, excluded rows
left out, and every `gt_*` authoring key removed so no judge sees templates or SQL. The build goes
through a staging table and one `CREATE OR REPLACE ... COPY GRANTS`, so a failure leaves the
previous resolved table intact. The source eval table is never written. Pass `--config` with the YAML
you will upload so metric versions and `source_metadata` are checked before the run.

**Exclusions are remembered.** Every row-level finding and exclusion is recorded in
`<EVAL_TABLE>_GT_ISSUES` with a hash of the row's question and ground truth. Later runs keep
operator exclusions (`--exclude`) in every mode and earlier auto-exclusions in skip mode, until that
row is edited: then the exclusion lapses and the row is checked again. Full and standard re-derive
auto-exclusions, and report rows that now pass under `exclusions.restored`. `--reset-exclusions`
starts clean.

### Step 4: Act on the decision

| `decision` | Gate | Action |
|---|---|---|
| `PROCEED` | — | Launch |
| `PROCEED_WITH_WARNINGS` | `GT-CHECK-WARN-PROCEED` | Log the warning counts and any `exclusions`; launch |
| `ROW_FAILURES` | `GT-CHECK-ROW-FAIL` | INTERACTIVE: fix the listed rows and re-run, or re-run with `--exclude <failing_test_ids>`. AUTONOMOUS never gets here: `--auto-exclude` leaves the rows out (a DEV/TEST duplicate keeps one copy) and lists them under `exclusions.auto` |
| `BLOCKED` | `GT-CHECK-BLOCKER` | `[BLOCKER: GT-CHECK-BLOCKER: <codes>]`. Do not start the run |

Row fixes go through the existing ground-truth gates (`GT-INDEPENDENT-EVIDENCE`, then
`GT-FINAL-APPROVAL`). The check finds problems; it never edits ground truth.

### Step 5: Launch against the resolved table

Every launch reads `<EVAL_TABLE>_RESOLVED` or a view over it: the dataset in
`SYSTEM$CREATE_EVALUATION_DATASET`, `dataset.table_name` in YAML, the optimizer's split views, GEPA
and instruction-optimizer batches. A dataset copies its source table when it is created, so
resolving must happen before that copy. Record `resolve.epoch` with the run (completion contract).

## Post: after every run, before any failure analysis

A failing score means the agent is wrong **or the ground truth is**. Post decides which, row by
row, before anyone edits instructions, a semantic view or a model choice. Only rows where the
agent is actually wrong go on to failure analysis.

### Step 6: Ask (`GT-CHECK-POST-ASK`)

```bash
uv run python scripts/gt_check.py post --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
  --run-name <RUN_NAME> [--run-name ...] --summary
```

`--summary` runs no SQL and writes nothing. It returns the failing and unscored counts, raw scores
per run, and an `ask` block. INTERACTIVE: when `decision` is `FAILURES`, ask `ask.question`
("N of M rows failed. Check their ground truth before analyzing why?"), recommending **Check**.
Skip only if the operator accepts analyzing every failure as an agent failure. Nothing failed:
no question. AUTONOMOUS: always check; log `[AUTO-RESOLVED: GT-CHECK-POST-ASK → check]`.

### Step 7: Check the failing rows

```bash
uv run python scripts/gt_check.py post --connection <CONNECTION> \
  --eval-table <DATABASE>.<SCHEMA>.<EVAL_TABLE> --agent <DATABASE>.<SCHEMA>.<AGENT_NAME> \
  --run-name <RUN_NAME> [--run-name ...] [--auto-exclude] [--report-file <path>]
```

- Pass every run being compared. Several runs of one agent separate consistent failures from
  noise. For variants or candidates, which are separate agents, use `--run-name AGENT=RUN` (agents
  in the same schema): one call puts every variant on the same row set.
- Results join back to rows by question text; the ground truth breaks ties.
- For each record: an error, a non-200 status, a missing score or no judge call makes it
  `UNSCORED`, not wrong. A record fails when it scores below `--threshold` (default 1.0) on
  `answer_correctness`, or 0 on `factual_correctness_verdict`.
- For each failing row: its ground-truth SQL runs once (read-only guard, row limit). The numbers in
  the ground truth the run was given, and in the agent's answer, are compared with the result,
  allowing for either side's rounding and any stated `±N%`.
- The agent's own SQL comes from the run's trace spans (`GET_AI_OBSERVABILITY_EVENTS`). It runs
  under the same guard and is compared with the ground-truth result. Span fields aren't
  guaranteed, so a missing trace reports `UNAVAILABLE`, never a failure. `--no-trace` skips this.

| Class | Ground truth vs data | Agent | Route |
|---|---|---|---|
| `GT_WRONG` | Differs | Matches the data (or can't tell) | `ground_truth`: fix the ground truth; the agent is fine |
| `GT_AND_AGENT_WRONG` | Differs | Differs too | `ground_truth`: fix it and re-score before analyzing |
| `AGENT_WRONG` | Matches | Doesn't state the ground truth's values | `agent`; `semantic_view` if pre found the view can't answer the SQL; `review` if the agent's own SQL returned different data and it reported that data faithfully (a different reading of the question) |
| `JUDGE_FALSE_NEGATIVE` | Matches | States the ground truth's values | `judge`: format or ground-truth wording, not an agent fix |
| `UNVERIFIED` | No SQL, SQL failed, or no values to compare | — | `review`: expert review; can't drive changes on its own |
| `DRIFTED` | The result changed since the last pre hashed it | — | `rerun`: leave out |
| `UNSCORED` | — | Errored, or no score | `rerun`: fix the run, not an answer |

Drift uses result hashes stored by `pre`: every dynamic row, and static rows in full mode, carried
forward while their SQL is unchanged. Only a hash from the pre right before the run proves the data
moved during the run (`DRIFTED`). Against an older hash, a changed result reports
`CHANGED_SINCE_CHECK` in the evidence and the row is still classified: the ground truth may simply
be stale. Run post right after the run, before the next pre.

### Step 8: Act on the decision

| `decision` | Gate | Action |
|---|---|---|
| `CLEAN` | — | Analyze only `agent_wrong_test_ids`, in `fix_order` |
| `GT_ISSUES` | `GT-CHECK-REPAIR` | INTERACTIVE: repair `gt_wrong_test_ids` through `GT-INDEPENDENT-EVIDENCE`, then `GT-FINAL-APPROVAL` (or leave them out with `pre --exclude`), then analyze `agent_wrong_test_ids`. AUTONOMOUS: `--auto-exclude` keeps them out of later runs until the row is edited; continue and list them in the final report |
| `BLOCKED` | `GT-CHECK-BLOCKER` | Resolved table, run or agent missing: fix it and re-run post |

- **Scores:** report `scores.<run>.raw` and `adjusted` side by side. Adjusted leaves out rows with
  wrong ground truth or drifted data; unscored records count in neither. Never replace the raw
  score.
- **Fix order:** `fix_order` ranks rows ground truth first, then semantic view, then agent,
  consistent before intermittent.
- **Recording:** results go to `<EVAL_TABLE>_GT_ISSUES` with `SOURCE = 'post'` and the run labels;
  re-running post on the same runs replaces its rows.
- **Comparability:** a post exclusion changes the epoch at the next pre (`GT-CHECK-EPOCH-CHANGE`), so
  comparisons start from a fresh baseline.
- **Exit codes:** 0, or 2 for `BLOCKED` and for `GT_ISSUES` without `--auto-exclude`.

Without `--run-name`, post only re-runs dynamic rows' SQL and reports `DRIFTED` / `STABLE`.

## Loops

The initial ground-truth check happens once, at the first eval (normally the agent-evaluation
baseline). Model tests, flag sweeps, the optimizers and GEPA run after it, so they don't repeat it:

- **Loop start:** triage, then ask (INTERACTIVE) or auto-resolve. With the initial check on record
  and nothing changed, triage recommends skip. Record the mode (`gt_check_mode` in `metadata.yaml`
  or loop state).
- **Each iteration, generation or trial:** `pre --mode skip --if-stale` (plus `--auto-exclude` in
  AUTONOMOUS). The initial check's exclusions carry forward. If nothing changed, the resolved table
  is reused (`status: FRESH`), so iteration scores stay comparable.
- **`resolve.epoch_changed: true` (`GT-CHECK-EPOCH-CHANGE`):** a dynamic answer, the eval table or the
  exclusion set moved. Earlier scores were judged against other answers, so run a fresh baseline (the
  optimizer's RESUME_AFTER_SV_CHANGE Step 4) before comparing again.
- **`resolve.source_changed: true` (or triage's `source_changed`):** rows were added or edited since
  the last full/standard check, and skip mode didn't validate them. Re-ask, or in AUTONOMOUS run
  `pre --mode standard --auto-exclude`, before continuing.

## What the checks cover

Details, codes and fixes: `references/checks.md`. Docs-derived guidance: `references/best-practices.md`.

| Layer | Examples | Worst severity |
|---|---|---|
| Setup | Table/agent/semantic views exist; eval table in the agent's schema; analyst tools have a warehouse (399504); views read `_RESOLVED` | BLOCKER |
| Config | `source_metadata.type` lowercase; v1 metrics or EOL judge models; unpinned versions; `dataset.table_name` reading the unresolved table | BLOCKER |
| Format | JSON parses; non-empty answers (0 is valid); no `{placeholder}` text; tool names match the spec (tool name, semantic view name, search service, `web_search`, `agent_router`); legacy names; MCP tools (not called in evals); SQL in `tool_input`; follow-up questions | FAIL |
| Coverage | Ground-truth SQL compiles and the semantic view has its tables, columns and joins (`sv-coverage-checker`); rows without SQL reported as unchecked | FAIL |
| Time | Time-relative questions with fixed answers; fixed-period questions with clock-relative SQL; periods with no year ("first quarter") | WARN |
| Data | Full mode: static SQL returns rows and the answer's numbers appear in today's data | WARN |
| Dynamic | SQL runs, result is small, template renders, empty-period template exists | FAIL |
| Hygiene | Same question in DEV and TEST; duplicates; unassigned splits; thin categories | FAIL |
| Grants | Judge models missing from `CORTEX_MODELS_ALLOWLIST` (scores silently 0) | WARN |

## Dynamic ground truth

For questions whose answer moves with the calendar or the data, store how to compute the answer
instead of the answer. Full schema, formats and examples: `references/gt-schema.md`.

```json
{
  "gt_mode": "dynamic",
  "gt_sql": "SELECT d.FISCAL_YEAR, SUM(o.AMOUNT) AS REVENUE FROM DB.S.ORDERS_FACT o JOIN DB.S.DIM_DATE d ON o.ORDER_DATE = d.CALENDAR_DATE WHERE d.FISCAL_YEAR = YEAR(DATEADD(month, 3, CURRENT_DATE())) GROUP BY 1",
  "gt_template": "Revenue for fiscal year FY{FISCAL_YEAR} to date is {REVENUE|money:0} (within ±0.5%). The answer must cover the fiscal year starting October 1, not the calendar year.",
  "gt_template_empty": "No revenue has been recorded yet for the current fiscal year. The agent should say so, not report another period.",
  "ground_truth_output": "A single revenue total for the current fiscal year to date, naming the fiscal year (starts October 1).",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}
```

`ground_truth_output` is the fallback rubric (the docs' guidance for live data), so the row is still
scored sensibly if anything reads the source table directly. The SQL and templates go through
`GT-INDEPENDENT-EVIDENCE` and `GT-FINAL-APPROVAL` once; each resolve after that needs no approval.

## Limits

- `ANSWERABLE` means the semantic view has the tables, columns and joins the SQL uses. It does not
  check metric definitions (gross vs net), fiscal flags, or tool routing. It is not a predicted score.
- Rows with only a text answer can't be coverage- or data-checked. The report counts them, and
  warns when they are the majority. Add `gt_sql` to analyst rows to make the check meaningful.
- Time detection is lexical. "How are we tracking against plan?" is implicitly current and won't be
  caught; Full mode's data check catches drift on any row that has SQL.
- The report never contains data rows: only counts, hashes, query IDs and the numbers from your own
  answers that weren't found. `--show-resolved` adds rendered dynamic answers for operator review.
- Dynamic SQL is guarded (one SELECT/WITH statement, no DML, no `SYSTEM$` calls) and executed with
  the caller's rights and a statement timeout.
- Post compares numbers. A failing row whose ground truth states no numbers (names, rankings,
  prose) is `UNVERIFIED`, not cleared or blamed; give such rows `gt_sql` and literal values.
- Post doesn't rescore. A repaired row is scored by the next run, and drifted rows stay out until
  re-run.
- `--threshold 1.0` checks every row short of full credit. That is cheap (one query per failing
  row) and catches partial-credit rows whose ground truth is wrong.
