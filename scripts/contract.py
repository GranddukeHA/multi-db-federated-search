#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
contract.py — read the case's output contract and keep result.json honest.

Subcommands:
  inspect   Print case_id, research-question candidates, output_contract spec,
            required field names, and material hints found in case.json.
  scaffold  Write /app/output/result.json skeleton: case_id + every contract
            field set to null + status.state="partial" + a fill guide mapping
            each field to the evidence file that should supply it.
  validate  Check result.json: parses, case_id matches, every contract field
            present, no null left without an explicit unavailable reason.

The contract in /input/case.json is authoritative. This script never invents
field values; it only extracts names and checks coverage.
"""

import argparse
import json
import re
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig")), None
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


def find_case_id(case):
    for key in ("case_id", "caseId", "id"):
        v = case.get(key)
        if isinstance(v, (str, int)) and str(v).strip():
            return str(v)
    # nested fallback (depth-limited)
    def search(node, depth=0):
        if depth > 3 or not isinstance(node, dict):
            return None
        for key in ("case_id", "caseId"):
            v = node.get(key)
            if isinstance(v, (str, int)) and str(v).strip():
                return str(v)
        for v in node.values():
            if isinstance(v, dict):
                r = search(v, depth + 1)
                if r:
                    return r
        return None
    return search(case)


def _find_contract_node(case):
    keys = ("output_contract", "outputContract", "outputs", "expected_outputs", "output_schema")
    for key in keys:
        if key in case:
            return case[key]
    def search(node, depth=0):
        if depth > 3 or not isinstance(node, dict):
            return None
        for key in keys:
            if key in node:
                return node[key]
        for v in node.values():
            if isinstance(v, dict):
                r = search(v, depth + 1)
                if r is not None:
                    return r
        return None
    return search(case)


def extract_contract(case):
    """Return (contract_spec, field_names). Handles dict / list / nested shapes."""
    spec = _find_contract_node(case) if isinstance(case, dict) else None
    if spec is None:
        return None, []
    names = []

    def walk(node, prefix=""):
        if isinstance(node, dict):
            if "fields" in node and isinstance(node["fields"], (dict, list)):
                walk(node["fields"], prefix)
                return
            if "properties" in node and isinstance(node["properties"], dict):
                walk(node["properties"], prefix)
                return
            for k, v in node.items():
                if k in ("description", "type", "required", "note", "semantics", "format", "items", "example"):
                    continue
                names.append(prefix + k)
                if isinstance(v, dict) and ("properties" in v or "fields" in v):
                    walk(v, prefix + k + ".")
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, str):
                    names.append(prefix + item)
                elif isinstance(item, dict):
                    n = item.get("name") or item.get("field") or item.get("key")
                    if isinstance(n, str):
                        names.append(prefix + n)
    walk(spec)
    # dedupe, keep order
    seen, out = set(), []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return spec, out


QUESTION_KEYS = ("research_question", "question", "task", "goal", "objective", "topic", "query", "description", "problem")


def find_question(case):
    out = {}
    for k in QUESTION_KEYS:
        v = case.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:2000]
        elif isinstance(v, dict):
            for kk, vv in v.items():
                if isinstance(vv, str) and vv.strip():
                    out[k + "." + kk] = vv.strip()[:2000]
    return out


FILL_HINTS = [
    (r"record|candidate|result|paper|work|document|literature|item", "federation/merged.json (works[]) + federation/screened.json (ranked included)"),
    (r"dedup|duplicate|cluster|identity|merge", "federation/clusters.json + federation/merged.json (dedup_edges, conflicts)"),
    (r"coverage|missing|gap|omit|遗漏", "federation/coverage.json + federation/status.json (gaps)"),
    (r"quer|search|retriev|检索", "federation/queries.json"),
    (r"evidence|provenance|source|trace|证据|来源", "federation/merged.json (sources, field_provenance) + federation/queries.json"),
    (r"refer|cit|引文|引用", "federation/references.json"),
    (r"screen|rank|filter|relevance|排序|筛选", "federation/screened.json + federation/decisions.jsonl"),
    (r"status|state|uncertain|limit|状态", "federation/status.json"),
    (r"change|diff|increment|iterat|增量|迭代", "federation/changelog.json"),
]


def hint_for(field):
    fl = field.lower()
    for pat, hint in FILL_HINTS:
        if re.search(pat, fl):
            return hint
    return "derive from federation/* evidence; if not computable from materials, set null and record reason in status.unavailable_fields"


def cmd_inspect(args):
    case, err = load_json(args.case)
    if case is None:
        print(json.dumps({"error": "cannot read case.json: %s" % err}))
        sys.exit(2)
    spec, names = extract_contract(case)
    out = {"case_id": find_case_id(case),
           "top_level_keys": sorted(case.keys()) if isinstance(case, dict) else None,
           "question_candidates": find_question(case) if isinstance(case, dict) else {},
           "output_contract": spec,
           "required_fields": names,
           "materials_hint": {k: case.get(k) for k in ("materials", "inputs", "files", "resources", "sources", "databases", "constraints", "budget") if isinstance(case, dict) and k in case}}
    print(json.dumps(out, ensure_ascii=False, indent=1)[:8000])


def cmd_scaffold(args):
    case, err = load_json(args.case)
    if case is None:
        print(json.dumps({"error": "cannot read case.json: %s" % err}))
        sys.exit(2)
    spec, names = extract_contract(case)
    cid = find_case_id(case)
    result = {"case_id": cid,
              "status": {"state": "partial",
                         "note": "skeleton written early; fields are filled from computed evidence, never fabricated",
                         "completed": [], "unfinished": ["all contract fields pending"],
                         "unavailable_fields": {}, "uncertainty": []}}
    guide = {}
    for n in names:
        result[n] = None
        guide[n] = hint_for(n)
    result["_fill_guide"] = guide
    result["_contract_spec"] = spec
    outp = Path(args.out)
    outp.parent.mkdir(parents=True, exist_ok=True)
    if outp.exists() and not args.force:
        print(json.dumps({"error": "result.json exists; use --force to overwrite (scaffold is a skeleton)", "path": str(outp)}))
        sys.exit(2)
    outp.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({"scaffold": str(outp), "case_id": cid, "contract_fields": names}, ensure_ascii=False))


def cmd_validate(args):
    case, err = load_json(args.case)
    result, err2 = load_json(args.result)
    problems = []
    if case is None:
        problems.append("case.json unreadable: %s" % err)
    if result is None:
        problems.append("result.json unreadable: %s" % err2)
        print(json.dumps({"pass": False, "problems": problems}, ensure_ascii=False))
        sys.exit(1)
    spec, names = extract_contract(case) if case else (None, [])
    cid = find_case_id(case) if case else None
    if cid and str(result.get("case_id")) != cid:
        problems.append("case_id mismatch: result=%r case=%r" % (result.get("case_id"), cid))
    if not cid:
        problems.append("case_id not found in case.json; result.case_id=%r (verify manually)" % result.get("case_id"))
    missing = [n for n in names if n not in result]
    if missing:
        problems.append("contract fields missing from result.json: %s" % missing)
    status = result.get("status") or {}
    unavailable = status.get("unavailable_fields") or {}
    nulls = [n for n in names if n in result and result[n] is None]
    unexplained = [n for n in nulls if n not in unavailable]
    if unexplained:
        problems.append("null contract fields without reason in status.unavailable_fields: %s" % unexplained)
    if not names:
        problems.append("WARNING: no output_contract fields extracted; verify case.json contract shape manually (inspect)")
    if "_fill_guide" in result or "_contract_spec" in result:
        problems.append("scaffold helper keys (_fill_guide/_contract_spec) must be removed from final result.json")
    ok = not any(not p.startswith("WARNING") for p in problems)
    print(json.dumps({"pass": ok, "contract_fields": len(names), "null_with_reason": len(nulls) - len(unexplained),
                      "problems": problems}, ensure_ascii=False, indent=1))
    sys.exit(0 if ok else 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("inspect"); p.add_argument("--case", required=True); p.set_defaults(fn=cmd_inspect)
    p = sub.add_parser("scaffold"); p.add_argument("--case", required=True); p.add_argument("--out", required=True); p.add_argument("--force", action="store_true"); p.set_defaults(fn=cmd_scaffold)
    p = sub.add_parser("validate"); p.add_argument("--case", required=True); p.add_argument("--result", required=True); p.set_defaults(fn=cmd_validate)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()