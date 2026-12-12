"""Function-calling conversational agent loop (ADR 0006, ticket #20).

One Turn = one request. The LLM is the controller: it chooses between tools
until it delivers a final answer. The service holds no memory — the Consumer
replays prior Turns from the request history.

Tools (ADR 0006 decision #6):
- get_schema(table_name)  — table-scoped schema block, unlimited
- run_sql(sql)            — read-only; safety validation runs INSIDE the tool on
                            every candidate, so the loop can wander but the
                            datasource surface stays exactly as before
- plan(steps)             — this Turn's plan for a multi-query answer; once per
                            Turn and not counted against the budget (ADR 0010 / #38)
- final_answer(answer_type, message, analysis?) — delivers a Result, a
                            Clarification, or a Refusal; a multi-query Result may
                            carry an `analysis` (headline / findings / caveats).
                            ADR 0006 refusal-first: a result claim without an
                            executed query is rejected by the tool itself, so
                            clarify/refuse remain the only exits

Budget: 8 model steps per Turn; exhaustion is a hard STEP_BUDGET_EXCEEDED
failure — never best-effort SQL (ADR 0006 decision #8). A `plan` call buys the
Turn one extra step (once), so planning does not eat the answer's room.
"""

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional

import pandas as pd

from core.config import settings
from core.data.database import run_select
from core.profiles import load_hints, load_table_notes
from core.domain.sql_safety import PIIBlockedError, SQLSafetyError, validate_and_sanitize_sql
from core.services.turn_digest import digest_block
from core.services.data_knowledge import (
    SAMPLE_LIMIT,
    MAX_VALUE_CHARS,
    column_blocked,
    format_table_notes,
    is_identifier,
    pii_guard,
)
from core.services.answer_grounding import (
    drop_ungrounded_sentences,
    fallback_message,
    ungrounded_numbers,
)

logger = logging.getLogger(__name__)

AGENT_STEP_BUDGET = int(os.getenv("AGENT_STEP_BUDGET", "8"))
STEP_BUDGET_EXCEEDED = "STEP_BUDGET_EXCEEDED"

# ADR 0010 / ticket #35: mechanical loop guards.
MAX_PROBES_AFTER_EMPTY = 2  # run_sql calls allowed after a successful 0-row query
_DUPLICATE_PREFIX = "DUPLICATE_SQL"
_EXPLORATION_PREFIX = "EXPLORATION_LIMIT"
# ADR 0010 / ticket #38: a Turn may state a plan once; the plan step is refunded
# from the budget so planning never costs the answer a step.
MAX_PLAN_STEPS = 8
MAX_ANALYSIS_REPAIRS = 2
MAX_ANALYSIS_REQUIRED_REPAIRS = 1
# A cause / comparison / trend question is answered best as a synthesis, even
# when one query carries every number. Checked in code so the envelope field is
# not left to the model's mood (ADR 0010 / #38).
_ANALYSIS_QUESTION_RE = re.compile(
    r"(สาเหตุ|ต้นเหตุ|เพราะอะไร|เพราะเหตุใด|ทำไม|ปัจจัย|เทียบ|เปรียบเทียบ|"
    r"แตกต่าง|ต่างกัน|ต่างจาก|แนวโน้ม)")


# A follow-up that only narrows the previous Turn ("ช่วยกรองเฉพาะ X", "เฉพาะ X",
# "แล้วของ X ล่ะ"). ADR 0010 / ticket #34: its result must keep the previous
# Turn's output columns — checked in code, not left to the model.
_FOLLOWUP_FILTER_RE = re.compile(r"(ช่วยกรอง|กรองเฉพาะ|^\s*เฉพาะ|แล้วของ.+ล่ะ)")
MAX_SHAPE_REPAIRS = 2

# A question that asks for one row per group ("แยกตาม X", "มีอะไรบ้าง", "แต่ละ X").
# Answered with a single ungrouped row of numbers only, the model has almost
# always returned an exploration probe (record counts per table) instead of the
# breakdown (eval/sts/ERROR_ANALYSIS.md, group E). Sent back once; a second
# final_answer is accepted, since a breakdown can truly have one group.
_BREAKDOWN_QUESTION_RE = re.compile(r"(แยกตาม|อะไรบ้าง|แต่ละ|เหตุผลอะไร|สาเหตุ|ปัจจัย)")
_GROUP_BY_RE = re.compile(r"\bgroup\s+by\b", re.IGNORECASE)


def previous_turn_columns(question: str, history: Optional[list]) -> Optional[List[str]]:
    """Column names the answer must keep, or None when this is not a narrowing
    follow-up (or the previous Turn has no digest to compare against)."""
    if not history or not _FOLLOWUP_FILTER_RE.search(question or ""):
        return None
    last = history[-1]
    if last.get("answer_type") != "result":
        return None
    cols = [c.get("name") for c in ((last.get("digest") or {}).get("columns") or [])
            if c.get("name")]
    return cols or None


def _normalize_sql(sql: str) -> str:
    """Whitespace/case/trailing-semicolon-insensitive key for duplicate detection."""
    return " ".join((sql or "").strip().rstrip(";").split()).lower()


def _normalize_analysis(raw: Any) -> Optional[dict]:
    """The model's `analysis` argument as the envelope's shape, or None.

    Tolerant on input (a single finding may arrive as a string) and strict on
    output: only non-empty strings survive, because every entry is rendered
    verbatim by a Consumer. Pure; never raises.
    """
    if not isinstance(raw, dict):
        return None

    def _text(value) -> str:
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            return ""
        return " ".join(str(value).split())

    def _list(value) -> List[str]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return []
        return [t for t in (_text(v) for v in value) if t]

    headline = _text(raw.get("headline")) or None
    findings = _list(raw.get("findings"))
    caveats = _list(raw.get("caveats"))
    if not (headline or findings or caveats):
        return None
    return {"headline": headline, "findings": findings, "caveats": caveats}


ANSWER_TYPES = ("result", "clarification", "refusal")

_SAFETY_REJECTION_PREFIX = "SAFETY_REJECTED"
# ADR 0016: a personal-data column in the result is refused in code. The reply
# tells the model how to go on, so it neither loops on the same query nor
# answers a personal-data request with an aggregate by accident.
_PII_STEER = (
    "If the question asks for personal data (names, contacts, ID numbers, "
    "addresses, guardians, birth dates), call final_answer with answer_type "
    "'refusal' and a Thai message that offers an aggregate alternative. "
    "Otherwise rewrite the query without that column: return the id, or COUNT it.")

AGENT_SYSTEM_PROMPT = """You are a Thai natural-language-to-SQL agent for an \
aggregate analytics database. You answer ONE question per conversation Turn, \
using tools — you do not answer from memory.

### Datasource dialect:
{dialect}

### Conversation so far (prior Turns, oldest first):
{history_block}

### Current question:
{question}

### Retrieved few-shot examples:
{examples_block}

### Database schema (summary):
{schema_summary}

### Tools:
- get_schema(table_name): full column list for one table. Use when unsure \
about columns or join paths.
- plan(steps): write this Turn's short plan before a multi-query answer — a list \
of short strings, one per step. Call it ONCE, as your first tool call, when the \
question asks why, compares groups, or follows a trend and needs 2–4 queries. It \
is not counted against the step budget.
- describe_table(table_name): what the table MEANS and which population its rows \
cover (e.g. only opened cases vs all assessed students), key columns and join \
paths. Use it when unsure which table answers a question — especially "why / \
cause" questions.
- sample_values(table_name, column_name): up to 20 real distinct values of one \
column, to see how a status / province / category value is actually spelled \
before you filter on it. Personal-data columns are refused.
- run_sql(sql): executes a READ-ONLY SELECT (WITH ... SELECT allowed) against \
the datasource. Safety validation runs inside the tool — write operations and \
forbidden tables are rejected and the reason is returned to you. A LIMIT of at \
most {max_limit} is enforced automatically. The LAST run_sql of a Turn is the \
rows the Consumer displays — when you analyse with several queries, make the \
last one the table worth showing.
- final_answer(answer_type, message, analysis?): end the Turn. answer_type is one of:
  * "result" — a query already executed successfully this Turn; message is
a short Thai paragraph (2–3 sentences) that: (1) answers the question in
words, including any "why/why-not" part when the rows support it (e.g. the
top entity and what stands out about it), (2) notes one salient fact from
the result (largest/smallest/total), and (3) stays strictly inside what the
rows show — never invent a reason the data does not contain. The Consumer
displays this message as a chat bubble next to the table/chart. When the
question asks why, compares groups, or follows a trend — even when one query
answers it — you MUST also pass `analysis` = {{headline, findings[],
caveats[]}}: one headline sentence, the compare/synthesise findings, and
caveats naming what the data cannot show (a table with no rows for the
requested province, a measure another table does not carry). Every number in
the message and the analysis must come from this Turn's rows. Omit `analysis`
for a plain count or listing.
  * "clarification" — the question is ambiguous (missing measure, population \
snapshot, timeframe, or grouping); message asks ONE concrete follow-up \
question (Thai). When a genuine choice is unresolved, ask — never guess.
  * "refusal" — the request is out of scope (personal data / non-analytical \
or write requests); message explains and suggests an analytical alternative \
(Thai). Personal-data and out-of-scope requests are ALWAYS refusals, never \
clarifications.

### Datasource-specific knowledge (from the active Domain profile):
{hints_block}

### Rules:
1. Before any run_sql, classify the question. If it misses a concrete \
measure, population snapshot, date range, or grouping — things every \
answerable analytical question here states — call final_answer with \
answer_type "clarification", asking for exactly the missing piece. The \
Datasource-specific knowledge block above may list the shapes this database \
treats as incomplete, alongside a complete contrast case; treat exactly \
those shapes as needing one clarifying question, and do not guess the \
missing piece. A vague relative-time reference without explicit dates MUST \
clarify which period is meant, even if the retrieved examples or the schema \
offer a way to compute it (those examples are traps here) — never reinterpret \
it as the current snapshot unless the block names that literal word.
2. Personal-data requests (names, contacts, guardians, individual salaries) \
and write operations are refusals — never call get_schema or run_sql to hunt \
for such data. A mixed request (analytics plus personal data; the \
Datasource-specific knowledge block may give an example) — refuse the entire \
request; do not answer its analytical part.
3. Decide yourself which tool to call next; prefer run_sql when the question \
passed rule 1 and the schema above already answers it.
4. Interpret pronouns and ellipsis from the prior Turns above (the \
Datasource-specific knowledge block may give examples); rewrite them into a \
self-contained query.
5. If run_sql fails, read the error and fix the SQL — retry with run_sql.
6. Call final_answer(result) only AFTER a successful run_sql this Turn.
7. Entity label rule: a result grouped by or filtered to one entity must \
include that entity's readable label column (its name) next to the \
measures — never the id alone; select the id only when the user asks for \
the code itself. The label column is never a person's name — person \
identifiers stay out of results per rule 2.
8. Why / comparison / trend questions need more than one side: call plan once, \
then run 1–4 queries that carry every side of the comparison (e.g. HIGH vs \
NORMAL students, or the table the question names vs the table that actually \
carries the measure) — a grouped query counts, a lone tier does not — then \
final_answer with `analysis`. State in caveats what the ran queries cannot \
show (e.g. one table has no rows for the requested province). Never assert a \
cause from a single count.
"""


@dataclass
class AgentTurnResult:
    """Everything the caller needs to build the envelope for one Turn."""
    answer_type: str = "result"
    message: Optional[str] = None
    sql: Optional[str] = None
    rows: Optional[List[dict]] = None
    row_count: int = 0
    truncated: bool = False
    columns: list = field(default_factory=list)
    summary: Optional[dict] = None
    viz_config: Optional[dict] = None
    steps_used: int = 0
    rag_examples_count: int = 0
    prep_ms: Optional[int] = None  # context-preparation duration (spec #27 / #31)
    error: Optional[str] = None  # error code, e.g. STEP_BUDGET_EXCEEDED
    error_message: Optional[str] = None
    # ADR 0010 / #38: optional synthesis for a multi-query Result Turn.
    analysis: Optional[dict] = None


def _history_block(history: Optional[list]) -> str:
    if not history:
        return "(none — this is the first Turn)"
    lines = [("A follow-up such as \"ช่วยกรองเฉพาะ X\" / \"เฉพาะ X\" / \"แล้วของ X ล่ะ\" "
              "modifies the MOST RECENT Turn: re-run its query with the new filter "
              "and keep its output shape (same measure, same breakdown columns).")]
    for i, turn in enumerate(history, 1):
        latest = " (MOST RECENT)" if i == len(history) else ""
        head = f"Turn {i}{latest}: question: {turn.get('question', '')}"
        atype = turn.get("answer_type", "result")
        if atype == "result":
            head += f"\n  SQL used: {turn.get('sql', '')}"
            head += f"\n  result rows returned: {turn.get('row_count', 0)}"
            digest = digest_block(turn.get("digest"))
            if digest:
                head += "\n" + "\n".join(digest)
        elif atype == "clarification":
            head += "\n  (the agent asked a clarifying question)"
        else:
            head += "\n  (the agent refused — out of scope)"
        lines.append(head)
    return "\n".join(lines)


AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_schema",
            "description": ("Full column list for one table. Use when unsure "
                            "about columns or join paths."),
            "parameters": {
                "type": "object",
                "properties": {
                    "table_name": {"type": "string", "description": "Exact table name"},
                },
                "required": ["table_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_table",
            "description": ("What a table means and which population its rows "
                            "cover, key columns and join paths."),
            "parameters": {
                "type": "object",
                "properties": {
                    "table_name": {"type": "string", "description": "Exact table name"},
                },
                "required": ["table_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sample_values",
            "description": ("Up to 20 real distinct values of one column, to check "
                            "how a value is spelled before filtering. Personal-data "
                            "columns are refused."),
            "parameters": {
                "type": "object",
                "properties": {
                    "table_name": {"type": "string"},
                    "column_name": {"type": "string"},
                },
                "required": ["table_name", "column_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "plan",
            "description": ("Write this Turn's short plan before a multi-query "
                            "answer (why / comparison / trend). Call ONCE as the "
                            "first tool call; not counted against the step "
                            "budget."),
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Short steps, one per query plus the synthesis",
                    },
                },
                "required": ["steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": ("Execute a READ-ONLY SELECT against the datasource. "
                            "Safety validation runs inside the tool — writes and "
                            "forbidden tables are rejected with the reason returned "
                            "to you. A LIMIT cap is enforced automatically."),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "One SELECT statement"},
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "final_answer",
            "description": ("End the Turn. answer_type: 'result' — a query already "
                            "executed successfully this Turn; 'clarification' — the "
                            "question is ambiguous, ask ONE concrete follow-up, "
                            "never guess; 'refusal' — out of scope or personal "
                            "data."),
            "parameters": {
                "type": "object",
                "properties": {
                    "answer_type": {"type": "string",
                                    "enum": ["result", "clarification", "refusal"]},
                    "message": {"type": "string",
                                "description": "The user-facing message (Thai)"},
                    "analysis": {
                        "type": "object",
                        "description": ("For a multi-query result: synthesise the "
                                        "findings and state the data's limits. "
                                        "Every number must come from this "
                                        "Turn's rows."),
                        "properties": {
                            "headline": {"type": "string",
                                         "description": "One sentence answer"},
                            "findings": {"type": "array", "items": {"type": "string"},
                                         "description": "2-5 supported findings"},
                            "caveats": {"type": "array", "items": {"type": "string"},
                                        "description": ("What the ran queries cannot "
                                                        "show")},
                        },
                    },
                    "executed_question": {"type": "string",
                                          "description": ("For result answers: the "
                                                          "self-contained question the "
                                                          "executed SQL answers")},
                },
                "required": ["answer_type", "message"],
            },
        },
    },
]


class _AgentSession:
    """Mutable per-Turn state threaded through the tool implementations."""

    def __init__(self, engine_obj, db_engine, dialect, bundle, max_limit, question):
        self.engine_obj = engine_obj
        self.db_engine = db_engine
        self.dialect = dialect
        self.bundle = bundle
        self.max_limit = max_limit
        self.question = question
        self.executed_sql: Optional[str] = None
        self.executed_rows: Optional[List[dict]] = None
        self.executed_df: Optional[pd.DataFrame] = None
        self.executed_truncated: bool = False
        self.schema_queries: list = []
        self.seen_sql: dict = {}          # normalized SQL -> tool output (ticket #35)
        self.empty_seen: bool = False     # a query executed OK with 0 rows
        self.probes_after_empty: int = 0
        self.turn_rows: list = []         # rows of every successful run_sql (grounding, ticket #36)
        self.grounding_repairs: int = 0
        self.required_columns: Optional[List[str]] = None
        self.shape_repairs: int = 0
        self.breakdown_repaired: bool = False
        self.table_notes: dict = load_table_notes(settings.DOMAIN_PROFILE)
        self.plan_steps: List[str] = []
        self.plan_accepted: bool = False
        self.plan_refunded: bool = False
        self.analysis_repairs: int = 0
        self.analysis_required_repairs: int = 0

    # --- tool: get_schema -----------------------------------------------------
    async def tool_get_schema(self, table_name: str) -> str:
        self.schema_queries.append(table_name)
        wanted = (table_name or "").strip().lower()
        tables = self.bundle.raw_tables or {}
        for name, cols in tables.items():
            if name.lower() == wanted:
                return f"Table {name}:\n{cols}"
        # fuzzy help: list what does exist (capped)
        sample = ", ".join(sorted(tables.keys())[:40])
        return (f"Table '{table_name}' not found. Available tables "
                f"(first 40): {sample}")

    # --- tool: describe_table (ADR 0010 / ticket #37) ---------------------------
    def _resolve_table(self, table_name: str) -> Optional[str]:
        wanted = (table_name or "").strip().lower()
        for name in (self.bundle.raw_tables or {}):
            if name.lower() == wanted:
                return name
        return None

    async def tool_describe_table(self, table_name: str) -> str:
        name = self._resolve_table(table_name)
        if name is None:
            sample = ", ".join(sorted((self.bundle.raw_tables or {}).keys())[:40])
            return (f"Table '{table_name}' not found. Available tables "
                    f"(first 40): {sample}")
        return format_table_notes(name, self.table_notes, self.bundle.raw_tables.get(name))

    # --- tool: sample_values (ADR 0010 / ticket #37) ------------------------------
    async def tool_sample_values(self, table_name: str, column_name: str) -> str:
        name = self._resolve_table(table_name)
        if name is None:
            return f"Table '{table_name}' not found or not available."
        if not is_identifier(name) or not is_identifier(column_name or ""):
            return "REFUSED: table and column must be plain identifiers."
        if column_blocked(column_name, self.table_notes):
            return (f"REFUSED: column '{column_name}' looks like personal data or a "
                    f"credential — its values cannot be sampled. Aggregate instead.")
        sql = (f'SELECT DISTINCT "{column_name}" FROM "{name}" '
               f'WHERE "{column_name}" IS NOT NULL ORDER BY 1 LIMIT {SAMPLE_LIMIT + 1}')
        try:
            safe = validate_and_sanitize_sql(
                sql, dialect=self.dialect, max_limit=SAMPLE_LIMIT + 1,
                allowed_tables=self.bundle.all_tables)
            df = await asyncio.to_thread(run_select, self.db_engine, safe.sql, SAMPLE_LIMIT + 1)
        except SQLSafetyError as e:
            return f"{_SAFETY_REJECTION_PREFIX}: {e}"
        except Exception as e:
            return f"EXECUTION_ERROR: {str(e)}"
        # NOTE: deliberately does not touch executed_sql/rows — sampling a column
        # must never satisfy the "a result needs an executed query" gate.
        vals = [str(v)[:MAX_VALUE_CHARS] for v in df.iloc[:, 0].tolist()]
        return json.dumps({"table": name, "column": column_name,
                           "values": vals[:SAMPLE_LIMIT],
                           "more_values_exist": len(vals) > SAMPLE_LIMIT},
                          ensure_ascii=False, default=str)

    # --- tool: plan (ADR 0010 / ticket #38) -----------------------------------
    async def tool_plan(self, steps) -> str:
        """Record this Turn's plan. Once per Turn; a second call is refused."""
        if self.plan_accepted:
            return ("PLAN_ALREADY_SET: this Turn already has a plan. Do not plan "
                    "again — run the next query in it, or call final_answer.")
        if isinstance(steps, str):
            steps = [steps]
        if not isinstance(steps, list):
            return "ERROR: plan(steps) takes a list of short step strings."
        cleaned = [" ".join(str(s).split()) for s in steps
                   if s is not None and str(s).strip()]
        if not cleaned:
            return "ERROR: plan(steps) needs at least one non-empty step."
        self.plan_steps = cleaned[:MAX_PLAN_STEPS]
        self.plan_accepted = True
        return json.dumps(
            {"ok": True, "plan": self.plan_steps,
             "note": ("Plan recorded. Run the queries in it, then call "
                      "final_answer with analysis.")},
            ensure_ascii=False)

    # --- tool: run_sql --------------------------------------------------------
    async def tool_run_sql(self, sql: str) -> str:
        key = _normalize_sql(sql)
        if key in self.seen_sql:
            # Same statement already ran this Turn: never hit the datasource twice.
            return (f"{_DUPLICATE_PREFIX}: this exact query already ran this Turn; "
                    f"its result was: {self.seen_sql[key]} — do not repeat it. "
                    f"Answer with final_answer, or change the approach.")
        if self.empty_seen and self.probes_after_empty >= MAX_PROBES_AFTER_EMPTY:
            return (f"{_EXPLORATION_PREFIX}: an earlier query returned 0 rows and "
                    f"you have already used {MAX_PROBES_AFTER_EMPTY} follow-up "
                    f"queries. Stop probing: call final_answer(result) now and "
                    f"state plainly what the data shows (including that no matching "
                    f"rows exist).")
        if self.empty_seen:
            self.probes_after_empty += 1
        try:
            safe = validate_and_sanitize_sql(
                sql, dialect=self.dialect, max_limit=self.max_limit,
                allowed_tables=self.bundle.all_tables,
                **pii_guard(self.table_notes, self.bundle.raw_tables))
        except PIIBlockedError as e:
            return f"{_SAFETY_REJECTION_PREFIX}: PII_BLOCKED — {e} {_PII_STEER}"
        except SQLSafetyError as e:
            # ADR 0006: the gate lives inside the tool; the model reads the
            # rejection and can correct itself, but nothing ever executes.
            return f"{_SAFETY_REJECTION_PREFIX}: {e}"
        try:
            df = await asyncio.to_thread(run_select, self.db_engine, safe.sql, self.max_limit)
        except Exception as e:
            err = f"EXECUTION_ERROR: {str(e)}"
            self.seen_sql[key] = err
            return err
        self.executed_sql = safe.sql
        self.executed_df = df
        self.executed_rows = df.to_dict(orient="records")
        self.turn_rows.append(self.executed_rows)
        self.executed_truncated = len(df) >= self.max_limit
        preview = df.head(20).to_dict(orient="records")
        payload = {"row_count": len(df), "truncated": self.executed_truncated,
                   "rows_preview": preview}
        if len(df) == 0:
            self.empty_seen = True
            payload["note"] = (
                "0 rows. An empty result is a valid answer when the join and "
                "filter are correct — call final_answer(result) and say that no "
                f"matching data exists. At most {MAX_PROBES_AFTER_EMPTY} more "
                "exploratory queries are allowed.")
        out = json.dumps(payload, ensure_ascii=False, default=str)
        self.seen_sql[key] = out
        return out

    # --- grounding (ADR 0010 / ticket #36) ------------------------------------
    def _user_text(self, history) -> str:
        parts = [self.question] + [t.get("question", "") for t in (history or [])]
        return " ".join(parts)

    def check_followup_shape(self) -> Optional[str]:
        """Repair instruction when a narrowing follow-up did not keep the previous
        Turn's output columns; None when fine (or after MAX_SHAPE_REPAIRS)."""
        need = self.required_columns
        if not need or self.executed_df is None or self.shape_repairs >= MAX_SHAPE_REPAIRS:
            return None
        have = {str(c).lower() for c in self.executed_df.columns}
        missing = [c for c in need if c.lower() not in have]
        if not missing:
            return None
        self.shape_repairs += 1
        return ("ERROR: this question only narrows the previous Turn, so the result "
                "must keep that Turn's output columns "
                f"[{', '.join(need)}] but yours lacks [{', '.join(missing)}]. Re-run "
                "the PREVIOUS Turn's query (shown in the history) with only the new "
                "filter added — same tables, same grouping, same columns — then call "
                "final_answer again.")

    def check_breakdown_shape(self) -> Optional[str]:
        """Repair instruction when a breakdown question is about to be answered
        with one all-numeric row; None when fine or already sent back once."""
        df = self.executed_df
        if (self.breakdown_repaired or df is None or len(df) != 1
                or not _BREAKDOWN_QUESTION_RE.search(self.question or "")):
            return None
        if _GROUP_BY_RE.search(self.executed_sql or ""):
            return None  # it did group: one row means the data has one group
        if not all(pd.api.types.is_numeric_dtype(df[c]) for c in df.columns):
            return None  # a labelled row is a real one-group answer
        self.breakdown_repaired = True
        return ("ERROR: the question asks for a breakdown (one row per group), but "
                "the last query returned one ungrouped row of numbers: "
                "that looks like an exploration probe, not the answer. Run the "
                "breakdown query itself (GROUP BY the asked dimension, with its Thai "
                "label first), then call final_answer again. If the data really has "
                "a single group, call final_answer again unchanged.")

    def _shown_rows(self) -> list:
        """The rows the Consumer will display = the last executed query. The
        message must describe what is on screen, not an earlier probe of the
        same Turn (the Oct 2026 text/table mismatch)."""
        return [self.executed_rows] if self.executed_rows is not None else []

    def ground_message(self, message: str, history) -> Optional[str]:
        """None when the message is grounded in what the user will SEE (the last
        query). Otherwise the repair instruction; callers allow two repairs."""
        user_text = self._user_text(history)
        bad = ungrounded_numbers(message, self._shown_rows(), user_text)
        if not bad:
            return None
        shown = ", ".join(f"{b:g}" for b in sorted(set(bad))[:6])
        if not ungrounded_numbers(message, self.turn_rows, user_text):
            return ("ERROR: your message describes the result of an EARLIER query "
                    f"(figures {shown}), but the table shown to the user is the LAST "
                    "query's rows. Run the query your message is about as your last "
                    "run_sql (it will be answered instantly if it already ran), or "
                    "rewrite the message to describe the last result. Then call "
                    "final_answer again.")
        return (f"ERROR: the message states numbers that are not in the result rows "
                f"shown to the user: {shown}. State only figures those rows show; do "
                f"not quote or compare with figures from earlier Turns. Call "
                f"final_answer again.")

    def grounded_fallback(self, message: str, history) -> str:
        kept = drop_ungrounded_sentences(message, self._shown_rows(), self._user_text(history))
        return kept or fallback_message(len(self.executed_rows or []))

    # --- analysis grounding (ADR 0010 / ticket #38) ---------------------------
    def _analysis_strings(self, analysis: dict) -> List[str]:
        parts = [analysis.get("headline") or ""]
        parts += analysis.get("findings") or []
        parts += analysis.get("caveats") or []
        return [p for p in parts if p]

    def ground_analysis(self, analysis: dict, history) -> Optional[str]:
        """None when every number in the analysis is grounded in this Turn.

        An analysis may quote ANY query of the Turn — that is the point of a
        multi-query answer — so it is checked against all of them, not only the
        rows the Consumer displays (ticket #36's rule still applies to each
        finding; its shown-rows scope does not, because the synthesis is the
        output here).
        """
        user_text = self._user_text(history)
        bad: List[float] = []
        for text in self._analysis_strings(analysis):
            bad.extend(ungrounded_numbers(text, self.turn_rows, user_text))
        if not bad:
            return None
        shown = ", ".join(f"{b:g}" for b in sorted(set(bad))[:6])
        return (f"ERROR: the analysis states numbers that no query in this Turn "
                f"returned: {shown}. A finding may only use figures from this "
                f"Turn's results (or the user's own words); a comparison must be "
                f"supported by the queries you actually ran. Rewrite the analysis "
                f"or run the missing query, then call final_answer again.")

    def cleaned_analysis(self, analysis: dict, history) -> Optional[dict]:
        """Deterministic last resort: drop every ungrounded sentence; None when
        nothing grounded survives."""
        user_text = self._user_text(history)

        def _keep(text: str) -> str:
            return drop_ungrounded_sentences(text, self.turn_rows, user_text)

        headline = _keep(analysis.get("headline") or "") or None
        findings = [t for t in (_keep(f) for f in analysis.get("findings") or []) if t]
        caveats = [t for t in (_keep(c) for c in analysis.get("caveats") or []) if t]
        if not (headline or findings or caveats):
            return None
        return {"headline": headline, "findings": findings, "caveats": caveats}

    # --- tool: final_answer ---------------------------------------------------
    async def tool_final_answer(self, answer_type: str, message: str = "") -> str:
        if answer_type not in ANSWER_TYPES:
            return (f"ERROR: answer_type must be one of {ANSWER_TYPES}; "
                    f"call final_answer again.")
        if answer_type == "result":
            if not self.executed_sql:
                # refusal-first discipline, enforced mechanically: a Result
                # cannot be claimed for a query that never ran this Turn.
                return ("ERROR: no successful run_sql this Turn yet. Run the "
                        "query with run_sql first, or answer with "
                        "clarification/refusal instead.")
            return "OK"
        if answer_type in ("clarification", "refusal") and not (message or "").strip():
            return (f"ERROR: a {answer_type} needs a message for the user; "
                    f"call final_answer again.")
        return "OK"


def _hints_block() -> str:
    """The active Domain profile's hints, verbatim (ADR 0014).

    Read per Turn rather than cached at import so a profile switch in demo mode
    (ADR 0013) changes the prompt on the next question. No hints means the
    literal "(none)", never an unfilled placeholder.
    """
    return load_hints(settings.DOMAIN_PROFILE).strip() or "(none)"


def _schema_summary(bundle) -> str:
    tables = bundle.raw_tables or {}
    lines = [f"- {name}: {cols}" for name, cols in list(tables.items())[:60]]
    return "\n".join(lines)


async def run_agent_turn(
    engine_obj,
    question: str,
    db_engine,
    dialect: str,
    history: Optional[list] = None,
    max_limit: Optional[int] = None,
    preferred_chart_type: Optional[str] = None,
    on_event: Optional[Callable[[dict], None]] = None,
) -> AgentTurnResult:
    """Run one conversational Turn with the LLM as the controller.

    engine_obj is the NLPEngine (or a test double) providing ``_llm``,
    ``_prepare_context(**kw)`` and ``_viz_service``.

    on_event (optional, grilling agreement on perceived latency): receives
    Progress event dicts as the loop hits milestones — turn_started, sql_planned
    (the SQL exists the moment the model wrote it), sql_ok (row count),
    sql_failed, tool (get_schema/final_answer), turn_done. Events say nothing
    the final envelope would not; they are not part of the Session and are
    never replayed into history. Exceptions from the observer are swallowed —
    a broken listener must never break the Turn. None = exact legacy behaviour.
    """
    started = time.monotonic()
    prep_started = time.monotonic()
    seq = 0

    def emit(event: str, **fields) -> None:
        nonlocal seq
        if on_event is None:
            return
        seq += 1
        payload = {"event": event, "seq": seq,
                   "elapsed_ms": int((time.monotonic() - started) * 1000),
                   **fields}
        try:
            on_event(payload)
        except Exception:
            logger.warning("Progress-event observer raised; ignored", exc_info=True)

    if max_limit is None:
        max_limit = settings.MAX_SQL_LIMIT

    bundle = await engine_obj._prepare_context(
        question=question, engine=db_engine, dialect=dialect, agent_mode=True)
    prep_ms = int((time.monotonic() - prep_started) * 1000)
    session = _AgentSession(engine_obj, db_engine, dialect, bundle, max_limit,
                            question)
    session.required_columns = previous_turn_columns(question, history)

    system = AGENT_SYSTEM_PROMPT.format(
        dialect=dialect,
        history_block=_history_block(history),
        question=question,
        examples_block=bundle.sql_examples_text or "(none)",
        schema_summary=_schema_summary(bundle),
        hints_block=_hints_block(),
        max_limit=max_limit,
    )
    # Providers disagree on whether a messages array may hold ONLY a system
    # message: OpenAI accepts it, Zhipu rejects it with HTTP 400 code 1214
    # ("The messages parameter is illegal") — found live (Oct 2026) when
    # MODEL_PROVIDER switched to GLM-5.3-Flash and every Turn died at step 1
    # with LLM_FAILED. The question keeps its system-prompt section (prompt
    # stability for the existing provider) AND travels as the user turn, so
    # the array is valid for every OpenAI-compatible provider.
    messages: List[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]
    emit("turn_started", question=question)

    llm = engine_obj._llm
    # The model cannot call tools it never sees: bind the spec once per Turn.
    # (Regression ticket #21: without this a real ChatOpenAI answers in prose
    # until the budget is gone.)
    tool_llm = llm.bind_tools(AGENT_TOOLS)
    steps = 0
    budget = AGENT_STEP_BUDGET
    while steps < budget:
        steps += 1
        try:
            ai_msg = await tool_llm.ainvoke(messages)
        except Exception as e:
            return AgentTurnResult(
                error="LLM_FAILED", error_message=str(e), steps_used=steps,
                prep_ms=prep_ms)

        tool_calls = getattr(ai_msg, "tool_calls", None) or []
        if not tool_calls:
            # Prose without a tool call is a wasted step, not an answer —
            # the loop continues (counts toward the budget).
            messages.append({"role": "assistant", "content": str(getattr(ai_msg, "content", ""))})
            messages.append({"role": "system", "content":
                             "Respond with a tool call (get_schema, describe_table, "
                             "sample_values, plan, run_sql, or final_answer) — not "
                             "with prose."})
            continue

        messages.append({
            "role": "assistant",
            "content": str(getattr(ai_msg, "content", "") or ""),
            "tool_calls": [
                {"name": tc.get("name"), "args": tc.get("args", {}),
                 "id": tc.get("id") or f"call_{i}"}
                for i, tc in enumerate(tool_calls)
            ],
        })

        done: Optional[AgentTurnResult] = None
        tool_outputs = []
        for i, tc in enumerate(tool_calls):
            name = tc.get("name")
            args = tc.get("args") or {}
            call_id = tc.get("id") or f"call_{i}"
            try:
                if name == "get_schema":
                    emit("tool", tool="get_schema")
                    out = await session.tool_get_schema(args.get("table_name", ""))
                elif name == "describe_table":
                    emit("tool", tool="describe_table")
                    out = await session.tool_describe_table(args.get("table_name", ""))
                elif name == "sample_values":
                    emit("tool", tool="sample_values")
                    out = await session.tool_sample_values(
                        args.get("table_name", ""), args.get("column_name", ""))
                elif name == "plan":
                    emit("tool", tool="plan")
                    out = await session.tool_plan(args.get("steps"))
                    if session.plan_accepted and not session.plan_refunded:
                        # ADR 0010 / #38: planning is free — the Turn gets the
                        # step back once, so a 3-query answer still fits.
                        session.plan_refunded = True
                        budget += 1
                elif name == "run_sql":
                    emit("sql_planned", sql=args.get("sql", ""))
                    out = await session.tool_run_sql(args.get("sql", ""))
                    if out.startswith(_SAFETY_REJECTION_PREFIX) or out.startswith(
                            "EXECUTION_ERROR:"):
                        emit("sql_failed")
                    elif out.startswith((_DUPLICATE_PREFIX, _EXPLORATION_PREFIX)):
                        pass  # guard reply, nothing ran — no progress event
                    else:
                        try:
                            emit("sql_ok", row_count=json.loads(out).get("row_count"))
                        except Exception:
                            emit("sql_ok")
                elif name == "final_answer":
                    out = await session.tool_final_answer(
                        args.get("answer_type", ""), args.get("message", ""))
                    if out == "OK" and args.get("answer_type") == "result":
                        shape = session.check_followup_shape() or session.check_breakdown_shape()
                        if shape:
                            out = shape
                    if out == "OK" and args.get("answer_type") == "result":
                        repair = session.ground_message(args.get("message", ""), history)
                        if repair and session.grounding_repairs < 2:
                            session.grounding_repairs += 1
                            out = repair
                        elif repair:
                            args["message"] = session.grounded_fallback(
                                args.get("message", ""), history)
                    analysis = _normalize_analysis(args.get("analysis"))
                    if (out == "OK" and args.get("answer_type") == "result"
                            and analysis is None
                            and _ANALYSIS_QUESTION_RE.search(question or "")
                            and session.analysis_required_repairs < MAX_ANALYSIS_REQUIRED_REPAIRS):
                        # Answered a cause/comparison with no synthesis: ask once
                        # for it; a second attempt is accepted regardless, so a
                        # stubborn model can never kill the Turn.
                        session.analysis_required_repairs += 1
                        out = ("ERROR: this question asks for a cause, a comparison "
                               "or a trend, but the result carries no `analysis`. "
                               "Call final_answer again with `analysis` = "
                               "{headline, findings[], caveats[]}: the comparison "
                               "the rows support and what the data cannot show. "
                               "Keep the message a short paragraph.")
                    if out == "OK" and args.get("answer_type") == "result" and analysis:
                        # Ticket #36 applies to every finding: a synthesis may
                        # quote any query of this Turn, but nothing it did not run.
                        repair = session.ground_analysis(analysis, history)
                        if repair and session.analysis_repairs < MAX_ANALYSIS_REPAIRS:
                            session.analysis_repairs += 1
                            out = repair
                        elif repair:
                            analysis = session.cleaned_analysis(analysis, history)
                    if out == "OK" and args.get("answer_type") == "result":
                        args["analysis"] = analysis
                    else:
                        args.pop("analysis", None)
                    if out == "OK":
                        done = _build_final(session, args, bundle,
                                            preferred_chart_type, steps)
                        done.prep_ms = prep_ms
                else:
                    out = (f"ERROR: unknown tool '{name}'. Available tools: "
                           f"get_schema, describe_table, sample_values, plan, "
                           f"run_sql, final_answer.")
            except Exception as e:
                # A tool crash must be readable by the model, never fatal to the
                # Turn — the loop is exactly the mechanism for recovering.
                logger.warning("Agent tool %s raised: %s", name, e)
                out = f"TOOL_ERROR: {e}"
            tool_outputs.append({
                "role": "tool", "tool_call_id": call_id, "name": name,
                "content": out,
            })

        messages.extend(tool_outputs)
        if done is None and budget > 3 and steps == budget - 2:
            messages.append({"role": "system", "content":
                             "Only 2 steps remain in this Turn. Do not explore "
                             "further: call final_answer now with what the data "
                             "shows (or a clarification if the question cannot "
                             "be answered)."})
        if done is not None:
            emit("turn_done", answer_type=done.answer_type,
                 row_count=done.row_count)
            return done

    emit("turn_done", answer_type="error", error=STEP_BUDGET_EXCEEDED)
    return AgentTurnResult(
        error=STEP_BUDGET_EXCEEDED,
        error_message=(f"Agent exceeded its {budget}-step budget "
                       f"without a final answer."),
        steps_used=steps,
        prep_ms=prep_ms,
    )


def _build_final(session, args, bundle, preferred_chart_type, steps) -> AgentTurnResult:
    """Assemble the Turn result from the session state at final_answer time."""
    answer_type = args.get("answer_type")
    message = (args.get("message") or "").strip() or None
    result = AgentTurnResult(answer_type=answer_type, message=message,
                             steps_used=steps,
                             rag_examples_count=bundle.rag_count,
                             analysis=args.get("analysis"))
    if answer_type == "result":
        result.sql = session.executed_sql
        result.rows = session.executed_rows
        result.row_count = len(session.executed_rows or [])
        result.truncated = session.executed_truncated
        if session.executed_df is not None:
            from core.viz.column_meta import describe_result
            col_dicts, summary_dict = describe_result(
                session.executed_rows, result.truncated)
            result.columns = col_dicts
            result.summary = summary_dict
            result.viz_config = session.engine_obj._viz_service.recommend(
                session.executed_df, session.question, preferred_chart_type)
    return result
