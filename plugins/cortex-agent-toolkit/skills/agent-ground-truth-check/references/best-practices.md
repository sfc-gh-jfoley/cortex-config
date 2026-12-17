# Evaluation Best Practices

Distilled from Snowflake's
[Cortex Agent evaluations](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-evaluations)
page (reviewed 2026-12-17), with the ground-truth check that enforces each point. Re-read the page when
judge models or metric versions change; Snowflake announces those as unbundled behavior changes.

## Ground truth that a judge can score

| Practice | Check |
|---|---|
| `ground_truth_output` is fed to an LLM judge: write a plain-language rubric from literal, verifiable values (numbers, dates, names), not placeholders | `GT_PLACEHOLDER`, `GT_NO_LITERALS` |
| Known answers: state the value, the tolerance or rounding, the scope (date range, filters) and what to exclude. "Two readers would agree whether a reply meets the bar" | `GT_VALUE_MISMATCH` uses the answer's own ±N% |
| Live or changing data: the docs suggest describing what a correct answer should and shouldn't contain | Kept as the dynamic row's fallback; `gt_mode: dynamic` adds the actual number |
| Refusals and out-of-scope questions: say what the agent should do and that it shouldn't fabricate | — |
| Multi-fact investigations: list each fact and the explanations to avoid; logical consistency catches contradictions, ground truth catches coherent but wrong answers | — |
| Ground truth staleness is a documented limitation: "What was our revenue?" and "...for the first quarter?" drift; "between January and March of 2026" doesn't | `STALE_PRONE`, `UNANCHORED_PERIOD`, `TIME_MISMATCH`; dynamic rows |

## Tool metrics ground truth

| Practice | Check |
|---|---|
| `tool_name` is the name the agent sees in traces: the Cortex Analyst tool name (its semantic view name also matches), the Cortex Search service name, a custom tool's registered name, or the fixed names `web_search` and `agent_router` | `UNKNOWN_TOOL_NAME`, `LEGACY_TOOL_NAME` |
| `[]` means no tool should be called | Accepted |
| For Cortex Analyst, `tool_input` is the natural-language query the agent generates, not SQL you author; expected SQL and results go in `tool_output` | `TOOL_INPUT_IS_SQL` |
| `tool_input` and `tool_output` are judged semantically as text | `TOOL_OUTPUT_OBJECT` (INFO) |
| Tool selection accuracy is deterministic (no judge): if it moves between runs, the agent called different tools | — |
| TSA and TEA score only documented tool types; use answer correctness, logical consistency or a custom metric for others | — |

## Dataset mechanics

| Practice | Check |
|---|---|
| Ground truth is VARIANT. `OBJECT_CONSTRUCT` returns OBJECT: wrap it in `TO_VARIANT` or use `PARSE_JSON` | `GT_COLUMN_NOT_VARIANT`; the resolved table converts |
| One ground-truth object can serve several metrics; keys a metric doesn't use are ignored | `gt_*` keys rely on this |
| Custom metrics receive the entire ground-truth JSON through `{{ground_truth}}` | Why `gt_*` keys are stripped before any run |
| A dataset is created from a table. With `dataset:` in the YAML, START tries to create it on every run; for changed rows use a new `dataset_name` or `SYSTEM$CREATE_EVALUATION_DATASET` | Resolve always runs before the dataset is created |
| `source_metadata.type` is the case-sensitive constant `dataset` | `CONFIG_SOURCE_TYPE` |
| Each input is one turn; multi-turn context isn't carried | `CONTEXT_DEPENDENT` |

## Comparable scores

| Practice | Check |
|---|---|
| A run re-invokes the agent; it doesn't replay traces. Orchestration is non-deterministic, so pinned runs still vary | Loops reuse the resolved table (`--if-stale`) so only the agent varies |
| Pin a committed agent version (not live, not an alias) for runs you compare over time | `AGENT_VERSION_UNPINNED` (INFO) |
| Name the orchestration model instead of `auto` | `ORCHESTRATION_MODEL_AUTO` (INFO) |
| Pin metric versions; scores from different versions aren't comparable. `v3` (claude-sonnet-4-6 / openai-gpt-5.4) is current; `v1` (claude-4-sonnet) reached end-of-life on 2026-10-14 and pinned runs fail | `METRIC_VERSION_UNPINNED`, `METRIC_V1_EOL`, `JUDGE_MODEL_EOL` |
| Before gating CI/CD on a threshold, run the dataset several times to learn its normal range | The optimizer's multi-slot runs already do this |

## Access

| Practice | Check |
|---|---|
| Role needs a Cortex database role (CORTEX_USER, CORTEX_AGENT_USER, CORTEX_ANALYST_USER or CORTEX_REST_API_USER), EXECUTE TASK, USAGE on the agent's and data's database and schema, CREATE DATASET / FILE FORMAT / TASK on the run schema, USAGE and MONITOR on the agent, READ on the config stage, and access to every tool | agent-evaluation Phase 0.5 |
| With model access control on, a role without access to a judge model gets scores of 0 and no actionable error, even if `AI_COMPLETE` on that model works | `JUDGE_MODEL_NOT_ALLOWED` |
| No judge runs on Google Cloud; those accounts need `CORTEX_ENABLED_CROSS_REGION = 'ANY_REGION'` | — |

## Reading results after a run

| Practice | Check |
|---|---|
| `GET_AI_EVALUATION_DATA` returns one row per record and metric: `RECORD_ID`, `INPUT`, `OUTPUT`, `ERROR`, `GROUND_TRUTH`, `EVAL_AGG_SCORE`, `METRIC_STATUS` and `METRIC_CALLS` (`explanation`, `full_metadata.normalized_score`). It has no TEST_ID, so join on the question. Live runs (2026-12-17) differ from the docs: `GROUND_TRUTH` holds the `ground_truth_output` text, not the dataset JSON, and `METRIC_STATUS` uses `code`, not `status` | post maps by question; duplicates tie-break on the answer; both forms accepted; `UNMAPPED_RECORDS` |
| A dataset copies its rows when it is created; later runs on it never re-read the source table or view (verified 2026-12-17) | pre builds `_RESOLVED` before dataset creation; changed answers need a new dataset |
| A record with an error or a non-200 status (400: missing ground truth) wasn't scored; it isn't a wrong answer | post `UNSCORED` |
| A judge the role can't use scores 0 without an actionable error, which reads as a wrong answer | `JUDGE_MODEL_NOT_ALLOWED` (pre); post `ALL_ZERO_RUN` |
| A score is only as good as the ground truth it was judged against; check a failing row's ground truth against the data before changing the agent | post `GT_WRONG`, `GT_AND_AGENT_WRONG` |
| Each input runs as one trace; the trace's spans carry the tool calls and the SQL the agent ran (`GET_AI_OBSERVABILITY_EVENTS`; `ai.observability.record_id` equals the evaluation `RECORD_ID`). Each SQL tool call writes two spans: `SqlExecution_*` holds the complete statement, while the tool span's copy can reference CTEs it doesn't define. Span fields other than the run name and severity can change | post re-runs the last `SqlExecution` statement; a missing span is `UNAVAILABLE`, never a failure |
| An unfiltered `COUNT(*)`, or a filter that column statistics answer (`IS NOT NULL`), is served from metadata: `EXPLAIN` shows no table, so coverage can't be checked | `COVERAGE_UNKNOWN`; give such ground-truth SQL a filter the data must be read for |
| Judges vary run to run; repeat runs to learn the normal range before reading a difference as real | post `consistency` across runs |

## Known limitations that invalidate rows

| Limitation | Check |
|---|---|
| MCP server tools aren't called during evaluation runs | `MCP_TOOL_NOT_EVALUATED` |
| Session attributes and variables aren't passed, so agents that depend on them (including row access policies keyed on them) won't match production | `SESSION_DEPENDENT_SQL` |
| Code execution has no side effects; written files can't be evaluated | — |
| Throughput: if runs time out, split the dataset (for example by tool) | — |

## Cost

Each run pays for agent invocations, judge inference at the metric version's model rate, task and
metric warehouse time, and dataset storage. The check adds warehouse time only for the SQL it runs:
`EXPLAIN` compiles in Standard mode, and each static row's query in Full mode. Dynamic rows run
their SQL in every mode.
