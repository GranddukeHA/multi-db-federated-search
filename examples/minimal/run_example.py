#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_example.py — reproducible runner for the MINIMAL INVOCATION EXAMPLE (示例).

This script demonstrates the full skill invocation flow on the synthetic demo
case in input/ (case_id: demo-minimal-001). It is NOT a formal case answer:
the demo case, the screening decisions, and the produced result.json are all
illustrative examples, labeled as such.

Usage:
  python run_example.py --work <work-dir> [--out <result.json>]

Steps performed (same flow the agent follows per SKILL.md):
  1. federate.py run        (inventory -> normalize -> queries -> dedup -> merge
                             -> coverage -> references -> status)
  2. federate.py screen-sheet; write decisions.jsonl (example decisions);
     federate.py screen-apply
  3. contract.py scaffold   (early honest skeleton)
  4. assemble result.json from computed evidence (demo contract mapping)
  5. contract.py validate + selfcheck.py
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent.parent
INPUT = HERE / "input"
CASE = INPUT / "case.json"


def run(script, *args):
    cmd = [sys.executable, str(SKILL / "scripts" / script), *args]
    print("+", " ".join(cmd), flush=True)
    import os
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=env)
    sys.stdout.write(r.stdout or "")
    if r.returncode != 0:
        sys.stderr.write(r.stderr or "")
        raise SystemExit("step failed: %s (exit %d)" % (script, r.returncode))
    return r.stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", default=str(HERE / "example_output" / "result.json"))
    args = ap.parse_args()
    work = Path(args.work)
    st = work / "federation"

    run("federate.py", "run", "--input", str(INPUT), "--work", str(work), "--case", str(CASE))
    run("federate.py", "screen-sheet", "--work", str(work))

    # Example screening decisions (agent judgments on the demo question).
    example = json.loads((HERE / "decisions_example.json").read_text(encoding="utf-8"))
    with (st / "decisions.jsonl").open("w", encoding="utf-8") as fh:
        for d in example["decisions"]:
            fh.write(json.dumps(d, ensure_ascii=False) + "\n")
    run("federate.py", "screen-apply", "--work", str(work))

    run("contract.py", "scaffold", "--case", str(CASE), "--out", str(work / "result_skeleton.json"), "--force")

    # Assemble the demo result from computed evidence (demo-specific mapping).
    merged = json.loads((st / "merged.json").read_text(encoding="utf-8"))
    clusters = json.loads((st / "clusters.json").read_text(encoding="utf-8"))
    coverage = json.loads((st / "coverage.json").read_text(encoding="utf-8"))
    queries = json.loads((st / "queries.json").read_text(encoding="utf-8"))
    inventory = json.loads((st / "inventory.json").read_text(encoding="utf-8"))
    status = json.loads((st / "status.json").read_text(encoding="utf-8"))
    screened = json.loads((st / "screened.json").read_text(encoding="utf-8"))
    references = json.loads((st / "references.json").read_text(encoding="utf-8"))

    result = {
        "case_id": "demo-minimal-001",
        "example_notice": "EXAMPLE OUTPUT (示意输出) for the minimal invocation example; not a formal platform case result.",
        "merged_records": merged["works"],
        "dedup_report": {
            "clusters": clusters["clusters"],
            "arbitration": clusters["arbitration"],
            "conflicts": merged["conflicts"],
            "stats": clusters["stats"],
            "rule_version": merged["rule_version"],
        },
        "coverage_report": coverage,
        "evidence": {
            "queries": queries["queries"],
            "raw_files": [{"path": f["path"], "sha256": f["sha256"], "source": f["source"],
                           "records": f["records_estimate"]} for f in inventory["files"]
                          if f["role"] == "source_response"],
            "provenance_chain": "source -> query_id -> raw file + JSON pointer -> normalized rec_id -> cluster edge (dedup evidence) -> merged work (field_provenance per field)",
            "reference_graph": {"stats": references["stats"],
                                "matched_edges": [e for e in references["edges"] if e["matched_work_id"]],
                                "note": references["note"]},
            "screening": {"ranking_rule": screened["ranking_rule"],
                          "included": screened["included"],
                          "excluded": screened["excluded"],
                          "decisions_file": "decisions.jsonl (example decisions in decisions_example.json)"},
        },
        "status": {
            "state": status["overall"],
            "completed": status["completed"] + ["screen"],
            "unfinished": ["arxiv source coverage: declared in case.sources but no arxiv materials provided (no live retrieval permitted)"],
            "gaps": status["gaps"],
            "unavailable_fields": {},
            "uncertainty": status["uncertainty"] + [
                "Publisher-shape record is an interface fixture constructed from real Crossref metadata (labeled in the file); adapter detection is heuristic.",
                "Screening decisions are example agent judgments, not ground truth.",
            ],
            "screening_stats": screened["stats"],
        },
    }
    outp = Path(args.out)
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("wrote", outp)

    run("contract.py", "validate", "--case", str(CASE), "--result", str(outp))
    run("selfcheck.py", "--work", str(work), "--case", str(CASE), "--result", str(outp), "--input", str(INPUT))
    print("EXAMPLE RUN COMPLETE (pass). Output is illustrative, labeled as example.")


if __name__ == "__main__":
    main()