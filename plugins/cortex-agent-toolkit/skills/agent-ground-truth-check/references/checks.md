# Ground-Truth Checks

Every finding has a `code`, a `severity`, a `layer`, a `detail`, and a `test_id` for row-level
findings. Severity decides the gate:

| Severity | Gate | Effect |
|---|---|---|
| BLOCKER | `GT-CHECK-BLOCKER` (TERMINATE) | The run must not start; nothing is written |
| FAIL | `GT-CHECK-ROW-FAIL` (AUTO_RESOLVE) | INTERACTIVE: fix the row or `--exclude` it. AUTONOMOUS: `--auto-exclude` leaves it out and records it |
| WARN | `GT-CHECK-WARN-PROCEED` (AUTO_RESOLVE) | Proceed; counts logged |
| INFO | — | Reported only |

Which layers run depends on the mode chosen at `GT-CHECK-PRE-ASK`: **skip** runs setup,
config, grants and dynamic rows; **standard** adds format, time, coverage and hygiene for every row;
**full** adds the data check on static rows.

Row-level FAIL and WARN findings, and every exclusion, are written to
`<EVAL_TABLE>_GT_ISSUES` (`TEST_ID, CODE, SEVERITY, LAYER, DETAIL, EXCLUDED_BY, GT_HASH, SOURCE,
RUN_NAME, MODE, EPOCH, RECORDED_AT`). `EXCLUDED_BY` is `operator`, `pre` (auto-excluded by pre), `post` (excluded by post) or NULL
(still in the run). `GT_HASH` ties a record to the row's question and ground truth at the time;
editing the row lapses its exclusion. Query it for the repair list:

```sql
SELECT TEST_ID, CODE, SEVERITY, DETAIL, EXCLUDED_BY
FROM <EVAL_TABLE>_GT_ISSUES
ORDER BY EXCLUDED_BY NULLS LAST, SEVERITY, TEST_ID;
```

## Setup

| Code | Severity | Means | Fix |
|---|---|---|---|
| `EVAL_TABLE_NOT_FOUND` | BLOCKER | Table missing or not visible to the role | Check the name and grants |
| `SOURCE_IS_RESOLVED` | BLOCKER | `--eval-table` points at a `_RESOLVED` copy | Pass the source table |
| `MISSING_COLUMN` | BLOCKER | No ID, `INPUT_QUERY` or `GROUND_TRUTH` column | Use the canonical schema, or `--id-column` |
| `PROVENANCE_COLUMN_CONFLICT` | BLOCKER | Source already has a `GT_MODE`/`GT_SQL`/... column | Rename it |
| `EMPTY_DATASET` | BLOCKER | No rows | Add rows |
| `MISSING_ID` | BLOCKER | Rows without an ID can't be excluded or joined back to results | Fill the IDs |
| `TOO_MANY_EXCLUSIONS` | BLOCKER | `--auto-exclude` would leave out more than `--max-exclude-share` (default 25%) of rows; an eval on the rest says little | Repair the ground truth (see the issues table), or raise the limit deliberately |
| `GT_COLUMN_NOT_VARIANT` | WARN | `GROUND_TRUTH` is OBJECT or VARCHAR; docs specify VARIANT | The resolved table converts it; fix the source when convenient |
| `AGENT_NOT_FOUND` | BLOCKER | `DESCRIBE AGENT` failed | Check the name and USAGE |
| `AGENT_SPEC_UNPARSEABLE` | BLOCKER | Spec isn't JSON or YAML | Inspect the spec |
| `SCHEMA_MISMATCH` | BLOCKER | Eval table not in the agent's database and schema; every metric fails with "Metric failed" | Move the table |
| `NO_TOOL_WAREHOUSE` | BLOCKER | An analyst tool lacks `execution_environment.warehouse`; runs fail with 399504 | Fix the spec (agent-ddl) |
| `SV_MISSING` | BLOCKER | A tool's semantic view isn't visible | Create it or grant access |
| `SV_NAME_UNCHECKED` | INFO | Semantic view name isn't a plain 3-part name | — |
| `ORCHESTRATION_MODEL_AUTO` | INFO | No explicit orchestration model; a model change can look like agent variance | Name the model |
| `WAREHOUSE_UNAVAILABLE` | WARN | Couldn't `USE WAREHOUSE`; SQL checks may fail | Pass `--warehouse` |
| `VIEW_MISSING` | WARN | A `--views` view doesn't exist yet | Create it over `_RESOLVED` |
| `VIEW_NOT_ON_RESOLVED` | BLOCKER with dynamic rows, else WARN | A launch view reads the source table, so dynamic rows would be scored against the fallback rubric | `CREATE OR REPLACE VIEW ... AS SELECT * FROM <EVAL_TABLE>_RESOLVED WHERE ...` |
| `EXCLUDE_UNKNOWN_ID` | WARN | `--exclude` names an ID that isn't in the table | Check the IDs |
| `EXCLUDED_BY_OPERATOR`, `EXCLUDED` | INFO | Issues-table record for an excluded row with no current finding | — |
| `RESOLVED_TABLE_MISSING` | BLOCKER | `post` before any `pre` | Run `pre` |

## Config (`--config`)

| Code | Severity | Means | Fix |
|---|---|---|---|
| `CONFIG_UNREADABLE` | BLOCKER | YAML can't be read | Fix the file |
| `CONFIG_SOURCE_TYPE` | BLOCKER | `source_metadata.type` isn't lowercase `dataset` | Use `dataset` |
| `METRIC_V1_EOL` | BLOCKER | A metric pins `v1`; its judge reached end-of-life on 2026-10-14 and runs fail | Pin `v3` |
| `JUDGE_MODEL_EOL` | BLOCKER | A custom metric uses `claude-4-sonnet` | Use `claude-sonnet-4-6` or `openai-gpt-5.4` |
| `CONFIG_READS_UNRESOLVED` | BLOCKER | `dataset.table_name` is the source table and the dataset has dynamic rows | Point it at `_RESOLVED` or a view over it |
| `METRIC_VERSION_UNPINNED` | WARN | A metric uses `auto` or no version; scores from different versions aren't comparable | Pin `v3` |
| `CUSTOM_METRIC_MODEL_UNPINNED` | WARN | Custom metric without `model`; the default rolls forward | Set `model` |
| `AGENT_VERSION_UNPINNED` | INFO | Evaluating the live version | Pin a committed version for runs you compare over time |

## Grants

| Code | Severity | Means | Fix |
|---|---|---|---|
| `JUDGE_MODEL_NOT_ALLOWED` | WARN | `CORTEX_MODELS_ALLOWLIST` lists no judge for the metric version; a denied judge returns 0 with no actionable error | Allow the model, or grant it through model RBAC |
| `GRANT_CHECK_UNAVAILABLE` | INFO | Couldn't read the parameter | Verify judge access manually |

Role grants (CORTEX_USER, IMPERSONATE, MONITOR, CREATE DATASET) stay in agent-evaluation Phase 0.5.

## Format (per row)

| Code | Severity | Means | Fix |
|---|---|---|---|
| `MISSING_ID`, `DUPLICATE_ID` | BLOCKER / FAIL | ID missing (blocker) or shared (auto-exclude drops every row with that ID; there's no way to tell which is right) | Fix IDs |
| `EMPTY_QUESTION` | FAIL | Blank `INPUT_QUERY` | Fill it |
| `CONTEXT_DEPENDENT` | WARN | Reads like a follow-up ("and for 2024?"); each input runs as one turn | Make the question self-contained |
| `GT_INVALID_JSON` | FAIL | `GROUND_TRUTH` isn't a JSON object | Fix the JSON |
| `GT_MISSING_OUTPUT` | FAIL | Missing or blank `ground_truth_output` (numeric 0 is a valid answer) | Write the answer |
| `GT_MODE_INVALID` | FAIL | `gt_mode` isn't `static` or `dynamic` | Fix it |
| `GT_PLACEHOLDER` | FAIL / WARN | `{placeholder}` or `<value>` in the answer (FAIL); TBD/TODO/??? (WARN). The judge needs literal values | Write values, or make the row dynamic |
| `GT_NO_LITERALS` | WARN | Data question with a prose-only answer; prose rubrics score 0 against data | Add the actual numbers, dates or names |
| `DYNAMIC_NO_SQL`, `DYNAMIC_NO_TEMPLATE`, `DYNAMIC_NO_FALLBACK` | FAIL | A required dynamic key is missing | See `gt-schema.md` |
| `TEMPLATE_INVALID` | FAIL | Malformed placeholder or unknown format | Fix the template |
| `GT_INVOCATIONS_NOT_ARRAY`, `GT_INVOCATION_NO_TOOL_NAME` | FAIL | `ground_truth_invocations` malformed | Use an array of objects with `tool_name`; `[]` means no tools |
| `UNKNOWN_TOOL_NAME` | FAIL | Not a tool of this agent. Accepted: tool name, an analyst tool's semantic view name, a search tool's service name, `web_search`, `agent_router` | Use a configured name |
| `LEGACY_TOOL_NAME` | FAIL | `cortex_analyst_text_to_sql` is a type, not a name | Use `tools[].tool_spec.name` |
| `INTERNAL_TOOL_NAME` | WARN | `system_execute_sql` is internal | Use the configured tool name unless you saw it in run explanations |
| `MCP_TOOL_NOT_EVALUATED` | FAIL | Evaluation runs don't call MCP tools | Evaluate MCP behavior elsewhere |
| `TOOL_INPUT_IS_SQL` | WARN | Analyst `tool_input` is the natural-language query the agent sends | Move SQL to `tool_output` |
| `TOOL_OUTPUT_OBJECT` | INFO | Docs define `tool_output` as a string; the object form is still read | Optional |
| `SQL_NOT_READ_ONLY` | FAIL (dynamic) / WARN (static) | Ground-truth SQL isn't one read-only statement; it is never run | Rewrite as one `SELECT` |
| `SESSION_DEPENDENT_SQL` | WARN | SQL reads session variables, role or user; eval runs don't pass session attributes, so results differ from production | Remove the dependency, or don't evaluate this row |

## Time

| Code | Severity | Means | Fix |
|---|---|---|---|
| `STALE_PRONE` | WARN | Time-relative question with a fixed answer | `gt_mode: dynamic`, or anchor the question to absolute dates |
| `TIME_MISMATCH` | WARN | Relative question with fixed-date SQL, or a fixed-period question with clock-relative SQL | Make question and SQL agree |
| `UNANCHORED_PERIOD` | WARN | A period with no year ("first quarter") drifts every year | Add the year |
| `RUBRIC_ONLY_RELATIVE` | INFO | Relative question with a rubric-only answer: won't go stale, can't catch a wrong number | Consider dynamic |
| `WEAK_TIME_SIGNAL` | INFO | "latest", "current", "recent" with a fixed answer | Confirm it can't go stale |
| `DYNAMIC_NOT_NEEDED` | INFO | Dynamic row whose question names a fixed period | Static is enough unless data is restated |

## Coverage

| Code | Severity | Means | Fix |
|---|---|---|---|
| `GT_SQL_DOES_NOT_COMPILE` | FAIL | `EXPLAIN` fails: invalid column, missing object, no privilege | Fix the SQL, or the object it moved to |
| `NOT_ANSWERABLE` | FAIL | Semantic view lacks a table (`TABLE_NOT_REGISTERED`), column (`COLUMN_NOT_EXPOSED`) or join (`RELATIONSHIP_MISSING`) the SQL needs | Fix the view (sv-coverage-checker "Fix and iterate"), or the question |
| `COVERAGE_UNKNOWN` | WARN | Checker couldn't parse the plan (lateral/asof joins, CTE-only plans) | Review manually |
| `COVERAGE_CHECKER_UNAVAILABLE` | WARN | `semantic-view-toolkit` not found; SQL only compiled | `--coverage-module` or `SV_COVERAGE_CHECKER_PATH` |
| `SV_DDL_UNREADABLE` | WARN | `GET_DDL` on the semantic view failed | Grant access to the view |
| `COVERAGE_ERROR` | WARN | Checker raised an error for a view | Inspect the detail |
| `COVERAGE_MOSTLY_UNCHECKED` | WARN | Most rows have no checkable SQL | Add `gt_sql` to analyst rows |

The report's `coverage.unchecked` counts why rows weren't checked: `NO_SQL`, `NOT_ANALYST_TOOL`,
`NO_EXPECTED_TOOL`, `SEMANTIC_MODEL_FILE`, `CHECKER_UNAVAILABLE`, `SV_DDL_UNREADABLE`.

## Data (Full mode, static rows with SQL)

| Code | Severity | Means | Fix |
|---|---|---|---|
| `GT_SQL_ERROR` | FAIL | SQL compiles but fails at run time | Fix the SQL |
| `GT_SQL_TIMEOUT` | WARN | Exceeded `--timeout` | Raise it, or simplify |
| `GT_SQL_NO_ROWS`, `GT_SQL_ALL_NULL` | WARN | Nothing to compare | Check scope and filters |
| `GT_VALUE_MISMATCH` | WARN | Numbers in the answer don't appear in today's result (tolerance: the answer's own ±N%, else 1%, plus display rounding) | Re-validate the answer, or make the row dynamic |

## Dynamic rows (every mode)

| Code | Severity | Means | Fix |
|---|---|---|---|
| `DYNAMIC_SQL_ERROR` | FAIL | Query failed | Fix the SQL |
| `DYNAMIC_RESULT_TOO_LARGE` | FAIL | More than 1,000 rows | Aggregate |
| `DYNAMIC_EMPTY_RESULT` | FAIL | No rows (or all NULL) and no `gt_template_empty` | Add an empty-period answer |
| `TEMPLATE_UNKNOWN_COLUMN` | FAIL | Placeholder isn't a result column, or a column is used in the empty template | Fix names |
| `TEMPLATE_FORMAT_TYPE` | FAIL | Number format on a non-number | Use `raw` or cast in SQL |
| `DYNAMIC_RENDERED_BLANK` | FAIL | Template rendered to nothing | Fix the template |
| `TEMPLATE_ROWS_TRUNCATED` | WARN | `{ROWS}` showed 25 rows of more | Aggregate or filter |

## Hygiene

| Code | Severity | Means | Fix |
|---|---|---|---|
| `SPLIT_LEAK` | FAIL | Same question (normalized) in DEV and TEST; TEST is no longer held out. `--auto-exclude` keeps the lowest-ID copy and leaves the others out | Keep one copy |
| `DUPLICATE_QUESTION` | WARN | Duplicate within a split | Remove one |
| `NEAR_DUPLICATE_ACROSS_SPLITS` | WARN | Over 90% token overlap across splits | Review |
| `UNASSIGNED_SPLIT` | WARN | Some rows have no SPLIT | eval-data Workflow A or C |
| `THIN_CATEGORY` | WARN | Fewer than 3 questions per split in a category | eval-data Workflow D |
| `HYGIENE_SKIPPED` | INFO | Near-duplicate scan skipped above 3,000 rows | — |

## Post (after a run)

Classes, routes and the decision are in `SKILL.md` (Post). Each row in the report carries
`evidence`: `gt_vs_data`, `gt_values_not_in_data`, `drift` (`STABLE`, `DRIFTED`,
`CHANGED_SINCE_CHECK`, `UNKNOWN`) and query IDs, plus per failing run the agent's
`gt_values_not_stated`, `vs_data` and `agent_sql` (`SAME_RESULT`, `DIFFERENT_RESULT`, `ERROR`,
`UNAVAILABLE`, `SKIPPED`). Like pre, the report never contains data rows.

| Code | Severity | Means | Fix |
|---|---|---|---|
| `AGENT_REQUIRED` | BLOCKER | `--run-name` without `--agent` | Pass the agent |
| `RUN_NOT_FOUND` | BLOCKER | No records for a run (wrong name, wrong agent for an `AGENT=RUN` entry, or no MONITOR) | Check the run name and grants |
| `NO_CORRECTNESS_METRIC` | WARN | The run has no `answer_correctness` or `factual_correctness_verdict` results; nothing to check | Run a correctness metric |
| `UNMAPPED_RECORDS` | WARN | Records whose question matches no row: the table changed after the run, or duplicates couldn't be told apart | Re-run, or fix duplicates |
| `ALL_ZERO_RUN` | WARN | Every scored record in a run scored 0, the signature of a judge the role can't use | Check `CORTEX_MODELS_ALLOWLIST` before analyzing |
| `TRACE_UNAVAILABLE` | INFO | The run's trace spans couldn't be read; agent SQL isn't compared | Grant MONITOR, or pass `--no-trace` |
| `RESOLVED_TABLE_MISSING` | BLOCKER | `post` before any `pre` | Run `pre` |

Post records each classified row in `<EVAL_TABLE>_GT_ISSUES` with `CODE` = the class, `SOURCE =
'post'` and `RUN_NAME` = the run labels. Severity there: `GT_WRONG` and `GT_AND_AGENT_WRONG` FAIL,
`JUDGE_FALSE_NEGATIVE` and `UNVERIFIED` WARN, the rest INFO.
