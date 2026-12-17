"""Pure logic for agent-ground-truth-check: parsing, classification, templates, checks.

No Snowflake access here. gt_check.py does the I/O and calls these functions,
so everything in this module is deterministic and covered by contract tests.
"""

import datetime as dt
import decimal
import hashlib
import json
import math
import re

GT_CHECK_VERSION = "1.0.0"
MODES = ("full", "standard", "skip")
SEVERITY_ORDER = {"BLOCKER": 0, "FAIL": 1, "WARN": 2, "INFO": 3}

# Keys starting with gt_ are authoring keys. They are stripped from GROUND_TRUTH in the
# resolved table so no judge (system or custom metric) ever sees templates or SQL.
AUTHORING_PREFIX = "gt_"
LEGACY_TOOL_NAMES = {"cortex_analyst_text_to_sql"}
INTERNAL_TOOL_NAMES = {"system_execute_sql"}
FIXED_TOOL_NAMES = {"web_search", "agent_router"}
PROVENANCE_COLUMNS = ("GT_MODE", "GT_RESOLVED_AT", "GT_RESULT_HASH", "GT_QUERY_ID", "GT_SQL")
ROWS_LIMIT = 25
DYNAMIC_FETCH_LIMIT = 1000
DEFAULT_TOLERANCE = 0.01

# Judge models per system metric version (Snowflake docs, Cortex Agent evaluations).
JUDGE_MODELS = {"v2": ["claude-sonnet-4-5", "openai-gpt-5.2"], "v3": ["claude-sonnet-4-6", "openai-gpt-5.4"]}
EOL_JUDGE_MODELS = {"claude-4-sonnet"}

_FQN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*\.[A-Za-z_][A-Za-z0-9_$]*\.[A-Za-z_][A-Za-z0-9_$]*$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


# --------------------------------------------------------------------------- findings

def finding(code, severity, layer, detail, test_id=None):
    item = {"code": code, "severity": severity, "layer": layer, "detail": detail}
    if test_id is not None:
        item["test_id"] = test_id
    return item


def sort_findings(findings):
    return sorted(findings, key=lambda f: (SEVERITY_ORDER[f["severity"]], f["layer"], str(f.get("test_id", "")), f["code"]))


def decide(findings, excluded_ids=()):
    """Map findings to a decision and the gate that applies to it. FAILs on excluded rows don't
    block, but the decision still carries a warning so the exclusions get surfaced."""
    excluded = {str(x) for x in excluded_ids}
    if any(f["severity"] == "BLOCKER" for f in findings):
        return "BLOCKED", "GT-CHECK-BLOCKER"
    if any(f["severity"] == "FAIL" and str(f.get("test_id")) not in excluded for f in findings):
        return "ROW_FAILURES", "GT-CHECK-ROW-FAIL"
    if any(f["severity"] in ("WARN", "FAIL") for f in findings):
        return "PROCEED_WITH_WARNINGS", "GT-CHECK-WARN-PROCEED"
    return "PROCEED", None


def exit_code(decision):
    return 0 if decision in ("PROCEED", "PROCEED_WITH_WARNINGS") else 2


# --------------------------------------------------------------------------- identifiers

def validate_fqn(name, label):
    if not name or not _FQN_RE.match(name):
        raise ValueError(f"{label} must be DB.SCHEMA.NAME with unquoted identifiers (got {name!r})")
    return name.upper()


def validate_identifier(name, label):
    if not name or not _IDENT_RE.match(name):
        raise ValueError(f"{label} must be an unquoted identifier (got {name!r})")
    return name.upper()


def resolved_name(eval_table):
    return f"{eval_table.upper()}_RESOLVED"


def normalize_id(value):
    """Eval-table IDs come back as int, Decimal or str; keep one stable form."""
    if isinstance(value, decimal.Decimal) and value == value.to_integral_value():
        return int(value)
    return value


# --------------------------------------------------------------------------- ground truth

def parse_gt(raw):
    """Parse GROUND_TRUTH (JSON text, or a dict) into (object, error)."""
    if raw is None:
        return None, None
    if isinstance(raw, dict):
        return raw, None
    text = str(raw).strip()
    if not text:
        return None, None
    try:
        value = json.loads(text)
    except ValueError:
        return None, "GROUND_TRUTH is not valid JSON"
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None, "GROUND_TRUTH is a JSON string, not an object"
    if not isinstance(value, dict):
        return None, "GROUND_TRUTH must be a JSON object"
    return value, None


def gt_mode(gt):
    mode = (gt or {}).get("gt_mode", "static")
    return mode.strip().lower() if isinstance(mode, str) else mode


def output_text(gt):
    """ground_truth_output as text. Numeric 0 and false are valid answers."""
    if not gt or "ground_truth_output" not in gt:
        return None
    value = gt["ground_truth_output"]
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def authoring_keys(gt):
    return sorted(k for k in (gt or {}) if isinstance(k, str) and k.startswith(AUTHORING_PREFIX))


def invocations(gt):
    value = (gt or {}).get("ground_truth_invocations")
    return value if isinstance(value, list) else []


# --------------------------------------------------------------------------- agent spec

def parse_spec(raw):
    """DESCRIBE AGENT returns the spec as JSON text; fall back to YAML."""
    if isinstance(raw, dict):
        return raw
    if raw is None:
        raise ValueError("agent spec is empty")
    try:
        value = json.loads(raw)
    except ValueError:
        import yaml  # only needed for YAML specs
        value = yaml.safe_load(raw)
    if not isinstance(value, dict):
        raise ValueError("agent spec is not an object")
    return value


def _tool_kind(tool_type):
    t = (tool_type or "").lower()
    if "analyst" in t:
        return "analyst"
    if "mcp" in t:
        return "mcp"
    if "web" in t:
        return "web"
    if "search" in t:
        return "search"
    return "custom"


def tool_catalog(spec):
    """Index tools by every name the evaluator accepts in ground_truth_invocations.

    Docs: a Cortex Analyst tool also matches by its semantic view name; Cortex Search by
    its service name; web_search and agent_router are fixed names.
    """
    resources = (spec or {}).get("tool_resources") or {}
    tools = []
    for entry in (spec or {}).get("tools") or []:
        if not isinstance(entry, dict):
            continue
        tool_spec = entry.get("tool_spec", entry)
        name = tool_spec.get("name")
        if not name:
            continue
        res = resources.get(name) or {}
        tool = {
            "name": name,
            "type": str(tool_spec.get("type") or ""),
            "kind": _tool_kind(tool_spec.get("type")),
            "aliases": {name.lower()},
            "semantic_view": None,
            "semantic_model_file": None,
            "warehouse": None,
        }
        if tool["kind"] == "analyst":
            view = res.get("semantic_view")
            tool["semantic_model_file"] = res.get("semantic_model_file")
            env = res.get("execution_environment") or {}
            tool["warehouse"] = env.get("warehouse") or res.get("warehouse")
            if view:
                tool["semantic_view"] = view.upper()
                tool["aliases"] |= {view.lower(), view.split(".")[-1].lower()}
        elif tool["kind"] == "search":
            service = res.get("name") or res.get("search_service")
            if service:
                tool["aliases"] |= {service.lower(), service.split(".")[-1].lower()}
        tools.append(tool)
    index = {}
    for tool in tools:
        for alias in tool["aliases"]:
            index.setdefault(alias, tool)
    return {"tools": tools, "index": index}


def match_tool(catalog, tool_name):
    """Return (tool, problem_code). problem_code is None when the name is valid."""
    name = str(tool_name or "").strip().lower()
    if name in catalog["index"]:
        return catalog["index"][name], None
    if name in FIXED_TOOL_NAMES:
        return {"name": name, "kind": "web" if name == "web_search" else "router"}, None
    if name in LEGACY_TOOL_NAMES:
        return None, "LEGACY_TOOL_NAME"
    if name in INTERNAL_TOOL_NAMES:
        return None, "INTERNAL_TOOL_NAME"
    return None, "UNKNOWN_TOOL_NAME"


def orchestration_model(spec):
    models = (spec or {}).get("models") or {}
    return models.get("orchestration") if isinstance(models, dict) else None


# --------------------------------------------------------------------------- SQL text

def strip_sql(sql, keep_strings=False):
    """Remove comments (and, unless keep_strings, string literals and quoted identifiers)."""
    out, i, n = [], 0, len(sql or "")
    while i < n:
        if sql.startswith("--", i) or sql.startswith("//", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            out.append(" ")
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        if sql.startswith("$$", i):
            j = sql.find("$$", i + 2)
            end = n if j < 0 else j + 2
            out.append(sql[i:end] if keep_strings else " '' ")
            i = end
            continue
        ch = sql[i]
        if ch in "'\"":
            j = i + 1
            while j < n:
                if ch == "'" and sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            end = min(j + 1, n)
            out.append(sql[i:end] if keep_strings else (" '' " if ch == "'" else ' "" '))
            i = end
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_DML_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP|UNDROP|GRANT|REVOKE|CALL|EXECUTE|"
    r"COPY|PUT|REMOVE|USE|BEGIN|COMMIT|ROLLBACK)\b", re.I)


def read_only_problem(sql):
    """None if sql is one read-only SELECT/WITH statement, else the reason it isn't."""
    if not sql or not str(sql).strip():
        return "empty SQL"
    body = strip_sql(str(sql)).strip()
    while body.endswith(";"):
        body = body[:-1].rstrip()
    if ";" in body:
        return "multiple statements"
    if not re.match(r"(?is)^\(*\s*(SELECT|WITH)\b", body):
        return "must start with SELECT or WITH"
    if re.search(r"(?i)\bSYSTEM\$", body):
        return "SYSTEM$ functions are not allowed"
    match = _DML_RE.search(body)
    if match:
        return f"contains {match.group(1).upper()}"
    return None


def is_semantic_view_query(sql):
    return bool(re.search(r"(?i)\bSEMANTIC_VIEW\s*\(", strip_sql(sql or "")))


_SESSION_RE = re.compile(
    r"(?<![\w$])\$[A-Za-z_]\w*|\b(?:CURRENT_ROLE|CURRENT_USER|CURRENT_SECONDARY_ROLES|CURRENT_SESSION|"
    r"IS_ROLE_IN_SESSION|IS_DATABASE_ROLE_IN_SESSION|INVOKER_ROLE|INVOKER_SHARE)\s*\(", re.I)


def session_dependent(sql):
    """Evaluation runs don't pass session attributes or variables (docs, Known limitations)."""
    return bool(_SESSION_RE.search(strip_sql(sql or "")))


def extract_gt_sql(gt, catalog):
    """Return (sql, analyst_tool, source) for the row's ground-truth SQL, if any."""
    analyst = [match_tool(catalog, inv.get("tool_name"))[0] for inv in invocations(gt) if isinstance(inv, dict)]
    analyst = [t for t in analyst if t and t.get("kind") == "analyst"]
    first_analyst = analyst[0] if analyst else None
    top = (gt or {}).get("gt_sql")
    if isinstance(top, str) and top.strip():
        if first_analyst is None:
            single = [t for t in catalog["tools"] if t["kind"] == "analyst"]
            first_analyst = single[0] if len(single) == 1 else None
        return top.strip(), first_analyst, "gt_sql"
    for inv in invocations(gt):
        if not isinstance(inv, dict):
            continue
        tool, _ = match_tool(catalog, inv.get("tool_name"))
        if not tool or tool.get("kind") != "analyst":
            continue
        out = inv.get("tool_output")
        sql = None
        if isinstance(out, dict):
            sql = out.get("SQL") or out.get("sql")
        elif isinstance(out, str):
            fenced = re.search(r"```(?:sql)?\s*(.+?)```", out, re.S | re.I)
            candidate = fenced.group(1) if fenced else out
            if re.match(r"(?is)^\s*\(*\s*(SELECT|WITH)\b", candidate):
                sql = candidate
        if isinstance(sql, str) and sql.strip():
            return sql.strip(), tool, "tool_output"
    return None, None, None


def any_sql(gt):
    """True if the row carries ground-truth SQL anywhere (used by triage, which has no agent spec)."""
    if isinstance((gt or {}).get("gt_sql"), str) and gt["gt_sql"].strip():
        return True
    for inv in invocations(gt):
        out = inv.get("tool_output") if isinstance(inv, dict) else None
        if isinstance(out, dict) and (out.get("SQL") or out.get("sql")):
            return True
        if isinstance(out, str) and re.search(r"(?is)(?:^|```(?:sql)?)\s*\(*\s*(SELECT|WITH)\b", out):
            return True
    return False


# --------------------------------------------------------------------------- time sensitivity

_RELATIVE_RES = [re.compile(p, re.I) for p in (
    r"\b(?:today|tonight|yesterday|tomorrow)(?:'s)?\b",
    r"\b(?:this|current|last|previous|prior|past|next|trailing|rolling)\s+(?:fiscal\s+|calendar\s+)?"
    r"(?:day|week|month|quarter|qtr|year|yr|half|period|season|fy)s?\b",
    r"\b(?:ytd|qtd|mtd|wtd|ttm|ltm)\b",
    r"\b(?:year|quarter|month|week)[-\s]to[-\s]date\b",
    r"\b(?:last|past|previous|prior|trailing|rolling|next)\s+\d+\s+(?:days?|weeks?|months?|quarters?|years?)\b",
    r"\b\d+\s+(?:days?|weeks?|months?|quarters?|years?)\s+ago\b",
    r"\bso\s+far\b",
    r"\b(?:as\s+of|until|through|thru)\s+(?:today|now|yesterday)\b",
    r"\bright\s+now\b",
    r"\bthis\s+(?:morning|afternoon|evening)\b",
)]
_WEAK_RES = [re.compile(p, re.I) for p in (
    r"\blatest\b", r"\bcurrent(?:ly)?\b", r"\brecent(?:ly)?\b", r"\bnow\b", r"\bto\s+date\b",
)]
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b|\bFY\s?'?\d{2,4}\b", re.I)
_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b")
_PERIOD_RE = re.compile(
    r"\b(?:q[1-4]|h[12]|(?:first|second|third|fourth|1st|2nd|3rd|4th)\s+(?:quarter|half)|january|february|march|"
    r"april|june|july|august|september|october|november|december)\b", re.I)
_ANCHORED_RE = re.compile(
    r"\b(?:last|first|final)\s+(?:day|week|month|quarter|half)\s+of\s+(?:fiscal\s+|calendar\s+)?"
    r"(?:(?:19|20)\d{2}|fy\s?'?\d{2,4})\b", re.I)


def classify_question(text):
    """relative | weak | unanchored | absolute | none, plus the matched signals."""
    t = text or ""
    anchored = bool(_YEAR_RE.search(t) or _DATE_RE.search(t))
    unanchored_text = _ANCHORED_RE.sub(" ", t)
    strong = [m.group(0) for r in _RELATIVE_RES for m in [r.search(unanchored_text)] if m]
    if strong:
        return {"class": "relative", "signals": strong}
    if anchored:
        return {"class": "absolute", "signals": []}
    weak = [m.group(0) for r in _WEAK_RES for m in [r.search(t)] if m]
    if weak:
        return {"class": "weak", "signals": weak}
    period = _PERIOD_RE.search(t)
    if period:
        return {"class": "unanchored", "signals": [period.group(0)]}
    return {"class": "none", "signals": []}


_SQL_RELATIVE_RE = re.compile(
    r"\b(?:CURRENT_DATE|CURRENT_TIMESTAMP|CURRENT_TIME|GETDATE|SYSDATE|SYSTIMESTAMP|LOCALTIMESTAMP|LOCALTIME)\b"
    r"|\bIS_(?:CURRENT|THIS|LAST|PRIOR|PREVIOUS)_\w+", re.I)
_SQL_ABSOLUTE_RE = re.compile(
    r"'(?:19|20)\d{2}-\d{2}-\d{2}|\bDATE\s*'(?:19|20)\d{2}|(?:=|<=?|>=?|\bBETWEEN|\bIN\s*\()\s*'?(?:19|20)\d{2}\b",
    re.I)


def classify_sql(sql):
    if not sql:
        return "none"
    body = strip_sql(sql, keep_strings=True)
    rel = bool(_SQL_RELATIVE_RE.search(body))
    absolute = bool(_SQL_ABSOLUTE_RE.search(body))
    if rel and absolute:
        return "mixed"
    return "relative" if rel else ("absolute" if absolute else "none")


def time_findings(test_id, question, gt, sql):
    """Compare how the question, its SQL and its stored answer move with the calendar."""
    q = classify_question(question)
    s = classify_sql(sql)
    mode = gt_mode(gt)
    has_literals = bool(re.search(r"\d", output_text(gt) or ""))
    signals = ", ".join(q["signals"])
    out = []
    if q["class"] == "relative" and mode != "dynamic":
        if s in ("relative", "mixed"):
            out.append(finding("STALE_PRONE", "WARN", "time", f"time-relative question ({signals}); its SQL moves "
                               "with the clock but the stored answer is fixed. Set gt_mode to dynamic", test_id))
        elif s == "absolute":
            out.append(finding("TIME_MISMATCH", "WARN", "time", f"time-relative question ({signals}) but its SQL "
                               "pins fixed dates", test_id))
        elif has_literals:
            out.append(finding("STALE_PRONE", "WARN", "time", f"time-relative question ({signals}) with fixed values "
                               "in the stored answer. Use gt_mode dynamic or anchor the question to absolute dates",
                               test_id))
        else:
            out.append(finding("RUBRIC_ONLY_RELATIVE", "INFO", "time", "rubric-only answer won't go stale but can't "
                               "catch a wrong number; consider gt_mode dynamic", test_id))
    elif q["class"] == "absolute":
        if s == "relative":
            out.append(finding("TIME_MISMATCH", "WARN", "time", "question names a fixed period but its SQL moves "
                               "with the clock", test_id))
        if mode == "dynamic":
            out.append(finding("DYNAMIC_NOT_NEEDED", "INFO", "time", "question names a fixed period; static ground "
                               "truth is enough unless the data is restated", test_id))
    elif q["class"] == "unanchored":
        out.append(finding("UNANCHORED_PERIOD", "WARN", "time", f"names a period without a year ({signals}); the "
                           "answer drifts every year. Add the year or use gt_mode dynamic", test_id))
    elif q["class"] == "weak" and mode != "dynamic" and has_literals:
        out.append(finding("WEAK_TIME_SIGNAL", "INFO", "time", f"may be time-relative ({signals}); confirm the stored "
                           "answer can't go stale", test_id))
    return q, s, out


# --------------------------------------------------------------------------- numbers in answers

_TOLERANCE_RE = re.compile(r"(?:±|\+/-|\+-|within)\s*(\d+(?:\.\d+)?)\s*%", re.I)
_DATE_SPAN_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b")
_NUM_RE = re.compile(
    r"(?P<cur>[$€£])?\s?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?P<suf>\s?(?:%|percent\b|bn\b|mn\b|thousand\b|million\b|billion\b|trillion\b|[KkMmBbTt]\b))?")
_SCALES = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9,
           "billion": 1e9, "t": 1e12, "trillion": 1e12}
_MONTHS = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
           r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
_RANK_BEFORE_RE = re.compile(r"(?:top|bottom|first|last|rank(?:ed)?|#|no\.)\s*$", re.I)
_MONTH_BEFORE_RE = re.compile(r"\b(?:" + _MONTHS + r")\.?\s*$", re.I)


def _blank(match):
    return " " * len(match.group(0))


def extract_numbers(text):
    """Numbers an answer asserts about the data, plus any tolerance it states."""
    if not text:
        return [], None
    tolerance = None
    tol_match = _TOLERANCE_RE.search(text)
    if tol_match:
        tolerance = float(tol_match.group(1)) / 100
    work = _DATE_SPAN_RE.sub(_blank, _TOLERANCE_RE.sub(_blank, text))
    numbers = []
    for m in _NUM_RE.finditer(work):
        start, end = m.start("num"), m.end("num")
        raw, cur = m.group("num"), m.group("cur")
        suffix = (m.group("suf") or "").strip().lower()
        prev = work[start - 1] if start > 0 else ""
        if prev.isalpha() or prev == "_" or (prev in "-#" and start > 1 and work[start - 2].isalnum()):
            continue  # identifiers like FY2026, Q3, CUS-0001
        if re.match(r"(?:st|nd|rd|th)\b", work[end:end + 3], re.I):
            continue  # ordinals
        before = work[max(0, start - 14):start - (1 if cur else 0)]
        if _RANK_BEFORE_RE.search(before) or _MONTH_BEFORE_RE.search(before):
            continue  # "top 5", "March 3"
        value = float(raw.replace(",", ""))
        if not cur and not suffix and "." not in raw and 1900 <= value <= 2100:
            continue  # bare years
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        scale = _SCALES.get(suffix, 1.0)
        numbers.append({
            "raw": m.group(0).strip(),
            "value": value * scale,
            "kind": "pct" if suffix in ("%", "percent") else "number",
            "abs_tol": 0.5 * (10 ** -decimals) * scale if (decimals or scale != 1.0) else 0.0,
            "count": not cur and not suffix and not decimals,  # a plain integer can be a row count
        })
    return numbers, tolerance


def is_number(value):
    return isinstance(value, (int, float, decimal.Decimal)) and not isinstance(value, bool)


def _close(actual, expected, rel_tol, abs_tol):
    if not math.isfinite(actual):
        return False
    return math.isclose(actual, expected, rel_tol=rel_tol, abs_tol=max(abs_tol, 1e-9))


def unmatched_numbers(gt_numbers, rows, tolerance=None):
    """GT numbers with no matching numeric cell in the result (rounding and % aware)."""
    rel = DEFAULT_TOLERANCE if tolerance is None else tolerance
    cells = [float(v) for row in rows for v in row if is_number(v)]
    missing = []
    for num in gt_numbers:
        candidates = [(num["value"], num["abs_tol"])]
        if num["kind"] == "pct":
            candidates.append((num["value"] / 100, num["abs_tol"] / 100))
        found = any(_close(cell, value, rel, tol) for cell in cells for value, tol in candidates)
        if not found and num.get("count") and len(rows) > 1 and num["value"] == len(rows):
            found = True  # "3 regions" matched by a 3-row result; never money, decimals or one-row aggregates
        if not found:
            missing.append(num["raw"])
    return missing


# --------------------------------------------------------------------------- templates

class TemplateError(ValueError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


_TOKEN_RE = re.compile(r"\{\{|\}\}|\{([A-Za-z_][A-Za-z0-9_]*)(?:\|([a-z_]+)(?::(\d+))?)?\}")
_FORMATS = {"raw", "int", "num", "money", "money_compact", "compact", "pct", "date"}
_BUILTINS = {"TODAY", "NOW", "ROW_COUNT", "ROWS"}


def template_fields(template):
    """Validate template syntax; return the referenced column names (upper case)."""
    if not isinstance(template, str) or not template.strip():
        raise TemplateError("TEMPLATE_INVALID", "template is empty")
    fields = []
    leftover = _TOKEN_RE.sub(lambda m: (fields.append(m) or ""), template)
    if "{" in leftover or "}" in leftover:
        raise TemplateError("TEMPLATE_INVALID", "unbalanced or malformed {placeholder}; escape literal braces as {{ }}")
    names = []
    for m in fields:
        if not m.group(1):
            continue
        fmt = m.group(2)
        if fmt and fmt not in _FORMATS:
            raise TemplateError("TEMPLATE_INVALID", f"unknown format '{fmt}' for {{{m.group(1)}}}")
        if m.group(1).upper() not in _BUILTINS:
            names.append(m.group(1).upper())
    return names


def _compact(x, decimals):
    for scale, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(x) >= scale:
            return f"{x / scale:,.{decimals}f}{suffix}"
    return f"{x:,.{decimals}f}"


def format_value(value, fmt=None, arg=None):
    if value is None:
        return "none"
    if fmt == "date":
        return value.isoformat()[:10] if hasattr(value, "isoformat") else str(value)[:10]
    if fmt == "raw":
        return str(value)
    if not is_number(value):
        if fmt:
            raise TemplateError("TEMPLATE_FORMAT_TYPE", f"format '{fmt}' needs a number, got {type(value).__name__}")
        return value.isoformat() if hasattr(value, "isoformat") else str(value)
    if fmt is None:
        # Plain by default so years and IDs render as-is (FY2027, not FY2,027).
        if isinstance(value, decimal.Decimal):
            return format(value.normalize(), "f")
        if isinstance(value, int):
            return str(value)
        return f"{value:.4f}".rstrip("0").rstrip(".")
    x = float(value)
    digits = int(arg) if arg is not None else None
    sign = "-" if x < 0 else ""
    if fmt == "int":
        return f"{round(x):,}"
    if fmt == "num":
        return f"{x:,.{2 if digits is None else digits}f}"
    if fmt == "money":
        return f"{sign}${abs(x):,.{2 if digits is None else digits}f}"
    if fmt == "money_compact":
        return f"{sign}${_compact(abs(x), 2 if digits is None else digits)}"
    if fmt == "compact":
        return _compact(x, 2 if digits is None else digits)
    if fmt == "pct":
        return f"{x * 100:,.{1 if digits is None else digits}f}%"
    raise TemplateError("TEMPLATE_INVALID", f"unknown format '{fmt}'")


def render_rows(columns, rows, limit=ROWS_LIMIT):
    shown = rows[:limit]
    text = "; ".join(", ".join(f"{c}={format_value(v)}" for c, v in zip(columns, row)) for row in shown)
    if len(rows) > limit:
        text += f" (first {limit} of {len(rows):,} rows)"
    return text


def render_template(template, columns, rows, context):
    template_fields(template)
    index = {c.upper(): i for i, c in enumerate(columns)}
    first = rows[0] if rows else None

    def replace(m):
        token = m.group(0)
        if token == "{{":
            return "{"
        if token == "}}":
            return "}"
        name, fmt, arg = m.group(1).upper(), m.group(2), m.group(3)
        if name == "TODAY":
            return context["today"]
        if name == "NOW":
            return context["now"]
        if name == "ROW_COUNT":
            return f"{len(rows):,}"
        if name == "ROWS":
            return render_rows(columns, rows)
        if name not in index:
            raise TemplateError("TEMPLATE_UNKNOWN_COLUMN", f"{{{m.group(1)}}} is not a column of the result "
                                f"({', '.join(columns) or 'no columns'})")
        if first is None:
            raise TemplateError("TEMPLATE_UNKNOWN_COLUMN", f"{{{m.group(1)}}} used in gt_template_empty, which "
                                "renders with no result row")
        return format_value(first[index[name]], fmt, arg)

    return _TOKEN_RE.sub(replace, template)


def is_empty_result(rows):
    return not rows or all(v is None for v in rows[0])


def resolve_output(gt, columns, rows, context):
    """Render the dynamic answer: gt_template for data, gt_template_empty for no data."""
    if is_empty_result(rows):
        empty = gt.get("gt_template_empty")
        if not isinstance(empty, str) or not empty.strip():
            raise TemplateError("DYNAMIC_EMPTY_RESULT", "query returned no rows (or only NULLs) and "
                                "gt_template_empty is not set")
        return render_template(empty, columns, [], context)
    return render_template(gt["gt_template"], columns, rows, context)


# --------------------------------------------------------------------------- hashing and epochs

def _norm(value):
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, decimal.Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, float):
        return round(value, 9) if math.isfinite(value) else str(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    return str(value)


def result_hash(columns, rows):
    """Order-insensitive hash of a query result."""
    body = sorted(json.dumps([_norm(v) for v in row], default=str) for row in rows)
    payload = json.dumps({"c": [str(c).upper() for c in columns], "r": body})
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def compute_epoch(source_fingerprint, dynamic_hashes, excluded_ids):
    payload = json.dumps({
        "v": GT_CHECK_VERSION.split(".")[0],
        "src": str(source_fingerprint),
        "dyn": sorted(f"{k}:{h}" for k, h in dynamic_hashes.items()),
        "excl": sorted(str(x) for x in excluded_ids),
    })
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def resolved_comment(epoch, source_fingerprint, resolved_at, mode, rows, dynamic, excluded, check=None):
    """Table comment for <EVAL_TABLE>_RESOLVED. `check` carries the last full/standard check
    (checked, checked_at, checked_src) so skip-mode refreshes don't erase it."""
    parts = [f"agent-ground-truth-check v{GT_CHECK_VERSION}", f"epoch={epoch}", f"src={source_fingerprint}",
             f"at={resolved_at}", f"mode={mode}", f"rows={rows}", f"dynamic={dynamic}", f"excluded={excluded}"]
    if check:
        parts += [f"checked={check['checked']}", f"checked_at={check['checked_at']}",
                  f"checked_src={check['checked_src']}"]
    return " ".join(parts)


def parse_resolved_comment(comment):
    if not comment or "agent-ground-truth-check" not in comment:
        return None
    return dict(re.findall(r"(\w+)=(\S+)", comment))


def last_check(comment):
    """The last full/standard ground-truth check recorded in a parsed comment, or None."""
    if comment and comment.get("checked") in ("full", "standard"):
        return {k: comment.get(k) for k in ("checked", "checked_at", "checked_src")}
    return None


# --------------------------------------------------------------------------- exclusions

def id_from_text(text):
    """IDs round-trip through VARCHAR in the issues table; restore integers."""
    return int(text) if re.fullmatch(r"-?\d+", str(text)) else text


def id_key(value):
    return (0, value) if isinstance(value, int) else (1, str(value))


def auto_exclusions(rows, findings, excluded_ids):
    """IDs that --auto-exclude leaves out of a run: every row with a FAIL, except that a question
    duplicated across DEV and TEST keeps its lowest-ID copy. Returns (ids, leak_notes)."""
    excluded = {str(x) for x in excluded_ids}
    fails = {}
    for item in findings:
        if item["severity"] == "FAIL" and "test_id" in item and str(item["test_id"]) not in excluded:
            fails.setdefault(str(item["test_id"]), set()).add(item["code"])
    out = {tid for tid, found in fails.items() if found - {"SPLIT_LEAK"}}
    groups = {}
    for row in rows:
        tid = str(row["id"])
        if tid in excluded or tid in out or "SPLIT_LEAK" not in fails.get(tid, ()):
            continue
        groups.setdefault(normalize_question(row["question"]), []).append(row)
    notes = []
    for group in groups.values():
        group = sorted(group, key=lambda r: id_key(r["id"]))
        for row in group[1:]:
            out.add(str(row["id"]))
            notes.append(finding("SPLIT_LEAK", "FAIL", "hygiene", f"same question as row {group[0]['id']} in "
                                 f"the other split; this copy is left out and row {group[0]['id']} kept", row["id"]))
    ids = sorted((id_from_text(t) for t in out), key=id_key)
    return ids, notes


def issue_rows(findings, operator_ids, auto_ids, row_hashes):
    """Rows for <EVAL_TABLE>_GT_ISSUES: (TEST_ID, CODE, SEVERITY, LAYER, DETAIL, EXCLUDED_BY, GT_HASH).

    Every row-level FAIL/WARN is recorded; EXCLUDED_BY is 'operator', 'pre' (auto-excluded) or
    NULL (row still in the run). Rows post excluded keep their own records. GT_HASH ties the record
    to the row's current ground truth, so an exclusion lapses once that ground truth is edited.
    """
    operator = {str(x) for x in operator_ids}
    auto = {str(x) for x in auto_ids}

    def excluded_by(tid):
        return "operator" if tid in operator else ("pre" if tid in auto else None)

    out, seen = [], set()
    for item in findings:
        if "test_id" not in item or item["severity"] not in ("FAIL", "WARN"):
            continue
        tid = str(item["test_id"])
        out.append((tid, item["code"], item["severity"], item["layer"], str(item["detail"])[:2000],
                    excluded_by(tid), row_hashes.get(tid)))
        seen.add(tid)
    for tid in sorted((operator | auto) - seen, key=lambda t: id_key(id_from_text(t))):
        out.append((tid, "EXCLUDED_BY_OPERATOR" if tid in operator else "EXCLUDED", "INFO", "setup",
                    "left out of the run", excluded_by(tid), row_hashes.get(tid)))
    return out


def row_hash(question, gt, raw):
    """Identity of a row's question and ground truth; changes when either is edited."""
    body = json.dumps(gt, sort_keys=True, separators=(",", ":"), default=str) if gt is not None else str(raw or "")
    return hashlib.sha256(f"{question or ''}\x1f{body}".encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- row checks

_BRACE_RE = re.compile(r"(?<!\{)\{[A-Za-z_][A-Za-z0-9_]*(?:\|[^{}]*)?\}(?!\})")
_ANGLE_RE = re.compile(r"<\s*(?:value|answer|number|amount|insert[^>]*|tbd|fill[^>]*|placeholder|expected[^>]*)\s*>",
                       re.I)
_TODO_RE = re.compile(r"\b(?:TBD|TODO|FIXME)\b|\?\?\?")
_CONTEXT_RE = re.compile(r"\b(?:what about|and for|same but|also show|how about)\b", re.I)


def row_findings(row, catalog, reference_free=False):
    """Format checks for one parsed eval row. Returns (findings, sql, analyst_tool, sql_source)."""
    tid, question, gt, gt_error = row["id"], row["question"], row["gt"], row["gt_error"]
    out = []
    if not (question or "").strip():
        out.append(finding("EMPTY_QUESTION", "FAIL", "format", "INPUT_QUERY is empty", tid))
    elif _CONTEXT_RE.search(question):
        out.append(finding("CONTEXT_DEPENDENT", "WARN", "format", "reads like a follow-up; each eval input runs as "
                           "a single turn with no prior context", tid))
    if reference_free:
        return out, None, None, None
    if gt_error:
        out.append(finding("GT_INVALID_JSON", "FAIL", "format", gt_error, tid))
        return out, None, None, None
    if gt is None:
        out.append(finding("GT_MISSING_OUTPUT", "FAIL", "format", "GROUND_TRUTH is NULL", tid))
        return out, None, None, None

    mode = gt_mode(gt)
    text = output_text(gt)
    if mode not in ("static", "dynamic"):
        out.append(finding("GT_MODE_INVALID", "FAIL", "format", f"gt_mode must be static or dynamic, got {mode!r}", tid))
    if text is None or not text.strip():
        code = "DYNAMIC_NO_FALLBACK" if mode == "dynamic" else "GT_MISSING_OUTPUT"
        detail = ("dynamic rows keep a rubric-style ground_truth_output as the fallback answer"
                  if mode == "dynamic" else "ground_truth_output is missing or blank")
        out.append(finding(code, "FAIL", "format", detail, tid))
    else:
        if _BRACE_RE.search(text) or _ANGLE_RE.search(text):
            out.append(finding("GT_PLACEHOLDER", "FAIL", "format", "ground_truth_output contains a placeholder; the "
                               "judge needs literal values (put templates in gt_template)", tid))
        elif _TODO_RE.search(text):
            out.append(finding("GT_PLACEHOLDER", "WARN", "format", "ground_truth_output contains TBD/TODO/???", tid))

    if mode == "dynamic":
        sql = gt.get("gt_sql")
        if not isinstance(sql, str) or not sql.strip():
            out.append(finding("DYNAMIC_NO_SQL", "FAIL", "format", "dynamic row has no gt_sql", tid))
        template = gt.get("gt_template")
        if not isinstance(template, str) or not template.strip():
            out.append(finding("DYNAMIC_NO_TEMPLATE", "FAIL", "format", "dynamic row has no gt_template", tid))
        for key in ("gt_template", "gt_template_empty"):
            value = gt.get(key)
            if isinstance(value, str) and value.strip():
                try:
                    template_fields(value)
                except TemplateError as exc:
                    out.append(finding(exc.code, "FAIL", "format", f"{key}: {exc.detail}", tid))

    raw_invocations = gt.get("ground_truth_invocations")
    if raw_invocations is not None and not isinstance(raw_invocations, list):
        out.append(finding("GT_INVOCATIONS_NOT_ARRAY", "FAIL", "format", "ground_truth_invocations must be an array",
                           tid))
    expected_kinds = []
    for inv in invocations(gt):
        if not isinstance(inv, dict) or not inv.get("tool_name"):
            out.append(finding("GT_INVOCATION_NO_TOOL_NAME", "FAIL", "format", "every invocation needs tool_name", tid))
            continue
        tool, problem = match_tool(catalog, inv["tool_name"])
        if problem == "LEGACY_TOOL_NAME":
            out.append(finding(problem, "FAIL", "format", f"'{inv['tool_name']}' is a tool type; use the configured "
                               "tool name (tools[].tool_spec.name)", tid))
        elif problem == "INTERNAL_TOOL_NAME":
            out.append(finding(problem, "WARN", "format", f"'{inv['tool_name']}' is internal; expected tools are "
                               "scored by configured name", tid))
        elif problem:
            names = sorted(t["name"] for t in catalog["tools"])
            out.append(finding(problem, "FAIL", "format", f"'{inv['tool_name']}' is not a tool of this agent "
                               f"(tools: {', '.join(names) or 'none'})", tid))
        if tool:
            expected_kinds.append(tool["kind"])
            if tool["kind"] == "mcp":
                out.append(finding("MCP_TOOL_NOT_EVALUATED", "FAIL", "format", f"'{inv['tool_name']}' is an MCP "
                                   "tool; evaluation runs don't call MCP tools", tid))
            if tool["kind"] == "analyst":
                tin = inv.get("tool_input")
                if isinstance(tin, str) and re.match(r"(?is)^\s*\(*\s*(SELECT|WITH)\b", tin):
                    out.append(finding("TOOL_INPUT_IS_SQL", "WARN", "format", "for Cortex Analyst, tool_input is "
                                       "the natural-language query; put SQL in tool_output", tid))
            if isinstance(inv.get("tool_output"), (dict, list)):
                out.append(finding("TOOL_OUTPUT_OBJECT", "INFO", "format", "docs define tool_output as a string",
                                   tid))

    sql, tool, source = extract_gt_sql(gt, catalog)
    if sql:
        problem = read_only_problem(sql)
        if problem:
            severity = "FAIL" if mode == "dynamic" else "WARN"
            out.append(finding("SQL_NOT_READ_ONLY", severity, "format", f"ground-truth SQL rejected: {problem}", tid))
        if session_dependent(sql):
            out.append(finding("SESSION_DEPENDENT_SQL", "WARN", "format", "SQL reads session state (variables, "
                               "role, user); evaluation runs don't pass session attributes", tid))
    if (mode == "static" and text and "analyst" in expected_kinds and not re.search(r"\d", text)
            and classify_question(question)["class"] != "relative"):
        out.append(finding("GT_NO_LITERALS", "WARN", "format", "data question with a prose-only answer; the judge "
                           "needs actual values (numbers, dates, names)", tid))
    return out, sql, tool, source


# --------------------------------------------------------------------------- dataset-level checks

def normalize_question(question):
    return " ".join(re.findall(r"[a-z0-9]+", (question or "").lower()))


def _jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def hygiene_findings(rows, near_threshold=0.9, max_rows=3000):
    out = []
    groups = {}
    for row in rows:
        groups.setdefault(normalize_question(row["question"]), []).append(row)
    for key, group in groups.items():
        if not key or len(group) < 2:
            continue
        splits = {r.get("split") for r in group if r.get("split")}
        ids = ", ".join(str(r["id"]) for r in group)
        for r in group:
            if len(splits) > 1:
                out.append(finding("SPLIT_LEAK", "FAIL", "hygiene", f"same question in DEV and TEST (rows {ids})",
                                   r["id"]))
            else:
                out.append(finding("DUPLICATE_QUESTION", "WARN", "hygiene", f"duplicate question (rows {ids})", r["id"]))
    split_rows = [r for r in rows if r.get("split")]
    if len(rows) <= max_rows:
        tokens = [(r, set(normalize_question(r["question"]).split())) for r in split_rows]
        for i, (a, ta) in enumerate(tokens):
            for b, tb in tokens[i + 1:]:
                if (a["split"] != b["split"] and len(ta) >= 4 and len(tb) >= 4 and ta != tb
                        and _jaccard(ta, tb) >= near_threshold):
                    out.append(finding("NEAR_DUPLICATE_ACROSS_SPLITS", "WARN", "hygiene",
                                       f"near-duplicate of row {b['id']} in the other split", a["id"]))
    else:
        out.append(finding("HYGIENE_SKIPPED", "INFO", "hygiene", f"near-duplicate scan skipped above {max_rows} rows"))
    if split_rows and len(split_rows) < len(rows):
        out.append(finding("UNASSIGNED_SPLIT", "WARN", "hygiene", f"{len(rows) - len(split_rows)} rows have no SPLIT"))
    distinct_splits = sorted({r["split"] for r in split_rows})
    if len(distinct_splits) >= 2:
        counts = {}
        for r in split_rows:
            cat = r.get("category") or "(none)"
            counts.setdefault(cat, {s: 0 for s in distinct_splits})[r["split"]] += 1
        thin = sorted(c for c, per in counts.items() if min(per.values()) < 3)
        if thin:
            out.append(finding("THIN_CATEGORY", "WARN", "hygiene", f"fewer than 3 questions per split in: "
                               f"{', '.join(thin)}"))
    return out


def needs_ground_truth(config):
    """False when a config scores only reference-free metrics."""
    metrics = (config or {}).get("metrics") or []
    if not metrics:
        return True
    for metric in metrics:
        name = metric if isinstance(metric, str) else (metric or {}).get("name")
        prompt = None if isinstance(metric, str) else (metric or {}).get("prompt")
        if prompt is not None:
            if "{{ground_truth}}" in str(prompt):
                return True
        elif str(name).lower() != "logical_consistency":
            return True
    return False


def config_findings(config, path, source_table, has_dynamic):
    """Checks on an evaluation YAML config. Returns (findings, judge_versions)."""
    out = []
    evaluation = (config or {}).get("evaluation") or {}
    source = evaluation.get("source_metadata") or {}
    if "type" in source and source.get("type") != "dataset":
        out.append(finding("CONFIG_SOURCE_TYPE", "BLOCKER", "config", f"{path}: source_metadata.type must be "
                           f"lowercase 'dataset' (got {source.get('type')!r})"))
    versions = set()
    for metric in (config or {}).get("metrics") or []:
        if isinstance(metric, str):
            out.append(finding("METRIC_VERSION_UNPINNED", "WARN", "config", f"{path}: '{metric}' has no version; "
                               "scores from different versions aren't comparable"))
            versions.add("v3")
            continue
        if not isinstance(metric, dict):
            continue
        name = metric.get("name")
        if "prompt" in metric or "score_ranges" in metric:
            model = str(metric.get("model") or "auto").lower()
            if model in EOL_JUDGE_MODELS:
                out.append(finding("JUDGE_MODEL_EOL", "BLOCKER", "config", f"{path}: custom metric '{name}' uses "
                                   f"end-of-life judge {model}"))
            elif model == "auto":
                out.append(finding("CUSTOM_METRIC_MODEL_UNPINNED", "WARN", "config", f"{path}: custom metric "
                                   f"'{name}' has no model; the default rolls forward and can shift scores"))
            continue
        version = str(metric.get("version") or "auto").lower()
        if version == "auto":
            out.append(finding("METRIC_VERSION_UNPINNED", "WARN", "config", f"{path}: '{name}' version is auto; "
                               "pin v3 so scores stay comparable"))
            versions.add("v3")
        elif version.split("_")[0] == "v1":
            out.append(finding("METRIC_V1_EOL", "BLOCKER", "config", f"{path}: '{name}' pins {version}; the v1 judge "
                               "reached end-of-life on 2026-10-14 and runs fail"))
        else:
            versions.add(version.split("_")[0])
    agent_params = evaluation.get("agent_params") or {}
    version = agent_params.get("agent_version")
    if not version or str(version).upper() == "LIVE":
        out.append(finding("AGENT_VERSION_UNPINNED", "INFO", "config", f"{path}: evaluating the live agent version; "
                           "pin a committed version for runs you compare over time"))
    dataset = (config or {}).get("dataset") or {}
    table = str(dataset.get("table_name") or "").upper()
    if has_dynamic and table and table.split(".")[-1] == source_table.split(".")[-1]:
        out.append(finding("CONFIG_READS_UNRESOLVED", "BLOCKER", "config", f"{path}: dataset.table_name reads the "
                           f"source eval table; point it at {resolved_name(source_table)} or a view over it"))
    return out, versions


def allowlist_findings(allowlist_value, versions):
    """CORTEX_MODELS_ALLOWLIST gate: a denied judge returns scores of 0 with no actionable error."""
    if allowlist_value is None or str(allowlist_value).strip().lower() == "all":
        return []
    allowed = {m.strip().lower() for m in str(allowlist_value).split(",") if m.strip()}
    out = []
    for version in sorted(versions or {"v3"}):
        models = JUDGE_MODELS.get(version, [])
        if models and not any(m in allowed for m in models):
            out.append(finding("JUDGE_MODEL_NOT_ALLOWED", "WARN", "grants", f"CORTEX_MODELS_ALLOWLIST doesn't list a "
                               f"{version} judge ({' or '.join(models)}); unless granted through model RBAC, scores "
                               "come back as 0"))
    return out


# --------------------------------------------------------------------------- triage

def recommend_mode(check, source_changed, stale_prone, sv_changed):
    """full until a full/standard check is on record; after that, full only if the eval table or a
    semantic view changed. Otherwise skip: later phases (model tests, optimizer loops) run after the
    initial ground-truth check and only refresh dynamic answers."""
    if check is None:
        reasons = ["no ground-truth check on record for this eval table"]
        if stale_prone:
            reasons.append(f"{stale_prone} time-relative rows store fixed answers")
        return "full", reasons
    reasons = []
    if source_changed:
        reasons.append("eval table changed since the last ground-truth check")
    if sv_changed:
        reasons.append("a semantic view changed")
    if reasons:
        return "full", reasons
    return "skip", [f"ground truth checked ({check['checked']}, {check['checked_at']}) and unchanged since; "
                    "refresh dynamic answers and keep its exclusions"]


def ask_block(stats, recommended, reasons, check):
    last = f"{check['checked']} at {check['checked_at']}" if check else "never"
    return {
        "gate": "GT-CHECK-PRE-ASK",
        "question": "Check the ground truth before this eval run?",
        "context": (f"{stats['rows']} rows: {stats['dynamic']} dynamic, {stats['with_sql']} with ground-truth SQL, "
                    f"{stats['stale_prone']} time-relative with fixed answers. Last check: {last}; "
                    f"{stats.get('excluded', 0)} rows excluded, {stats.get('open_issues', 0)} rows with open issues."),
        "recommended": recommended,
        "reasons": reasons,
        "options": [
            {"mode": "full", "label": "Full check",
             "description": "Structure, tool names, coverage, time sensitivity and duplicates, plus run each row's "
                            "ground-truth SQL to confirm the stored numbers."},
            {"mode": "standard", "label": "Standard check",
             "description": "Everything in Full except running static rows' SQL against live data."},
            {"mode": "skip", "label": "Skip",
             "description": "No ground-truth checks: keep the last check's exclusions and re-resolve dynamic rows, "
                            "because the run needs current answers."},
        ],
    }


# --------------------------------------------------------------------------- post: after a run

CORRECTNESS_METRIC = "answer_correctness"
VERDICT_METRICS = ("factual_correctness_verdict",)  # optimizer custom metric: 0 = factually wrong
POST_CLASSES = ("GT_WRONG", "GT_AND_AGENT_WRONG", "AGENT_WRONG", "JUDGE_FALSE_NEGATIVE", "UNVERIFIED",
                "DRIFTED", "UNSCORED")
GT_WRONG_CLASSES = ("GT_WRONG", "GT_AND_AGENT_WRONG")
ADJUSTED_OUT = GT_WRONG_CLASSES + ("DRIFTED",)  # unscored records are in neither score
CLASS_ROUTE = {"GT_WRONG": "ground_truth", "GT_AND_AGENT_WRONG": "ground_truth", "AGENT_WRONG": "agent",
               "JUDGE_FALSE_NEGATIVE": "judge", "UNVERIFIED": "review", "DRIFTED": "rerun", "UNSCORED": "rerun"}
ROUTE_ORDER = ("ground_truth", "semantic_view", "agent", "review", "judge", "rerun")
CLASS_SEVERITY = {"GT_WRONG": "FAIL", "GT_AND_AGENT_WRONG": "FAIL", "AGENT_WRONG": "INFO",  # ground-truth view
                  "JUDGE_FALSE_NEGATIVE": "WARN", "UNVERIFIED": "WARN", "DRIFTED": "INFO", "UNSCORED": "INFO"}
SV_GAP_CODES = {"NOT_ANSWERABLE", "GT_SQL_DOES_NOT_COMPILE"}

_SCORE_RES = (re.compile(r"\*\*\s*score\s*:?\s*\*\*\s*:?\s*([01](?:\.\d+)?)", re.I),  # **Score:** 0.33
              re.compile(r"=\s*\*\*\s*([01](?:\.\d+)?)\s*\*\*"),                     # = **0.80**
              re.compile(r"\bscore\s*[:=]\s*([01](?:\.\d+)?)\b", re.I))


def _json(value):
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def parse_explanation_score(text):
    """Score written in a judge explanation; native tool metrics sometimes put it only there."""
    for pattern in _SCORE_RES:
        found = pattern.findall(str(text or ""))
        if found:
            return float(found[-1])
    return None


def metric_score(score, calls):
    """(score, source): EVAL_AGG_SCORE, else the judge's normalized_score, else the explanation."""
    if is_number(score):
        return float(score), "score"
    calls = _json(calls)
    calls = calls if isinstance(calls, list) else []
    for call in calls:
        meta = _json((call or {}).get("full_metadata")) if isinstance(call, dict) else None
        if isinstance(meta, dict) and is_number(meta.get("normalized_score")):
            return float(meta["normalized_score"]), "normalized_score"
    for call in reversed(calls):
        value = parse_explanation_score(call.get("explanation")) if isinstance(call, dict) else None
        if value is not None:
            return value, "explanation"
    return None, None


def group_records(recs):
    """GET_AI_EVALUATION_DATA returns one row per record and metric; fold them into records."""
    out = {}
    for r in recs:
        rid = str(r.get("RECORD_ID") or r.get("INPUT_ID"))
        rec = out.setdefault(rid, {"record_id": rid, "input": r.get("INPUT") or "", "output": r.get("OUTPUT") or "",
                                   "error": None, "ground_truth": r.get("GROUND_TRUTH"),
                                   "timestamp": r.get("TIMESTAMP"), "metrics": {}})
        if r.get("ERROR") and not rec["error"]:
            rec["error"] = str(r["ERROR"])
        name = r.get("METRIC_NAME")
        if not name:
            continue
        score, source = metric_score(r.get("EVAL_AGG_SCORE"), r.get("METRIC_CALLS"))
        status = _json(r.get("METRIC_STATUS"))
        status = status if isinstance(status, dict) else {}
        calls = _json(r.get("METRIC_CALLS"))
        # The docs name the key 'status'; live runs return 'code'.
        rec["metrics"][str(name).lower()] = {"score": score, "source": source,
                                             "status": status.get("status", status.get("code")),
                                             "message": status.get("message"),
                                             "calls": len(calls) if isinstance(calls, list) else 0}
    return list(out.values())


def record_verdict(rec, metric=CORRECTNESS_METRIC, threshold=1.0):
    """('UNSCORED', reason), ('PASS', score) or ('FAIL', score). A record that errored or has no
    usable score is unscored, not wrong."""
    if rec.get("error"):
        return "UNSCORED", f"agent error: {rec['error'][:200]}"
    graded = [m for m in (metric, *VERDICT_METRICS) if m in rec["metrics"]]
    if not graded:
        return "UNSCORED", f"no {metric} result"
    scores = {}
    for name in graded:
        m = rec["metrics"][name]
        if m["status"] not in (None, 200, "200"):
            return "UNSCORED", f"{name} status {m['status']}: {m['message'] or ''}".strip()
        if m["score"] is None:
            return "UNSCORED", f"{name} has no score" + ("" if m["calls"] else " and no judge call")
        scores[name] = m["score"]
    failed = (metric in scores and scores[metric] < threshold) or any(scores.get(v) == 0 for v in VERDICT_METRICS)
    return ("FAIL" if failed else "PASS"), scores.get(metric, min(scores.values()))


def record_gt_text(raw):
    """Ground-truth answer from an evaluation record. The docs describe GROUND_TRUTH as the dataset's
    JSON; live runs return the ground_truth_output text itself. Accept both."""
    gt, _ = parse_gt(raw)
    return (output_text(gt) or "") if gt is not None else str(raw or "")


def map_records(records, rows):
    """Join records to TEST_IDs by question text; the ground-truth answer breaks ties between
    duplicates. rows: [{id, question, gt}] with the ground truth the run was given."""
    by_question = {}
    for row in rows:
        by_question.setdefault(normalize_question(row["question"]), []).append(row)
    mapping, unmapped = {}, []
    for rec in records:
        candidates = by_question.get(normalize_question(rec["input"]), [])
        if len(candidates) > 1:
            answer = " ".join(record_gt_text(rec.get("ground_truth")).split())
            candidates = [r for r in candidates if " ".join((output_text(r["gt"]) or "").split()) == answer]
        if len(candidates) == 1:
            mapping[rec["record_id"]] = candidates[0]["id"]
        else:
            unmapped.append(rec["record_id"])
    return mapping, unmapped


def _candidates(num):
    out = [(num["value"], num["abs_tol"])]
    if num["kind"] == "pct":
        out.append((num["value"] / 100, num["abs_tol"] / 100))
    return out


def missing_from(expected, stated, tolerance=None):
    """Expected numbers that no stated number matches; the rounding of either side counts."""
    rel = DEFAULT_TOLERANCE if tolerance is None else tolerance
    return [e["raw"] for e in expected
            if not any(_close(x, y, rel, max(tx, ty)) for s in stated
                       for x, tx in _candidates(e) for y, ty in _candidates(s))]


def gt_vs_data(gt_text, rows):
    """MATCH, MISMATCH or NO_VALUES for the ground truth's numbers against the result."""
    numbers, tolerance = extract_numbers(gt_text)
    if not numbers:
        return "NO_VALUES", []
    missing = unmatched_numbers(numbers, rows, tolerance)
    return ("MISMATCH" if missing else "MATCH"), missing


def agent_vs_data(agent_text, rows):
    """MATCH, PARTIAL, MISMATCH or NO_VALUES for the numbers an answer states against a result."""
    numbers, tolerance = extract_numbers(agent_text)
    if not numbers:
        return "NO_VALUES", []
    missing = unmatched_numbers(numbers, rows, tolerance)
    if not missing:
        return "MATCH", []
    return ("PARTIAL" if len(missing) < len(numbers) else "MISMATCH"), missing


def agent_states_gt(gt_text, agent_text):
    """Ground-truth numbers the agent's answer doesn't state."""
    gt_numbers, tolerance = extract_numbers(gt_text)
    return missing_from(gt_numbers, extract_numbers(agent_text)[0], tolerance)


def classify_failure(check):
    """(class, reason) for a failing row. check: sql (bool), sql_error, drift (STABLE / DRIFTED /
    UNKNOWN), gt (gt_vs_data status) and agents (per failing record: missing_gt list, vs_data)."""
    if not check.get("sql"):
        return "UNVERIFIED", "no ground-truth SQL to check against"
    if check.get("sql_error"):
        return "UNVERIFIED", f"ground-truth SQL failed: {check['sql_error']}"
    if check.get("drift") == "DRIFTED":
        return "DRIFTED", "the ground-truth result changed since the dataset was resolved"
    if check.get("gt") == "NO_VALUES":
        return "UNVERIFIED", "the ground truth states no values to check"
    agents = check.get("agents") or []
    if check.get("gt") == "MISMATCH":
        if agents and all(a["vs_data"] in ("MISMATCH", "NO_VALUES") for a in agents):
            return "GT_AND_AGENT_WRONG", "neither the ground truth nor the agent matches the data"
        return "GT_WRONG", "the ground truth doesn't match the data"
    if any(a["missing_gt"] for a in agents):
        return "AGENT_WRONG", "the ground truth matches the data; the agent's answer doesn't"
    return "JUDGE_FALSE_NEGATIVE", "the agent states the ground truth's values; the judge scored it low"


def failure_route(cls, coverage_codes=(), different_reading=False):
    """Where the fix goes. Agent failures on rows the semantic view can't answer go to the view; an
    agent that faithfully reported a different query's result read the question differently."""
    if cls == "AGENT_WRONG" and set(coverage_codes) & SV_GAP_CODES:
        return "semantic_view"
    if cls == "AGENT_WRONG" and different_reading:
        return "review"
    return CLASS_ROUTE[cls]


def consistency(failed_runs, runs):
    return "consistent" if runs and failed_runs >= runs else "intermittent"


def fix_order(rows):
    """Ground truth, then semantic view, then agent; consistent failures before intermittent ones."""
    ranked = sorted(rows, key=lambda r: (ROUTE_ORDER.index(r["route"]), r["consistency"] != "consistent",
                                         id_key(r["test_id"])))
    return [r["test_id"] for r in ranked]


def run_scores(verdicts, classes):
    """Raw and adjusted mean correctness for one run. verdicts: [(test_id, verdict, value)];
    adjusted leaves out rows whose ground truth is wrong or whose data drifted."""
    scored = [(str(t), float(v)) for t, verdict, v in verdicts if verdict in ("PASS", "FAIL") and is_number(v)]
    kept = [v for t, v in scored if classes.get(t) not in ADJUSTED_OUT]

    def mean(values):
        return round(sum(values) / len(values), 4) if values else None

    return {"raw": mean([v for _, v in scored]), "adjusted": mean(kept), "n_raw": len(scored),
            "n_adjusted": len(kept), "unscored": sum(1 for _, verdict, _ in verdicts if verdict == "UNSCORED")}


def post_ask_block(failing, unscored, total, runs):
    return {
        "gate": "GT-CHECK-POST-ASK",
        "question": f"{failing} of {total} rows failed. Check their ground truth before analyzing why?",
        "context": f"{len(runs)} run(s): {', '.join(runs)}; {unscored} rows unscored (errors or no score).",
        "recommended": "check",
        "options": [
            {"choice": "check", "label": "Check the failing rows",
             "description": "Re-run each failing row's ground-truth SQL and compare the ground truth and the agent's "
                            "answer with the data, so only rows where the agent is wrong get analyzed."},
            {"choice": "skip", "label": "Skip",
             "description": "Analyze every failure as an agent failure, without checking the ground truth."},
        ],
    }


def result_contains(expected_rows, rows, tolerance=None, limit=200):
    """True when every value of expected_rows also appears in rows: numbers within tolerance, other
    values exactly. Column names and order are ignored, since an agent's aliases differ."""
    rel = DEFAULT_TOLERANCE if tolerance is None else tolerance
    numbers = [float(v) for row in rows for v in row if is_number(v)]
    others = {str(_norm(v)) for row in rows for v in row if v is not None and not is_number(v)}
    expected = [v for row in expected_rows for v in row if v is not None][:limit]
    if not expected:
        return not any(v is not None for row in rows for v in row)
    for value in expected:
        if is_number(value):
            if not any(_close(n, float(value), rel, 1e-9) for n in numbers):
                return False
        elif str(_norm(value)) not in others:
            return False
    return True


def agent_query(spans):
    """The query to re-run from a record's spans [(span name, sql)]: the last SqlExecution span holds
    the complete statement; the tool span's copy can reference CTEs it doesn't define."""
    executed = [sql for name, sql in spans if str(name or "").startswith("SqlExecution")]
    candidates = executed or [sql for _, sql in spans]
    return candidates[-1] if candidates else None
