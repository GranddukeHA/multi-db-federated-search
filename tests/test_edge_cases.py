#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_edge_cases.py — robustness / anomaly tests for the federation pipeline.

All fixtures here are SYNTHETIC (constructed for testing, clearly labeled).
They are generated at runtime in a temporary directory; nothing is written
into the skill package. Run:

  python tests/test_edge_cases.py

Exit 0 = all tests pass. Covers: year-semantics conflicts, identifier
conflicts, fuzzy auto-merge, borderline arbitration + resolution, retraction
flags, malformed JSON, BOM / Latin-1 encoding, missing-field reasons,
incremental changelog, determinism, empty-input honest failure,
preprint/published separation, author guard, screening validation.
"""

import contextlib
import io
import json
import sys
import tempfile
from argparse import Namespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import federate  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("  %s %s%s" % ("PASS" if cond else "FAIL", name, (" — " + detail) if detail and not cond else ""))


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return fn(*a, **kw)


def pipeline(inp, work, case=None):
    quiet(federate.cmd_inventory, Namespace(input=str(inp), work=str(work)))
    quiet(federate.cmd_normalize, Namespace(work=str(work)))
    quiet(federate.cmd_queries, Namespace(work=str(work)))
    quiet(federate.cmd_dedup, Namespace(work=str(work)))
    quiet(federate.cmd_merge, Namespace(work=str(work)))
    quiet(federate.cmd_coverage, Namespace(work=str(work), case=str(case) if case else None))
    quiet(federate.cmd_references, Namespace(work=str(work)))
    quiet(federate.cmd_status, Namespace(work=str(work)))
    return work / "federation"


def wj(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def cr_work(doi, title, authors=None, issued=(2020, 5, 1), print_=None, online=None, extra=None):
    w = {"DOI": doi, "title": [title], "type": "journal-article",
         "issued": {"date-parts": [list(issued)]},
         "container-title": ["Journal of Tests"], "publisher": "Test Publisher"}
    if authors:
        w["author"] = [{"given": g, "family": f} for g, f in authors]
    if print_:
        w["published-print"] = {"date-parts": [list(print_)]}
    if online:
        w["published-online"] = {"date-parts": [list(online)]}
    if extra:
        w.update(extra)
    return {"message": w}


def ep_result(doi=None, pmid=None, title="", pub_year=2020, first=None, author_string=None, extra=None):
    r = {"id": pmid or "0", "source": "MED", "title": title, "pubYear": str(pub_year),
         "journalTitle": "J Tests", "authorString": author_string or ""}
    if doi:
        r["doi"] = doi
    if pmid:
        r["pmid"] = pmid
    if first:
        r["firstPublicationDate"] = first
    if extra:
        r.update(extra)
    return {"hitCount": 1, "request": {"query": "test"}, "resultList": {"result": [r]}}


def merged(st):
    return json.loads((st / "merged.json").read_text(encoding="utf-8"))


def clusters(st):
    return json.loads((st / "clusters.json").read_text(encoding="utf-8"))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="fedtest_"))
    print("synthetic fixtures in", tmp)

    # 1. year semantics conflict (online 2020 vs issue 2021)
    d = tmp / "t1" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", cr_work("10.1234/y", "A Study of Year Semantics",
                              issued=(2020, 5, 1), print_=(2021, 1, 10), online=(2020, 5, 1)))
    wj(d / "ep.json", ep_result(doi="10.1234/y", pmid="111", title="A study of year semantics",
                                pub_year=2021, first="2020-05-01"))
    st = pipeline(d, tmp / "t1" / "work")
    m = merged(st)
    w = m["works"][0]
    check("year_conflict_merged_year", len(m["works"]) == 1 and w["year"] == 2020, str(w.get("year")))
    yc = [c for c in m["conflicts"] if c["field"] == "year"]
    check("year_conflict_logged", bool(yc) and yc[0]["rule"] == "earliest_publication_year")
    check("year_alternatives_kept", any(a["value"] == 2021 and a["semantics"] == "pub_year" for a in w["year_alternatives"]))

    # 2. identifier conflict -> arbitration, kept separate
    d = tmp / "t2" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", cr_work("10.1234/shared", "Quantum Error Correction Below Threshold"))
    wj(d / "pub.json", {"doi": "10.1234/shared", "title": "Completely Different Paper About Ocean Biology",
                        "year": 2020, "type": "article"})
    st = pipeline(d, tmp / "t2" / "work")
    cl, m = clusters(st), merged(st)
    arb = [a for a in cl["arbitration"] if a["type"] == "identifier_conflict"]
    check("identifier_conflict_arbitration", len(arb) == 1)
    check("identifier_conflict_kept_separate", len(m["works"]) == 2)

    # 3. fuzzy auto-merge (no shared identifier)
    d = tmp / "t3" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", cr_work("10.1234/alpha", "Deep Learning for Protein Structure Prediction",
                              authors=[("John", "Smith"), ("Alice", "Doe")], issued=(2020,)))
    wj(d / "ep.json", ep_result(pmid="999001", title="Deep learning for protein structure prediction.",
                                pub_year=2021, author_string="Smith J, Doe A"))
    st = pipeline(d, tmp / "t3" / "work")
    cl, m = clusters(st), merged(st)
    check("fuzzy_auto_merge", len(m["works"]) == 1)
    edges = cl["clusters"][0]["edges"]
    check("fuzzy_evidence_recorded", any(e["basis"] == "fuzzy" and e["title_similarity"] >= 0.92 for e in edges))

    # 4. borderline -> arbitration -> resolution merge
    d = tmp / "t4" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", cr_work("10.1234/beta", "Deep Learning for Protein Structure Prediction",
                              authors=[("John", "Smith"), ("Alice", "Doe")], issued=(2020,)))
    wj(d / "ep.json", ep_result(pmid="999002", title="Deep learning for protein structure prediction: a review",
                                pub_year=2021, author_string="Smith J, Doe A"))
    work = tmp / "t4" / "work"
    st = pipeline(d, work)
    cl = clusters(st)
    arb = [a for a in cl["arbitration"] if a["type"] == "fuzzy_borderline"]
    check("borderline_queued", len(arb) == 1 and len(merged(st)["works"]) == 2)
    if arb:
        federate.write_jsonl(st / "arbitration_resolutions.jsonl",
                             [{"arb_id": arb[0]["arb_id"], "decision": "merge",
                               "reason": "synthetic test: subtitle variant of the same work", "resolved_by": "test"}])
        quiet(federate.cmd_dedup, Namespace(work=str(work)))
        quiet(federate.cmd_merge, Namespace(work=str(work)))
        m2 = merged(st)
        check("arbitration_resolution_applied", len(m2["works"]) == 1)
        check("resolution_logged", any(e.get("basis") == "arbitration_merge" for e in clusters(st)["clusters"][0]["edges"]))

    # 5. retraction flags from both sources
    d = tmp / "t5" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", cr_work("10.1234/retr", "Finding X in System Y",
                              extra={"update-to": [{"DOI": "10.1234/notice", "type": "retraction"}]}))
    wj(d / "ep.json", ep_result(doi="10.1234/retr", pmid="222", title="Finding X in System Y",
                                extra={"commentCorrectionList": {"commentCorrection": [
                                    {"id": "333", "source": "MED", "type": "Retraction", "orderIn": 0}]}}))
    st = pipeline(d, tmp / "t5" / "work")
    m = merged(st)
    check("retraction_flagged", len(m["works"]) == 1 and m["works"][0]["flags"]["retracted"] is True)
    check("retraction_evidence_both_sources", len(m["works"][0]["flag_evidence"]) >= 2)
    check("retracted_not_dropped", m["stats"]["retracted_works"] == 1)

    # 6. malformed JSON + BOM + Latin-1
    d = tmp / "t6" / "input"; d.mkdir(parents=True)
    (d / "broken.json").write_text("{invalid json", encoding="utf-8")
    ep = ep_result(pmid="444", title="BOM Record About Testing", pub_year=2019)
    (d / "bom.json").write_text("\ufeff" + json.dumps(ep), encoding="utf-8")
    cr = cr_work("10.1234/latin", "Caf\u00e9 Society Study")
    (d / "latin1.json").write_bytes(json.dumps(cr, ensure_ascii=False).encode("latin-1"))
    st = pipeline(d, tmp / "t6" / "work")
    inv = json.loads((st / "inventory.json").read_text(encoding="utf-8"))
    check("malformed_file_gap", any(g["kind"] == "unparseable_file" for g in inv["gaps"]))
    norm = federate.read_jsonl(st / "normalized.jsonl")
    check("bom_and_latin1_parsed", len(norm) == 2)
    check("latin1_fallback_noted", any(e.get("note") == "encoding_fallback_latin1" for e in inv["files"]))
    check("pipeline_continues_after_bad_file", len(merged(st)["works"]) == 2)

    # 7. missing-field reasons
    d = tmp / "t7" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", cr_work("10.1234/nofields", "Record Without Abstract Or Authors"))
    st = pipeline(d, tmp / "t7" / "work")
    norm = federate.read_jsonl(st / "normalized.jsonl")
    reasons = {m["field"]: m["reason"] for m in norm[0]["missing_fields"]}
    check("missing_abstract_reason", reasons.get("abstract") == "not_provided_by_source")
    check("missing_authors_reason", reasons.get("authors") == "not_provided_by_source")
    cov = json.loads((st / "coverage.json").read_text(encoding="utf-8"))
    check("systematic_missing_reported", "abstract" in cov["systematically_missing_fields"]["crossref"])

    # 8. incremental changelog
    d1 = tmp / "t8" / "b1"; d1.mkdir(parents=True)
    wj(d1 / "cr.json", {"message": {"items": [
        cr_work("10.1234/a", "Stable Paper A")["message"],
        cr_work("10.1234/c", "Paper C Original Title")["message"]]}})
    d2 = tmp / "t8" / "b2"; d2.mkdir(parents=True)
    wj(d2 / "cr.json", {"message": {"items": [
        cr_work("10.1234/a", "Stable Paper A")["message"],
        cr_work("10.1234/c", "Paper C Updated Title")["message"],
        cr_work("10.1234/g", "New Paper G")["message"]]}})
    st1 = pipeline(d1, tmp / "t8" / "w1")
    st2 = pipeline(d2, tmp / "t8" / "w2")
    out = tmp / "t8" / "changelog.json"
    quiet(federate.cmd_incremental, Namespace(previous=str(st1 / "merged.json"),
                                              current=str(st2 / "merged.json"),
                                              out=str(out), work=str(tmp / "t8")))
    ch = json.loads(out.read_text(encoding="utf-8"))
    check("incremental_added", ch["stats"]["added"] == 1)
    check("incremental_updated", ch["stats"]["updated"] == 1 and ch["updated"][0]["changed_fields"] == ["title"])
    check("incremental_unchanged", ch["stats"]["unchanged"] == 1)

    # 9. determinism
    st_a = pipeline(d1, tmp / "t9" / "wa")
    st_b = pipeline(d1, tmp / "t9" / "wb")
    check("determinism_merged", (st_a / "merged.json").read_bytes() == (st_b / "merged.json").read_bytes())
    check("determinism_normalized", (st_a / "normalized.jsonl").read_bytes() == (st_b / "normalized.jsonl").read_bytes())

    # 10. empty input -> honest failure, no crash
    d = tmp / "t10" / "input"; d.mkdir(parents=True)
    wj(d / "case.json", {"case_id": "empty", "output_contract": {"merged_records": "list"}})
    st = pipeline(d, tmp / "t10" / "work")
    status = json.loads((st / "status.json").read_text(encoding="utf-8"))
    check("empty_input_failed_state", status["overall"] == "failed")
    check("empty_input_no_fabrication", merged(st)["stats"]["works"] == 0)

    # 11. preprint vs published kept separate with arbitration
    d = tmp / "t11" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", cr_work("10.1234/pub", "Genome Editing Method Z",
                              authors=[("John", "Smith")], issued=(2021,)))
    wj(d / "pp.json", {"arxiv_id": "2001.00001", "title": "Genome Editing Method Z",
                       "authors": ["John Smith"], "year": 2020, "type": "preprint"})
    st = pipeline(d, tmp / "t11" / "work")
    cl, m = clusters(st), merged(st)
    check("preprint_published_separate", len(m["works"]) == 2)
    check("preprint_published_arbitration", any(a["type"] == "preprint_published_pair" for a in cl["arbitration"]))

    # 12. author guard blocks false fuzzy merge
    d = tmp / "t12" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", cr_work("10.1234/x1", "Identical Title About Methods",
                              authors=[("John", "Smith")], issued=(2020,)))
    wj(d / "ep.json", ep_result(pmid="555", title="Identical title about methods",
                                pub_year=2020, author_string="Brown R, Green T"))
    st = pipeline(d, tmp / "t12" / "work")
    check("author_guard_blocks_merge", len(merged(st)["works"]) == 2)

    # 13. screening validation (missing reason / uncovered works)
    d = tmp / "t13" / "input"; d.mkdir(parents=True)
    wj(d / "cr.json", {"message": {"items": [
        cr_work("10.1234/s1", "Screening Paper One")["message"],
        cr_work("10.1234/s2", "Screening Paper Two")["message"]]}})
    work = tmp / "t13" / "work"
    st = pipeline(d, work)
    m = merged(st)
    federate.write_jsonl(st / "decisions.jsonl", [
        {"work_id": m["works"][0]["work_id"], "decision": "include", "relevance": 2, "reason": ""},
        {"work_id": m["works"][1]["work_id"], "decision": "include", "relevance": 3, "reason": "relevant to test question"}])
    quiet(federate.cmd_screen_apply, Namespace(work=str(work)))
    sc = json.loads((st / "screened.json").read_text(encoding="utf-8"))
    check("screening_missing_reason_invalid", sc["stats"]["invalid"] == 1)
    check("screening_uncovered_reported", sc["stats"]["uncovered"] == 1)
    check("screening_valid_applied", sc["stats"]["included"] == 1)

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED:", ", ".join(FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()