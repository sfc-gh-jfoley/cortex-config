#!/usr/bin/env python3
"""Ground-truth check for Cortex Agent evaluations: one check, run before and after an eval.

  triage   Read-only summary and the recommended check mode. Feeds the
           "check the ground truth before this run?" question (GT-CHECK-PRE-ASK).
  pre      Before a run, check every row against the agent, its semantic views and the data,
           then build <EVAL_TABLE>_RESOLVED: dynamic answers rendered from their SQL, authoring
           keys (gt_*) stripped. Every eval launch reads this table or a view over it.
           --dry-run checks without writing anything.
  post     After a run, check what failed and why: re-run ground-truth SQL and report rows
           whose answer moved during the run.

Usage:
    uv run python scripts/gt_check.py triage --connection C --eval-table DB.S.T
    uv run python scripts/gt_check.py pre    --connection C --eval-table DB.S.T --agent DB.S.A \\
        --mode standard [--if-stale] [--views DB.S.V1,DB.S.V2] [--config eval_config.yaml] [--exclude 3,9]
    uv run python scripts/gt_check.py post   --connection C --eval-table DB.S.T

JSON report on stdout, progress on stderr. Data rows never appear in the report.
Exit codes: 0 proceed, 2 blocked / row failures / drift, 1 tool error.
"""

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gtc_common as gtc  # noqa: E402

DEFAULT_CHECKER = (Path(__file__).resolve().parents[4] / "semantic-view-toolkit" / "skills"
                   / "sv-coverage-checker" / "sv_coverage_checker.py")
MEMORY_TABLE = "GT_CHECK_MEMORY_GT"
COVERAGE_CHUNK = 500
EVAL_DATA_SQL = ("SELECT RECORD_ID, INPUT_ID, TIMESTAMP, INPUT, OUTPUT, ERROR, GROUND_TRUTH, METRIC_NAME, "
                 "EVAL_AGG_SCORE, METRIC_STATUS, METRIC_CALLS "
                 "FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_EVALUATION_DATA(%s, %s, %s, 'CORTEX AGENT', %s))")
SPAN_SQL = ('SELECT RECORD_ATTRIBUTES:"ai.observability.record_id"::VARCHAR AS RECORD_ID, RECORD:name::VARCHAR AS SPAN, '
            'RECORD_ATTRIBUTES:"snow.ai.observability.agent.tool.sql_execution.query"::VARCHAR AS SQL_TEXT '
            "FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_OBSERVABILITY_EVENTS(%s, %s, %s, 'CORTEX AGENT')) "
            'WHERE RECORD_ATTRIBUTES:"snow.ai.observability.run.name"::VARCHAR = %s '
            'AND RECORD_ATTRIBUTES:"snow.ai.observability.agent.tool.sql_execution.query" IS NOT NULL '
            "ORDER BY START_TIMESTAMP")
_TIMEOUT_RE = re.compile(r"timeout|timed out|canceled", re.I)


def log(message):
    print(f"[gt-check] {message}", file=sys.stderr)


def connect(connection_name, timeout):
    import snowflake.connector
    return snowflake.connector.connect(
        connection_name=connection_name,
        session_parameters={"QUERY_TAG": "agent-ground-truth-check", "STATEMENT_TIMEOUT_IN_SECONDS": timeout},
    )


class Db:
    """Thin wrapper over a snowflake.connector connection."""

    def __init__(self, conn):
        self.conn = conn

    def query(self, sql, params=None, limit=None):
        cur = self.conn.cursor()
        try:
            if params is None:
                cur.execute(sql)
            else:
                cur.execute(sql, params)
            cols = [d[0] for d in (cur.description or [])]
            data = cur.fetchmany(limit) if limit else cur.fetchall()
            return cols, [list(r) for r in data], getattr(cur, "sfqid", None)
        finally:
            cur.close()

    def dicts(self, sql, params=None):
        cols, data, _ = self.query(sql, params)
        return [dict(zip(cols, r)) for r in data]

    def execute(self, sql, params=None):
        self.query(sql, params)

    def executemany(self, sql, rows):
        cur = self.conn.cursor()
        try:
            cur.executemany(sql, rows)
        finally:
            cur.close()


# --------------------------------------------------------------------------- coverage adapter

class _Row:
    """Row with Snowpark-style access by position or column name."""

    def __init__(self, names, values):
        self._values = values
        self._index = {}
        for i, name in enumerate(names):
            self._index.setdefault(name, i)
            self._index.setdefault(str(name).lower(), i)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        i = self._index.get(key, self._index.get(str(key).lower()))
        if i is None:
            raise KeyError(key)
        return self._values[i]


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def collect(self):
        return self._rows


class ConnectorSession:
    """The Snowpark calls sv_coverage_checker makes (session.sql(...).collect()), served over the
    connector. Ground-truth SQL is supplied in memory, so the coverage check creates no table."""

    def __init__(self, db, items):
        self.db = db
        self.items = items

    def sql(self, text):
        if " ".join(text.split()).upper() == f"SELECT QUESTION_ID, SQL_TEXT FROM {MEMORY_TABLE}":
            return _Result([_Row(["QUESTION_ID", "SQL_TEXT"], [qid, sql]) for qid, sql in self.items])
        cols, data, _ = self.db.query(text)
        return _Result([_Row(cols, row) for row in data])


def load_checker(override=None):
    for candidate in (override, os.environ.get("SV_COVERAGE_CHECKER_PATH"), str(DEFAULT_CHECKER)):
        if candidate and Path(candidate).is_file():
            spec = importlib.util.spec_from_file_location("sv_coverage_checker", candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module, candidate
    return None, None


def _quote(name):
    return '"' + str(name).replace('"', '""') + '"'


def _short_error(exc):
    return " ".join(str(exc).split())[:300]


def parse_ids(text):
    ids = []
    for part in (text or "").split(","):
        part = part.strip()
        if part:
            ids.append(int(part) if re.fullmatch(r"-?\d+", part) else part)
    return ids


# --------------------------------------------------------------------------- ground-truth check

class GroundTruthCheck:
    def __init__(self, args):
        self.args = args
        self.mode = getattr(args, "mode", None)
        self.eval_table = gtc.validate_fqn(args.eval_table, "--eval-table")
        self.id_col = gtc.validate_identifier(args.id_column, "--id-column")
        self.resolved = gtc.resolved_name(self.eval_table)
        self.issues_table = f"{self.eval_table}_GT_ISSUES"
        self.agent = gtc.validate_fqn(args.agent, "--agent") if getattr(args, "agent", None) else None
        self.views = [gtc.validate_fqn(v.strip(), "--views") for v in (getattr(args, "views", "") or "").split(",")
                      if v.strip()]
        self.requested = parse_ids(getattr(args, "exclude", ""))
        self.operator_ids, self.auto_ids, self.post_ids, self.restored = [], [], [], []
        self.excluded = []
        if getattr(args, "warehouse", None):
            gtc.validate_identifier(args.warehouse, "--warehouse")
        self.findings = []
        self.columns = []
        self.catalog = {"tools": [], "index": {}}
        self.context = {"today": None, "now": None, "timezone": None, "warehouse": None}
        self.checker_info = None
        self.fresh_hashes = {}
        self.previous = None
        self.previous_exclusions = []
        self.previous_ids = set()
        self.db = None

    # ----- helpers

    def add(self, items):
        self.findings.extend(items)

    def attach(self, db):
        """Bind the connection; use --warehouse right away so early metadata queries have one."""
        self.db = db
        warehouse = getattr(self.args, "warehouse", None)
        if warehouse:
            self.db.execute(f"USE WAREHOUSE {warehouse.upper()}")
            self.context["warehouse"] = warehouse.upper()

    def blocked(self):
        return any(f["severity"] == "BLOCKER" for f in self.findings)

    def table_columns(self, fqn):
        database, schema, name = fqn.split(".")
        recs = self.db.dicts(
            f"SELECT COLUMN_NAME, DATA_TYPE FROM {database}.INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION", (schema, name))
        return [(r["COLUMN_NAME"], str(r["DATA_TYPE"]).upper()) for r in recs]

    def previous_comment(self):
        database, schema, name = self.resolved.split(".")
        try:
            recs = self.db.dicts(f"SHOW TABLES LIKE %s IN SCHEMA {database}.{schema}", (name,))
        except Exception:
            return None
        for rec in recs:
            if str(rec.get("name", "")).upper() == name:
                return gtc.parse_resolved_comment(rec.get("comment"))
        return None

    def fingerprint(self):
        _, data, _ = self.db.query(f"SELECT HASH_AGG(*) FROM {self.eval_table}")
        return str(data[0][0]) if data else "0"

    def load_previous(self):
        """The last resolve's comment and the exclusions recorded in the issues table."""
        self.previous = self.previous_comment()
        try:
            recs = self.db.dicts(
                "SELECT TEST_ID, GT_HASH, MAX(IFF(EXCLUDED_BY = 'operator', 1, 0)) AS BY_OPERATOR, "
                "MAX(IFF(EXCLUDED_BY = 'post', 1, 0)) AS BY_POST "
                f"FROM {self.issues_table} WHERE EXCLUDED_BY IS NOT NULL GROUP BY 1, 2")
        except Exception:
            recs = []  # no issues table yet
        self.previous_exclusions = [
            {"id": gtc.id_from_text(r["TEST_ID"]), "hash": r["GT_HASH"],
             "kind": "operator" if r["BY_OPERATOR"] else ("post" if r["BY_POST"] else "pre")}
            for r in recs]

    def set_exclusions(self, rows):
        """Which rows sit out this run. A recorded exclusion carries forward while the row's question
        and ground truth are unchanged: operator and post exclusions in every mode, pre
        auto-exclusions only in skip mode (full and standard re-derive them)."""
        hashes = {str(r["id"]): r["hash"] for r in rows}
        unknown = [x for x in self.requested if str(x) not in hashes]
        if unknown:
            self.add([gtc.finding("EXCLUDE_UNKNOWN_ID", "WARN", "setup", f"--exclude IDs not in the table: {unknown}")])
        operator = [x for x in self.requested if str(x) in hashes]
        carried, post = [], []
        if not getattr(self.args, "reset_exclusions", False):
            for prev in self.previous_exclusions:
                if hashes.get(str(prev["id"])) != prev["hash"]:
                    continue  # row edited or removed: the exclusion lapses and the row is checked again
                if prev["kind"] == "operator":
                    operator.append(prev["id"])
                elif prev["kind"] == "post":
                    post.append(prev["id"])
                elif self.mode == "skip":
                    carried.append(prev["id"])
        self.operator_ids = sorted({str(x): x for x in operator}.values(), key=gtc.id_key)
        op = {str(x) for x in self.operator_ids}
        self.post_ids = sorted({str(x): x for x in post if str(x) not in op}.values(), key=gtc.id_key)
        taken = op | {str(x) for x in self.post_ids}
        self.auto_ids = sorted({str(x): x for x in carried if str(x) not in taken}.values(), key=gtc.id_key)
        self.excluded = self.operator_ids + self.auto_ids + self.post_ids
        self.previous_ids = {str(p["id"]) for p in self.previous_exclusions if hashes.get(str(p["id"])) == p["hash"]}

    def is_excluded(self, tid):
        return str(tid) in {str(x) for x in self.excluded}

    def included(self, rows):
        excluded = {str(x) for x in self.excluded}
        return [r for r in rows if str(r["id"]) not in excluded]

    def apply_auto_exclusions(self, rows):
        """--auto-exclude (AUTONOMOUS): leave failing rows out of the run and record why, instead of
        pausing. A DEV/TEST duplicate keeps one copy. Blockers still stop the run."""
        if not getattr(self.args, "auto_exclude", False) or self.blocked() or not rows:
            return
        new_ids, notes = gtc.auto_exclusions(rows, self.findings, self.excluded)
        if new_ids:
            self.auto_ids = sorted(self.auto_ids + new_ids, key=gtc.id_key)
            self.excluded = self.operator_ids + self.auto_ids + self.post_ids
            if self.mode != "skip":
                excluded = {str(x) for x in self.excluded}
                notes_by_id = {str(n["test_id"]): n["detail"] for n in notes}
                kept = []
                for item in self.findings:
                    tid = str(item.get("test_id"))
                    if item["layer"] == "hygiene" and tid not in excluded:
                        continue  # recomputed below for the rows still in the run
                    if item["code"] == "SPLIT_LEAK" and tid in notes_by_id:
                        item = dict(item, detail=notes_by_id[tid])
                    kept.append(item)
                self.findings = kept + gtc.hygiene_findings(self.included(rows))
        limit = getattr(self.args, "max_exclude_share", 0.25)
        sitting_out = len(self.auto_ids) + len(self.post_ids)
        if sitting_out / len(rows) > limit and not any(f["code"] == "TOO_MANY_EXCLUSIONS" for f in self.findings):
            self.add([gtc.finding("TOO_MANY_EXCLUSIONS", "BLOCKER", "setup",
                                 f"{sitting_out} of {len(rows)} rows would sit out (limit {limit:.0%}); the "
                                 "ground truth needs repair before an eval says anything (--max-exclude-share)")])

    # ----- setup layer

    def load_rows(self):
        self.columns = self.table_columns(self.eval_table)
        names = {c.upper(): t for c, t in self.columns}
        if not self.columns:
            self.add([gtc.finding("EVAL_TABLE_NOT_FOUND", "BLOCKER", "setup",
                                 f"{self.eval_table} not found or not visible to this role")])
            return []
        if self.eval_table.endswith("_RESOLVED"):
            self.add([gtc.finding("SOURCE_IS_RESOLVED", "BLOCKER", "setup",
                                 "pass the source eval table, not the resolved copy")])
        missing = [c for c in (self.id_col, "INPUT_QUERY", "GROUND_TRUTH") if c not in names]
        if missing:
            self.add([gtc.finding("MISSING_COLUMN", "BLOCKER", "setup", f"eval table lacks {', '.join(missing)}")])
            return []
        conflicts = [c for c in gtc.PROVENANCE_COLUMNS if c in names]
        if conflicts:
            self.add([gtc.finding("PROVENANCE_COLUMN_CONFLICT", "BLOCKER", "setup",
                                 f"eval table already has {', '.join(conflicts)}; the resolved table adds these")])
        if names["GROUND_TRUTH"] != "VARIANT":
            self.add([gtc.finding("GT_COLUMN_NOT_VARIANT", "WARN", "setup",
                                 f"GROUND_TRUTH is {names['GROUND_TRUTH']}; docs specify VARIANT (the resolved "
                                 "table converts it)")])
        select = [_quote(self.id_col), "INPUT_QUERY", "GROUND_TRUTH::VARCHAR AS GT"]
        select += [c for c in ("SPLIT", "TEST_CATEGORY") if c in names]
        recs = self.db.dicts(f"SELECT {', '.join(select)} FROM {self.eval_table}")
        rows = []
        for rec in recs:
            gt, error = gtc.parse_gt(rec.get("GT"))
            rows.append({
                "id": gtc.normalize_id(rec.get(self.id_col)),
                "question": rec.get("INPUT_QUERY") or "",
                "gt": gt,
                "gt_error": error,
                "split": rec.get("SPLIT"),
                "category": rec.get("TEST_CATEGORY"),
                "hash": gtc.row_hash(rec.get("INPUT_QUERY"), gt, rec.get("GT")),
            })
        if not rows:
            self.add([gtc.finding("EMPTY_DATASET", "BLOCKER", "setup", "eval table has no rows")])
        missing_ids = sum(1 for r in rows if r["id"] is None)
        if missing_ids:
            self.add([gtc.finding("MISSING_ID", "BLOCKER", "setup", f"{missing_ids} rows have no {self.id_col}; IDs "
                                 "are needed to exclude rows and join results back")])
        seen = {}
        for row in rows:
            if row["id"] is not None:
                seen.setdefault(str(row["id"]), []).append(row)
        for tid, group in seen.items():
            if len(group) > 1:
                self.add([gtc.finding("DUPLICATE_ID", "FAIL", "format", f"{len(group)} rows share this ID",
                                     group[0]["id"])])
        return rows

    def load_agent(self, checks=True):
        """Parse the agent spec into the tool catalog; checks=False skips pre's setup checks."""
        try:
            recs = self.db.dicts(f"DESCRIBE AGENT {self.agent}")
        except Exception as exc:
            self.add([gtc.finding("AGENT_NOT_FOUND", "BLOCKER", "setup", _short_error(exc))])
            return
        record = recs[0] if recs else {}
        key = next((k for k in record if str(k).lower() in ("agent_spec", "spec")), None)
        try:
            spec = gtc.parse_spec(record.get(key) if key else None)
        except Exception as exc:
            self.add([gtc.finding("AGENT_SPEC_UNPARSEABLE", "BLOCKER", "setup", _short_error(exc))])
            return
        self.catalog = gtc.tool_catalog(spec)
        if not checks:
            return
        if self.agent.split(".")[:2] != self.eval_table.split(".")[:2]:
            self.add([gtc.finding("SCHEMA_MISMATCH", "BLOCKER", "setup",
                                 "eval table must be in the agent's database and schema, or every metric "
                                 "fails with 'Metric failed'")])
        model = gtc.orchestration_model(spec)
        if not model or str(model).lower() == "auto":
            self.add([gtc.finding("ORCHESTRATION_MODEL_AUTO", "INFO", "setup",
                                 "name the orchestration model explicitly so a model change isn't read as "
                                 "agent variance")])
        for tool in self.catalog["tools"]:
            if tool["kind"] != "analyst":
                continue
            if not tool["warehouse"]:
                self.add([gtc.finding("NO_TOOL_WAREHOUSE", "BLOCKER", "setup",
                                     f"tool '{tool['name']}' has no execution_environment.warehouse; "
                                     "DATA_AGENT_RUN fails with 399504")])
            view = tool["semantic_view"]
            if not view:
                continue
            try:
                gtc.validate_fqn(view, "semantic_view")
            except ValueError:
                self.add([gtc.finding("SV_NAME_UNCHECKED", "INFO", "setup",
                                     f"semantic view '{view}' isn't a plain 3-part name; existence not checked")])
                continue
            database, schema, name = view.split(".")
            try:
                recs = self.db.dicts(f"SHOW SEMANTIC VIEWS LIKE %s IN SCHEMA {database}.{schema}", (name,))
                exists = any(str(r.get("name", "")).upper() == name for r in recs)
            except Exception:
                exists = False
            if not exists:
                self.add([gtc.finding("SV_MISSING", "BLOCKER", "setup",
                                     f"semantic view {view} (tool '{tool['name']}') not found or not visible")])

    def set_context(self):
        database, schema, _ = self.eval_table.split(".")
        self.db.execute(f"USE DATABASE {database}")
        self.db.execute(f"USE SCHEMA {database}.{schema}")
        warehouse = getattr(self.args, "warehouse", None)
        if not warehouse:
            candidates = [t["warehouse"] for t in self.catalog["tools"] if t.get("warehouse")]
            warehouse = candidates[0] if candidates else None
        if warehouse:
            try:
                gtc.validate_identifier(warehouse, "warehouse")
                self.db.execute(f"USE WAREHOUSE {warehouse}")
                self.context["warehouse"] = warehouse.upper()
            except Exception as exc:
                self.add([gtc.finding("WAREHOUSE_UNAVAILABLE", "WARN", "setup",
                                     f"could not use warehouse {warehouse}: {_short_error(exc)}")])
        _, data, _ = self.db.query("SELECT TO_VARCHAR(CURRENT_DATE(), 'YYYY-MM-DD'), "
                                   "TO_VARCHAR(CURRENT_TIMESTAMP(), 'YYYY-MM-DD HH24:MI TZH:TZM'), "
                                   "TO_VARCHAR(CURRENT_TIMESTAMP(), 'YYYY-MM-DD\"T\"HH24:MI:SS.FF3TZH:TZM')")
        self.context["today"], self.context["now"], self.context["resolved_at"] = data[0]
        try:
            recs = self.db.dicts("SHOW PARAMETERS LIKE 'TIMEZONE' IN SESSION")
            self.context["timezone"] = recs[0].get("value") if recs else None
        except Exception:
            pass

    def load_configs(self):
        versions = set()
        configs = []
        for path in getattr(self.args, "config", []) or []:
            try:
                import yaml
                with open(path) as handle:
                    configs.append((path, yaml.safe_load(handle) or {}))
            except Exception as exc:
                self.add([gtc.finding("CONFIG_UNREADABLE", "BLOCKER", "config", f"{path}: {_short_error(exc)}")])
        reference_free = bool(getattr(self.args, "reference_free", False))
        if configs and not any(gtc.needs_ground_truth(cfg) for _, cfg in configs):
            reference_free = True
        return configs, versions, reference_free

    def check_grants(self, versions):
        try:
            recs = self.db.dicts("SHOW PARAMETERS LIKE 'CORTEX_MODELS_ALLOWLIST' IN ACCOUNT")
        except Exception:
            self.add([gtc.finding("GRANT_CHECK_UNAVAILABLE", "INFO", "grants",
                                 "couldn't read CORTEX_MODELS_ALLOWLIST; verify judge model access")])
            return
        value = recs[0].get("value") if recs else None
        self.add(gtc.allowlist_findings(value, versions))

    def check_views(self, has_dynamic):
        bare = self.resolved.split(".")[-1]
        for view in self.views:
            try:
                _, data, _ = self.db.query("SELECT GET_DDL('VIEW', %s)", (view,))
                ddl = data[0][0] if data else ""
            except Exception:
                self.add([gtc.finding("VIEW_MISSING", "WARN", "setup", f"{view} not found; create it over {bare}")])
                continue
            if not re.search(rf"\b{re.escape(bare)}\b", ddl or "", re.I):
                severity = "BLOCKER" if has_dynamic else "WARN"
                self.add([gtc.finding("VIEW_NOT_ON_RESOLVED", severity, "setup",
                                     f"{view} doesn't read {bare}; recreate it as SELECT * FROM {self.resolved} ...")])

    # ----- SQL layers

    def coverage(self, plans):
        """plans: test_id -> {"sql", "tool", "mode"}; returns test_id -> coverage status."""
        status = {}
        checker, path = (None, None)
        groups, compile_only = {}, []
        for tid, plan in plans.items():
            tool = plan["tool"]
            if gtc.is_semantic_view_query(plan["sql"]):
                compile_only.append(tid)
            elif tool and tool.get("semantic_model_file"):
                status[tid] = "UNCHECKED:SEMANTIC_MODEL_FILE"
                compile_only.append(tid)
            elif tool and tool.get("semantic_view"):
                groups.setdefault(tool["semantic_view"], []).append(tid)
            else:
                status[tid] = "UNCHECKED:" + ("NOT_ANALYST_TOOL" if tool else "NO_EXPECTED_TOOL")
                compile_only.append(tid)
        if groups:
            checker, path = load_checker(getattr(self.args, "coverage_module", None))
            if checker is None:
                self.add([gtc.finding("COVERAGE_CHECKER_UNAVAILABLE", "WARN", "coverage",
                                     "semantic-view-toolkit sv_coverage_checker.py not found; only compiling SQL "
                                     "(set --coverage-module or SV_COVERAGE_CHECKER_PATH)")])
                for tids in groups.values():
                    for tid in tids:
                        status[tid] = "UNCHECKED:CHECKER_UNAVAILABLE"
                        compile_only.append(tid)
                groups = {}
            else:
                self.checker_info = {"path": path, "version": getattr(checker, "CHECKER_VERSION", None)}
        for view, tids in groups.items():
            for start in range(0, len(tids), COVERAGE_CHUNK):
                chunk = tids[start:start + COVERAGE_CHUNK]
                session = ConnectorSession(self.db, [(str(t), plans[t]["sql"]) for t in chunk])
                try:
                    result = checker.sv_coverage_checker(session, MEMORY_TABLE, view)
                except Exception as exc:
                    self.add([gtc.finding("COVERAGE_ERROR", "WARN", "coverage", f"{view}: {_short_error(exc)}")])
                    for tid in chunk:
                        status[tid] = "UNCHECKED:COVERAGE_ERROR"
                        compile_only.append(tid)
                    continue
                if any("SV manifest parse failed" in str(w) for w in result.get("warnings", [])):
                    self.add([gtc.finding("SV_DDL_UNREADABLE", "WARN", "coverage",
                                         f"couldn't read GET_DDL for {view}; coverage not checked")])
                    for tid in chunk:
                        status[tid] = "UNCHECKED:SV_DDL_UNREADABLE"
                        compile_only.append(tid)
                    continue
                by_id = {str(t): t for t in chunk}
                for verdict in result.get("verdicts", []):
                    tid = by_id.get(str(verdict.get("question_id")))
                    if tid is None:
                        continue
                    kind = verdict.get("status")
                    detail = verdict.get("gap_detail") or verdict.get("failure_mode") or ""
                    status[tid] = kind
                    if kind == "NOT_ANSWERABLE":
                        self.add([gtc.finding("NOT_ANSWERABLE", "FAIL", "coverage",
                                             f"{view}: {verdict.get('failure_mode')} {detail}".strip(), tid)])
                    elif kind == "EXPLAIN_FAILED":
                        self.add([gtc.finding("GT_SQL_DOES_NOT_COMPILE", "FAIL", "coverage", str(detail)[:300], tid)])
                    elif kind == "UNKNOWN":
                        self.add([gtc.finding("COVERAGE_UNKNOWN", "WARN", "coverage", str(detail)[:300], tid)])
        for tid in compile_only:
            try:
                self.db.query(f"EXPLAIN USING TEXT {plans[tid]['sql']}")
                status.setdefault(tid, "COMPILES")
            except Exception as exc:
                status[tid] = "EXPLAIN_FAILED"
                self.add([gtc.finding("GT_SQL_DOES_NOT_COMPILE", "FAIL", "coverage", _short_error(exc), tid)])
        return status

    def data_check(self, row, sql):
        tid = row["id"]
        try:
            cols, data, qid = self.db.query(sql, limit=self.args.max_data_rows)
        except Exception as exc:
            code, severity = ("GT_SQL_TIMEOUT", "WARN") if _TIMEOUT_RE.search(str(exc)) else ("GT_SQL_ERROR", "FAIL")
            self.add([gtc.finding(code, severity, "data", _short_error(exc), tid)])
            return "ERROR"
        if len(data) < self.args.max_data_rows:  # complete result: post can tell drift from a wrong answer
            self.fresh_hashes[str(tid)] = {"hash": gtc.result_hash(cols, data), "query_id": qid, "sql": sql,
                                           "at": self.context["resolved_at"]}
        if not data:
            self.add([gtc.finding("GT_SQL_NO_ROWS", "WARN", "data", "ground-truth SQL returns no rows", tid)])
            return "NO_ROWS"
        if gtc.is_empty_result(data):
            self.add([gtc.finding("GT_SQL_ALL_NULL", "WARN", "data", "first result row is all NULL", tid)])
            return "ALL_NULL"
        numbers, tolerance = gtc.extract_numbers(gtc.output_text(row["gt"]))
        missing = gtc.unmatched_numbers(numbers, data, tolerance)
        if missing:
            self.add([gtc.finding("GT_VALUE_MISMATCH", "WARN", "data",
                                 f"{len(missing)} of {len(numbers)} values in the answer don't appear in the "
                                 f"current data: {', '.join(missing[:8])}", tid)])
            return "MISMATCH"
        return "MATCH" if numbers else "NO_VALUES"

    def resolve_dynamic(self, row):
        tid, gt = row["id"], row["gt"]
        try:
            cols, data, qid = self.db.query(gt["gt_sql"], limit=gtc.DYNAMIC_FETCH_LIMIT + 1)
        except Exception as exc:
            self.add([gtc.finding("DYNAMIC_SQL_ERROR", "FAIL", "dynamic", _short_error(exc), tid)])
            return None
        if len(data) > gtc.DYNAMIC_FETCH_LIMIT:
            self.add([gtc.finding("DYNAMIC_RESULT_TOO_LARGE", "FAIL", "dynamic",
                                 f"more than {gtc.DYNAMIC_FETCH_LIMIT} rows; aggregate the ground-truth query", tid)])
            return None
        try:
            output = gtc.resolve_output(gt, cols, data, self.context)
        except gtc.TemplateError as exc:
            self.add([gtc.finding(exc.code, "FAIL", "dynamic", exc.detail, tid)])
            return None
        if not output.strip():
            self.add([gtc.finding("DYNAMIC_RENDERED_BLANK", "FAIL", "dynamic", "template rendered to blank text", tid)])
            return None
        if len(data) > gtc.ROWS_LIMIT and "{ROWS" in str(gt.get("gt_template", "")).upper():
            self.add([gtc.finding("TEMPLATE_ROWS_TRUNCATED", "WARN", "dynamic",
                                 f"{{ROWS}} shows {gtc.ROWS_LIMIT} of {len(data)} rows", tid)])
        return {"output": output, "hash": gtc.result_hash(cols, data), "query_id": qid, "sql": gt["gt_sql"],
                "rows": len(data), "empty": gtc.is_empty_result(data)}

    # ----- commands

    def run_checks(self, db):
        """Shared body of check and resolve. Returns (rows, dynamic results)."""
        self.attach(db)
        configs, versions, reference_free = self.load_configs()
        rows = self.load_rows()
        if self.blocked() or not rows:
            return rows, {}
        self.load_previous()
        self.set_exclusions(rows)
        self.load_agent()
        if self.blocked():
            return rows, {}
        self.set_context()
        has_dynamic = any(gtc.gt_mode(r["gt"]) == "dynamic" for r in rows)
        for path, cfg in configs:
            items, used = gtc.config_findings(cfg, path, self.eval_table, has_dynamic)
            self.add(items)
            versions |= used
        self.check_grants(versions)

        plans, time_classes = {}, {}
        for row in rows:
            dynamic = gtc.gt_mode(row["gt"]) == "dynamic"
            if self.mode == "skip" and (not dynamic or self.is_excluded(row["id"])):
                continue
            items, sql, tool, _ = gtc.row_findings(row, self.catalog, reference_free)
            self.add(items)
            if self.mode != "skip" and not reference_free:
                q, _, extra = gtc.time_findings(row["id"], row["question"], row["gt"], sql)
                self.add(extra)
                time_classes[q["class"]] = time_classes.get(q["class"], 0) + 1
            if sql and gtc.read_only_problem(sql) is None:
                plans[row["id"]] = {"sql": sql, "tool": tool, "dynamic": dynamic}
        if self.mode != "skip":
            self.add(gtc.hygiene_findings(self.included(rows)))
        # First pass before any SQL runs, so a kept copy of a DEV/TEST duplicate is still checked.
        self.apply_auto_exclusions(rows)

        coverage = {}
        if self.mode != "skip" and not reference_free and not self.blocked():
            coverage = self.coverage({t: p for t, p in plans.items() if not self.is_excluded(t)})
            included = self.included(rows)
            unchecked = sum(1 for v in coverage.values() if v.startswith("UNCHECKED:"))
            unchecked += sum(1 for r in included if r["gt"] and not r["gt_error"]
                             and not gtc.extract_gt_sql(r["gt"], self.catalog)[0])
            if len(included) >= 5 and unchecked / len(included) > 0.5:
                self.add([gtc.finding("COVERAGE_MOSTLY_UNCHECKED", "WARN", "coverage",
                                     f"{unchecked} of {len(included)} rows have no checkable SQL; add gt_sql so "
                                     "coverage means something")])
        self.coverage_status = coverage
        self.time_classes = time_classes

        failing = {str(f.get("test_id")) for f in self.findings if f["severity"] == "FAIL"}
        dynamic_results, data_status = {}, {}
        for row in self.included(rows) if not self.blocked() else []:
            tid = row["id"]
            if gtc.gt_mode(row["gt"]) == "dynamic":
                if str(tid) in failing:
                    continue
                result = self.resolve_dynamic(row)
                if result:
                    dynamic_results[tid] = result
            elif (self.mode == "full" and not reference_free and tid in plans
                  and coverage.get(tid) != "EXPLAIN_FAILED" and str(tid) not in failing):
                data_status[tid] = self.data_check(row, plans[tid]["sql"])
        self.data_status = data_status
        self.check_views(has_dynamic)
        self.apply_auto_exclusions(rows)  # second pass: coverage, data and dynamic failures
        if self.mode != "skip":
            self.restored = sorted((p["id"] for p in self.previous_exclusions if p["kind"] == "pre"
                                    and str(p["id"]) in self.previous_ids and not self.is_excluded(p["id"])),
                                   key=gtc.id_key)
        return rows, dynamic_results

    def pre(self, db):
        """Before a run: check every row, then build the resolved table (or only check, --dry-run)."""
        return self.check(db) if getattr(self.args, "dry_run", False) else self.resolve(db)

    def check(self, db):
        rows, dynamic = self.run_checks(db)
        return self.report("pre", rows, dynamic)

    def resolve(self, db):
        rows, dynamic = self.run_checks(db)
        report = self.report("pre", rows, dynamic)
        if report["decision"] not in ("PROCEED", "PROCEED_WITH_WARNINGS"):
            report["resolve"] = {"table": self.resolved, "status": "NOT_WRITTEN"}
            return report
        excluded = list(self.excluded)
        live = {tid: d for tid, d in dynamic.items() if not self.is_excluded(tid)}
        fingerprint = self.fingerprint()
        epoch = gtc.compute_epoch(fingerprint, {str(k): v["hash"] for k, v in live.items()}, excluded)
        previous = self.previous or {}
        previous_epoch = previous.get("epoch")
        before = gtc.last_check(self.previous)
        validating = self.mode in ("full", "standard")
        check = ({"checked": self.mode, "checked_at": self.context["resolved_at"], "checked_src": fingerprint}
                 if validating else before)
        baseline = (before or {}).get("checked_src") or previous.get("src")
        info = {"table": self.resolved, "epoch": epoch, "previous_epoch": previous_epoch,
                "epoch_changed": bool(previous_epoch and previous_epoch != epoch),
                # Skip mode doesn't validate: rows edited since the last full/standard check are unchecked.
                "source_changed": (not validating) and bool(baseline) and baseline != fingerprint,
                "check": check, "excluded": excluded, "dynamic": len(live),
                "resolved_at": self.context.get("resolved_at"), "issues_table": self.issues_table}
        fresh = getattr(self.args, "if_stale", False) and previous_epoch == epoch
        if not fresh:
            keys = sorted({k for r in rows for k in gtc.authoring_keys(r["gt"])})
            info["rows"] = self.write_resolved(keys, excluded, live, epoch, fingerprint, check,
                                               self.static_hashes(rows))
        elif validating:
            self.db.execute(f"COMMENT ON TABLE {self.resolved} IS %s", (gtc.resolved_comment(
                epoch, fingerprint, self.context["resolved_at"], self.mode, previous.get("rows", "?"),
                len(live), len(excluded), check),))
        info["status"] = "FRESH" if fresh else "REBUILT"
        info["issues_recorded"] = self.write_issues(rows, epoch, replace=validating)
        report = self.report("pre", rows, dynamic)
        report["resolve"] = info
        if info["epoch_changed"]:
            report["epoch_gate"] = "GT-CHECK-EPOCH-CHANGE"
        return report

    def write_issues(self, rows, epoch, replace):
        """Record row-level findings and exclusions in <EVAL_TABLE>_GT_ISSUES. Full and standard
        runs replace the pre rows; skip runs only add rows that are newly excluded. Rows written by
        post (SOURCE = 'post') are never touched here."""
        hashes = {str(r["id"]): r["hash"] for r in rows}
        records = gtc.issue_rows(self.findings, self.operator_ids, self.auto_ids, hashes)
        if not replace:
            records = [r for r in records if r[5] and r[0] not in self.previous_ids]
            if not records:
                return 0
        self.ensure_issues_table()
        if replace:
            self.db.execute(f"DELETE FROM {self.issues_table} WHERE SOURCE = 'pre'")
        if records:
            stamp = ("pre", None, self.mode, epoch, self.context["resolved_at"])
            self.insert_issues([record + stamp for record in records])
        return len(records)

    def ensure_issues_table(self):
        self.db.execute(f"CREATE TRANSIENT TABLE IF NOT EXISTS {self.issues_table} (TEST_ID VARCHAR, CODE VARCHAR, "
                        "SEVERITY VARCHAR, LAYER VARCHAR, DETAIL VARCHAR, EXCLUDED_BY VARCHAR, GT_HASH VARCHAR, "
                        "SOURCE VARCHAR, RUN_NAME VARCHAR, MODE VARCHAR, EPOCH VARCHAR, RECORDED_AT TIMESTAMP_TZ)")

    def insert_issues(self, records):
        self.db.executemany(
            f"INSERT INTO {self.issues_table} (TEST_ID, CODE, SEVERITY, LAYER, DETAIL, EXCLUDED_BY, GT_HASH, "
            "SOURCE, RUN_NAME, MODE, EPOCH, RECORDED_AT) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            records)

    def static_hashes(self, rows):
        """Result hashes for static rows: from this run's data check (full mode), else carried from the
        previous resolved table while the row's SQL is unchanged."""
        out = dict(self.fresh_hashes)
        try:
            recs = self.db.dicts(f"SELECT {_quote(self.id_col)} AS ID, GT_SQL, GT_RESULT_HASH, GT_QUERY_ID, "
                                 "TO_VARCHAR(GT_RESOLVED_AT, 'YYYY-MM-DD\"T\"HH24:MI:SS.FF3TZH:TZM') AS AT "
                                 f"FROM {self.resolved} WHERE GT_MODE = 'static' AND GT_RESULT_HASH IS NOT NULL")
        except Exception:
            recs = []  # first resolve: no previous table
        previous = {str(gtc.normalize_id(r["ID"])): r for r in recs}
        for row in rows:
            tid = str(row["id"])
            if tid in out or tid not in previous or gtc.gt_mode(row["gt"]) == "dynamic":
                continue
            sql = gtc.extract_gt_sql(row["gt"], self.catalog)[0]
            if sql and sql == previous[tid]["GT_SQL"]:
                prev = previous[tid]
                out[tid] = {"hash": prev["GT_RESULT_HASH"], "query_id": prev["GT_QUERY_ID"], "sql": sql,
                            "at": prev["AT"]}
        return {tid: h for tid, h in out.items() if not self.is_excluded(gtc.id_from_text(tid))}

    def write_resolved(self, keys, excluded, dynamic, epoch, fingerprint, check, static=None):
        staging = f"{self.resolved}_STAGING"
        source_gt = 'TRY_PARSE_JSON(SRC."GROUND_TRUTH"::VARCHAR)'
        gt_expr = source_gt
        if keys:
            key_list = ", ".join("'" + k.replace("'", "''") + "'" for k in keys)
            gt_expr = f"TO_VARIANT(OBJECT_DELETE({source_gt}::OBJECT, {key_list}))"
        select = [f"{gt_expr} AS {_quote(name)}" if name.upper() == "GROUND_TRUTH" else f"SRC.{_quote(name)}"
                  for name, _ in self.columns]
        select += [f"IFF(LOWER({source_gt}:gt_mode::VARCHAR) = 'dynamic', 'dynamic', 'static') AS GT_MODE",
                   "NULL::TIMESTAMP_TZ AS GT_RESOLVED_AT", "NULL::VARCHAR AS GT_RESULT_HASH",
                   "NULL::VARCHAR AS GT_QUERY_ID", "NULL::VARCHAR AS GT_SQL"]
        where, params = "", None
        if excluded:
            where = f" WHERE SRC.{_quote(self.id_col)} NOT IN ({', '.join(['%s'] * len(excluded))})"
            params = tuple(excluded)
        log(f"building {staging}")
        try:
            self.db.execute(f"CREATE OR REPLACE TRANSIENT TABLE {staging} AS SELECT {', '.join(select)} "
                            f"FROM {self.eval_table} AS SRC{where}", params)
            for tid, item in dynamic.items():
                self.db.execute(
                    f"UPDATE {staging} SET GROUND_TRUTH = TO_VARIANT(OBJECT_INSERT(GROUND_TRUTH::OBJECT, "
                    "'ground_truth_output', %(output)s, TRUE)), GT_RESOLVED_AT = %(at)s::TIMESTAMP_TZ, "
                    "GT_RESULT_HASH = %(hash)s, GT_QUERY_ID = %(qid)s, GT_SQL = %(sql)s "
                    f"WHERE {_quote(self.id_col)} = %(id)s",
                    {"output": item["output"], "at": self.context["resolved_at"], "hash": item["hash"],
                     "qid": item["query_id"], "sql": item["sql"], "id": tid})
            if static:
                hashes = f"{self.resolved}_HASHES"
                self.db.execute(f"CREATE OR REPLACE TEMPORARY TABLE {hashes} (ID VARCHAR, GT_RESULT_HASH VARCHAR, "
                                "GT_QUERY_ID VARCHAR, GT_SQL VARCHAR, GT_RESOLVED_AT VARCHAR)")
                self.db.executemany(f"INSERT INTO {hashes} VALUES (%s, %s, %s, %s, %s)",
                                    [(tid, h["hash"], h["query_id"], h["sql"], h["at"]) for tid, h in static.items()])
                self.db.execute(f"UPDATE {staging} SET GT_RESULT_HASH = H.GT_RESULT_HASH, GT_QUERY_ID = H.GT_QUERY_ID, "
                                "GT_SQL = H.GT_SQL, GT_RESOLVED_AT = H.GT_RESOLVED_AT::TIMESTAMP_TZ "
                                f"FROM {hashes} H WHERE {staging}.{_quote(self.id_col)}::VARCHAR = H.ID "
                                f"AND {staging}.GT_MODE = 'static'")
                self.db.execute(f"DROP TABLE IF EXISTS {hashes}")
            _, data, _ = self.db.query(f"SELECT COUNT(*), COUNT_IF(GT_MODE = 'dynamic' AND GT_RESULT_HASH IS NULL) "
                                       f"FROM {staging}")
            total, unresolved = int(data[0][0]), int(data[0][1])
            if unresolved:
                raise RuntimeError(f"{unresolved} dynamic rows were not resolved; {self.resolved} left unchanged")
            log(f"replacing {self.resolved}")
            self.db.execute(f"CREATE OR REPLACE TRANSIENT TABLE {self.resolved} COPY GRANTS AS "
                            f"SELECT * FROM {staging}")
        finally:
            try:
                self.db.execute(f"DROP TABLE IF EXISTS {staging}")
            except Exception:
                pass
        comment = gtc.resolved_comment(epoch, fingerprint, self.context["resolved_at"], self.mode, total,
                                      len(dynamic), len(excluded), check)
        self.db.execute(f"COMMENT ON TABLE {self.resolved} IS %s", (comment,))
        return total

    def triage(self, db):
        self.attach(db)
        rows = self.load_rows()
        stats = {"rows": len(rows), "dynamic": 0, "with_sql": 0, "stale_prone": 0, "excluded": 0, "open_issues": 0}
        for row in rows:
            gt = row["gt"]
            if gtc.gt_mode(gt) == "dynamic":
                stats["dynamic"] += 1
                continue
            if gtc.any_sql(gt):
                stats["with_sql"] += 1
            text = gtc.output_text(gt) or ""
            if gtc.classify_question(row["question"])["class"] == "relative" and re.search(r"\d", text):
                stats["stale_prone"] += 1
        check, changed, fingerprint = None, False, None
        if self.columns:
            self.load_previous()
            hashes = {str(r["id"]): r["hash"] for r in rows}
            stats["excluded"] = len({str(p["id"]) for p in self.previous_exclusions
                                     if hashes.get(str(p["id"])) == p["hash"]})
            try:
                _, data, _ = self.db.query(f"SELECT COUNT(DISTINCT IFF(EXCLUDED_BY IS NULL AND SEVERITY IN "
                                           "('FAIL', 'WARN'), TEST_ID, NULL)) "
                                           f"FROM {self.issues_table}")
                stats["open_issues"] = int(data[0][0] or 0) if data else 0
            except Exception:
                pass
            fingerprint = self.fingerprint()
            check = gtc.last_check(self.previous)
            changed = bool(check and check.get("checked_src") != fingerprint)
        mode, reasons = gtc.recommend_mode(check, changed, stats["stale_prone"], self.args.sv_changed)
        decision = "BLOCKED" if self.blocked() else "PROCEED"
        return {
            "gt_check_version": gtc.GT_CHECK_VERSION, "command": "triage", "eval_table": self.eval_table,
            "resolved_table": self.resolved, "issues_table": self.issues_table, "decision": decision,
            "stats": stats, "last_check": check, "last_resolve": self.previous, "source_changed": changed,
            "recommended_mode": mode, "ask": gtc.ask_block(stats, mode, reasons, check),
            "findings": gtc.sort_findings(self.findings), "exit_code": 2 if decision == "BLOCKED" else 0,
        }

    def post(self, db):
        """After a run: what failed and why. Without --run-name, only the drift report for dynamic rows."""
        self.attach(db)
        names = {c.upper() for c, _ in self.table_columns(self.resolved)}
        if not {"GT_MODE", "GT_SQL", "GT_RESULT_HASH"} <= names:
            return {"gt_check_version": gtc.GT_CHECK_VERSION, "command": "post", "decision": "BLOCKED",
                    "gate": "GT-CHECK-BLOCKER",
                    "findings": [gtc.finding("RESOLVED_TABLE_MISSING", "BLOCKER", "setup",
                                             f"{self.resolved} not found; run pre first")], "exit_code": 2}
        entries = [r for r in (getattr(self.args, "run_name", None) or []) if r]
        if not entries:
            return self.drift_report()
        if not self.agent:
            self.add([gtc.finding("AGENT_REQUIRED", "BLOCKER", "setup", "--agent is required with --run-name")])
            return self.post_report(entries, [], {}, {})
        return self.post_runs(self.parse_runs(entries))

    def parse_runs(self, entries):
        """--run-name RUN (the --agent's run) or AGENT=RUN for a variant agent in the same schema, so
        candidates and variants are checked together on one row set. Returns [(agent, run, label)]."""
        runs = []
        for entry in entries:
            agent, sep, run = entry.partition("=")
            if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", agent) and run:
                runs.append((agent.upper(), run, entry))
            else:
                runs.append((self.agent.split(".")[2], entry, entry))
        return runs

    def drift_report(self):
        self.set_context()
        recs = self.db.dicts(f"SELECT {_quote(self.id_col)} AS ID, GT_SQL, GT_RESULT_HASH, GT_RESOLVED_AT "
                             f"FROM {self.resolved} WHERE GT_MODE = 'dynamic'")
        results = []
        for rec in recs:
            tid, sql = gtc.normalize_id(rec["ID"]), rec["GT_SQL"]
            problem = gtc.read_only_problem(sql)
            if problem:
                results.append({"test_id": tid, "status": "ERROR", "detail": problem})
                continue
            try:
                cols, data, _ = self.db.query(sql, limit=gtc.DYNAMIC_FETCH_LIMIT + 1)
                moved = gtc.result_hash(cols, data) != rec["GT_RESULT_HASH"]
                results.append({"test_id": tid, "status": "DRIFTED" if moved else "STABLE",
                                "resolved_at": str(rec["GT_RESOLVED_AT"])})
            except Exception as exc:
                results.append({"test_id": tid, "status": "ERROR", "detail": _short_error(exc)})
        drifted = [r["test_id"] for r in results if r["status"] == "DRIFTED"]
        errors = [r["test_id"] for r in results if r["status"] == "ERROR"]
        return {
            "gt_check_version": gtc.GT_CHECK_VERSION, "command": "post", "resolved_table": self.resolved,
            "decision": "DRIFTED" if drifted or errors else "STABLE", "rows": results,
            "drifted_test_ids": drifted, "error_test_ids": errors, "checked_at": self.context.get("now"),
            "next": ("Leave DRIFTED rows out of failure analysis: their answer changed while the run was in "
                     "flight." if drifted else "No dynamic answer moved during the run."),
            "exit_code": 2 if drifted or errors else 0,
        }

    def resolved_rows(self):
        """Resolved rows. FRESH: the hash was taken by the last pre (the one before the run), so a
        different result now means the data moved during or after the run."""
        recs = self.db.dicts(f"SELECT {_quote(self.id_col)} AS ID, GROUND_TRUTH::VARCHAR AS GT, GT_MODE, GT_SQL, "
                             "GT_RESULT_HASH, COALESCE(GT_RESOLVED_AT = MAX(GT_RESOLVED_AT) OVER (), FALSE) AS FRESH "
                             f"FROM {self.resolved}")
        return {str(gtc.normalize_id(r["ID"])): {"gt": gtc.parse_gt(r.get("GT"))[0], "mode": r.get("GT_MODE"),
                                                 "sql": r.get("GT_SQL"), "hash": r.get("GT_RESULT_HASH"),
                                                 "fresh": bool(r.get("FRESH"))}
                for r in recs}

    def pre_codes(self):
        """Codes pre recorded per row; coverage gaps route agent failures to the semantic view."""
        try:
            recs = self.db.dicts(f"SELECT TEST_ID, CODE FROM {self.issues_table} WHERE SOURCE = 'pre'")
        except Exception:
            return {}
        out = {}
        for rec in recs:
            out.setdefault(str(gtc.id_from_text(rec["TEST_ID"])), set()).add(rec["CODE"])
        return out

    def agent_sql(self, runs):
        """Agent SQL per evaluation record, from the run's trace spans. Span fields may change, so a
        missing trace means 'not compared', never a failure."""
        database, schema, _ = self.agent.split(".")
        out = {}
        for agent, run, label in runs:
            try:
                recs = self.db.dicts(SPAN_SQL, (database, schema, agent, run))
            except Exception as exc:
                self.add([gtc.finding("TRACE_UNAVAILABLE", "INFO", "post",
                                      f"run {label}: {_short_error(exc)}; agent SQL not compared")])
                continue
            for rec in recs:
                if rec.get("RECORD_ID") and rec.get("SQL_TEXT"):
                    out.setdefault(str(rec["RECORD_ID"]), []).append((rec.get("SPAN"), rec["SQL_TEXT"]))
        return out

    def run_sql(self, sql, cache):
        if sql in cache:
            return cache[sql]
        problem = gtc.read_only_problem(sql)
        if problem:
            cache[sql] = {"error": problem}
            return cache[sql]
        try:
            cols, data, qid = self.db.query(sql, limit=gtc.DYNAMIC_FETCH_LIMIT + 1)
            complete = len(data) <= gtc.DYNAMIC_FETCH_LIMIT
            cache[sql] = {"error": None, "cols": cols, "data": data[:gtc.DYNAMIC_FETCH_LIMIT], "complete": complete,
                          "hash": gtc.result_hash(cols, data) if complete else None, "query_id": qid}
        except Exception as exc:
            cache[sql] = {"error": _short_error(exc)}
        return cache[sql]

    def post_runs(self, runs):
        labels = [label for _, _, label in runs]
        rows = self.load_rows()
        if self.blocked() or not rows:
            return self.post_report(labels, [], {}, {})
        self.load_agent(checks=False)
        if self.blocked():
            return self.post_report(labels, [], {}, {})
        self.set_context()
        database, schema, _ = self.agent.split(".")
        source = {str(r["id"]): r for r in rows}
        resolved = self.resolved_rows()
        targets = [{"id": r["id"], "question": r["question"], "gt": resolved.get(str(r["id"]), {}).get("gt", r["gt"])}
                   for r in rows]
        metric = getattr(self.args, "correctness_metric", gtc.CORRECTNESS_METRIC).lower()
        threshold = getattr(self.args, "threshold", 1.0)
        per_row, verdicts, unmapped = {}, {}, 0
        for agent, run, label in runs:
            try:
                recs = self.db.dicts(EVAL_DATA_SQL, (database, schema, agent, run))
            except Exception as exc:
                self.add([gtc.finding("RUN_NOT_FOUND", "BLOCKER", "post", f"run {label}: {_short_error(exc)}")])
                continue
            if not recs:
                self.add([gtc.finding("RUN_NOT_FOUND", "BLOCKER", "post", f"no evaluation records for run {label}")])
                continue
            records = gtc.group_records(recs)
            if not any(metric in r["metrics"] or set(gtc.VERDICT_METRICS) & set(r["metrics"]) for r in records):
                self.add([gtc.finding("NO_CORRECTNESS_METRIC", "WARN", "post",
                                      f"run {label} has no {metric} results; nothing to check")])
                continue
            mapping, missing = gtc.map_records(records, targets)
            unmapped += len(missing)
            verdicts[label] = []
            for rec in records:
                tid = mapping.get(rec["record_id"])
                if tid is None:
                    continue
                verdict, value = gtc.record_verdict(rec, metric, threshold)
                verdicts[label].append((tid, verdict, value))
                per_row.setdefault(str(tid), {"id": tid, "records": []})["records"].append(
                    {"run": label, "rec": rec, "verdict": verdict, "value": value})
        if unmapped:
            self.add([gtc.finding("UNMAPPED_RECORDS", "WARN", "post",
                                  f"{unmapped} records match no row by question: the eval table changed after the "
                                  "run, or a question is duplicated")])
        for label, entries in verdicts.items():
            scored = [v for _, verdict, v in entries if verdict in ("PASS", "FAIL")]
            if len(scored) >= 3 and not any(scored):
                self.add([gtc.finding("ALL_ZERO_RUN", "WARN", "post",
                                      f"every scored record in run {label} scored 0: check judge model access "
                                      "(CORTEX_MODELS_ALLOWLIST) before reading it as agent failure")])
        if self.blocked():
            return self.post_report(labels, [], {}, verdicts)
        failing = {t: e for t, e in per_row.items() if any(r["verdict"] == "FAIL" for r in e["records"])}
        unscored = {t: e for t, e in per_row.items()
                    if t not in failing and not any(r["verdict"] == "PASS" for r in e["records"])}
        if getattr(self.args, "summary", False):
            return self.post_summary(labels, per_row, failing, unscored, verdicts)

        spans = {} if getattr(self.args, "no_trace", False) else self.agent_sql(runs)
        codes = self.pre_codes()
        cache, out = {}, []
        for tid, entry in failing.items():
            out.append(self.classify_row(tid, entry, source.get(tid), resolved.get(tid, {}), spans, codes, cache))
        for tid, entry in unscored.items():
            reasons = sorted({r["value"] for r in entry["records"] if r["verdict"] == "UNSCORED"})
            out.append({"test_id": entry["id"], "class": "UNSCORED", "route": "rerun", "reason": "; ".join(reasons),
                        "consistency": "consistent", "failed_runs": 0, "runs": 0, "evidence": {}})
        out.sort(key=lambda r: gtc.id_key(r["test_id"]))
        classes = {str(r["test_id"]): r["class"] for r in out}
        self.write_post_issues(labels, out, source)
        return self.post_report(labels, out, classes, verdicts)

    def classify_row(self, tid, entry, row, resolved, spans, codes, cache):
        fails = [r for r in entry["records"] if r["verdict"] == "FAIL"]
        scored_runs = {r["run"] for r in entry["records"] if r["verdict"] in ("PASS", "FAIL")}
        failed_runs = {r["run"] for r in fails}
        gt_text = gtc.record_gt_text(fails[0]["rec"]["ground_truth"])
        sql = resolved.get("sql") or (gtc.extract_gt_sql(row["gt"], self.catalog)[0] if row else None)
        check, evidence, gt_result = {"sql": bool(sql), "agents": []}, {}, None
        if sql:
            gt_result = self.run_sql(sql, cache)
            if gt_result["error"]:
                check["sql_error"] = gt_result["error"]
                gt_result = None
            else:
                stored = resolved.get("hash")
                if not stored or not gt_result["complete"]:
                    check["drift"] = "UNKNOWN"
                elif gt_result["hash"] == stored:
                    check["drift"] = "STABLE"
                else:  # an older hash can't say whether the data moved before or after the run
                    check["drift"] = "DRIFTED" if resolved.get("fresh") else "CHANGED_SINCE_CHECK"
                check["gt"], missing = gtc.gt_vs_data(gt_text, gt_result["data"])
                evidence.update(gt_vs_data=check["gt"], gt_values_not_in_data=missing[:8], drift=check["drift"],
                                gt_query_id=gt_result["query_id"])
        for fail in fails:
            answer = fail["rec"]["output"]
            agent = {"run": fail["run"], "missing_gt": gtc.agent_states_gt(gt_text, answer),
                     "vs_data": gtc.agent_vs_data(answer, gt_result["data"])[0] if gt_result else None,
                     "agent_sql": "SKIPPED" if getattr(self.args, "no_trace", False) else "UNAVAILABLE"}
            statement = gtc.agent_query(spans.get(fail["rec"]["record_id"], []))
            if statement:
                mine = self.run_sql(statement, cache)
                if mine["error"]:
                    agent.update(agent_sql="ERROR", agent_sql_error=mine["error"][:200])
                else:
                    agent["agent_sql_vs_answer"] = gtc.agent_vs_data(answer, mine["data"])[0]
                    if gt_result:
                        same = gtc.result_contains(gt_result["data"], mine["data"])
                        agent["agent_sql"] = "SAME_RESULT" if same else "DIFFERENT_RESULT"
                    else:
                        agent["agent_sql"] = "NOT_COMPARED"  # no ground-truth result to compare with
                    agent["agent_query_id"] = mine["query_id"]
            check["agents"].append(agent)
        cls, reason = gtc.classify_failure(check)
        different_reading = any(a["agent_sql"] == "DIFFERENT_RESULT" and a.get("agent_sql_vs_answer") == "MATCH"
                                for a in check["agents"])
        route = gtc.failure_route(cls, codes.get(tid, ()), different_reading)
        if route == "semantic_view":
            reason += "; the semantic view can't answer this row's SQL (" + ", ".join(
                sorted(set(codes.get(tid, ())) & gtc.SV_GAP_CODES)) + ")"
        elif route == "review" and cls == "AGENT_WRONG":
            reason += "; the agent reported its own query's result faithfully, so it read the question differently"
        evidence["agents"] = [dict({k: v for k, v in a.items() if k != "missing_gt"},
                                   gt_values_not_stated=a["missing_gt"][:8]) for a in check["agents"]]
        return {"test_id": entry["id"], "class": cls, "route": route, "reason": reason,
                "consistency": gtc.consistency(len(failed_runs), len(scored_runs)),
                "failed_runs": len(failed_runs), "runs": len(scored_runs), "evidence": evidence}

    def write_post_issues(self, runs, out, source):
        """Record post's classes in <EVAL_TABLE>_GT_ISSUES (SOURCE = 'post'); rerunning post on the same
        runs replaces its rows. --auto-exclude marks rows whose ground truth is wrong."""
        if not out:
            return
        auto = getattr(self.args, "auto_exclude", False)
        run_key = ",".join(runs)
        epoch = (self.previous_comment() or {}).get("epoch")
        stamp = ("post", run_key, None, epoch, self.context["resolved_at"])
        records = [(str(r["test_id"]), r["class"], gtc.CLASS_SEVERITY[r["class"]], "post", r["reason"][:2000],
                    "post" if auto and r["class"] in gtc.GT_WRONG_CLASSES else None,
                    (source.get(str(r["test_id"])) or {}).get("hash")) + stamp for r in out]
        self.ensure_issues_table()
        self.db.execute(f"DELETE FROM {self.issues_table} WHERE SOURCE = 'post' AND RUN_NAME = %s", (run_key,))
        self.insert_issues(records)

    def post_summary(self, runs, per_row, failing, unscored, verdicts):
        """--summary: counts and the GT-CHECK-POST-ASK block; runs no SQL and writes nothing."""
        return {
            "gt_check_version": gtc.GT_CHECK_VERSION, "command": "post", "summary": True, "runs": runs,
            "decision": "FAILURES" if failing else "NO_FAILURES",
            "counts": {"rows": len(per_row), "failing": len(failing), "unscored": len(unscored)},
            "failing_test_ids": sorted((e["id"] for e in failing.values()), key=gtc.id_key),
            "scores": {run: gtc.run_scores(v, {}) for run, v in verdicts.items()},
            "ask": gtc.post_ask_block(len(failing), len(unscored), len(per_row), runs) if failing else None,
            "findings": gtc.sort_findings([f for f in self.findings if f["layer"] == "post" or f["severity"] == "BLOCKER"]),
            "exit_code": 2 if self.blocked() else 0,
        }

    def post_report(self, runs, out, classes, verdicts):
        findings = gtc.sort_findings([f for f in self.findings if f["layer"] == "post" or f["severity"] == "BLOCKER"])
        auto = getattr(self.args, "auto_exclude", False)
        gt_wrong = [r["test_id"] for r in out if r["class"] in gtc.GT_WRONG_CLASSES]
        agent_wrong = [r["test_id"] for r in out if r["class"] == "AGENT_WRONG"]
        if self.blocked():
            decision, gate = "BLOCKED", "GT-CHECK-BLOCKER"
        elif gt_wrong:
            decision, gate = "GT_ISSUES", "GT-CHECK-REPAIR"
        else:
            decision, gate = "CLEAN", None
        report = {
            "gt_check_version": gtc.GT_CHECK_VERSION, "command": "post", "eval_table": self.eval_table,
            "resolved_table": self.resolved, "issues_table": self.issues_table, "agent": self.agent, "runs": runs,
            "decision": decision, "gate": gate,
            "classes": {c: sum(1 for r in out if r["class"] == c) for c in gtc.POST_CLASSES},
            "rows": out,
            "agent_wrong_test_ids": agent_wrong,
            "gt_wrong_test_ids": gt_wrong,
            "fix_order": gtc.fix_order(out),
            "scores": {run: gtc.run_scores(v, classes) for run, v in verdicts.items()},
            "drift": {"drifted_test_ids": [r["test_id"] for r in out if r["class"] == "DRIFTED"]},
            "exclusions": {"post": gt_wrong if auto else []},
            "findings": findings,
        }
        if decision == "BLOCKED":
            report["next"] = "Fix the BLOCKER findings and re-run post."
        elif decision == "GT_ISSUES" and not auto:
            report["next"] = ("GT-CHECK-REPAIR: repair gt_wrong_test_ids through GT-INDEPENDENT-EVIDENCE and "
                              "GT-FINAL-APPROVAL (or leave them out with pre --exclude) before analyzing. Analyze "
                              "only agent_wrong_test_ids.")
        elif decision == "GT_ISSUES":
            report["next"] = (f"{len(gt_wrong)} rows with wrong ground truth sit out later runs until they are edited "
                              "(the next pre reports an epoch change). Analyze only agent_wrong_test_ids, and list "
                              "gt_wrong_test_ids in the final report for repair.")
        else:
            report["next"] = "Analyze only agent_wrong_test_ids; report raw and adjusted scores side by side."
        report["exit_code"] = 2 if decision == "BLOCKED" or (decision == "GT_ISSUES" and not auto) else 0
        return report

    # ----- report

    def report(self, command, rows, dynamic):
        operator = {str(x) for x in self.operator_ids}
        auto = {str(x) for x in self.auto_ids}
        post = {str(x) for x in self.post_ids}
        findings = gtc.sort_findings(self.findings)
        for item in findings:
            tid = str(item.get("test_id"))
            if tid in operator or tid in auto or tid in post:
                item["excluded_by"] = "operator" if tid in operator else ("auto" if tid in auto else "post")
        decision, gate = gtc.decide(findings, self.excluded)
        counts = {s: sum(1 for f in findings if f["severity"] == s) for s in gtc.SEVERITY_ORDER}
        failing = sorted({f["test_id"] for f in findings if f["severity"] == "FAIL" and "test_id" in f
                          and "excluded_by" not in f}, key=gtc.id_key)
        auto_codes = {}
        for item in findings:
            if item.get("excluded_by") == "auto" and item["severity"] == "FAIL":
                auto_codes.setdefault(str(item["test_id"]), set()).add(item["code"])
        coverage = getattr(self, "coverage_status", {}) or {}
        unchecked = {}
        for value in coverage.values():
            if value.startswith("UNCHECKED:"):
                reason = value.split(":", 1)[1]
                unchecked[reason] = unchecked.get(reason, 0) + 1
        dynamic_rows = [r for r in rows if gtc.gt_mode(r["gt"]) == "dynamic"]
        report = {
            "gt_check_version": gtc.GT_CHECK_VERSION, "command": command, "mode": self.mode,
            "agent": self.agent, "eval_table": self.eval_table, "resolved_table": self.resolved,
            "issues_table": self.issues_table, "decision": decision, "gate": gate, "counts": counts,
            "rows": {"total": len(rows), "dynamic": len(dynamic_rows), "static": len(rows) - len(dynamic_rows),
                     "excluded": len(self.excluded)},
            "exclusions": {
                "operator": self.operator_ids,
                "auto": [{"test_id": x, "codes": sorted(auto_codes.get(str(x), {"carried from the last check"}))}
                         for x in self.auto_ids],
                "post": self.post_ids,
                "restored": self.restored,
            },
            "coverage": {
                "checked": sum(1 for v in coverage.values() if not v.startswith("UNCHECKED:")),
                "answerable": sum(1 for v in coverage.values() if v in ("ANSWERABLE", "COMPILES")),
                "not_answerable": sum(1 for v in coverage.values() if v == "NOT_ANSWERABLE"),
                "explain_failed": sum(1 for v in coverage.values() if v == "EXPLAIN_FAILED"),
                "unknown": sum(1 for v in coverage.values() if v == "UNKNOWN"),
                "unchecked": unchecked,
                "rows_without_sql": sum(1 for r in self.included(rows) if r["gt"] and not r["gt_error"]
                                        and not gtc.extract_gt_sql(r["gt"], self.catalog)[0]),
            },
            "time": getattr(self, "time_classes", {}),
            "data": {"checked": len(getattr(self, "data_status", {}) or {}),
                     "mismatch": sum(1 for v in (getattr(self, "data_status", {}) or {}).values() if v == "MISMATCH")},
            "dynamic": [{"test_id": tid, "rows": d["rows"], "empty": d["empty"], "hash": d["hash"],
                         "query_id": d["query_id"], **({"output": d["output"]} if self.args.show_resolved else {})}
                        for tid, d in dynamic.items()],
            "failing_test_ids": failing,
            "session": {k: self.context.get(k) for k in ("today", "timezone", "warehouse")},
            "coverage_checker": self.checker_info,
            "findings": findings,
        }
        if decision == "BLOCKED":
            report["next"] = "Do not start the eval. Fix the BLOCKER findings and re-run."
        elif decision == "ROW_FAILURES":
            report["next"] = ("GT-CHECK-ROW-FAIL: INTERACTIVE, fix these rows and re-run, or re-run with --exclude "
                              f"{','.join(str(x) for x in failing)}; AUTONOMOUS, re-run with --auto-exclude.")
        else:
            report["next"] = f"Launch the eval against {self.resolved} or a view over it."
            if self.auto_ids:
                report["next"] += (f" {len(self.auto_ids)} rows sit out (exclusions.auto, recorded in "
                                   f"{self.issues_table}); surface them in the run report for ground-truth repair.")
        report["exit_code"] = gtc.exit_code(decision)
        return report


# --------------------------------------------------------------------------- CLI

def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("--connection", required=True, help="named Snowflake connection")
        sp.add_argument("--eval-table", required=True, help="source eval table DB.SCHEMA.TABLE")
        sp.add_argument("--id-column", default="TEST_ID")
        sp.add_argument("--warehouse", help="warehouse for ground-truth SQL (default: the agent's)")
        sp.add_argument("--timeout", type=int, default=120, help="statement timeout in seconds")
        sp.add_argument("--report-file", help="also write the JSON report here")

    triage = sub.add_parser("triage", help="read-only summary and recommended mode")
    common(triage)
    triage.add_argument("--sv-changed", action="store_true", help="a semantic view changed since the last run")
    pre = sub.add_parser("pre", help="before a run: check every row, then build <EVAL_TABLE>_RESOLVED")
    common(pre)
    pre.add_argument("--agent", required=True, help="agent DB.SCHEMA.NAME")
    pre.add_argument("--mode", choices=gtc.MODES, default="standard")
    pre.add_argument("--dry-run", action="store_true", help="check only; write nothing")
    pre.add_argument("--config", action="append", default=[], help="local eval YAML (repeatable)")
    pre.add_argument("--views", default="", help="comma-separated views the launch reads")
    pre.add_argument("--exclude", default="", help="comma-separated IDs to leave out (kept until their GT changes)")
    pre.add_argument("--auto-exclude", action="store_true",
                     help="AUTONOMOUS: leave rows with FAIL findings out instead of stopping; recorded and reported")
    pre.add_argument("--max-exclude-share", type=float, default=0.25,
                     help="block if auto-excluded rows exceed this share of the dataset (default 0.25)")
    pre.add_argument("--reset-exclusions", action="store_true", help="ignore exclusions recorded by earlier runs")
    pre.add_argument("--reference-free", action="store_true", help="only reference-free metrics will run")
    pre.add_argument("--coverage-module", help="path to sv_coverage_checker.py")
    pre.add_argument("--max-data-rows", type=int, default=200, help="rows fetched per data check")
    pre.add_argument("--show-resolved", action="store_true", help="include rendered dynamic answers")
    pre.add_argument("--if-stale", action="store_true", help="skip the rebuild when nothing changed")
    post = sub.add_parser("post", help="after a run: what failed and why")
    common(post)
    post.add_argument("--agent", help="agent DB.SCHEMA.NAME (required with --run-name)")
    post.add_argument("--run-name", action="append", default=[],
                      help="evaluation run to check: RUN for --agent, or AGENT=RUN for a variant agent in the same "
                           "schema (repeatable; several runs separate consistent failures from noise)")
    post.add_argument("--summary", action="store_true",
                      help="counts and the GT-CHECK-POST-ASK block only; runs no SQL and writes nothing")
    post.add_argument("--threshold", type=float, default=1.0, help="answer_correctness below this counts as failing")
    post.add_argument("--correctness-metric", default=gtc.CORRECTNESS_METRIC)
    post.add_argument("--auto-exclude", action="store_true",
                      help="AUTONOMOUS: rows whose ground truth is wrong sit out later runs until they are edited")
    post.add_argument("--no-trace", action="store_true", help="don't compare the agent's SQL from the trace")
    for sp in (triage, post):
        sp.set_defaults(show_resolved=False)
    return parser


def emit(report, path=None):
    text = json.dumps(report, indent=2, default=str)
    print(text)
    if path:
        Path(path).write_text(text)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        check = GroundTruthCheck(args)
    except ValueError as exc:
        emit({"command": args.command, "error": str(exc), "exit_code": 1})
        return 1
    try:
        conn = connect(args.connection, args.timeout)
    except Exception as exc:
        emit({"command": args.command, "error": f"connection failed: {_short_error(exc)}", "exit_code": 1})
        return 1
    try:
        report = getattr(check, args.command)(Db(conn))
    except Exception as exc:
        log(f"error: {_short_error(exc)}")
        emit({"command": args.command, "error": _short_error(exc), "exit_code": 1})
        return 1
    finally:
        conn.close()
    emit(report, args.report_file)
    log(f"{args.command}: {report.get('decision')}")
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
