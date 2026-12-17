import importlib.util
import json
import re
import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/agent-ground-truth-check/scripts"
sys.path.insert(0, str(SCRIPTS))


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gtc = load("gtc_common")
gt_check = load("gt_check")

SPEC = {
    "models": {"orchestration": "claude-sonnet-4-6"},
    "tools": [
        {"tool_spec": {"type": "cortex_analyst_text_to_sql", "name": "orders_analyst", "description": "orders"}},
        {"tool_spec": {"type": "cortex_search", "name": "policy_search", "description": "docs"}},
        {"tool_spec": {"type": "mcp", "name": "crm_mcp", "description": "crm"}},
    ],
    "tool_resources": {
        "orders_analyst": {"semantic_view": "DB.S.SV_ORDERS",
                           "execution_environment": {"type": "warehouse", "warehouse": "WH"}},
        "policy_search": {"name": "DB.S.POLICY_SVC"},
    },
}
CATALOG = gtc.tool_catalog(SPEC)
CTX = {"today": "2026-12-17", "now": "2026-12-17 10:00 +00:00", "resolved_at": "2026-12-17T10:00:00.000+00:00"}


def codes(findings):
    return {f["code"] for f in findings}


def row(tid, question, gt, split=None, category=None):
    return {"id": tid, "question": question, "gt": gt, "gt_error": None, "split": split, "category": category}


class ClassifierContracts(unittest.TestCase):
    def test_question_classes(self):
        cases = {
            "What was our revenue for 2017?": "absolute",
            "What is the revenue for the current year?": "relative",
            "Revenue YTD by region": "relative",
            "Orders in the past 30 days": "relative",
            "What was revenue for the first quarter?": "unanchored",
            "Revenue in the last quarter of 2025": "absolute",
            "Compare this year with 2024": "relative",
            "Show the latest orders": "weak",
            "May I see churn by region?": "none",
        }
        for question, expected in cases.items():
            with self.subTest(question=question):
                self.assertEqual(gtc.classify_question(question)["class"], expected)

    def test_sql_classes(self):
        self.assertEqual(gtc.classify_sql("SELECT 1 FROM t WHERE YEAR(d) = YEAR(CURRENT_DATE())"), "relative")
        self.assertEqual(gtc.classify_sql("SELECT 1 FROM t WHERE d >= '2025-01-01'"), "absolute")
        self.assertEqual(gtc.classify_sql("SELECT 1 FROM t WHERE FISCAL_YEAR = 2026"), "absolute")
        self.assertEqual(gtc.classify_sql("SELECT 1 -- CURRENT_DATE\nFROM t"), "none")
        self.assertEqual(gtc.classify_sql("SELECT 1 FROM d WHERE IS_CURRENT_FISCAL_YEAR"), "relative")
        self.assertEqual(gtc.classify_sql("SELECT 1 FROM t WHERE d > '2024-01-01' AND d <= CURRENT_DATE"), "mixed")

    def test_time_findings(self):
        static = {"ground_truth_output": "Revenue this year is $4.2M."}
        relative_sql = "SELECT SUM(a) FROM t WHERE YEAR(d) = YEAR(CURRENT_DATE())"
        _, _, out = gtc.time_findings(1, "What is revenue this year?", static, relative_sql)
        self.assertIn("STALE_PRONE", codes(out))
        _, _, out = gtc.time_findings(1, "What is revenue this year?", dict(static, gt_mode="dynamic"), relative_sql)
        self.assertEqual(out, [])
        _, _, out = gtc.time_findings(1, "Revenue for 2017?", {"ground_truth_output": "$1"}, relative_sql)
        self.assertIn("TIME_MISMATCH", codes(out))
        _, _, out = gtc.time_findings(1, "Revenue for the first quarter?", {"ground_truth_output": "$1"}, None)
        self.assertEqual([f["severity"] for f in out], ["WARN"])
        _, _, out = gtc.time_findings(1, "Orders today?", {"ground_truth_output": "A whole-number count."}, None)
        self.assertEqual(codes(out), {"RUBRIC_ONLY_RELATIVE"})


class SqlGuardContracts(unittest.TestCase):
    def test_allows_read_only(self):
        for sql in ["SELECT 1", "with x as (select 1) select * from x;", "(SELECT 1)",
                    "SELECT 'drop table x' AS note -- delete me\nFROM t",
                    "SELECT created_at, update_date FROM t ORDER BY 1 DESC"]:
            with self.subTest(sql=sql):
                self.assertIsNone(gtc.read_only_problem(sql))

    def test_rejects_writes(self):
        for sql in ["DELETE FROM t", "SELECT 1; DROP TABLE t", "CALL p()", "EXECUTE IMMEDIATE 'x'",
                    "SELECT SYSTEM$CANCEL_ALL_QUERIES(1)", "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
                    "MERGE INTO t USING s ON 1=1 WHEN MATCHED THEN DELETE", ""]:
            with self.subTest(sql=sql):
                self.assertIsNotNone(gtc.read_only_problem(sql))

    def test_session_dependence(self):
        self.assertTrue(gtc.session_dependent("SELECT * FROM t WHERE region = $REGION"))
        self.assertTrue(gtc.session_dependent("SELECT * FROM t WHERE owner = CURRENT_USER()"))
        self.assertFalse(gtc.session_dependent("SELECT '$5' AS price, $$x$$ AS y FROM t"))


class TemplateContracts(unittest.TestCase):
    def test_formats(self):
        cols, rows = ["FY", "REV", "SHARE", "D"], [[2027, Decimal("1234567.891"), 0.1234, Decimal("2.50")]]
        text = gtc.render_template("FY{FY} {REV|money:0} {REV|money_compact} {SHARE|pct} {REV|int} {D|num:1} {D} "
                                  "{{x}} {ROW_COUNT} {TODAY}", cols, rows, CTX)
        self.assertEqual(text, "FY2027 $1,234,568 $1.23M 12.3% 1,234,568 2.5 2.5 {x} 1 2026-12-17")

    def test_zero_is_an_answer(self):
        self.assertEqual(gtc.render_template("{N|money}", ["N"], [[0]], CTX), "$0.00")
        self.assertEqual(gtc.output_text({"ground_truth_output": 0}), "0")

    def test_errors(self):
        for template, columns, rows, code in [
            ("{NOPE}", ["A"], [[1]], "TEMPLATE_UNKNOWN_COLUMN"),
            ("bad {A", ["A"], [[1]], "TEMPLATE_INVALID"),
            ("{A|bogus}", ["A"], [[1]], "TEMPLATE_INVALID"),
            ("{A|money}", ["A"], [["text"]], "TEMPLATE_FORMAT_TYPE"),
        ]:
            with self.subTest(template=template), self.assertRaises(gtc.TemplateError) as ctx:
                gtc.render_template(template, columns, rows, CTX)
            self.assertEqual(ctx.exception.code, code)

    def test_rows_truncate(self):
        text = gtc.render_template("{ROWS}", ["K"], [[i] for i in range(30)], CTX)
        self.assertIn("(first 25 of 30 rows)", text)

    def test_empty_results(self):
        gt = {"gt_template": "{REV|money}", "gt_template_empty": "No revenue yet as of {TODAY}."}
        self.assertEqual(gtc.resolve_output(gt, ["REV"], [[None]], CTX), "No revenue yet as of 2026-12-17.")
        with self.assertRaises(gtc.TemplateError) as ctx:
            gtc.resolve_output({"gt_template": "{REV}"}, ["REV"], [], CTX)
        self.assertEqual(ctx.exception.code, "DYNAMIC_EMPTY_RESULT")
        with self.assertRaises(gtc.TemplateError):
            gtc.resolve_output({"gt_template": "x", "gt_template_empty": "{REV}"}, ["REV"], [], CTX)


class NumberContracts(unittest.TestCase):
    def test_extraction_skips_non_data(self):
        numbers, tolerance = gtc.extract_numbers(
            "Music ($925.79B) leads; total ~$9.19T, up 12.4% (within ±2%). FY2026 Q3 CUS-0001 top 5, "
            "March 3, the 3rd week, 2025-01-01, in 2025.")
        self.assertEqual([n["raw"] for n in numbers], ["$925.79B", "$9.19T", "12.4%"])
        self.assertAlmostEqual(tolerance, 0.02)

    def test_matching(self):
        numbers, _ = gtc.extract_numbers("Revenue was $1.2M, margin 12.4%, across 3 regions.")
        rows = [["West", Decimal("1249000"), 0.1243], ["East", None, None], ["North", None, None]]
        self.assertEqual(gtc.unmatched_numbers(numbers, rows), [])
        numbers, _ = gtc.extract_numbers("Revenue was $1.5M.")
        self.assertEqual(gtc.unmatched_numbers(numbers, rows), ["$1.5M"])


class HashContracts(unittest.TestCase):
    def test_result_hash_is_order_and_scale_insensitive(self):
        a = gtc.result_hash(["A", "B"], [[1, Decimal("2.50")], [3, None]])
        self.assertEqual(a, gtc.result_hash(["a", "b"], [[3, None], [1, Decimal("2.5")]]))
        self.assertNotEqual(a, gtc.result_hash(["A", "B"], [[1, Decimal("2.51")], [3, None]]))

    def test_epoch_and_comment(self):
        base = gtc.compute_epoch("123", {"7": "abc"}, [])
        self.assertEqual(base, gtc.compute_epoch("123", {"7": "abc"}, []))
        self.assertNotEqual(base, gtc.compute_epoch("123", {"7": "abd"}, []))
        self.assertNotEqual(base, gtc.compute_epoch("124", {"7": "abc"}, []))
        self.assertNotEqual(base, gtc.compute_epoch("123", {"7": "abc"}, [9]))
        comment = gtc.resolved_comment(base, "123", CTX["resolved_at"], "standard", 10, 1, 0)
        self.assertEqual(gtc.parse_resolved_comment(comment)["epoch"], base)
        self.assertIsNone(gtc.parse_resolved_comment("someone else's comment"))


class RowContracts(unittest.TestCase):
    def check(self, gt, question="What was revenue for 2025?", reference_free=False):
        return gtc.row_findings(row(1, question, gt), CATALOG, reference_free)

    def test_tool_names(self):
        for name, expected in [("orders_analyst", set()), ("SV_ORDERS", set()), ("db.s.sv_orders", set()),
                               ("POLICY_SVC", set()), ("web_search", set()),
                               ("cortex_analyst_text_to_sql", {"LEGACY_TOOL_NAME"}),
                               ("system_execute_sql", {"INTERNAL_TOOL_NAME"}),
                               ("nope", {"UNKNOWN_TOOL_NAME"}), ("crm_mcp", {"MCP_TOOL_NOT_EVALUATED"})]:
            with self.subTest(name=name):
                out, _, _, _ = self.check({"ground_truth_output": "$5 in 2025",
                                           "ground_truth_invocations": [{"tool_name": name}]})
                self.assertEqual(codes(out) & {"LEGACY_TOOL_NAME", "INTERNAL_TOOL_NAME", "UNKNOWN_TOOL_NAME",
                                               "MCP_TOOL_NOT_EVALUATED"}, expected)

    def test_output_rules(self):
        self.assertEqual(self.check({"ground_truth_output": 0})[0], [])
        self.assertIn("GT_MISSING_OUTPUT", codes(self.check({"ground_truth_output": "  "})[0]))
        self.assertIn("GT_PLACEHOLDER", codes(self.check({"ground_truth_output": "Revenue is {REV}"})[0]))
        self.assertIn("GT_MISSING_OUTPUT", codes(self.check(None)[0]))
        self.assertEqual(self.check(None, reference_free=True)[0], [])

    def test_dynamic_requirements(self):
        out = codes(self.check({"gt_mode": "dynamic"})[0])
        self.assertTrue({"DYNAMIC_NO_SQL", "DYNAMIC_NO_TEMPLATE", "DYNAMIC_NO_FALLBACK"} <= out)
        out = codes(self.check({"gt_mode": "dynamic", "gt_sql": "DELETE FROM t", "gt_template": "{X",
                                "ground_truth_output": "rubric"})[0])
        self.assertTrue({"SQL_NOT_READ_ONLY", "TEMPLATE_INVALID"} <= out)
        self.assertIn("GT_MODE_INVALID", codes(self.check({"gt_mode": "live", "ground_truth_output": "x"})[0]))

    def test_docs_rules(self):
        out = codes(self.check({"ground_truth_output": "$5 in 2025", "ground_truth_invocations": [
            {"tool_name": "orders_analyst", "tool_input": "SELECT SUM(x) FROM t"}]})[0])
        self.assertIn("TOOL_INPUT_IS_SQL", out)
        self.assertIn("CONTEXT_DEPENDENT", codes(self.check({"ground_truth_output": "$5"}, "And for 2024?")[0]))
        out = codes(self.check({"ground_truth_output": "Returns revenue by region",
                                "ground_truth_invocations": [{"tool_name": "orders_analyst"}]})[0])
        self.assertIn("GT_NO_LITERALS", out)

    def test_sql_extraction(self):
        gt = {"gt_sql": "SELECT 2", "ground_truth_invocations": [
            {"tool_name": "orders_analyst", "tool_output": {"SQL": "SELECT 1"}}]}
        sql, tool, source = gtc.extract_gt_sql(gt, CATALOG)
        self.assertEqual((sql, tool["name"], source), ("SELECT 2", "orders_analyst", "gt_sql"))
        gt = {"ground_truth_invocations": [{"tool_name": "SV_ORDERS", "tool_output": "```sql\nSELECT 1\n```"}]}
        self.assertEqual(gtc.extract_gt_sql(gt, CATALOG)[0], "SELECT 1")
        gt = {"ground_truth_invocations": [{"tool_name": "policy_search", "tool_output": {"SQL": "SELECT 1"}}]}
        self.assertIsNone(gtc.extract_gt_sql(gt, CATALOG)[0])
        self.assertTrue(gtc.any_sql(gt))


class HygieneContracts(unittest.TestCase):
    def test_leaks_and_duplicates(self):
        rows = [row(1, "Revenue by region?", {}, "TRAIN", "a"), row(2, "revenue by REGION", {}, "VALIDATION", "a"),
                row(3, "Top products", {}, "TRAIN", "b"), row(4, "Top products!", {}, "TRAIN", "b"),
                row(5, "show monthly revenue by sales region please", {}, "TRAIN", "c"),
                row(6, "show monthly revenue by sales region", {}, "VALIDATION", "c"), row(7, "Unsplit", {})]
        out = gtc.hygiene_findings(rows, near_threshold=0.8)
        leak = [f for f in out if f["code"] == "SPLIT_LEAK"]
        self.assertEqual(sorted(f["test_id"] for f in leak), [1, 2])
        self.assertTrue(all(f["severity"] == "FAIL" for f in leak))
        self.assertEqual(sorted(f["test_id"] for f in out if f["code"] == "DUPLICATE_QUESTION"), [3, 4])
        self.assertIn("NEAR_DUPLICATE_ACROSS_SPLITS", codes(out))
        self.assertTrue({"UNASSIGNED_SPLIT", "THIN_CATEGORY"} <= codes(out))


class ConfigContracts(unittest.TestCase):
    def test_config_findings(self):
        cfg = {
            "dataset": {"table_name": "DB.S.EVAL"},
            "evaluation": {"source_metadata": {"type": "DATASET"}, "agent_params": {"agent_version": "VERSION$3"}},
            "metrics": ["logical_consistency", {"name": "answer_correctness", "version": "v1"},
                        {"name": "verdict", "prompt": "{{ground_truth}}", "score_ranges": {}, "model": "claude-4-sonnet"},
                        {"name": "tool_selection_accuracy", "version": "v3"}],
        }
        out, versions = gtc.config_findings(cfg, "c.yaml", "DB.S.EVAL", has_dynamic=True)
        blockers = {f["code"] for f in out if f["severity"] == "BLOCKER"}
        self.assertEqual(blockers, {"CONFIG_SOURCE_TYPE", "METRIC_V1_EOL", "JUDGE_MODEL_EOL",
                                    "CONFIG_READS_UNRESOLVED"})
        self.assertIn("METRIC_VERSION_UNPINNED", codes(out))
        self.assertEqual(versions, {"v3"})

    def test_reference_free_and_allowlist(self):
        self.assertFalse(gtc.needs_ground_truth({"metrics": [{"name": "logical_consistency", "version": "v3"}]}))
        self.assertTrue(gtc.needs_ground_truth({"metrics": ["answer_correctness"]}))
        self.assertEqual(gtc.allowlist_findings("All", {"v3"}), [])
        self.assertEqual(gtc.allowlist_findings("openai-gpt-5.4, llama3.1-70b", {"v3"}), [])
        self.assertIn("JUDGE_MODEL_NOT_ALLOWED", codes(gtc.allowlist_findings("llama3.1-70b", {"v3"})))


class DecisionContracts(unittest.TestCase):
    def test_precedence_and_exclusion(self):
        warn = gtc.finding("W", "WARN", "x", "")
        fail = gtc.finding("F", "FAIL", "x", "", 7)
        block = gtc.finding("B", "BLOCKER", "x", "")
        self.assertEqual(gtc.decide([warn, fail, block])[0], "BLOCKED")
        self.assertEqual(gtc.decide([warn, fail]), ("ROW_FAILURES", "GT-CHECK-ROW-FAIL"))
        self.assertEqual(gtc.decide([warn, fail], [7])[0], "PROCEED_WITH_WARNINGS")
        self.assertEqual(gtc.decide([]), ("PROCEED", None))
        self.assertEqual([gtc.exit_code(d) for d in ("PROCEED", "PROCEED_WITH_WARNINGS", "ROW_FAILURES", "BLOCKED")],
                         [0, 0, 2, 2])

    def test_triage_ask(self):
        check = {"checked": "full", "checked_at": "2026-12-17T10:00", "checked_src": "111"}
        mode, reasons = gtc.recommend_mode(None, False, 3, False)
        self.assertEqual(mode, "full")
        self.assertIn("3 time-relative rows store fixed answers", reasons)
        self.assertEqual(gtc.recommend_mode(check, False, 3, False)[0], "skip")
        self.assertEqual(gtc.recommend_mode(check, True, 0, False)[0], "full")
        self.assertEqual(gtc.recommend_mode(check, False, 0, True)[0], "full")
        block = gtc.ask_block({"rows": 3, "dynamic": 1, "with_sql": 2, "stale_prone": 0}, "skip", ["r"], check)
        self.assertEqual(block["gate"], "GT-CHECK-PRE-ASK")
        self.assertEqual([o["mode"] for o in block["options"]], ["full", "standard", "skip"])
        self.assertIn("full at 2026-12-17T10:00", block["context"])

    def test_auto_exclusions_keep_one_copy_of_a_leak(self):
        rows = [row(7, "Revenue 2024?", {}, "TRAIN"), row(8, "revenue 2024", {}, "VALIDATION"),
                row(9, "Bad tool", {}, "TRAIN")]
        findings = [gtc.finding("SPLIT_LEAK", "FAIL", "hygiene", "", 7), gtc.finding("SPLIT_LEAK", "FAIL", "hygiene", "", 8),
                    gtc.finding("UNKNOWN_TOOL_NAME", "FAIL", "format", "", 9), gtc.finding("W", "WARN", "x", "", 7)]
        ids, notes = gtc.auto_exclusions(rows, findings, [])
        self.assertEqual(ids, [8, 9])
        self.assertEqual([n["test_id"] for n in notes], [8])
        self.assertEqual(gtc.auto_exclusions(rows, findings, [8, 9])[0], [])

    def test_issue_rows_and_row_hash(self):
        findings = [gtc.finding("NOT_ANSWERABLE", "FAIL", "coverage", "gap", 3), gtc.finding("STALE_PRONE", "WARN", "time", "", 6),
                    gtc.finding("X", "INFO", "time", "", 6)]
        rows = gtc.issue_rows(findings, [9], [3], {"3": "h3", "6": "h6", "9": "h9"})
        self.assertEqual(rows, [("3", "NOT_ANSWERABLE", "FAIL", "coverage", "gap", "pre", "h3"),
                                ("6", "STALE_PRONE", "WARN", "time", "", None, "h6"),
                                ("9", "EXCLUDED_BY_OPERATOR", "INFO", "setup", "left out of the run", "operator", "h9")])
        a = gtc.row_hash("Q", {"b": 1, "a": 2}, None)
        self.assertEqual(a, gtc.row_hash("Q", {"a": 2, "b": 1}, None))
        self.assertNotEqual(a, gtc.row_hash("Q", {"a": 2, "b": 3}, None))
        self.assertNotEqual(a, gtc.row_hash("Q2", {"a": 2, "b": 1}, None))
        self.assertEqual(gtc.decide([gtc.finding("F", "FAIL", "x", "", 3)], [3])[0], "PROCEED_WITH_WARNINGS")


# --------------------------------------------------------------------------- post: pure logic

def eval_rows(rid, question, output, gt, score, error=None, status=200, metric="answer_correctness", calls=None):
    """GET_AI_EVALUATION_DATA rows for one record (one metric)."""
    calls = calls if calls is not None else [{"explanation": "judged", "full_metadata": {"normalized_score": score}}]
    return [{"RECORD_ID": rid, "INPUT_ID": rid, "TIMESTAMP": "2026-12-17 10:00", "INPUT": question, "OUTPUT": output,
             "ERROR": error, "GROUND_TRUTH": gt.get("ground_truth_output", "") if isinstance(gt, dict) else gt,
             "METRIC_NAME": metric, "EVAL_AGG_SCORE": score,
             "METRIC_STATUS": json.dumps({"code": status, "message": "Ok" if status == 200 else "Missing ground truth"}),
             "METRIC_CALLS": json.dumps(calls)}]


class PostLogicContracts(unittest.TestCase):
    def test_scores_from_explanations_and_metadata(self):
        self.assertEqual(gtc.parse_explanation_score("Tool use was partial. **Score:** 0.33"), 0.33)
        self.assertEqual(gtc.parse_explanation_score("2 of 3 calls correct = **0.67**"), 0.67)
        self.assertIsNone(gtc.parse_explanation_score("no number here"))
        self.assertEqual(gtc.metric_score(Decimal("0.5"), None), (0.5, "score"))
        meta = json.dumps([{"explanation": "x", "full_metadata": {"normalized_score": 0.8}}])
        self.assertEqual(gtc.metric_score(None, meta), (0.8, "normalized_score"))
        self.assertEqual(gtc.metric_score(None, [{"explanation": "**Score:** 1"}]), (1.0, "explanation"))
        self.assertEqual(gtc.metric_score(None, []), (None, None))

    def test_record_verdicts_separate_unscored_from_wrong(self):
        def verdict(**kw):
            return gtc.record_verdict(gtc.group_records(eval_rows("r", "Q", "A", {}, **kw))[0])
        self.assertEqual(verdict(score=1.0), ("PASS", 1.0))
        self.assertEqual(verdict(score=0.5), ("FAIL", 0.5))
        self.assertEqual(verdict(score=1.0, error="Agent timed out")[0], "UNSCORED")
        self.assertIn("status 400", verdict(score=None, status=400)[1])
        self.assertIn("no judge call", verdict(score=None, calls=[])[1])
        documented = eval_rows("r", "Q", "A", {}, None)
        documented[0]["METRIC_STATUS"] = json.dumps({"status": 400, "message": "Missing ground truth"})
        self.assertIn("status 400", gtc.record_verdict(gtc.group_records(documented)[0])[1])
        spans = [("SystemExecuteSQLTool_x", "SELECT 1 FROM __o"), ("SqlExecution_SystemSQL", "WITH __o AS (SELECT 1) SELECT 1 FROM __o"),
                 ("SystemExecuteSQLTool_x", "SELECT 2 FROM __o")]
        self.assertEqual(gtc.agent_query(spans), "WITH __o AS (SELECT 1) SELECT 1 FROM __o")
        self.assertEqual(gtc.agent_query([("Other", "SELECT 3")]), "SELECT 3")
        self.assertIsNone(gtc.agent_query([]))
        self.assertIn("no answer_correctness result", verdict(score=1.0, metric="logical_consistency")[1])
        rows = eval_rows("r", "Q", "A", {}, 1.0) + eval_rows("r", "Q", "A", {}, 0, metric="factual_correctness_verdict")
        self.assertEqual(gtc.record_verdict(gtc.group_records(rows)[0]), ("FAIL", 1.0))

    def test_records_map_back_by_question_with_gt_tiebreak(self):
        rows = [{"id": 1, "question": "Revenue 2024?", "gt": {"ground_truth_output": "$5"}},
                {"id": 2, "question": "revenue 2024", "gt": {"ground_truth_output": "$6"}},
                {"id": 3, "question": "Churn?", "gt": {"ground_truth_output": "low"}}]
        recs = gtc.group_records(eval_rows("a", "Revenue 2024?", "x", {"ground_truth_output": "$6"}, 1.0)
                                 + eval_rows("b", "Churn?", "x", {"ground_truth_output": "low"}, 1.0)
                                 + eval_rows("c", "Unknown question", "x", {}, 1.0))
        mapping, unmapped = gtc.map_records(recs, rows)
        self.assertEqual(mapping, {"a": 2, "b": 3})
        self.assertEqual(unmapped, ["c"])
        # GROUND_TRUTH arrives as the answer text (live) or the dataset JSON (documented)
        self.assertEqual(gtc.record_gt_text("Revenue was $1.00."), "Revenue was $1.00.")
        self.assertEqual(gtc.record_gt_text(json.dumps({"ground_truth_output": "Revenue was $1.00."})), "Revenue was $1.00.")
        self.assertEqual(gtc.record_gt_text("42"), "42")
        self.assertEqual(gtc.record_gt_text(None), "")

    def test_numbers_compare_with_either_sides_rounding(self):
        # A row count can stand in for a plain integer ("3 regions"), never for money or a one-row aggregate.
        self.assertEqual(gtc.gt_vs_data("Revenue in 2025 was $1.00.", [[Decimal("1234567.5")]]), ("MISMATCH", ["$1.00"]))
        self.assertEqual(gtc.gt_vs_data("There was 1 order.", [[5]]), ("MISMATCH", ["1"]))
        self.assertEqual(gtc.gt_vs_data("Revenue came from 3 regions.", [["E", 1], ["W", 2], ["N", 7]])[0], "MATCH")
        self.assertEqual(gtc.agent_states_gt("Revenue was $1,234,567.", "About $1.2M."), [])
        self.assertEqual(gtc.agent_states_gt("Revenue was $1,234,567.", "About $1.1M."), ["$1,234,567"])
        self.assertEqual(gtc.agent_states_gt("Margin was 12.5%.", "Margin: 0.125"), [])
        self.assertEqual(gtc.agent_vs_data("Revenue was $1,200 across 3 regions.", [["EAST", 400], ["WEST", 800],
                                                                                  ["NORTH", 0]])[0], "PARTIAL")
        self.assertEqual(gtc.agent_vs_data("Revenue was $1,200.", [[Decimal("1200")]])[0], "MATCH")
        self.assertEqual(gtc.agent_vs_data("No data found.", [[1]])[0], "NO_VALUES")
        self.assertEqual(gtc.gt_vs_data("FY2025 revenue was $999.", [[Decimal("999")]]), ("MATCH", []))
        self.assertTrue(gtc.result_contains([[2027, 1234567.5]], [[Decimal("1234567.50"), 2027, "x"]]))
        self.assertFalse(gtc.result_contains([[2027, 1234567.5]], [[1100000]]))

    def test_classification_grid(self):
        agent = lambda missing, vs: {"missing_gt": missing, "vs_data": vs}
        cases = [
            ({"sql": False}, "UNVERIFIED"),
            ({"sql": True, "sql_error": "invalid identifier"}, "UNVERIFIED"),
            ({"sql": True, "drift": "DRIFTED", "gt": "MATCH"}, "DRIFTED"),
            ({"sql": True, "gt": "NO_VALUES", "agents": [agent([], "MATCH")]}, "UNVERIFIED"),
            ({"sql": True, "gt": "MISMATCH", "agents": [agent(["$5"], "MATCH")]}, "GT_WRONG"),
            ({"sql": True, "gt": "MISMATCH", "agents": [agent(["$5"], "PARTIAL")]}, "GT_WRONG"),
            ({"sql": True, "gt": "MISMATCH", "agents": [agent(["$5"], "MISMATCH")]}, "GT_AND_AGENT_WRONG"),
            ({"sql": True, "gt": "MATCH", "agents": [agent(["$5"], "MISMATCH")]}, "AGENT_WRONG"),
            ({"sql": True, "gt": "MATCH", "drift": "CHANGED_SINCE_CHECK", "agents": [agent([], "MATCH")]},
             "JUDGE_FALSE_NEGATIVE"),
        ]
        for check, expected in cases:
            with self.subTest(check=check):
                self.assertEqual(gtc.classify_failure(check)[0], expected)
        self.assertEqual(gtc.failure_route("AGENT_WRONG", {"NOT_ANSWERABLE"}), "semantic_view")
        self.assertEqual(gtc.failure_route("AGENT_WRONG", (), different_reading=True), "review")
        self.assertEqual(gtc.failure_route("GT_WRONG", {"NOT_ANSWERABLE"}), "ground_truth")
        self.assertEqual((gtc.consistency(2, 2), gtc.consistency(1, 2)), ("consistent", "intermittent"))

    def test_fix_order_and_scores(self):
        rows = [{"test_id": 9, "route": "agent", "consistency": "consistent"},
                {"test_id": 4, "route": "agent", "consistency": "intermittent"},
                {"test_id": 7, "route": "ground_truth", "consistency": "intermittent"},
                {"test_id": 2, "route": "semantic_view", "consistency": "consistent"}]
        self.assertEqual(gtc.fix_order(rows), [7, 2, 9, 4])
        scores = gtc.run_scores([(1, "FAIL", 0.0), (2, "PASS", 1.0), (3, "FAIL", 0.5), (4, "UNSCORED", "err")],
                                {"1": "GT_WRONG", "3": "AGENT_WRONG"})
        self.assertEqual(scores, {"raw": 0.5, "adjusted": 0.75, "n_raw": 3, "n_adjusted": 2, "unscored": 1})


# --------------------------------------------------------------------------- flow with a fake database

DDL = """create semantic view SV_ORDERS
  tables (orders as DB.S.ORDERS_FACT primary key (order_id), dates as DB.S.DIM_DATE primary key (calendar_date))
  relationships (orders_to_dates as orders (order_date) references dates (calendar_date))
  dimensions (dates.fiscal_year as FISCAL_YEAR)
  metrics (orders.revenue as SUM(AMOUNT))"""

DYNAMIC_SQL = ("SELECT d.FISCAL_YEAR, SUM(o.AMOUNT) AS REVENUE FROM DB.S.ORDERS_FACT o JOIN DB.S.DIM_DATE d "
               "ON o.ORDER_DATE = d.CALENDAR_DATE WHERE d.FISCAL_YEAR = YEAR(DATEADD(month, 3, CURRENT_DATE())) "
               "GROUP BY 1")
PRODUCTS_SQL = "SELECT COUNT(*) FROM DB.S.PRODUCTS"


def tabular(sql):
    if "PRODUCTS" in sql:
        return [["0", 1, None, "TableScan", "DB.S.PRODUCTS", "PRODUCTS", "PRODUCT_ID"]]
    return [["0", 1, None, "TableScan", "DB.S.ORDERS_FACT", "O", "ORDER_DATE, AMOUNT"],
            ["0", 2, None, "TableScan", "DB.S.DIM_DATE", "D", "CALENDAR_DATE, FISCAL_YEAR"],
            ["0", 3, None, "InnerJoin", None, None, "joinKey: (O.ORDER_DATE = D.CALENDAR_DATE)"]]


PROVENANCE = [("GT_MODE", "TEXT"), ("GT_RESOLVED_AT", "TIMESTAMP_TZ"), ("GT_RESULT_HASH", "TEXT"),
              ("GT_QUERY_ID", "TEXT"), ("GT_SQL", "TEXT")]


class FakeDb:
    def __init__(self, rows, schema="S", comment=None, fingerprint="111", issues=None, open_issues=0,
                 resolved=None, eval_data=None, spans=None, pre_codes=None, results=None, previous_static=None):
        self.rows, self.schema, self.comment, self.fingerprint = rows, schema, comment, fingerprint
        self.issues = issues  # [[TEST_ID, GT_HASH, BY_OPERATOR, BY_POST]]; None = no issues table
        self.open_issues = open_issues
        self.resolved = resolved  # [[ID, GT, GT_MODE, GT_SQL, GT_RESULT_HASH, FRESH]]; None = no resolved table
        self.eval_data = eval_data or {}  # run -> GET_AI_EVALUATION_DATA rows (dicts)
        self.spans = spans  # run -> [[RECORD_ID, SQL_TEXT]]; "error" = trace not readable
        self.pre_codes = pre_codes or []
        self.results = results or {}  # exact SQL -> (columns, rows)
        self.previous_static = previous_static or []
        self.statements = []
        self.batches = []

    def query(self, sql, params=None, limit=None):
        s = " ".join(sql.split())
        u = s.upper()
        self.statements.append((s, params))
        if "INFORMATION_SCHEMA.COLUMNS" in u:
            columns = [("TEST_ID", "NUMBER"), ("TEST_CATEGORY", "TEXT"), ("INPUT_QUERY", "TEXT"),
                       ("GROUND_TRUTH", "VARIANT"), ("SPLIT", "TEXT")]
            if params and str(params[1]).endswith("_RESOLVED"):
                columns = columns + PROVENANCE if self.resolved is not None else []
            return ["COLUMN_NAME", "DATA_TYPE"], [[c, t] for c, t in columns], None
        if s in self.results:
            cols, data = self.results[s]
            return cols, data, f"qid-{abs(hash(s)) % 1000}"
        if u.startswith("SELECT RECORD_ID, INPUT_ID"):
            recs = self.eval_data.get(params[3], [])
            cols = sorted({k for r in recs for k in r})
            return cols, [[r.get(c) for c in cols] for r in recs], None
        if "GET_AI_OBSERVABILITY_EVENTS" in u:
            if self.spans == "error":
                raise RuntimeError("Insufficient privileges to operate on agent")
            return ["RECORD_ID", "SPAN", "SQL_TEXT"], (self.spans or {}).get(params[3], []), None
        if u.startswith('SELECT "TEST_ID" AS ID, GROUND_TRUTH::VARCHAR AS GT'):
            return (["ID", "GT", "GT_MODE", "GT_SQL", "GT_RESULT_HASH", "FRESH"],
                    [[r[0], json.dumps(r[1]), *r[2:]] for r in self.resolved], None)
        if u.startswith('SELECT "TEST_ID" AS ID, GT_SQL, GT_RESULT_HASH, GT_QUERY_ID'):
            return ["ID", "GT_SQL", "GT_RESULT_HASH", "GT_QUERY_ID", "AT"], self.previous_static, None
        if u.startswith('SELECT "TEST_ID" AS ID, GT_SQL, GT_RESULT_HASH, GT_RESOLVED_AT'):
            return (["ID", "GT_SQL", "GT_RESULT_HASH", "GT_RESOLVED_AT"],
                    [[r[0], r[3], r[4], CTX["resolved_at"]] for r in self.resolved if r[2] == "dynamic"], None)
        if u.startswith("SELECT TEST_ID, CODE FROM"):
            if self.issues is None and not self.pre_codes:
                raise RuntimeError("Object 'DB.S.EVAL_GT_ISSUES' does not exist")
            return ["TEST_ID", "CODE"], self.pre_codes, None
        if u.startswith('SELECT "TEST_ID", INPUT_QUERY'):
            return (["TEST_ID", "INPUT_QUERY", "GT", "SPLIT", "TEST_CATEGORY"],
                    [[r[0], r[1], json.dumps(r[2]), r[3], "rev"] for r in self.rows], None)
        if "_GT_ISSUES" in u and u.startswith("SELECT"):
            if self.issues is None:
                raise RuntimeError("Object 'DB.S.EVAL_GT_ISSUES' does not exist")
            if u.startswith("SELECT COUNT(DISTINCT"):
                return ["N"], [[self.open_issues]], None
            return ["TEST_ID", "GT_HASH", "BY_OPERATOR", "BY_POST"], self.issues, None
        if u.startswith("DESCRIBE AGENT"):
            return ["name", "agent_spec"], [["GTC_AGENT", json.dumps(SPEC)]], None
        if u.startswith("SHOW SEMANTIC VIEWS"):
            return ["name"], [["SV_ORDERS"]], None
        if u.startswith("USE "):
            return [], [], None
        if u.startswith("SELECT TO_VARCHAR(CURRENT_DATE()"):
            return ["A", "B", "C"], [[CTX["today"], CTX["now"], CTX["resolved_at"]]], None
        if u.startswith("SHOW PARAMETERS LIKE 'TIMEZONE'"):
            return ["key", "value"], [["TIMEZONE", "UTC"]], None
        if u.startswith("SHOW PARAMETERS LIKE 'CORTEX_MODELS_ALLOWLIST'"):
            return ["key", "value"], [["CORTEX_MODELS_ALLOWLIST", "All"]], None
        if u.startswith("SELECT GET_DDL('SEMANTIC_VIEW'"):
            return ["DDL"], [[DDL]], None
        if u.startswith("EXPLAIN USING TABULAR"):
            if "NOPE" in u:
                raise RuntimeError("SQL compilation error: invalid identifier 'NOPE'")
            return (["step", "id", "parent", "operation", "objects", "alias", "expressions"],
                    tabular(s), None)
        if u.startswith("EXPLAIN USING TEXT"):
            return ["content"], [["plan"]], None
        if u.startswith("SELECT HASH_AGG(*)"):
            return ["H"], [[self.fingerprint]], None
        if u.startswith("SHOW TABLES LIKE"):
            return ["name", "comment"], ([["EVAL_RESOLVED", self.comment]] if self.comment else []), None
        if u.startswith("SELECT COUNT(*), COUNT_IF"):
            return ["A", "B"], [[len(self.rows), 0]], None
        if u.startswith(("CREATE", "UPDATE", "DROP", "COMMENT", "DELETE")):
            return ["status"], [["ok"]], None
        if s == " ".join(DYNAMIC_SQL.split()):
            return ["FISCAL_YEAR", "REVENUE"], [[2027, Decimal("1234567.5")]], "qid-dyn"
        if s.startswith("SELECT SUM(AMOUNT) FROM DB.S.ORDERS_FACT"):
            return ["S"], [[Decimal("999")]], "qid-static"
        raise AssertionError(f"unexpected SQL: {s}")

    def dicts(self, sql, params=None):
        cols, data, _ = self.query(sql, params)
        return [dict(zip(cols, r)) for r in data]

    def execute(self, sql, params=None):
        self.query(sql, params)

    def executemany(self, sql, rows):
        s = " ".join(sql.split())
        self.statements.append((s, rows))
        self.batches.append((s, rows))

    def writes(self):
        return [(s, p) for s, p in self.statements if s.upper().startswith(("CREATE", "UPDATE", "DROP", "COMMENT",
                                                                              "INSERT", "MERGE", "DELETE"))]


GOOD_ROWS = [
    (1, "What was revenue for fiscal year 2025?",
     {"ground_truth_output": "FY2025 revenue was $999.", "gt_sql": "SELECT SUM(AMOUNT) FROM DB.S.ORDERS_FACT",
      "ground_truth_invocations": [{"tool_name": "orders_analyst"}]}, "TRAIN"),
    (2, "What is revenue for the current fiscal year?",
     {"gt_mode": "dynamic", "gt_sql": DYNAMIC_SQL,
      "gt_template": "FY{FISCAL_YEAR} revenue to date is {REVENUE|money:0} (within ±0.5%).",
      "ground_truth_output": "A single revenue total for the current fiscal year, naming the fiscal year.",
      "ground_truth_invocations": [{"tool_name": "orders_analyst"}]}, "VALIDATION"),
]


def args(*extra):
    return gt_check.build_parser().parse_args(list(extra))


PRODUCTS_ROW = (3, "How many products were sold in 2025?",
                {"ground_truth_output": "42 in 2025", "gt_sql": PRODUCTS_SQL,
                 "ground_truth_invocations": [{"tool_name": "orders_analyst"}]}, "TRAIN")
LEAK_ROWS = [(10, "Revenue by region in 2025?", {"ground_truth_output": "$5 in 2025"}, "TRAIN"),
             (11, "Revenue by region in 2025?", {"ground_truth_output": "$5 in 2025"}, "VALIDATION")]


def hash_of(fixture_row):
    return gtc.row_hash(fixture_row[1], fixture_row[2], None)


class FlowContracts(unittest.TestCase):
    base = ["--connection", "c", "--eval-table", "DB.S.EVAL", "--agent", "DB.S.GTC_AGENT"]

    def run_resolve(self, db, *extra):
        return gt_check.GroundTruthCheck(args("pre", *self.base, *extra)).pre(db)

    def test_resolve_writes_only_through_staging(self):
        db = FakeDb(GOOD_ROWS)
        report = self.run_resolve(db, "--mode", "standard")
        self.assertEqual(report["decision"], "PROCEED_WITH_WARNINGS" if report["counts"]["WARN"] else "PROCEED")
        self.assertEqual(report["resolve"]["status"], "REBUILT")
        writes = [s for s, _ in db.writes()]
        self.assertTrue(writes[0].startswith("CREATE OR REPLACE TRANSIENT TABLE DB.S.EVAL_RESOLVED_STAGING AS"))
        self.assertIn("OBJECT_DELETE", writes[0])
        self.assertTrue(any(s.startswith("CREATE OR REPLACE TRANSIENT TABLE DB.S.EVAL_RESOLVED COPY GRANTS")
                            for s in writes))
        source_write = (r"^(?:UPDATE|DELETE FROM|INSERT INTO|MERGE INTO|DROP TABLE(?: IF EXISTS)?|COMMENT ON TABLE|"
                        r"CREATE OR REPLACE(?: TRANSIENT)? TABLE) DB\.S\.EVAL(?:\s|$)")
        for statement in writes:
            self.assertNotRegex(statement, source_write)
        update = next((s, p) for s, p in db.writes() if s.startswith("UPDATE"))
        self.assertIn("%(output)s", update[0])
        self.assertEqual(update[1]["output"], "FY2027 revenue to date is $1,234,568 (within ±0.5%).")
        self.assertEqual(update[1]["id"], 2)

    def test_if_stale_reuses_fresh_table(self):
        first = FakeDb(GOOD_ROWS)
        epoch = self.run_resolve(first, "--mode", "skip")["resolve"]["epoch"]
        comment = gtc.resolved_comment(epoch, "111", CTX["resolved_at"], "skip", 2, 1, 0)
        again = FakeDb(GOOD_ROWS, comment=comment)
        report = self.run_resolve(again, "--mode", "skip", "--if-stale")
        self.assertEqual(report["resolve"]["status"], "FRESH")
        self.assertEqual(again.writes(), [])
        moved = FakeDb(GOOD_ROWS, comment=comment, fingerprint="222")
        report = self.run_resolve(moved, "--mode", "skip", "--if-stale")
        self.assertEqual(report["resolve"]["status"], "REBUILT")
        self.assertEqual(report["epoch_gate"], "GT-CHECK-EPOCH-CHANGE")

    def test_row_failures_block_writes_until_excluded(self):
        rows = GOOD_ROWS + [(3, "How many products were sold in 2025?",
                             {"ground_truth_output": "42 in 2025", "gt_sql": PRODUCTS_SQL,
                              "ground_truth_invocations": [{"tool_name": "orders_analyst"}]}, "TRAIN")]
        db = FakeDb(rows)
        report = self.run_resolve(db, "--mode", "standard")
        self.assertEqual(report["decision"], "ROW_FAILURES")
        self.assertIn("NOT_ANSWERABLE", {f["code"] for f in report["findings"] if f.get("test_id") == 3})
        self.assertEqual(db.writes(), [])
        self.assertIn("--exclude 3", report["next"])
        db = FakeDb(rows)
        report = self.run_resolve(db, "--mode", "standard", "--exclude", "3")
        self.assertEqual(report["resolve"]["excluded"], [3])
        create = next((s, p) for s, p in db.writes() if s.startswith("CREATE OR REPLACE TRANSIENT TABLE DB.S.EVAL_RESOLVED_STAGING"))
        self.assertIn('NOT IN (%s)', create[0])
        self.assertEqual(create[1], (3,))

    def test_excluding_one_side_of_a_leak_clears_it(self):
        leak = [(10, "Revenue by region in 2025?", {"ground_truth_output": "$5 in 2025"}, "TRAIN"),
                (11, "Revenue by region in 2025?", {"ground_truth_output": "$5 in 2025"}, "VALIDATION")]
        report = gt_check.GroundTruthCheck(args("pre", "--dry-run", *self.base, "--mode", "standard")).pre(FakeDb(GOOD_ROWS + leak))
        self.assertEqual(report["decision"], "ROW_FAILURES")
        self.assertEqual(report["failing_test_ids"], [10, 11])
        report = gt_check.GroundTruthCheck(args("pre", "--dry-run", *self.base, "--mode", "standard", "--exclude", "11")).pre(
            FakeDb(GOOD_ROWS + leak))
        self.assertNotIn("SPLIT_LEAK", {f["code"] for f in report["findings"]})
        self.assertIn(report["decision"], ("PROCEED", "PROCEED_WITH_WARNINGS"))

    def test_blocker_stops_everything(self):
        report = gt_check.GroundTruthCheck(args("pre", "--connection", "c", "--eval-table", "DB.OTHER.EVAL",
                                          "--agent", "DB.S.GTC_AGENT")).pre(FakeDb(GOOD_ROWS))
        self.assertEqual(report["decision"], "BLOCKED")
        self.assertIn("SCHEMA_MISMATCH", {f["code"] for f in report["findings"]})
        self.assertEqual(report["resolve"]["status"], "NOT_WRITTEN")
        report = gt_check.GroundTruthCheck(args("pre", "--connection", "c", "--eval-table", "DB.OTHER.EVAL",
                                          "--agent", "DB.S.GTC_AGENT", "--auto-exclude")).pre(FakeDb(GOOD_ROWS))
        self.assertEqual(report["decision"], "BLOCKED")

    def test_auto_exclude_proceeds_records_issues_and_keeps_one_leak_copy(self):
        db = FakeDb(GOOD_ROWS + [PRODUCTS_ROW] + LEAK_ROWS)
        report = self.run_resolve(db, "--mode", "standard", "--auto-exclude", "--max-exclude-share", "0.5")
        self.assertEqual(report["decision"], "PROCEED_WITH_WARNINGS")
        self.assertEqual(report["resolve"]["status"], "REBUILT")
        auto = {e["test_id"]: e["codes"] for e in report["exclusions"]["auto"]}
        self.assertEqual(sorted(auto), [3, 11])
        self.assertIn("NOT_ANSWERABLE", auto[3])
        self.assertFalse([f for f in report["findings"] if f["code"] == "SPLIT_LEAK" and f.get("test_id") == 10])
        self.assertIn("row 10 kept", next(f["detail"] for f in report["findings"]
                                          if f["code"] == "SPLIT_LEAK" and f.get("test_id") == 11))
        create = next((s, p) for s, p in db.writes() if s.startswith("CREATE OR REPLACE TRANSIENT TABLE DB.S.EVAL_RESOLVED_STAGING"))
        self.assertEqual(create[1], (3, 11))
        self.assertTrue(any(s == "DELETE FROM DB.S.EVAL_GT_ISSUES WHERE SOURCE = 'pre'" for s, _ in db.writes()))
        recorded = {(r[0], r[1], r[5], r[7]) for r in db.batches[0][1]}
        self.assertIn(("3", "NOT_ANSWERABLE", "pre", "pre"), recorded)
        self.assertIn(("11", "SPLIT_LEAK", "pre", "pre"), recorded)

    def test_too_many_exclusions_block(self):
        db = FakeDb(GOOD_ROWS + [PRODUCTS_ROW] + LEAK_ROWS)
        report = self.run_resolve(db, "--mode", "standard", "--auto-exclude")
        self.assertEqual(report["decision"], "BLOCKED")
        self.assertIn("TOO_MANY_EXCLUSIONS", {f["code"] for f in report["findings"]})
        self.assertEqual(db.writes(), [])

    def test_skip_mode_carries_exclusions_until_the_row_changes(self):
        recorded = [[str(PRODUCTS_ROW[0]), hash_of(PRODUCTS_ROW), 0, 0]]
        db = FakeDb(GOOD_ROWS + [PRODUCTS_ROW], issues=recorded)
        report = self.run_resolve(db, "--mode", "skip")
        self.assertEqual([e["test_id"] for e in report["exclusions"]["auto"]], [3])
        self.assertEqual(report["resolve"]["issues_recorded"], 0)
        create = next((s, p) for s, p in db.writes() if s.startswith("CREATE OR REPLACE TRANSIENT TABLE DB.S.EVAL_RESOLVED_STAGING"))
        self.assertEqual(create[1], (3,))
        edited = FakeDb(GOOD_ROWS + [PRODUCTS_ROW], issues=[["3", "hash-before-the-edit", 0, 0]])
        self.assertEqual(self.run_resolve(edited, "--mode", "skip")["rows"]["excluded"], 0)

    def test_standard_mode_rederives_auto_but_keeps_operator_exclusions(self):
        operator = FakeDb(GOOD_ROWS + [PRODUCTS_ROW], issues=[["3", hash_of(PRODUCTS_ROW), 1, 0]])
        report = self.run_resolve(operator, "--mode", "standard")
        self.assertEqual(report["exclusions"]["operator"], [3])
        self.assertEqual(report["decision"], "PROCEED_WITH_WARNINGS")
        auto = FakeDb(GOOD_ROWS + [PRODUCTS_ROW], issues=[["3", hash_of(PRODUCTS_ROW), 0, 0]])
        self.assertEqual(self.run_resolve(auto, "--mode", "standard")["decision"], "ROW_FAILURES")
        fixed = FakeDb(GOOD_ROWS, issues=[["1", hash_of(GOOD_ROWS[0]), 0, 0]])
        self.assertEqual(self.run_resolve(fixed, "--mode", "standard")["exclusions"]["restored"], [1])

    def test_triage_recommends_skip_after_a_check(self):
        check = {"checked": "full", "checked_at": CTX["resolved_at"], "checked_src": "111"}
        comment = gtc.resolved_comment("e1", "111", CTX["resolved_at"], "skip", 2, 1, 0, check)
        triage = lambda db: gt_check.GroundTruthCheck(args("triage", "--connection", "c", "--eval-table", "DB.S.EVAL")).triage(db)
        self.assertEqual(triage(FakeDb(GOOD_ROWS))["recommended_mode"], "full")
        report = triage(FakeDb(GOOD_ROWS, comment=comment, issues=[], open_issues=2))
        self.assertEqual(report["recommended_mode"], "skip")
        self.assertEqual(report["stats"]["open_issues"], 2)
        report = triage(FakeDb(GOOD_ROWS, comment=comment, fingerprint="222", issues=[]))
        self.assertEqual((report["recommended_mode"], report["source_changed"]), ("full", True))

    def test_resolve_records_the_validating_check(self):
        db = FakeDb(GOOD_ROWS)
        report = self.run_resolve(db, "--mode", "standard")
        self.assertEqual(report["resolve"]["check"]["checked"], "standard")
        comment = next(p[0] for s, p in db.writes() if s.startswith("COMMENT ON TABLE DB.S.EVAL_RESOLVED"))
        self.assertEqual(gtc.last_check(gtc.parse_resolved_comment(comment))["checked_src"], "111")
        moved = FakeDb(GOOD_ROWS, comment=comment, fingerprint="222")
        self.assertTrue(self.run_resolve(moved, "--mode", "skip")["resolve"]["source_changed"])

    def test_full_mode_runs_static_sql_and_never_reports_rows(self):
        db = FakeDb(GOOD_ROWS)
        report = gt_check.GroundTruthCheck(args("pre", "--dry-run", *self.base, "--mode", "full")).pre(db)
        self.assertEqual(report["data"]["checked"], 1)
        self.assertNotIn("1234567", json.dumps(report))
        self.assertEqual(db.writes(), [])

    def test_identifiers_validated_before_connecting(self):
        with self.assertRaises(ValueError):
            gt_check.GroundTruthCheck(args("pre", "--dry-run", "--connection", "c", "--eval-table", "DB.S.EVAL; DROP TABLE X",
                                     "--agent", "DB.S.A"))


class CoverageAdapterContracts(unittest.TestCase):
    def test_memory_rows_and_passthrough(self):
        db = FakeDb([])
        session = gt_check.ConnectorSession(db, [("1", "SELECT 1")])
        rows = session.sql(f"SELECT QUESTION_ID, SQL_TEXT FROM {gt_check.MEMORY_TABLE}").collect()
        self.assertEqual((rows[0]["QUESTION_ID"], rows[0][1]), ("1", "SELECT 1"))
        explain = session.sql("EXPLAIN USING TABULAR SELECT 1 FROM DB.S.ORDERS_FACT").collect()
        self.assertEqual(explain[0]["operation"], "TableScan")
        self.assertEqual(explain[0]["OPERATION"], "TableScan")
        self.assertFalse(any("GT_CHECK_MEMORY_GT" in s for s, _ in db.statements))


# --------------------------------------------------------------------------- post: flow with a fake database

ROW3_SQL = "SELECT SUM(AMOUNT) AS REV FROM DB.S.ORDERS_2024"
AGENT2_SQL = "SELECT SUM(O.AMOUNT) AS TOTAL FROM DB.S.ORDERS_FACT O WHERE O.FY = 2026"
POST_ROWS = GOOD_ROWS + [
    (3, "What was revenue in 2024?", {"ground_truth_output": "Revenue in 2024 was $1,500.", "gt_sql": ROW3_SQL,
                                      "ground_truth_invocations": [{"tool_name": "orders_analyst"}]}, "TRAIN"),
    (4, "Summarize churn last quarter.", {"ground_truth_output": "Churn fell."}, "TRAIN"),
    (5, "Which region grew fastest?", {"ground_truth_output": "EAST"}, "TRAIN"),
    (7, "What is the return policy window?", {"ground_truth_output": "30 days"}, "TRAIN"),
    (8, "How many products were sold in 2025?", {"ground_truth_output": "42 in 2025", "gt_sql": PRODUCTS_SQL,
                                                 "ground_truth_invocations": [{"tool_name": "orders_analyst"}]},
     "TRAIN"),
]
RENDERED = "FY2027 revenue to date is $1,234,568 (within ±0.5%)."


def resolved_for(rows):
    out = []
    for tid, _, gt, _ in rows:
        if gt.get("gt_mode") == "dynamic":
            resolved_gt = {k: v for k, v in gt.items() if not k.startswith("gt_")} | {"ground_truth_output": RENDERED}
            out.append([tid, resolved_gt, "dynamic", gt["gt_sql"],
                        gtc.result_hash(["FISCAL_YEAR", "REVENUE"], [[2027, Decimal("1234567.5")]]), True])
        else:
            out.append([tid, {k: v for k, v in gt.items() if not k.startswith("gt_")}, "static", None, None, False])
    return out


def run_records(run, row2_passes=False):
    gt = {r[0]: {k: v for k, v in r[2].items() if not k.startswith("gt_")} for r in POST_ROWS}
    gt[2] = gt[2] | {"ground_truth_output": RENDERED}
    q = {r[0]: r[1] for r in POST_ROWS}
    answers = {1: ("Revenue for FY2025 came to $999.00.", 0.6),
               2: (("FY2027 revenue to date is $1,234,568.", 1.0) if row2_passes else ("Revenue is $1.1M.", 0.0)),
               3: ("2024 revenue was $1,200.", 0.0), 4: ("Churn rose.", 0.0), 7: ("30 days.", 1.0),
               8: ("About 10 products.", 0.0)}
    out = []
    for tid, (answer, score) in answers.items():
        out += eval_rows(f"{run}-{tid}", q[tid], answer, gt[tid], score)
    out += eval_rows(f"{run}-5", q[5], "", gt[5], None, error="Agent timed out")
    return out


def post_db(**overrides):
    kw = dict(resolved=resolved_for(POST_ROWS),
              eval_data={"r1": run_records("r1"), "r2": run_records("r2", row2_passes=True)},
              spans={"r1": [["r1-2", "SqlExecution_SystemSQL", AGENT2_SQL],
                            ["r1-2", "SystemExecuteSQLTool_system_execute_sql", "SELECT SUM(AMOUNT) FROM __o"]]},
              pre_codes=[["8", "NOT_ANSWERABLE"]],
              results={ROW3_SQL: (["REV"], [[Decimal("1200")]]), PRODUCTS_SQL: (["N"], [[42]]),
                       AGENT2_SQL: (["TOTAL"], [[Decimal("1100000")]])})
    kw.update(overrides)
    return FakeDb(POST_ROWS, **kw)


class PostFlowContracts(unittest.TestCase):
    base = ["--connection", "c", "--eval-table", "DB.S.EVAL", "--agent", "DB.S.GTC_AGENT"]

    def run_post(self, db, *extra):
        return gt_check.GroundTruthCheck(args("post", *self.base, *extra)).post(db)

    def test_failing_rows_are_classified_before_anyone_blames_the_agent(self):
        db = post_db()
        report = self.run_post(db, "--run-name", "r1", "--run-name", "r2")
        by_id = {r["test_id"]: r for r in report["rows"]}
        self.assertEqual({t: r["class"] for t, r in by_id.items()},
                         {1: "JUDGE_FALSE_NEGATIVE", 2: "AGENT_WRONG", 3: "GT_WRONG", 4: "UNVERIFIED",
                          5: "UNSCORED", 8: "AGENT_WRONG"})
        self.assertEqual((by_id[2]["route"], by_id[2]["consistency"]), ("review", "intermittent"))
        self.assertEqual((by_id[8]["route"], by_id[8]["consistency"]), ("semantic_view", "consistent"))
        self.assertEqual(by_id[3]["evidence"]["gt_values_not_in_data"], ["$1,500"])
        self.assertEqual(by_id[2]["evidence"]["agents"][0]["agent_sql"], "DIFFERENT_RESULT")
        self.assertEqual(by_id[1]["evidence"]["agents"][0]["agent_sql"], "UNAVAILABLE")
        self.assertEqual((report["decision"], report["gate"], report["exit_code"]), ("GT_ISSUES", "GT-CHECK-REPAIR", 2))
        self.assertEqual(report["gt_wrong_test_ids"], [3])
        self.assertEqual(report["agent_wrong_test_ids"], [2, 8])
        self.assertEqual(report["fix_order"], [3, 8, 4, 2, 1, 5])
        self.assertEqual(report["scores"]["r1"], {"raw": 0.2667, "adjusted": 0.32, "n_raw": 6, "n_adjusted": 5,
                                                  "unscored": 1})
        self.assertNotIn("1234567", json.dumps(report))  # data rows never appear in the report
        writes = [s for s, _ in db.writes()]
        self.assertEqual([s for s in writes if not s.startswith(("CREATE TRANSIENT TABLE IF NOT EXISTS DB.S.EVAL_GT_ISSUES",
                                                                  "DELETE FROM DB.S.EVAL_GT_ISSUES", "INSERT INTO DB.S.EVAL_GT_ISSUES"))], [])
        self.assertIn(("DELETE FROM DB.S.EVAL_GT_ISSUES WHERE SOURCE = 'post' AND RUN_NAME = %s", ("r1,r2",)), db.writes())
        recorded = {r[0]: (r[1], r[5], r[7], r[8]) for r in db.batches[0][1]}
        self.assertEqual(recorded["3"], ("GT_WRONG", None, "post", "r1,r2"))

    def test_auto_exclude_keeps_wrong_ground_truth_out_until_edited(self):
        db = post_db()
        report = self.run_post(db, "--run-name", "r1", "--auto-exclude")
        self.assertEqual((report["decision"], report["exit_code"], report["exclusions"]["post"]), ("GT_ISSUES", 0, [3]))
        row3 = next(r for r in db.batches[0][1] if r[0] == "3")
        self.assertEqual((row3[5], row3[6]), ("post", hash_of(POST_ROWS[2])))
        later = FakeDb(GOOD_ROWS + [POST_ROWS[2]], issues=[["3", hash_of(POST_ROWS[2]), 0, 1]])
        pre = gt_check.GroundTruthCheck(args("pre", *self.base, "--mode", "standard")).pre(later)
        self.assertEqual(pre["exclusions"]["post"], [3])
        staging = next(p for s, p in later.writes() if s.startswith("CREATE OR REPLACE TRANSIENT TABLE DB.S.EVAL_RESOLVED_STAGING"))
        self.assertEqual(staging, (3,))
        relabeled = [r for s, rows in later.batches if s.startswith("INSERT INTO DB.S.EVAL_GT_ISSUES")
                     for r in rows if r[5] == "post"]
        self.assertEqual(relabeled, [])  # pre never writes post's exclusions; post keeps its own records
        edited = FakeDb(GOOD_ROWS + [POST_ROWS[2]], issues=[["3", "hash-before-the-fix", 0, 1]])
        pre = gt_check.GroundTruthCheck(args("pre", *self.base, "--mode", "skip")).pre(edited)
        self.assertEqual(pre["exclusions"]["post"], [])

    def test_summary_asks_without_running_sql_or_writing(self):
        db = post_db()
        report = self.run_post(db, "--run-name", "r1", "--summary")
        self.assertEqual(report["decision"], "FAILURES")
        self.assertEqual(report["counts"], {"rows": 7, "failing": 5, "unscored": 1})
        self.assertEqual(report["ask"]["gate"], "GT-CHECK-POST-ASK")
        self.assertIn("5 of 7 rows failed", report["ask"]["question"])
        self.assertEqual(db.writes(), [])
        self.assertFalse([s for s, _ in db.statements if s in (ROW3_SQL, PRODUCTS_SQL, AGENT2_SQL)])

    def test_trace_and_run_problems(self):
        zero = {"r1": [dict(r, EVAL_AGG_SCORE=0.0) for r in run_records("r1")]}
        report = self.run_post(post_db(eval_data=zero), "--run-name", "r1", "--summary")
        self.assertIn("ALL_ZERO_RUN", {f["code"] for f in report["findings"]})
        report = self.run_post(post_db(spans="error"), "--run-name", "r1")
        self.assertIn("TRACE_UNAVAILABLE", {f["code"] for f in report["findings"]})
        self.assertEqual(report["decision"], "GT_ISSUES")
        report = self.run_post(post_db(), "--run-name", "missing-run")
        self.assertEqual((report["decision"], report["gate"]), ("BLOCKED", "GT-CHECK-BLOCKER"))
        report = gt_check.GroundTruthCheck(args("post", "--connection", "c", "--eval-table", "DB.S.EVAL")).post(
            FakeDb(POST_ROWS))
        self.assertEqual(report["findings"][0]["code"], "RESOLVED_TABLE_MISSING")

    def test_variant_agents_are_checked_on_one_row_set(self):
        db = post_db()
        report = self.run_post(db, "--run-name", "r1", "--run-name", "GTC_AGENT_MODEL_B=r2")
        self.assertEqual(report["runs"], ["r1", "GTC_AGENT_MODEL_B=r2"])
        agents = [p[2] for s, p in db.statements if s.startswith("SELECT RECORD_ID, INPUT_ID")]
        self.assertEqual(agents, ["GTC_AGENT", "GTC_AGENT_MODEL_B"])
        self.assertEqual(set(report["scores"]), {"r1", "GTC_AGENT_MODEL_B=r2"})
        with self.assertRaises(ValueError):
            gt_check.GroundTruthCheck(args("post", "--connection", "c", "--eval-table", "DB.S.EVAL",
                                           "--agent", "DB.S.A; DROP"))

    def test_without_run_names_post_reports_drift(self):
        report = gt_check.GroundTruthCheck(args("post", "--connection", "c", "--eval-table", "DB.S.EVAL")).post(
            post_db(resolved=[[2, {}, "dynamic", DYNAMIC_SQL,
                               gtc.result_hash(["FISCAL_YEAR", "REVENUE"], [[2027, Decimal("1234567.5")]]), True]]))
        self.assertEqual((report["decision"], report["drifted_test_ids"]), ("STABLE", []))

    def test_pre_stores_and_carries_static_hashes(self):
        db = FakeDb(GOOD_ROWS)
        gt_check.GroundTruthCheck(args("pre", *self.base, "--mode", "full")).pre(db)
        stored = next(rows for s, rows in db.batches if s.startswith("INSERT INTO DB.S.EVAL_RESOLVED_HASHES"))
        self.assertEqual(stored[0][:3], ("1", gtc.result_hash(["S"], [[Decimal("999")]]), "qid-static"))
        self.assertTrue(any(s.startswith("UPDATE DB.S.EVAL_RESOLVED_STAGING SET GT_RESULT_HASH = H.GT_RESULT_HASH")
                            for s, _ in db.writes()))
        sql = GOOD_ROWS[0][2]["gt_sql"]
        carried = FakeDb(GOOD_ROWS, previous_static=[[1, sql, "h-old", "q-old", "2026-12-01T00:00:00.000+00:00"]])
        gt_check.GroundTruthCheck(args("pre", *self.base, "--mode", "skip")).pre(carried)
        stored = next(rows for s, rows in carried.batches if s.startswith("INSERT INTO DB.S.EVAL_RESOLVED_HASHES"))
        self.assertEqual(stored, [("1", "h-old", "q-old", sql, "2026-12-01T00:00:00.000+00:00")])
        changed = FakeDb(GOOD_ROWS, previous_static=[[1, "SELECT 1", "h-old", "q-old", "2026-12-01"]])
        gt_check.GroundTruthCheck(args("pre", *self.base, "--mode", "skip")).pre(changed)
        self.assertFalse([s for s, _ in changed.batches if s.startswith("INSERT INTO DB.S.EVAL_RESOLVED_HASHES")])


# --------------------------------------------------------------------------- repository wiring

class WiringContracts(unittest.TestCase):
    def markdown(self):
        return [p for p in (ROOT / "skills").rglob("*.md") if ".venv" not in p.parts]

    def test_every_gt_check_gate_is_registered(self):
        inventory = (ROOT / "references/gate-inventory.md").read_text()
        used = set()
        for path in self.markdown() + [ROOT / "SKILL.md", SCRIPTS / "gtc_common.py"]:
            used |= set(re.findall(r"GT-CHECK-[A-Z]+(?:-[A-Z]+)*", path.read_text()))
        self.assertTrue(used)
        for gate in sorted(used):
            with self.subTest(gate=gate):
                self.assertIn(f"| `{gate}` |", inventory)

    # Steps that diagnose failing rows use only post's agent_wrong_test_ids; steps that compare variants
    # compare post's adjusted scores on one row set. Both run post before anything else.
    DIAGNOSE = ["skills/agent-evaluation/SKILL.md", "skills/agent-optimizer/references/optimize.md",
                "skills/agent-instruction-optimizer/SKILL.md", "skills/agent-gepa-optimizer/SKILL.md"]
    COMPARE = ["skills/agent-optimizer/references/flag-sweep.md", "skills/agent-model-tester/SKILL.md",
               "skills/agent-gepa-optimizer/SKILL.md"]

    def test_every_failure_analysis_runs_post_first(self):
        for rel in sorted(set(self.DIAGNOSE + self.COMPARE)):
            text = (ROOT / rel).read_text()
            with self.subTest(path=rel):
                self.assertRegex(text, r"gt_check\.py post[^`]*--run-name")
                self.assertIn("agent_wrong_test_ids" if rel in self.DIAGNOSE else "scores.adjusted", text)
        self.assertIn("agent_wrong_test_ids", (ROOT / "skills/agent-evaluation/references/root-cause-analysis.md").read_text())

    def test_every_eval_launch_runs_pre(self):
        for path in self.markdown():
            if path.name == "README.md" or "agent-ground-truth-check" in path.parts:
                continue
            text = path.read_text()
            if re.search(r"EXECUTE_AI_EVALUATION\(\s*'START'", text):
                with self.subTest(path=str(path.relative_to(ROOT))):
                    self.assertIn("agent-ground-truth-check", text)


if __name__ == "__main__":
    unittest.main()
