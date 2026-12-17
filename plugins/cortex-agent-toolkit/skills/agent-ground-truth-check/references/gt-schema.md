# Ground Truth Schema

The eval table keeps the toolkit's canonical layout (`TEST_ID`, `TEST_CATEGORY`, `INPUT_QUERY`,
`GROUND_TRUTH VARIANT`, `SPLIT`). This page covers what goes inside `GROUND_TRUTH`.

Keys starting with `gt_` are **authoring keys**. The check reads them and strips them when it builds
`<EVAL_TABLE>_RESOLVED`, so no judge sees SQL or templates. Custom metrics receive the whole
ground-truth JSON through `{{ground_truth}}`, which is why the keys are removed rather than ignored.

## Static rows (the default)

```json
{
  "ground_truth_output": "Total revenue in FY2025 was $4,213,551.27 (within ±0.5%).",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}],
  "gt_sql": "SELECT SUM(o.AMOUNT) FROM DB.S.ORDERS_FACT o JOIN DB.S.DIM_DATE d ON o.ORDER_DATE = d.CALENDAR_DATE WHERE d.FISCAL_YEAR = 2025"
}
```

`gt_sql` is optional on static rows, and worth adding to every analyst row. It is what makes the
coverage check (does the semantic view have the tables, columns and joins?) and the Full-mode data
check (does the stored number still match the data?) possible. Without it a row is reported as
unchecked. The older location, `ground_truth_invocations[].tool_output.SQL`, is also read.

## Dynamic rows

Use for questions whose correct answer moves with the calendar or the data: "this year", "YTD",
"last month", "today", "latest". Store how to compute the answer, not the answer.

| Key | Required | Purpose |
|---|---|---|
| `gt_mode` | yes | `"dynamic"` |
| `gt_sql` | yes | One read-only `SELECT`/`WITH` statement that computes the answer |
| `gt_template` | yes | The answer text, with `{COLUMN}` placeholders filled from the result |
| `gt_template_empty` | when the period can be empty | Used when the query returns no rows or only NULLs (for example January 1 for "this year") |
| `ground_truth_output` | yes | A rubric fallback: what a correct answer contains, with no numbers. Used if anything reads the source table without resolving |
| `ground_truth_invocations` | as for static rows | Expected tools |

```json
{
  "gt_mode": "dynamic",
  "gt_sql": "SELECT d.FISCAL_YEAR, SUM(o.AMOUNT) AS REVENUE FROM DB.S.ORDERS_FACT o JOIN DB.S.DIM_DATE d ON o.ORDER_DATE = d.CALENDAR_DATE WHERE d.FISCAL_YEAR = YEAR(DATEADD(month, 3, CURRENT_DATE())) AND o.ORDER_DATE <= CURRENT_DATE() GROUP BY 1",
  "gt_template": "Revenue for fiscal year FY{FISCAL_YEAR} to date is {REVENUE|money:0} (within ±0.5%). The answer must cover the fiscal year that starts October 1, not the calendar year.",
  "gt_template_empty": "No revenue has been recorded yet for the current fiscal year. The agent should say so rather than report another period.",
  "ground_truth_output": "A single revenue total for the current fiscal year to date, naming the fiscal year (it starts October 1) and not the calendar year.",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}
```

### Writing the SQL

- One statement, `SELECT` or `WITH` only. DML, DDL, `CALL`, `EXECUTE IMMEDIATE` and `SYSTEM$`
  functions are rejected before anything runs.
- Use physical tables, fully qualified, so the coverage check can map them to the semantic view.
  A `SEMANTIC_VIEW(...)` query also works; it is compiled rather than structurally diffed.
- Encode the business definition of "current". If the agent's instructions say "this year" means
  the fiscal year, the SQL must too. This is exactly where agents fail, and the SQL is reviewed once
  by a subject-matter expert instead of re-checking a number every day.
- Return a small result: at most 1,000 rows, ideally one. Ground truth should be a few facts.
- `CURRENT_DATE()` uses the session `TIMEZONE`. The report records the check session's timezone;
  make it match the timezone of the user the evaluation runs as, or day and year boundaries can
  differ near midnight.
- Match what the agent can see. If data lands nightly, "today" has no rows until tomorrow; say so in
  `gt_template_empty`, or scope to the last loaded day.

### Template syntax

| Token | Renders |
|---|---|
| `{COL}` | Column `COL` from the first result row, plain (`2027`, `1234567.5`) |
| `{COL\|int}` | `1,234,568` |
| `{COL\|num:N}` | `1,234,567.50` (N decimals, default 2) |
| `{COL\|money:N}` | `$1,234,567.50` (N decimals, default 2) |
| `{COL\|money_compact:N}` | `$1.23M` |
| `{COL\|compact:N}` | `1.23M` |
| `{COL\|pct:N}` | `12.3%` from the fraction `0.123` (N decimals, default 1) |
| `{COL\|date}` | `2026-12-17` |
| `{COL\|raw}` | The value as returned |
| `{ROWS}` | Every row as `COL=value` pairs, first 25 rows |
| `{ROW_COUNT}` | Number of rows |
| `{TODAY}`, `{NOW}` | Session date and time at resolve |
| `{{`, `}}` | Literal braces |

Column names match case-insensitively. NULL renders as `none`. Unknown columns, unknown formats,
and number formats applied to text fail the row (`TEMPLATE_UNKNOWN_COLUMN`, `TEMPLATE_INVALID`,
`TEMPLATE_FORMAT_TYPE`).

Write the template the way the docs ask for any answer: literal values, the tolerance, the scope,
and what to exclude. Two readers should agree on whether a reply meets it.

### More examples

Orders today, with an empty-day answer:

```json
{
  "gt_mode": "dynamic",
  "gt_sql": "SELECT COUNT(*) AS ORDERS FROM DB.S.ORDERS_FACT WHERE ORDER_DATE = CURRENT_DATE()",
  "gt_template": "{ORDERS|int} orders were placed today ({TODAY}). The count must be for today only.",
  "ground_truth_output": "A whole-number count of orders placed today, scoped to today's date."
}
```

COUNT never returns zero rows, so no empty template is needed: zero orders renders as `0`.

Year-to-date revenue by region, as a list:

```json
{
  "gt_mode": "dynamic",
  "gt_sql": "SELECT REGION, SUM(AMOUNT) AS REVENUE FROM DB.S.ORDERS_FACT WHERE ORDER_DATE >= DATE_TRUNC('year', CURRENT_DATE()) GROUP BY 1 ORDER BY 2 DESC",
  "gt_template": "Calendar year-to-date revenue by region: {ROWS}. Values within ±1%; every region listed.",
  "ground_truth_output": "Revenue by region for the calendar year to date, listing every region with a dollar amount."
}
```

## Authoring workflow

1. Write `gt_sql` and `gt_template`. Run
   `gt_check.py pre --dry-run --mode full --show-resolved ...` to see the rendered answer.
2. Validate the SQL and template with independent evidence (`GT-INDEPENDENT-EVIDENCE`) and get
   operator approval (`GT-FINAL-APPROVAL`). This happens once; later resolves need no approval.
3. Insert with `PARSE_JSON` (or `TO_VARIANT(OBJECT_CONSTRUCT(...))`) so the column type is VARIANT:

```sql
INSERT INTO <DATABASE>.<SCHEMA>.<AGENT_NAME>_EVAL (TEST_CATEGORY, INPUT_QUERY, GROUND_TRUTH, SPLIT)
SELECT 'revenue', 'What is revenue for the current fiscal year?', PARSE_JSON($${
  "gt_mode": "dynamic",
  "gt_sql": "SELECT d.FISCAL_YEAR, SUM(o.AMOUNT) AS REVENUE FROM ... GROUP BY 1",
  "gt_template": "Revenue for fiscal year FY{FISCAL_YEAR} to date is {REVENUE|money:0} (within ±0.5%).",
  "gt_template_empty": "No revenue has been recorded yet for the current fiscal year.",
  "ground_truth_output": "A single revenue total for the current fiscal year to date, naming the fiscal year.",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}$$), NULL;
```

`$$` quoting avoids escaping the single quotes inside the SQL.

## What the resolved table contains

`<EVAL_TABLE>_RESOLVED` (transient) has every source column, with `GROUND_TRUTH` converted to
VARIANT and `gt_*` keys removed. Dynamic rows carry the rendered `ground_truth_output`. Five
provenance columns are added, which datasets ignore because only the query and ground-truth columns
are mapped:

| Column | Content |
|---|---|
| `GT_MODE` | `static` or `dynamic` |
| `GT_RESOLVED_AT` | When the dynamic answer was computed |
| `GT_RESULT_HASH` | Order-insensitive hash of the query result (used by `post` and `--if-stale`) |
| `GT_QUERY_ID` | Query ID of the resolving query |
| `GT_SQL` | The dynamic SQL, for `post` |

The table comment records the check version, epoch, source fingerprint, time, mode and counts.
