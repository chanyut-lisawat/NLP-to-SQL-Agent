"""Re-score saved STS eval runs under the current scorer and benchmark, without an LLM.

Each SQL question's saved pred_sql and its current gold SQL are executed again
(read-only) and passed through eval/scoring.py. Use it after a scorer or gold
change so old runs stay comparable with new ones. Answer-type questions keep
their saved verdict.

    python eval/rescore_sts.py eval/sts/run.json [more.json ...]     # writes run.rescored.json

Needs DATABASE_URL to the STS datasource. The result is only as current as the
database: rows that changed since the original run change the gold result too.
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dotenv import load_dotenv

from core.data.database import create_readonly_engine, run_select
from eval.scoring import score_sql_row, summarize

ROW_CAP = 100_000  # far above any gold result; the safety LIMIT is not applied here


def rescore(path, db, questions):
    report = json.load(open(path, encoding="utf-8"))
    gold_by_id = {q["id"]: q.get("gold_sql") for q in questions}
    for rec in report["results"]:
        if rec.get("expected_type") or not rec.get("executable") or not rec.get("pred_sql"):
            continue  # answer-type verdicts and runs that never produced rows stay as saved
        gold_df = run_select(db, gold_by_id[rec["id"]], ROW_CAP)
        pred_df = run_select(db, rec["pred_sql"], ROW_CAP)
        score_sql_row(rec, gold_df, pred_df, retry=rec.get("retry_count", 0))
    report.update(summarize(report["results"], questions))
    report["rescored"] = True
    out = path.removesuffix(".json") + ".rescored.json"
    json.dump(report, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    return out, report


def main():
    load_dotenv(os.path.join(ROOT, ".env"), override=False)
    db = create_readonly_engine(os.environ["DATABASE_URL"], timeout_seconds=60)
    questions = json.load(open(os.path.join(ROOT, "eval/benchmark_sts.json"), encoding="utf-8"))["questions"]
    for path in sys.argv[1:]:
        before = json.load(open(path, encoding="utf-8"))["overall"]
        out, report = rescore(path, db, questions)
        after = report["overall"]
        print(f"{os.path.basename(path)}: strict {before['execution_accuracy']:.3f} -> "
              f"{after['execution_accuracy']:.3f}, relaxed {before['execution_accuracy_relaxed']:.3f} -> "
              f"{after['execution_accuracy_relaxed']:.3f}  ({out})")


if __name__ == "__main__":
    main()
