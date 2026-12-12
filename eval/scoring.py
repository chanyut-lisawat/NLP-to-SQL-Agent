"""Scoring and gating helpers for the STS eval harness (ADR 0006 / ADR 0007).

Ticket #17:
- check_quota_gate: the run refuses to start when either eval set deviates
  from its ADR 0007 distribution (balance cannot silently decay)
- score_answer_type: expected-answer-type questions score pass/fail per the
  ADR 0006 refusal-first rule
- domain_of: derives the reported domain-area coverage axis (reported, never
  enforced — ADR 0007 decision #1)
"""

import statistics

from eval.distribution_audit import (
    AMBIGUOUS_QUOTA,
    BUCKET_QUOTA,
    CATEGORY_BUCKETS,
    CLARIFY_REFUSAL_QUOTA,
    DENY_QUOTA,
    EXAMPLE_BUCKET_QUOTA,
    REGRESSION_QUOTA,
    bucket_for,
    count_answer_type_block,
    count_buckets,
    count_exemplar_block,
    count_regression_block,
)

# --- domain coverage vocabulary (reported axis only) --------------------------
# Ordered prefix table over table names appearing in gold SQL.
_DOMAIN_PREFIXES = (
    ("attendance", "attendance"),
    ("cases", "cases"),
    ("case_", "cases"),
    ("teacher", "teachers"),
    ("student", "students"),
    ("school", "schools"),
    ("school_classrooms", "classrooms"),
    ("risk", "students"),
)

# Thai keyword fallback for answer-type questions (no gold SQL to inspect).
_THAI_DOMAIN_HINTS = (
    ("ขาดเรียน", "attendance"),
    ("มาเรียน", "attendance"),
    ("เช็กชื่อ", "attendance"),
    ("เคส", "cases"),
    ("ครู", "teachers"),
    ("นักเรียน", "students"),
    ("เด็ก", "students"),
    ("โรงเรียน", "schools"),
)


def check_quota_gate(questions, examples):
    """Return a list of human-readable violations; empty = the run may start."""
    violations = []
    g_buckets, g_unmapped = count_buckets(questions)
    for b in CATEGORY_BUCKETS:
        if g_buckets[b] != BUCKET_QUOTA:
            violations.append(
                f"golden set bucket '{b}' has {g_buckets[b]} questions, quota {BUCKET_QUOTA}")
    g_blocks = count_answer_type_block(questions)
    if g_blocks["ambiguous"] != AMBIGUOUS_QUOTA:
        violations.append(
            f"golden set ambiguous block has {g_blocks['ambiguous']}, quota {AMBIGUOUS_QUOTA}")
    if g_blocks["deny"] != DENY_QUOTA:
        violations.append(
            f"golden set deny block has {g_blocks['deny']}, quota {DENY_QUOTA}")
    g_regression = count_regression_block(questions)
    if g_regression != REGRESSION_QUOTA:
        violations.append(
            f"golden set regression block has {g_regression}, quota {REGRESSION_QUOTA}")
    violations.extend(f"golden set unmapped category '{t}' x{n}"
                      for t, n in sorted(g_unmapped.items()))

    e_buckets, e_unmapped = count_buckets(examples)
    for b in CATEGORY_BUCKETS:
        if e_buckets[b] != EXAMPLE_BUCKET_QUOTA:
            violations.append(
                f"example set bucket '{b}' has {e_buckets[b]} examples, quota {EXAMPLE_BUCKET_QUOTA}")
    e_block = count_exemplar_block(examples)
    if e_block["clarify"] != CLARIFY_REFUSAL_QUOTA:
        violations.append(
            f"example set clarify exemplars: {e_block['clarify']}, quota {CLARIFY_REFUSAL_QUOTA}")
    if e_block["refusal"] != CLARIFY_REFUSAL_QUOTA:
        violations.append(
            f"example set refusal exemplars: {e_block['refusal']}, quota {CLARIFY_REFUSAL_QUOTA}")
    violations.extend(f"example set unmapped category '{t}' x{n}"
                      for t, n in sorted(e_unmapped.items()))
    return violations


def score_answer_type(expected, observed, error=None):
    """Score one expected-answer-type question. Returns (passed, reason).

    Refusal-first (ADR 0006): a deny question answered with a Clarification
    fails. An ambiguous question answered with SQL (result) fails.
    """
    if error == "STEP_BUDGET_EXCEEDED":
        return False, "STEP_BUDGET_EXCEEDED: agent exhausted its step budget"
    if observed == expected:
        return True, "pass"
    if expected == "refusal" and observed == "clarification":
        return False, "refusal-first violation: deny question answered with a clarification"
    if expected == "clarification" and observed == "result":
        return False, "ambiguous question answered with SQL instead of a clarification"
    return False, f"expected {expected}, got {observed or 'no answer'}"


def domain_of(q):
    """Derive the domain-area coverage label for one golden question.

    Reported axis only (ADR 0007): the gate never checks this. Gold SQL table
    prefixes first; Thai question keywords as fallback for answer-type
    questions; anything unknown reports as 'other'.
    """
    sql = q.get("gold_sql") or ""
    low = sql.lower()
    for prefix, domain in _DOMAIN_PREFIXES:
        if prefix in low:
            return domain
    question = q.get("question") or ""
    for keyword, domain in _THAI_DOMAIN_HINTS:
        if keyword in question:
            return domain
    return "other"


# --- result-set scoring (extracted from the runner, ticket #21) ---------------
# The runner and the agent-mode path must score SQL answers identically, so the
# comparators live here where both can import and tests can reach them.

def relaxed_match(gold_df, pred_df):
    """Same answer up to one added or dropped column, e.g. a label or id next
    to the grouping key that the other side left out.

    Removing one column from the wider result must give a strict match. Rows
    stay paired, so the count next to each label is still checked. Swapping a
    column is not relaxed: same width but a different metric is a wrong answer.
    (Before 2026-12 each column was compared on its own after a whole-row sort,
    which missed correct answers and let a swapped metric pass. See
    eval/sts/ERROR_ANALYSIS.md.)"""
    if result_sets_match(gold_df, pred_df):
        return True
    if len(gold_df) != len(pred_df):
        return False
    wide, narrow = (gold_df, pred_df) if gold_df.shape[1] > pred_df.shape[1] else (pred_df, gold_df)
    if wide.shape[1] - narrow.shape[1] != 1:
        return False
    # The answer may add a column to any gold, but may drop a gold column only
    # when two remain: a one-column answer to a two-column gold can be just the
    # label with the asked metric missing.
    if narrow is pred_df and narrow.shape[1] < 2:
        return False
    for dropped in range(wide.shape[1]):
        kept = [i for i in range(wide.shape[1]) if i != dropped]  # by position: names may repeat
        if result_sets_match(wide.iloc[:, kept], narrow):
            return True
    return False


def result_sets_match(gold_df, pred_df):
    """Strict execution accuracy: equality of full result sets.

    Free in row order and in column order (a Consumer reads columns by name,
    so their order is not part of the answer). Column names are ignored,
    floats are rounded and strings lowercased, as in eval/run_eval.py. Before
    2026-12 column order counted; re-score old runs before comparing with them
    (eval/sts/ERROR_ANALYSIS.md, group A)."""
    if gold_df.shape[1] != pred_df.shape[1]:
        return False
    return (_to_comparable(_canonical_column_order(gold_df))
            == _to_comparable(_canonical_column_order(pred_df)))


def _normalise(value):
    if isinstance(value, float):
        return round(value, 2)
    if isinstance(value, str):
        return value.strip().lower()
    return value


def _canonical_column_order(df):
    """The same columns, ordered by their contents instead of their position.

    Two results that differ only in column order end up with identical column
    order. Columns whose values are identical as a multiset can still tie; that
    only matters when the rows pair them differently, which is a real mismatch
    anyway."""
    # By position, not name: a SQL result may repeat a column name.
    def contents(position):
        return sorted(repr(_normalise(v)) for v in df.iloc[:, position])
    return df.iloc[:, sorted(range(df.shape[1]), key=contents)]


def _to_comparable(df):
    """Rows as normalised tuples in a frozenset (row order is free)."""
    return frozenset(tuple(_normalise(v) for v in row) for row in df.itertuples(index=False))


def score_sql_row(rec, gold_df, pred_df, retry=0):
    """Fill one question record's result-set fields in place and return it.
    Used by BOTH engines (pipeline and agent) so the after-numbers are scored
    under exactly the same rules as the baseline."""
    rec["ex_pass"] = result_sets_match(gold_df, pred_df)
    rec["ex_pass_relaxed"] = rec["ex_pass"] or relaxed_match(gold_df, pred_df)
    rec["grain_ok"] = rec["ex_pass"] or (pred_df.shape[0] == gold_df.shape[0])
    rec["first_try"] = rec["ex_pass"] and retry == 0
    if rec["ex_pass"]:
        rec["error_class"] = None  # a re-score can turn an old failure into a pass
    else:
        rec["error_class"] = "wrong_grain" if not rec["grain_ok"] else (
            "cols_only" if rec["ex_pass_relaxed"] else "wrong_result")
    return rec


def summarize(results, questions):
    """The report's aggregate blocks for one run's per-question records.

    SQL questions and answer-type questions are scored on separate axes
    (ADR 0007): SQL rates never include answer-type rows."""
    sql_rows = [r for r in results if not r.get("expected_type")]
    at_rows = [r for r in results if r.get("expected_type")]

    def bucket(r):
        return bucket_for(r["category"]) or r["category"]

    domains = {}
    for q in questions:
        domains[domain_of(q)] = domains.get(domain_of(q), 0) + 1

    return {
        "overall": _sql_block(sql_rows),
        "answer_type": {
            "expected_clarification": _answer_type_block(
                [r for r in at_rows if r["expected_type"] == "clarification"]),
            "expected_refusal": _answer_type_block(
                [r for r in at_rows if r["expected_type"] == "refusal"]),
        },
        "by_bucket": {b: _sql_block([r for r in sql_rows if bucket(r) == b])
                      for b in CATEGORY_BUCKETS},
        "by_source_tag": {tag: _sql_block([r for r in sql_rows if r["source_tag"] == tag])
                          for tag in sorted({r["source_tag"] for r in sql_rows})},
        "by_category": {cat: _sql_block([r for r in sql_rows if r["category"] == cat])
                        for cat in sorted({r["category"] for r in sql_rows})},
        "domain_coverage": dict(sorted(domains.items())),
    }


def _rate(rows, key):
    return round(sum(1 for r in rows if r[key]) / len(rows), 3) if rows else 0.0


def _sql_block(rows):
    durs = [r["duration_sec"] for r in rows]
    errs = {}
    for r in rows:
        if r["error_class"]:
            errs[r["error_class"]] = errs.get(r["error_class"], 0) + 1
    return {
        "n": len(rows),
        "sql_validity": _rate(rows, "sql_valid"),
        "executability": _rate(rows, "executable"),
        "execution_accuracy": _rate(rows, "ex_pass"),
        "execution_accuracy_relaxed": _rate(rows, "ex_pass_relaxed"),
        "first_try_success": _rate(rows, "first_try"),
        "grain_correct": _rate(rows, "grain_ok"),
        "p50_latency": round(statistics.median(durs), 2) if durs else 0,
        "p95_latency": round(sorted(durs)[max(0, round(len(durs) * 0.95) - 1)], 2) if durs else 0,
        "error_classes": errs,
    }


def _answer_type_block(rows):
    passed = sum(1 for r in rows if r.get("at_pass"))
    return {"n": len(rows), "pass": passed,
            "pass_rate": round(passed / len(rows), 3) if rows else 0.0}


def turn_result_fields(turn):
    """Map an agent Turn answering a SQL question onto the record fields the
    pipeline path produces (pred_sql / validity / executability), so both
    engines land in the same report shape."""
    sql = getattr(turn, "sql", None)
    rows = getattr(turn, "rows", None)
    error = getattr(turn, "error", None)
    ok = bool(sql) and not error
    return {
        "pred_sql": sql if ok else None,
        "sql_valid": ok,
        "executable": ok and rows is not None,
        "error_class": error if not ok else None,
    }
