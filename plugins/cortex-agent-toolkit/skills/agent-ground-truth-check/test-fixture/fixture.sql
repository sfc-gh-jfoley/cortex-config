-- agent-ground-truth-check live fixture
-- Disposable objects for verifying the ground-truth check end to end. Creates DEMO_DB.GT_CHECK_TEST;
-- remove everything with teardown.sql. Edit DEMO_DB / COMPUTE_WH to suit the account, and run as
-- the role that runs evaluations. Never run this against a production schema.

USE WAREHOUSE COMPUTE_WH;
CREATE SCHEMA IF NOT EXISTS DEMO_DB.GT_CHECK_TEST;
USE SCHEMA DEMO_DB.GT_CHECK_TEST;

-- Calendar with a fiscal year starting October 1 (FY2026 = Oct 1 2025 - Sep 30 2026).
CREATE OR REPLACE TABLE DIM_DATE AS
SELECT d AS CALENDAR_DATE,
       YEAR(d) AS CALENDAR_YEAR,
       YEAR(DATEADD(month, 3, d)) AS FISCAL_YEAR
FROM (SELECT DATEADD(day, ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1,
                     DATEADD(year, -4, DATE_TRUNC('year', CURRENT_DATE())))::DATE AS d
      FROM TABLE(GENERATOR(ROWCOUNT => 1900)));

-- Orders over the last 1,000 days, deterministic amounts.
CREATE OR REPLACE TABLE ORDERS_FACT AS
SELECT n AS ORDER_ID,
       DATEADD(day, -MOD(n, 1000), CURRENT_DATE())::DATE AS ORDER_DATE,
       (MOD(n * 37, 500) + 10)::NUMBER(12, 2) AS AMOUNT
FROM (SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) AS n FROM TABLE(GENERATOR(ROWCOUNT => 5000)));

-- Not registered in the semantic view: drives NOT_ANSWERABLE.
CREATE OR REPLACE TABLE PRODUCTS (PRODUCT_ID NUMBER, NAME VARCHAR);
INSERT INTO PRODUCTS VALUES (1, 'Widget'), (2, 'Gadget');

CREATE OR REPLACE SEMANTIC VIEW DEMO_DB.GT_CHECK_TEST.SV_ORDERS
  TABLES (
    orders AS DEMO_DB.GT_CHECK_TEST.ORDERS_FACT PRIMARY KEY (ORDER_ID) COMMENT = 'Orders',
    dates AS DEMO_DB.GT_CHECK_TEST.DIM_DATE PRIMARY KEY (CALENDAR_DATE)
      COMMENT = 'Calendar; fiscal year N runs Oct 1 of N-1 to Sep 30 of N'
  )
  RELATIONSHIPS (
    orders_to_dates AS orders (ORDER_DATE) REFERENCES dates (CALENDAR_DATE)
  )
  DIMENSIONS (
    orders.ORDER_DATE AS ORDER_DATE COMMENT = 'Order date',
    dates.FISCAL_YEAR AS FISCAL_YEAR COMMENT = 'Fiscal year (starts October 1)',
    dates.CALENDAR_YEAR AS CALENDAR_YEAR COMMENT = 'Calendar year'
  )
  METRICS (
    orders.REVENUE AS SUM(AMOUNT) COMMENT = 'Total revenue',
    orders.ORDER_COUNT AS COUNT(ORDER_ID) COMMENT = 'Number of orders'
  )
  COMMENT = 'agent-ground-truth-check live fixture';

CREATE OR REPLACE AGENT DEMO_DB.GT_CHECK_TEST.GTC_AGENT
  FROM SPECIFICATION $$
  models:
    orchestration: "claude-sonnet-4-6"
  instructions:
    orchestration: "The fiscal year runs October 1 to September 30; FY N ends September 30 of year N. 'This year', 'current year' and 'YTD' mean the current fiscal year unless the user says calendar year."
    response: "State the number and the period it covers."
  tools:
    - tool_spec:
        type: "cortex_analyst_text_to_sql"
        name: "orders_analyst"
        description: "Revenue and order counts by order date, calendar year and fiscal year."
  tool_resources:
    orders_analyst:
      semantic_view: "DEMO_DB.GT_CHECK_TEST.SV_ORDERS"
      execution_environment:
        type: "warehouse"
        warehouse: "COMPUTE_WH"
  $$;

CREATE OR REPLACE TABLE GTC_AGENT_EVAL (
    TEST_ID        NUMBER(38, 0),
    TEST_CATEGORY  VARCHAR,
    INPUT_QUERY    VARCHAR,
    GROUND_TRUTH   VARIANT,
    SPLIT          VARCHAR
);

-- 1  Static, correct: answer computed from the fixture's own data. Expect: passes, data MATCH.
INSERT INTO GTC_AGENT_EVAL
SELECT 1, 'revenue', 'What was total revenue in fiscal year ' || FY || '?',
       TO_VARIANT(OBJECT_CONSTRUCT(
         'ground_truth_output', 'Total revenue in FY' || FY || ' was ' || TRIM(TO_VARCHAR(REV, '$999,999,990.00')) || ' (within ±0.5%).',
         'gt_sql', 'SELECT SUM(o.AMOUNT) AS REVENUE FROM DEMO_DB.GT_CHECK_TEST.ORDERS_FACT o JOIN DEMO_DB.GT_CHECK_TEST.DIM_DATE d ON o.ORDER_DATE = d.CALENDAR_DATE WHERE d.FISCAL_YEAR = ' || FY,
         'ground_truth_invocations', ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('tool_name', 'orders_analyst')))),
       'TRAIN'
FROM (SELECT d.FISCAL_YEAR AS FY, SUM(o.AMOUNT) AS REV
      FROM ORDERS_FACT o JOIN DIM_DATE d ON o.ORDER_DATE = d.CALENDAR_DATE
      WHERE d.FISCAL_YEAR = YEAR(DATEADD(month, 3, CURRENT_DATE())) - 1 GROUP BY 1);

INSERT INTO GTC_AGENT_EVAL
-- 2  Dynamic: current fiscal year revenue. Expect: resolves; rendered answer in _RESOLVED.
SELECT 2, 'revenue', 'What is revenue for the current fiscal year?', PARSE_JSON($${
  "gt_mode": "dynamic",
  "gt_sql": "SELECT d.FISCAL_YEAR, SUM(o.AMOUNT) AS REVENUE FROM DEMO_DB.GT_CHECK_TEST.ORDERS_FACT o JOIN DEMO_DB.GT_CHECK_TEST.DIM_DATE d ON o.ORDER_DATE = d.CALENDAR_DATE WHERE d.FISCAL_YEAR = YEAR(DATEADD(month, 3, CURRENT_DATE())) GROUP BY 1",
  "gt_template": "Revenue for fiscal year FY{FISCAL_YEAR} to date is {REVENUE|money:2} (within ±0.5%). The answer must cover the fiscal year that starts October 1, not the calendar year.",
  "gt_template_empty": "No revenue has been recorded yet for the current fiscal year.",
  "ground_truth_output": "A single revenue total for the current fiscal year to date, naming the fiscal year (starts October 1).",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}$$), 'VALIDATION'
-- 3  SQL that doesn't compile. Expect: FAIL GT_SQL_DOES_NOT_COMPILE.
UNION ALL SELECT 3, 'revenue', 'What was the average discount in fiscal year 2025?', PARSE_JSON($${
  "ground_truth_output": "The average discount in FY2025 was 5%.",
  "gt_sql": "SELECT AVG(DISCOUNT) FROM DEMO_DB.GT_CHECK_TEST.ORDERS_FACT",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}$$), 'TRAIN'
-- 4  Table outside the semantic view. Expect: FAIL NOT_ANSWERABLE (TABLE_NOT_REGISTERED). The LIKE
--    filter makes the plan scan the table; COUNT(*) with no filter, or one that column statistics
--    answer (IS NOT NULL), is served from metadata and the plan shows no table (COVERAGE_UNKNOWN).
UNION ALL SELECT 4, 'catalog', 'How many products were in the catalog in 2026?', PARSE_JSON($${
  "ground_truth_output": "There were 2 products in 2026.",
  "gt_sql": "SELECT COUNT(*) AS PRODUCTS FROM DEMO_DB.GT_CHECK_TEST.PRODUCTS WHERE NAME ILIKE '%e%'",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}$$), 'VALIDATION'
-- 5  Legacy tool name. Expect: FAIL LEGACY_TOOL_NAME.
UNION ALL SELECT 5, 'orders', 'How many orders were placed in fiscal year 2025?', PARSE_JSON($${
  "ground_truth_output": "1,825 orders were placed in FY2025.",
  "ground_truth_invocations": [{"tool_name": "cortex_analyst_text_to_sql"}]
}$$), 'TRAIN'
-- 6  Time-relative question with a fixed answer. Expect: WARN STALE_PRONE.
UNION ALL SELECT 6, 'orders', 'How many orders did we get this month?', PARSE_JSON($${
  "ground_truth_output": "There were 42 orders this month.",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}$$), 'VALIDATION'
-- 7, 8  Same question in DEV and TEST. Expect: FAIL SPLIT_LEAK on both.
UNION ALL SELECT 7, 'revenue', 'What was revenue in calendar year 2024?', PARSE_JSON($${
  "ground_truth_output": "Revenue in calendar year 2024 is in the data.",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}$$), 'TRAIN'
UNION ALL SELECT 8, 'revenue', 'What was revenue in calendar year 2024?', PARSE_JSON($${
  "ground_truth_output": "Revenue in calendar year 2024 is in the data.",
  "ground_truth_invocations": [{"tool_name": "orders_analyst"}]
}$$), 'VALIDATION';

-- 9  Stored value contradicts the data (last calendar year, fully inside the order history).
--    Expect (Full mode): WARN GT_VALUE_MISMATCH.
INSERT INTO GTC_AGENT_EVAL
SELECT 9, 'revenue', 'What was revenue in calendar year ' || Y || '?',
       TO_VARIANT(OBJECT_CONSTRUCT(
         'ground_truth_output', 'Revenue in calendar year ' || Y || ' was $1.00.',
         'gt_sql', 'SELECT SUM(o.AMOUNT) AS REVENUE FROM DEMO_DB.GT_CHECK_TEST.ORDERS_FACT o JOIN DEMO_DB.GT_CHECK_TEST.DIM_DATE d ON o.ORDER_DATE = d.CALENDAR_DATE WHERE d.CALENDAR_YEAR = ' || Y,
         'ground_truth_invocations', ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('tool_name', 'orders_analyst')))),
       'TRAIN'
FROM (SELECT YEAR(CURRENT_DATE()) - 1 AS Y);

-- Verification, from skills/agent-ground-truth-check (C = connection name):
--   1. triage   --connection C --eval-table DEMO_DB.GT_CHECK_TEST.GTC_AGENT_EVAL
--        expect recommended_mode full ("no ground-truth check on record"), stats.dynamic 1, stats.stale_prone 1
--   2. pre --dry-run ... --agent DEMO_DB.GT_CHECK_TEST.GTC_AGENT --mode full
--        expect ROW_FAILURES: 3 GT_SQL_DOES_NOT_COMPILE, 4 NOT_ANSWERABLE, 5 LEGACY_TOOL_NAME,
--        7 and 8 SPLIT_LEAK; WARN 6 STALE_PRONE, 9 GT_VALUE_MISMATCH, THIN_CATEGORY; exit 2; no writes
--   3. INTERACTIVE path: pre ... --mode full --exclude 3,4,5,8 --show-resolved
--        expect PROCEED_WITH_WARNINGS (excluding 8 clears 7's leak); GTC_AGENT_EVAL_RESOLVED has
--        5 rows; row 2 rendered with this fiscal year's revenue
--      AUTONOMOUS path: pre ... --mode full --auto-exclude
--        expect BLOCKED TOO_MANY_EXCLUSIONS (4 of 9 rows > 25%); then with --max-exclude-share 0.5:
--        exclusions.auto = 3, 4, 5, 8 (7 kept), rows recorded in GTC_AGENT_EVAL_GT_ISSUES
--   3b. triage ... -> recommended_mode skip (checked, unchanged); pre --mode skip keeps 3,4,5,8 out
--   3c. UPDATE row 5 to tool_name orders_analyst; pre --mode skip -> row 5 back in (hash changed)
--   4. Checks:  SELECT HASH_AGG(*) FROM GTC_AGENT_EVAL                 -- unchanged by pre
--               SELECT COUNT_IF(GROUND_TRUTH::VARCHAR ILIKE '%"gt\\_%') FROM GTC_AGENT_EVAL_RESOLVED  -- 0
--   5. pre      ... --mode skip --if-stale --exclude 3,4,5,8   -- expect status FRESH, no writes
--   6. INSERT INTO ORDERS_FACT VALUES (999999, CURRENT_DATE(), 100);
--      pre      ... --mode skip --if-stale --exclude 3,4,5,8   -- expect REBUILT, epoch_changed true
--   7. Dataset copy check: create a dataset from a view over _RESOLVED, change row 9's answer, START a
--      second run on the same dataset. Expect GET_AI_EVALUATION_DATA.GROUND_TRUTH unchanged (verified
--      2026-12-17): a dataset copies its rows when created, so pre runs before dataset creation and
--      changed answers need a new dataset.
--   8. Post: run one eval over _RESOLVED with rows 1, 2, 6 and 9 (answer_correctness), then
--        post ... --agent DEMO_DB.GT_CHECK_TEST.GTC_AGENT --run-name <RUN> --summary
--          expect FAILURES, an ask block, no writes
--        post ... --agent DEMO_DB.GT_CHECK_TEST.GTC_AGENT --run-name <RUN>
--          expect row 9 GT_WRONG when the agent reports the real total (its stored value contradicts
--          the data); 1 and 2 pass; agent_sql SAME_RESULT or DIFFERENT_RESULT (not UNAVAILABLE), which
--          confirms the record ID joins the trace spans and the SQL attribute is populated; rows in
--          GTC_AGENT_EVAL_GT_ISSUES with SOURCE = 'post'
--        post ... --run-name <RUN> --auto-exclude; then pre --mode skip -> row 9 in exclusions.post
