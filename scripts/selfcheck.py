#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
selfcheck.py — quality gate before submission of a case result.

Checks (all computed from actual files, nothing assumed):
  1. result.json parses; case_id matches case.json; every output_contract
     field present; nulls only with explicit reasons (delegates to contract.py).
  2. Identity: no two merged works share a normalized DOI unless an
     identifier_conflict arbitration entry explains the split.
  3. Provenance: every work has >=1 source; every source file exists in the
     input materials and its JSON pointer resolves; field_provenance pointers
     resolve; content_hash recomputes correctly (determinism evidence).
  4. Conflicts: every conflict has resolved_value + rule.
  5. Arbitration: every entry resolved or reported unresolved in status.
  6. Screening (if run): every decision has a reason; uncovered works reported.
  7. Honesty: status.overall consistent with gaps; no empty result without an
     explicit empty-result explanation.

Exit 0 = pass, 1 = fail. Report written to <work>/federation/selfcheck_report.json.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))
import contract  # noqa: E402
from federate import load_json, pointer_resolve, norm_doi, sha1_12, read_jsonl  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work", required=True)
    ap.add_argument("--case", required=True)
    ap.add_argument("--result", required=True)
    ap.add_argument("--input", help="input root override (default: from inventory.json)")
    args = ap.parse_args()

    st = Path(args.work) / "federation"
    problems, warnings, checks = [], [], {}

    # 1. contract coverage via contract.py validate logic (in-process)
    case, err = load_json(args.case)
    result, err2 = load_json(args.result)
    if case is None:
        problems.append("case.json unreadable: %s" % err)
    if result is None:
        problems.append("result.json unreadable: %s" % err2)
    if case is not None and result is not None:
        spec, names = contract.extract_contract(case)
        cid = contract.find_case_id(case)
        if cid and str(result.get("case_id")) != cid:
            problems.append("case_id mismatch")
        missing = [n for n in names if n not in result]
        if missing:
            problems.append("contract fields missing: %s" % missing)
        status = result.get("status") or {}
        unavailable = status.get("unavailable_fields") or {}
        unexplained = [n for n in names if n in result and result[n] is None and n not in unavailable]
        if unexplained:
            problems.append("null fields without reason: %s" % unexplained)
        if "_fill_guide" in result or "_contract_spec" in result:
            problems.append("scaffold helper keys still present in result.json")
        checks["contract_fields"] = len(names)

    merged, _ = load_json(st / "merged.json")
    inv, _ = load_json(st / "inventory.json")
    if merged is None:
        problems.append("merged.json missing; pipeline did not run")
        merged = {"works": [], "conflicts": [], "arbitration_unresolved": []}
    input_root = Path(args.input) if args.input else (Path(inv["input_root"]) if inv else None)
    if input_root is None:
        problems.append("input root unknown; run inventory first")

    works = merged.get("works", [])
    checks["works"] = len(works)

    # 2. identity uniqueness
    doi_owner = {}
    work_recs = {w["work_id"]: {s["rec_id"] for s in w.get("sources", [])} for w in works}
    for w in works:
        d = w["native_ids"].get("doi")
        for dv in (d if isinstance(d, list) else [d] if d else []):
            dv = norm_doi(dv)
            if dv in doi_owner and doi_owner[dv] != w["work_id"]:
                other = doi_owner[dv]
                arb = merged.get("arbitration_unresolved", [])
                explained = any(
                    a.get("type") == "identifier_conflict"
                    and {a.get("rec_a"), a.get("rec_b")} & work_recs.get(other, set())
                    and {a.get("rec_a"), a.get("rec_b")} & work_recs.get(w["work_id"], set())
                    for a in arb)
                if not explained:
                    problems.append("DOI %s shared by works %s and %s without a matching identifier_conflict arbitration"
                                    % (dv, other, w["work_id"]))
            doi_owner[dv] = w["work_id"]
    checks["distinct_dois"] = len(doi_owner)

    # 3. provenance resolvability + content hash
    raw_cache = {}
    prov_checked = prov_bad = 0
    for w in works:
        if not w.get("sources"):
            problems.append("work %s has no sources" % w["work_id"])
        for s in w.get("sources", []):
            if input_root is None:
                break
            f = input_root / s["source_file"]
            if not f.exists():
                problems.append("work %s source file missing: %s" % (w["work_id"], s["source_file"]))
                continue
            if s["source_file"] not in raw_cache:
                raw_cache[s["source_file"]], _ = load_json(f)
            obj = raw_cache[s["source_file"]]
            if obj is not None and pointer_resolve(obj, s["raw_pointer"]) is None:
                problems.append("work %s raw pointer does not resolve: %s#%s"
                                % (w["work_id"], s["source_file"], s["raw_pointer"]))
        for field, p in (w.get("field_provenance") or {}).items():
            sf = p.get("source_file")
            ptr = p.get("field_pointer") or p.get("raw_pointer")
            if not sf or ptr is None or input_root is None:
                continue
            prov_checked += 1
            if sf not in raw_cache:
                raw_cache[sf], _ = load_json(input_root / sf)
            obj = raw_cache.get(sf)
            if obj is not None and pointer_resolve(obj, ptr) is None:
                prov_bad += 1
                problems.append("work %s field %s provenance pointer unresolved: %s#%s"
                                % (w["work_id"], field, sf, ptr))
        core = {k: w.get(k) for k in ("native_ids", "title", "authors", "venue", "year", "type", "volume", "issue", "pages")}
        expect = sha1_12(json.dumps(core, ensure_ascii=False, sort_keys=True))
        if w.get("content_hash") != expect:
            problems.append("work %s content_hash mismatch (tampered or non-deterministic merge)" % w["work_id"])
    checks["field_provenance_checked"] = prov_checked
    checks["field_provenance_bad"] = prov_bad

    # 4. conflicts
    for c in merged.get("conflicts", []):
        if "resolved_value" not in c or not c.get("rule"):
            problems.append("conflict without resolution: %s" % json.dumps(c, ensure_ascii=False)[:120])
    checks["conflicts"] = len(merged.get("conflicts", []))

    # 5. arbitration
    arb_all = read_jsonl(st / "arbitration.jsonl")
    unresolved = [a for a in arb_all if not a.get("resolution")]
    reported = {a.get("arb_id") for a in merged.get("arbitration_unresolved", [])}
    for a in unresolved:
        if a.get("arb_id") not in reported:
            problems.append("unresolved arbitration %s not reported in merged.json" % a.get("arb_id"))
    checks["arbitration_unresolved"] = len(unresolved)

    # 6. screening
    screened, _ = load_json(st / "screened.json")
    if screened is not None:
        for b in screened.get("invalid_decisions", []):
            problems.append("invalid screening decision: %s" % json.dumps(b, ensure_ascii=False)[:120])
        if screened["stats"]["uncovered"] and not (result or {}).get("status", {}).get("uncertainty"):
            warnings.append("unscreened works exist; ensure result.status documents them")
        checks["screened"] = screened["stats"]
        if screened["stats"]["included"] == 0 and works:
            st_status = (result or {}).get("status", {})
            if not st_status.get("note") and not st_status.get("uncertainty"):
                problems.append("zero included works without explicit empty-result explanation")

    # 7. honesty of status
    statusf, _ = load_json(st / "status.json")
    if statusf and result is not None:
        rst = (result.get("status") or {}).get("state")
        if rst == "complete" and statusf.get("overall") in ("partial", "failed"):
            problems.append("result.status.state=complete but pipeline status=%s" % statusf.get("overall"))
        if statusf.get("gaps") and rst == "complete":
            warnings.append("pipeline reports gaps; verify result documents them")

    ok = not problems
    report = {"pass": ok, "problems": problems, "warnings": warnings, "checks": checks}
    (st / "selfcheck_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({"pass": ok, "problems": len(problems), "warnings": len(warnings), "checks": checks}, ensure_ascii=False))
    for p in problems[:20]:
        print("  FAIL %s" % p)
    for w in warnings[:10]:
        print("  WARN %s" % w)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()