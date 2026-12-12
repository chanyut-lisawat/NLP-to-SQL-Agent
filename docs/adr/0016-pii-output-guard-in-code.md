---
status: accepted
---

# Personal-data columns are kept out of every result in code

## Context

ADR 0002 left PII to the prompt. Its consequence reads: "the prompt instructs the
model not to *select* PII columns, but nothing enforces it". The STS read-only role
hides only password and PIN hashes through column grants. Students' and teachers'
names, phone numbers, citizen IDs, addresses and guardian details stay readable,
so a single query that the model writes, or that a user steers it into writing,
returns them to the Consumer. The refusal rule held 4/4 in evaluation, but that
is a property of one model on one prompt, not a guarantee.

A guard already existed for one tool: `column_blocked()` stops the agent's
`sample_values` from sampling such columns, using a name pattern that each
Domain profile can widen (`_global.blocked_column_pattern` in `table_notes.json`).
`run_sql` and the one-shot pipeline did not use it.

## Decision

1. **`validate_and_sanitize_sql` refuses a query whose result would carry a
   personal-data column** (`PIIBlockedError`, a kind of `SQLSafetyError`), on every
   path that executes model SQL: the agent's `run_sql`, the one-shot pipeline and
   the demo wizard's `run_readonly`. The predicate is `column_blocked()`, the same
   one `sample_values` uses, so one pattern per profile governs everything.
2. **"In the result" means any SELECT list, at any nesting depth.** An inner
   projection is what an outer query reads. Such a column may still filter, join,
   group and order, and it may be counted, because `COUNT` cannot return the
   value. `MIN`, `MAX`, `STRING_AGG` and functions such as `CONCAT` or `LEFT` are
   refused, as are `SUM` and `AVG` (over a one-row group they return the value).
3. **`SELECT *` and `t.*` are refused over a table that has a blocked column**,
   using the column list the engine has already cached. The message asks for
   explicit columns.
4. **The agent is told how to go on.** The rejection reads `SAFETY_REJECTED:
   PII_BLOCKED — …` and tells the model to answer with a Refusal when the
   question asks for personal data. Otherwise it should rewrite the query with the
   id or a `COUNT`.
5. **The one-shot path fails without retrying.** It has no Refusal answer type, and
   a self-correction prompt would only push the model to answer the same request
   another way. The envelope reports `EXEC_FAILED`, which ADR 0003 already defines
   for a safety-validator rejection, so the contract does not change.

## Consequences

- Asking for a list of named people (for example "รายชื่อนักเรียนเสี่ยง") always gets
  a Refusal, or an error on the one-shot path. Grouping by a person now yields
  their id instead of their name. This is deliberate: people's names are not
  Entity labels (ADR 0009).
- The guard matches on column names. A personal-data column whose name does not
  match the pattern is not caught. Widen `_global.blocked_column_pattern` in the
  profile when the schema has one. Column grants on the role are still the
  stronger control, where the database owner can apply them.
- The guard is conservative. An expression that only tests a blocked column inside
  the SELECT list (`CASE WHEN phone IS NULL …`) is refused. The model can move the
  test to `WHERE` or wrap it in `COUNT`.
- Everything else ADR 0002 left out stays out: row-level scope, capability gating,
  small-group suppression, and sending column names and question text to the LLM
  provider.
- All 102 gold and example SQL statements in the STS benchmark and Example set
  pass the guard unchanged.
