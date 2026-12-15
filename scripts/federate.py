#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
federate.py — deterministic multi-source literature federation pipeline.

Stages: inventory -> normalize -> queries -> dedup -> merge -> coverage ->
        references -> status. Plus: incremental diff, screening worksheet /
        apply, PDF auxiliary metadata, XML reference extraction.

Design rules (see config/*.json and docs/METHOD.md):
  * Offline-first: captured source responses in the input materials are the
    factual basis. No network access is performed by this script.
  * Every unified record keeps source file + JSON pointer provenance.
  * Dedup: exact normalized identifiers first (with a title-similarity guard),
    then conservative fuzzy matching; borderline cases go to arbitration.
  * Merge: per-field priority / special rules; conflicts are logged, never
    silently overwritten; missing != unknown.
  * Deterministic: sorted iteration, content-hash identities, no timestamps
    in identity computation. Same inputs -> byte-identical outputs.

Python >= 3.8, standard library only. Cross-platform (Linux evaluation
sandbox, Windows/macOS development).
"""

import argparse
import difflib
import hashlib
import html
import json
import re
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

RULE_VERSION = "1.0.0"
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"

# Force UTF-8 stdio regardless of console code page (Windows cp936 etc.).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

# ---------------------------------------------------------------- utilities

def eprint(*a):
    print(*a, file=sys.stderr)


def load_json(path):
    """Return (obj, error). Tolerates UTF-8 BOM; never raises on bad JSON."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = p.read_text(encoding="latin-1")
            return _parse_json(text, str(p), "encoding_fallback_latin1")
        except Exception as exc:  # noqa: BLE001
            return None, "read_error: %s" % exc
    except Exception as exc:  # noqa: BLE001
        return None, "read_error: %s" % exc
    return _parse_json(text, str(p), None)


def _parse_json(text, path, note):
    try:
        obj = json.loads(text)
        return obj, note
    except Exception as exc:  # noqa: BLE001
        return None, "json_parse_error: %s" % exc


def write_json(path, obj):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                   encoding="utf-8")
    tmp.replace(p)


def write_jsonl(path, rows):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(p)


def read_jsonl(path):
    rows = []
    p = Path(path)
    if not p.exists():
        return rows
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception as exc:  # noqa: BLE001
            eprint("WARN bad jsonl line in %s: %s" % (path, exc))
    return rows


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha1_12(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)


def strip_tags(s):
    if s is None:
        return None
    s = TAG_RE.sub(" ", str(s))
    s = html.unescape(s)
    return WS_RE.sub(" ", s).strip()


def clean_text(s):
    if s is None:
        return None
    s = unicodedata.normalize("NFKC", str(s))
    s = html.unescape(s)
    return WS_RE.sub(" ", s).strip() or None


def norm_title(s):
    """Normalization for matching only (display titles keep original case)."""
    if s is None:
        return ""
    s = strip_tags(s)
    s = unicodedata.normalize("NFKC", s).casefold()
    s = PUNCT_RE.sub(" ", s)
    return WS_RE.sub(" ", s).strip()


def title_tokens(s):
    stop = {"a", "an", "the", "of", "and", "or", "for", "in", "on", "to", "with", "by", "from"}
    return [t for t in norm_title(s).split() if t not in stop]


def norm_doi(s):
    if not s:
        return None
    s = str(s).strip()
    s = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", s, flags=re.I)
    s = s.strip().lower()
    m = re.search(r"10\.\d{4,9}/\S+", s)
    if m:
        return m.group(0).rstrip(".,;)")
    return s or None


def norm_pmid(s):
    if s is None:
        return None
    m = re.search(r"\d+", str(s))
    return m.group(0) if m else None


def norm_pmcid(s):
    if not s:
        return None
    s = str(s).strip().upper()
    m = re.search(r"(PMC)?\d+", s)
    if not m:
        return None
    digits = re.search(r"\d+", m.group(0)).group(0)
    return "PMC" + digits


def norm_arxiv(s):
    if not s:
        return None
    s = str(s).strip()
    s = re.sub(r"^https?://arxiv\.org/(abs|pdf)/", "", s, flags=re.I)
    s = re.sub(r"v\d+$", "", s)
    return s.lower() or None


def norm_issn(s):
    if not s:
        return None
    d = re.sub(r"[^0-9Xx]", "", str(s))
    if len(d) == 8:
        return (d[:4] + "-" + d[4:]).upper()
    return str(s).strip() or None


def date_parts_to_iso(parts):
    """Crossref date-parts [[Y,M,D]] -> 'Y-M-D' (partial allowed)."""
    try:
        seq = parts[0] if parts and isinstance(parts[0], list) else parts
        if not seq:
            return None
        y = int(seq[0])
        if not (1000 <= y <= 2100):
            return None
        out = "%04d" % y
        if len(seq) >= 2 and seq[1]:
            out += "-%02d" % int(seq[1])
            if len(seq) >= 3 and seq[2]:
                out += "-%02d" % int(seq[2])
        return out
    except Exception:  # noqa: BLE001
        return None


def year_of_iso(iso):
    if not iso:
        return None
    m = re.match(r"(\d{4})", str(iso))
    return int(m.group(1)) if m else None


def pointer_resolve(obj, pointer):
    """Resolve a JSON pointer like /message/items/3. '' -> root."""
    if pointer in ("", "/"):
        return obj
    cur = obj
    for tok in pointer.lstrip("/").split("/"):
        tok = tok.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, list):
            try:
                cur = cur[int(tok)]
            except Exception:  # noqa: BLE001
                return None
        elif isinstance(cur, dict):
            if tok not in cur:
                return None
            cur = cur[tok]
        else:
            return None
    return cur


def ptr_join(base, *toks):
    out = base.rstrip("/")
    for t in toks:
        out += "/" + str(t).replace("~", "~0").replace("/", "~1")
    return out


def first_nonempty(*vals):
    for v in vals:
        if v not in (None, "", [], {}):
            return v
    return None


def get_path(obj, path, default=None):
    cur = obj
    for tok in path.split("."):
        if isinstance(cur, dict) and tok in cur:
            cur = cur[tok]
        else:
            return default
    return cur


# ---------------------------------------------------------------- detection

def looks_like_record(d):
    if not isinstance(d, dict):
        return False
    keys = {k.lower() for k in d.keys()}
    has_title = bool(keys & {"title", "article_title", "articletitle", "name"})
    has_id = bool(keys & {"doi", "pmid", "pmcid", "arxiv_id", "id", "article_doi"})
    return has_title or has_id


def detect_source(obj, path):
    """Return (source, shape, note). shape: work-list|work|result-list|result|records|unknown."""
    name = Path(path).name.lower()
    if isinstance(obj, dict):
        msg = obj.get("message")
        if isinstance(msg, dict) and (
            "items" in msg or obj.get("message-type") in ("work-list", "work")
            or ("DOI" in msg and "type" in msg)
        ):
            if "items" in msg:
                return "crossref", "work-list", None
            return "crossref", "work", None
        if "DOI" in obj and ("issued" in obj or "container-title" in obj or obj.get("type")):
            return "crossref", "work", "bare crossref work object"
        if "resultList" in obj or ("hitCount" in obj and "request" in obj):
            return "europepmc", "result-list", None
        if ("pmid" in obj or "pmcid" in obj) and (
            "authorString" in obj or "journalTitle" in obj or "title" in obj
        ):
            return "europepmc", "result", None
        if "feed" in obj and isinstance(obj.get("feed"), dict) and "entry" in obj["feed"]:
            return "arxiv", "atom-json", None
        for wrap in ("article", "metadata", "record", "data", "result", "item"):
            inner = obj.get(wrap)
            if isinstance(inner, dict) and looks_like_record(inner):
                return "publisher", "wrapped:" + wrap, "heuristic wrapper detection"
            if isinstance(inner, list) and inner and all(looks_like_record(x) for x in inner[:5]):
                return "publisher", "wrapped-list:" + wrap, "heuristic wrapper detection"
        if looks_like_record(obj):
            return "publisher", "record", "heuristic record detection"
        return "unknown", "unknown", "no recognizable source schema"
    if isinstance(obj, list):
        if obj and all(looks_like_record(x) for x in obj[:5]):
            return "generic", "records", None
        return "unknown", "list", "list without recognizable records"
    return "unknown", "scalar", "not an object"


# ---------------------------------------------------------------- adapters

def extract_records(obj, source, shape):
    """Yield (raw_record, json_pointer) pairs."""
    if source == "crossref":
        if shape == "work-list":
            for i, it in enumerate(obj["message"]["items"]):
                yield it, "/message/items/%d" % i
        elif shape == "work":
            if "message" in obj and isinstance(obj["message"], dict):
                yield obj["message"], "/message"
            else:
                yield obj, ""
        return
    if source == "europepmc":
        if shape == "result-list":
            for i, it in enumerate(obj.get("resultList", {}).get("result", [])):
                yield it, "/resultList/result/%d" % i
        else:
            yield obj, ""
        return
    if source == "arxiv" and shape == "atom-json":
        entries = obj["feed"].get("entry", [])
        if isinstance(entries, dict):
            entries = [entries]
        for i, it in enumerate(entries):
            yield it, "/feed/entry/%d" % i
        return
    if source == "publisher":
        if shape.startswith("wrapped:"):
            yield obj[shape.split(":", 1)[1]], "/" + shape.split(":", 1)[1]
            return
        if shape.startswith("wrapped-list:"):
            wrap = shape.split(":", 1)[1]
            for i, it in enumerate(obj[wrap]):
                yield it, "/%s/%d" % (wrap, i)
            return
        yield obj, ""
        return
    if source == "generic" and shape == "records":
        for i, it in enumerate(obj):
            yield it, "/%d" % i
        return


TYPE_MAP_CROSSREF = {
    "journal-article": "journal-article",
    "proceedings-article": "proceedings-article",
    "posted-content": "preprint",
    "book-chapter": "book-chapter",
    "book": "book",
    "report": "report",
    "dataset": "dataset",
    "peer-review": "other",
    "component": "other",
}


def parse_author_string(s):
    """'Smith J, Doe A B' -> [{family, given, full}] (heuristic, noted)."""
    out = []
    if not s:
        return out
    s = clean_text(s)
    for part in re.split(r",\s*(?=[A-Z\u00C0-\u024F])|;\s*", s):
        part = part.strip().rstrip(".")
        if not part:
            continue
        toks = part.split()
        if len(toks) >= 2 and all(len(t) <= 4 and t.replace(".", "").isalpha() for t in toks[1:]):
            out.append({"family": toks[0], "given": " ".join(toks[1:]), "full": part,
                        "orcid": None, "affiliation": None})
        elif len(toks) >= 2:
            out.append({"family": toks[-1], "given": " ".join(toks[:-1]), "full": part,
                        "orcid": None, "affiliation": None})
        else:
            out.append({"family": None, "given": None, "full": part,
                        "orcid": None, "affiliation": None})
    return out


def parse_publisher_authors(val):
    if val is None:
        return []
    if isinstance(val, str):
        return parse_author_string(val)
    if isinstance(val, dict):
        val = [val]
    out = []
    if isinstance(val, list):
        for a in val:
            if isinstance(a, str):
                out.extend(parse_author_string(a))
            elif isinstance(a, dict):
                family = first_nonempty(a.get("family"), a.get("lastName"), a.get("last_name"), a.get("surname"))
                given = first_nonempty(a.get("given"), a.get("firstName"), a.get("first_name"), a.get("forename"))
                full = first_nonempty(a.get("name"), a.get("fullName"), a.get("full_name"),
                                      ((given or "") + " " + (family or "")).strip() or None)
                if family is None and full and len(str(full).split()) >= 2:
                    toks = str(full).split()
                    family, given = toks[-1], " ".join(toks[:-1])
                out.append({"family": family, "given": given, "full": full,
                            "orcid": norm_doi(a.get("orcid")) if a.get("orcid") else None,
                            "affiliation": clean_text(a.get("affiliation") if isinstance(a.get("affiliation"), str)
                                                      else get_path(a, "affiliation.name"))})
    return out


def normalize_record(raw, source, shape, rel_path, pointer, idx, native_id=None):
    """Build a unified record with per-field provenance and missing-field reasons."""
    rec_id = "%s:%s:%s" % (source, Path(rel_path).stem, native_id or idx)
    notes = []
    missing = []
    prov = {}

    def prov_set(field, value, subpointer=""):
        if value in (None, "", [], {}):
            return
        orig = value
        truncated = False
        s = json.dumps(orig, ensure_ascii=False) if not isinstance(orig, str) else orig
        if len(s) > 4000:
            s = s[:4000]
            truncated = True
        prov[field] = {"source": source, "raw_pointer": pointer + subpointer,
                       "original_value": s, "truncated": truncated}

    def miss(field, reason):
        missing.append({"field": field, "reason": reason})

    ids = {"doi": None, "pmid": None, "pmcid": None, "arxiv_id": None, "publisher_id": None}
    title = None
    authors = []
    venue = {"name": None, "issn": [], "publisher": None}
    dates = {"issued": None, "published_print": None, "published_online": None,
             "first_publication": None, "pub_year": None}
    rtype, rtype_raw = "other", None
    abstract = None
    volume = issue = pages = None
    refs = []
    cites = {}
    flags = {"retracted": False, "correction": False, "preprint": False}
    flag_evidence = []
    url = None

    if source == "crossref":
        ids["doi"] = norm_doi(raw.get("DOI"))
        prov_set("doi", raw.get("DOI"), "/DOI")
        t = raw.get("title")
        title = clean_text(strip_tags(t[0])) if isinstance(t, list) and t else clean_text(strip_tags(t)) if isinstance(t, str) else None
        if title:
            prov_set("title", t, "/title")
        else:
            miss("title", "empty_in_source" if t is not None else "not_provided_by_source")
        for a in raw.get("author", []) or []:
            aff = a.get("affiliation") or []
            authors.append({"family": clean_text(a.get("family")), "given": clean_text(a.get("given")),
                            "full": clean_text(((a.get("given") or "") + " " + (a.get("family") or "")).strip()) or None,
                            "orcid": re.sub(r"^https?://orcid\.org/", "", a.get("ORCID", "")) or None,
                            "affiliation": clean_text(aff[0].get("name")) if aff and isinstance(aff[0], dict) else None})
        if authors:
            prov_set("authors", raw.get("author"), "/author")
        else:
            miss("authors", "not_provided_by_source" if "author" not in raw else "empty_in_source")
        ct = raw.get("container-title")
        venue["name"] = clean_text(ct[0]) if isinstance(ct, list) and ct else clean_text(ct) if isinstance(ct, str) else None
        if venue["name"]:
            prov_set("venue", ct, "/container-title")
        else:
            miss("venue", "empty_in_source" if ct is not None else "not_provided_by_source")
        venue["issn"] = sorted({norm_issn(x) for x in raw.get("ISSN", []) or [] if norm_issn(x)})
        venue["publisher"] = clean_text(raw.get("publisher"))
        for key, field in (("issued", "issued"), ("published-print", "published_print"),
                           ("published-online", "published_online")):
            dp = get_path(raw, key + ".date-parts")
            iso = date_parts_to_iso(dp) if dp else None
            dates[field] = iso
            if dp and not iso:
                miss("dates." + field, "unparsed")
        rtype_raw = raw.get("type")
        rtype = TYPE_MAP_CROSSREF.get(rtype_raw, "other")
        if rtype_raw and rtype == "other":
            notes.append("unmapped crossref type: %s" % rtype_raw)
        prov_set("type", rtype_raw, "/type")
        abstract = clean_text(strip_tags(raw.get("abstract")))
        if abstract:
            prov_set("abstract", raw.get("abstract"), "/abstract")
        else:
            miss("abstract", "not_provided_by_source" if "abstract" not in raw else "empty_in_source")
        volume, issue, pages = clean_text(raw.get("volume")), clean_text(raw.get("issue")), clean_text(raw.get("page"))
        for r in raw.get("reference", []) or []:
            refs.append({"key": r.get("key"), "doi": norm_doi(r.get("DOI")),
                         "title": clean_text(r.get("article-title")),
                         "year": int(r["year"]) if str(r.get("year", "")).isdigit() else None,
                         "raw": clean_text(r.get("unstructured"))})
        if refs:
            prov_set("references", raw.get("reference"), "/reference")
        elif "reference" not in raw:
            miss("references", "not_provided_by_source")
        if isinstance(raw.get("is-referenced-by-count"), int):
            cites["crossref_is_referenced_by_count"] = raw["is-referenced-by-count"]
            prov_set("citation_counts", raw["is-referenced-by-count"], "/is-referenced-by-count")
        for u in raw.get("update-to", []) or []:
            ut = str(u.get("type", "")).lower()
            if ut in ("retraction", "withdrawal"):
                flags["retracted"] = True
                flag_evidence.append({"source": source, "kind": "update-to:" + ut, "doi": u.get("DOI")})
            elif ut in ("correction", "erratum", "addendum"):
                flags["correction"] = True
                flag_evidence.append({"source": source, "kind": "update-to:" + ut, "doi": u.get("DOI")})
        if rtype == "preprint":
            flags["preprint"] = True
        url = raw.get("URL")
        miss("pmid", "not_provided_by_source")
        miss("pmcid", "not_provided_by_source")

    elif source == "europepmc":
        ids["doi"] = norm_doi(raw.get("doi"))
        ids["pmid"] = norm_pmid(raw.get("pmid"))
        ids["pmcid"] = norm_pmcid(raw.get("pmcid"))
        if str(raw.get("source", "")).upper() == "PPR":
            ids["arxiv_id"] = norm_arxiv(raw.get("id")) if re.match(r"^\d{4}\.\d{4,5}", str(raw.get("id", ""))) else None
            flags["preprint"] = True
        for f in ("doi", "pmid", "pmcid"):
            if raw.get(f):
                prov_set(f, raw.get(f), "/" + f)
        title = clean_text(strip_tags(raw.get("title")))
        if title:
            prov_set("title", raw.get("title"), "/title")
        else:
            miss("title", "empty_in_source" if "title" in raw else "not_provided_by_source")
        al = get_path(raw, "authorList.author") or []
        for a in al:
            if a.get("collectiveName"):
                authors.append({"family": None, "given": None, "full": clean_text(a["collectiveName"]),
                                "orcid": None, "affiliation": None})
            else:
                authors.append({"family": clean_text(a.get("lastName")), "given": clean_text(first_nonempty(a.get("firstName"), a.get("initials"))),
                                "full": clean_text(first_nonempty(a.get("fullName"), ((a.get("firstName") or "") + " " + (a.get("lastName") or "")).strip())),
                                "orcid": re.sub(r"^https?://orcid\.org/", "", str(a.get("orcid") or "")) or None,
                                "affiliation": clean_text(get_path(a, "affiliation"))})
        if not authors and raw.get("authorString"):
            authors = parse_author_string(raw["authorString"])
            notes.append("authors parsed from authorString (heuristic)")
        if authors:
            prov_set("authors", first_nonempty(al, raw.get("authorString")), "/authorList" if al else "/authorString")
        else:
            miss("authors", "not_provided_by_source")
        venue["name"] = clean_text(first_nonempty(raw.get("journalTitle"), get_path(raw, "journalInfo.journal.title")))
        if venue["name"]:
            prov_set("venue", first_nonempty(raw.get("journalTitle"), get_path(raw, "journalInfo.journal.title")), "/journalTitle")
        else:
            miss("venue", "not_provided_by_source")
        issns = [get_path(raw, "journalInfo.journal.ISSN"), get_path(raw, "journalInfo.journal.essn")]
        venue["issn"] = sorted({norm_issn(x) for x in issns if norm_issn(x)})
        dates["first_publication"] = clean_text(raw.get("firstPublicationDate"))
        if raw.get("pubYear") and str(raw["pubYear"]).isdigit():
            dates["pub_year"] = int(raw["pubYear"])
        elif raw.get("pubYear"):
            miss("dates.pub_year", "unparsed")
        ji = raw.get("journalInfo") or {}
        volume, issue, pages = clean_text(ji.get("volume")), clean_text(ji.get("issue")), clean_text(raw.get("pageInfo"))
        ptl = get_path(raw, "pubTypeList.pubType") or []
        rtype_raw = ";".join(ptl) if ptl else None
        if flags["preprint"] or any("preprint" in str(x).lower() for x in ptl):
            rtype = "preprint"
            flags["preprint"] = True
        elif any("journal article" in str(x).lower() for x in ptl):
            rtype = "journal-article"
        elif any("book" in str(x).lower() for x in ptl):
            rtype = "book"
        elif ptl:
            rtype = "other"
            notes.append("unmapped europepmc pubType: %s" % rtype_raw)
        if rtype_raw:
            prov_set("type", ptl, "/pubTypeList")
        abstract = clean_text(strip_tags(raw.get("abstractText")))
        if abstract:
            prov_set("abstract", raw.get("abstractText"), "/abstractText")
        else:
            miss("abstract", "not_provided_by_source" if "abstractText" not in raw else "empty_in_source")
        if isinstance(raw.get("citedByCount"), int):
            cites["europepmc_citedByCount"] = raw["citedByCount"]
            prov_set("citation_counts", raw["citedByCount"], "/citedByCount")
        for cc in get_path(raw, "commentCorrectionList.commentCorrection") or []:
            cct = str(cc.get("type", "")).lower()
            if "retract" in cct:
                flags["retracted"] = True
                flag_evidence.append({"source": source, "kind": "commentCorrection:" + cc.get("type", ""), "id": cc.get("id")})
            elif "correct" in cct or "errat" in cct:
                flags["correction"] = True
                flag_evidence.append({"source": source, "kind": "commentCorrection:" + cc.get("type", ""), "id": cc.get("id")})
        if title and re.match(r"^\s*(retraction|withdrawn)\b", title, re.I):
            notes.append("title carries retraction/withdrawal marker")
            flags["retracted"] = True
            flag_evidence.append({"source": source, "kind": "title_marker", "id": raw.get("id")})
        ftu = get_path(raw, "fullTextUrlList.fullTextUrl") or []
        url = first_nonempty("https://doi.org/" + ids["doi"] if ids["doi"] else None,
                             ftu[0].get("url") if ftu and isinstance(ftu[0], dict) else None)
        miss("references", "not_provided_by_source")

    elif source in ("publisher", "generic", "arxiv"):
        ids["doi"] = norm_doi(first_nonempty(raw.get("doi"), raw.get("DOI"), raw.get("article_doi")))
        ids["pmid"] = norm_pmid(first_nonempty(raw.get("pmid"), raw.get("PMID")))
        ids["pmcid"] = norm_pmcid(first_nonempty(raw.get("pmcid"), raw.get("PMCID")))
        ids["arxiv_id"] = norm_arxiv(first_nonempty(raw.get("arxiv_id"), raw.get("arxiv")))
        ids["publisher_id"] = clean_text(first_nonempty(raw.get("id"), raw.get("article_id"), raw.get("pii")))
        for f in ("doi", "pmid", "pmcid", "arxiv_id"):
            if ids[f]:
                prov_set(f, ids[f])
        title = clean_text(strip_tags(first_nonempty(raw.get("title"), raw.get("article_title"), raw.get("articleTitle"))))
        if title:
            prov_set("title", title)
        else:
            miss("title", "not_provided_by_source")
        authors = parse_publisher_authors(first_nonempty(raw.get("authors"), raw.get("author"), raw.get("creators")))
        if authors:
            prov_set("authors", first_nonempty(raw.get("authors"), raw.get("author")))
            notes.append("publisher author parsing is heuristic")
        else:
            miss("authors", "not_provided_by_source")
        venue["name"] = clean_text(first_nonempty(raw.get("journal"), raw.get("venue"), raw.get("container_title"), raw.get("journal_title")))
        if venue["name"]:
            prov_set("venue", venue["name"])
        else:
            miss("venue", "not_provided_by_source")
        issn = first_nonempty(raw.get("issn"), raw.get("ISSN"))
        venue["issn"] = sorted({norm_issn(x) for x in (issn if isinstance(issn, list) else [issn]) if norm_issn(x)})
        venue["publisher"] = clean_text(raw.get("publisher"))
        pd = first_nonempty(raw.get("publication_date"), raw.get("published"), raw.get("date"), raw.get("issued"))
        if isinstance(pd, str):
            m = re.match(r"(\d{4})(-\d{2})?(-\d{2})?", pd)
            if m:
                dates["issued"] = m.group(0)
            else:
                miss("dates.issued", "unparsed")
        elif isinstance(pd, dict):
            dates["issued"] = date_parts_to_iso(pd.get("date-parts"))
        y = first_nonempty(raw.get("year"), raw.get("pubYear"), raw.get("publication_year"))
        if y is not None and str(y).isdigit():
            dates["pub_year"] = int(y)
        elif y is not None:
            miss("dates.pub_year", "unparsed")
        if source == "arxiv":
            dates["first_publication"] = clean_text(get_path(raw, "published")) or dates["first_publication"]
            ids["arxiv_id"] = ids["arxiv_id"] or norm_arxiv(raw.get("id"))
            flags["preprint"] = True
        rtype_raw = clean_text(first_nonempty(raw.get("type"), raw.get("article_type"), raw.get("document_type")))
        tl = str(rtype_raw or "").lower()
        if "preprint" in tl or source == "arxiv":
            rtype = "preprint"
            flags["preprint"] = True
        elif "proceeding" in tl or "conference" in tl:
            rtype = "proceedings-article"
        elif "chapter" in tl:
            rtype = "book-chapter"
        elif "journal" in tl or "article" in tl or "research" in tl:
            rtype = "journal-article"
        elif "book" in tl:
            rtype = "book"
        elif "report" in tl:
            rtype = "report"
        elif "dataset" in tl:
            rtype = "dataset"
        else:
            rtype = "other"
        if rtype_raw:
            prov_set("type", rtype_raw)
        abstract = clean_text(strip_tags(first_nonempty(raw.get("abstract"), raw.get("description"), raw.get("summary"))))
        if abstract:
            prov_set("abstract", abstract)
        else:
            miss("abstract", "not_provided_by_source")
        volume = clean_text(raw.get("volume"))
        issue = clean_text(raw.get("issue"))
        pages = clean_text(first_nonempty(raw.get("pages"), raw.get("page"),
                                          ((str(raw.get("first_page")) + "-" + str(raw.get("last_page")))
                                           if raw.get("first_page") and raw.get("last_page") else None)))
        for r in raw.get("references", []) or []:
            if isinstance(r, dict):
                refs.append({"key": r.get("key"), "doi": norm_doi(r.get("doi") or r.get("DOI")),
                             "title": clean_text(r.get("title") or r.get("article-title")),
                             "year": int(r["year"]) if str(r.get("year", "")).isdigit() else None,
                             "raw": clean_text(r.get("unstructured") or r.get("citation"))})
            elif isinstance(r, str):
                m = re.search(r"10\.\d{4,9}/\S+", r)
                refs.append({"key": None, "doi": norm_doi(m.group(0)) if m else None,
                             "title": None, "year": None, "raw": clean_text(r)})
        if refs:
            prov_set("references", raw.get("references"))
        else:
            miss("references", "not_provided_by_source")
        if raw.get("retracted") or raw.get("is_retracted"):
            flags["retracted"] = True
            flag_evidence.append({"source": source, "kind": "retracted_field"})
        url = clean_text(first_nonempty(raw.get("url"), raw.get("URL"), raw.get("link")))
        if ids["doi"] and not url:
            url = "https://doi.org/" + ids["doi"]

    # year: earliest known publication year across semantics
    year_candidates = []
    for sem in ("issued", "published_online", "published_print", "first_publication"):
        y = year_of_iso(dates.get(sem))
        if y:
            year_candidates.append((y, sem))
    if dates.get("pub_year"):
        year_candidates.append((dates["pub_year"], "pub_year"))
    year, year_sem = None, "no date provided by any field"
    if year_candidates:
        year_candidates.sort()
        year, year_sem = year_candidates[0]
        year_sem = "earliest_known_publication (%s)" % year_candidates[0][1]

    if not title:
        notes.append("record has no usable title; identity relies on identifiers")

    return {
        "rec_id": rec_id, "source": source, "source_file": rel_path, "raw_pointer": pointer,
        "native_ids": ids, "title": title, "authors": authors, "venue": venue,
        "dates": dates, "year": year, "year_semantics": year_sem,
        "type": rtype, "type_raw": rtype_raw, "abstract": abstract,
        "volume": volume, "issue": issue, "pages": pages,
        "references": refs, "citation_counts": cites,
        "flags": flags, "flag_evidence": flag_evidence, "url": url,
        "field_provenance": prov, "missing_fields": missing, "normalization_notes": notes,
    }


# ---------------------------------------------------------------- state helpers

def state_dir(work):
    d = Path(work) / "federation"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_rules():
    rules, _ = load_json(CONFIG_DIR / "dedup_rules.json")
    if rules is None:
        eprint("FATAL: cannot load config/dedup_rules.json")
        sys.exit(2)
    return rules


def iter_input_files(input_dir):
    root = Path(input_dir)
    for p in sorted(root.rglob("*")):
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts):
            yield p


def rel_to(p, root):
    return str(Path(p).resolve().relative_to(Path(root).resolve())).replace("\\", "/")


# ---------------------------------------------------------------- stages

def cmd_inventory(args):
    st = state_dir(args.work)
    root = Path(args.input).resolve()
    entries, gaps = [], []
    for p in iter_input_files(root):
        rel = rel_to(p, root)
        ext = p.suffix.lower()
        entry = {"path": rel, "bytes": p.stat().st_size, "sha256": sha256_file(p),
                 "ext": ext, "role": "unknown", "source": None, "shape": None,
                 "records_estimate": None, "parse_status": "ok", "note": None}
        if p.name.lower() in ("case.json",):
            entry["role"] = "case"
        elif p.name.lower() in ("task.md", "readme.md") or ext == ".md":
            entry["role"] = "task_text"
        elif ext == ".json":
            obj, err = load_json(p)
            if err and obj is None:
                entry["parse_status"] = "error"
                entry["note"] = err
                gaps.append({"kind": "unparseable_file", "path": rel, "detail": err})
            else:
                source, shape, note = detect_source(obj, rel)
                entry.update(role="source_response", source=source, shape=shape, note=note or err)
                n = sum(1 for _ in extract_records(obj, source, shape))
                entry["records_estimate"] = n
                if source == "unknown":
                    gaps.append({"kind": "unrecognized_schema", "path": rel,
                                 "detail": note or "no recognizable source schema"})
        elif ext == ".jsonl":
            rows = read_jsonl(p)
            entry.update(role="source_response", source="generic", shape="jsonl",
                         records_estimate=len(rows))
        elif ext == ".pdf":
            entry.update(role="document_pdf", note="auxiliary evidence; use pdf-meta subcommand")
        elif ext in (".xml",):
            entry.update(role="fulltext_xml", note="auxiliary; use xml-refs subcommand for reference extraction")
        elif ext in (".txt", ".csv", ".tsv", ".yaml", ".yml"):
            entry.update(role="auxiliary_text")
        else:
            entry.update(role="other")
            gaps.append({"kind": "unclassified_file", "path": rel, "detail": "extension " + ext})
        entries.append(entry)
    inv = {"input_root": str(root), "files": entries, "gaps": gaps,
           "counts": {"files": len(entries),
                      "source_responses": sum(1 for e in entries if e["role"] == "source_response"),
                      "pdfs": sum(1 for e in entries if e["role"] == "document_pdf")}}
    write_json(st / "inventory.json", inv)
    write_json(st / "status_inventory.json",
               {"stage": "inventory", "state": "ok" if not gaps else "degraded", "gaps": gaps})
    print(json.dumps(inv["counts"], ensure_ascii=False))
    for e in entries:
        if e["role"] == "source_response":
            print("  %-12s %-14s %3s rec  %s" % (e["source"], e["shape"], e["records_estimate"], e["path"]))
    for g in gaps:
        print("  GAP %s: %s (%s)" % (g["kind"], g["path"], g["detail"]))


def load_inventory(st):
    inv, err = load_json(st / "inventory.json")
    if inv is None:
        eprint("FATAL: run inventory first (%s)" % err)
        sys.exit(2)
    return inv


def cmd_normalize(args):
    st = state_dir(args.work)
    inv = load_inventory(st)
    root = Path(inv["input_root"])
    records, errors = [], []
    for e in inv["files"]:
        if e["role"] != "source_response" or e["parse_status"] != "ok":
            continue
        p = root / e["path"]
        if e["ext"] == ".jsonl":
            for i, raw in enumerate(read_jsonl(p)):
                if isinstance(raw, dict):
                    records.append(normalize_record(raw, "generic", "jsonl", e["path"], "/%d" % i, i))
            continue
        obj, err = load_json(p)
        if obj is None:
            errors.append({"path": e["path"], "error": err})
            continue
        source, shape = e["source"], e["shape"]
        if source == "unknown":
            continue
        for i, (raw, pointer) in enumerate(extract_records(obj, source, shape)):
            if not isinstance(raw, dict):
                errors.append({"path": e["path"], "pointer": pointer, "error": "non-object record"})
                continue
            nid = raw.get("DOI") or raw.get("id") or raw.get("pmid") or i
            records.append(normalize_record(raw, source, shape, e["path"], pointer, i, native_id=nid))
    records.sort(key=lambda r: r["rec_id"])
    write_jsonl(st / "normalized.jsonl", records)
    state = "ok" if not errors else "degraded"
    write_json(st / "status_normalize.json",
               {"stage": "normalize", "state": state, "records": len(records), "errors": errors,
                "gaps": [{"kind": "normalize_error", **x} for x in errors]})
    by_source = {}
    for r in records:
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
    print(json.dumps({"records": len(records), "by_source": by_source, "errors": len(errors)}, ensure_ascii=False))
    for x in errors:
        print("  ERROR %s" % x)


def cmd_queries(args):
    st = state_dir(args.work)
    inv = load_inventory(st)
    root = Path(inv["input_root"])
    queries = []
    for e in sorted(inv["files"], key=lambda x: x["path"]):
        if e["role"] != "source_response" or e["parse_status"] != "ok" or e["ext"] != ".json":
            continue
        obj, err = load_json(root / e["path"])
        if obj is None:
            continue
        source = e["source"]
        params, hits, returned, note = None, None, None, None
        if source == "crossref":
            msg = obj.get("message", obj)
            params = msg.get("query")
            hits = msg.get("total-results")
            returned = len(msg.get("items", [])) if "items" in msg else 1
            if params is None:
                note = "query parameters not embedded in response (single-work lookup or stripped capture)"
            elif isinstance(params, dict) and params.get("search-terms") is None:
                note = "Crossref did not echo the query string (e.g. query.bibliographic); params recorded as embedded"
        elif source == "europepmc":
            params = obj.get("request")
            hits = obj.get("hitCount")
            returned = len(obj.get("resultList", {}).get("result", []))
            if params is None:
                note = "query parameters not embedded in response"
        else:
            note = "query parameters not embedded in response (publisher/generic capture)"
        qid = "Q%03d" % (len(queries) + 1)
        queries.append({"query_id": qid, "source": source, "params": params,
                        "file": e["path"], "sha256": e["sha256"],
                        "hits": hits, "returned": returned, "note": note,
                        "origin": "captured_in_materials"})
    write_json(st / "queries.json", {"queries": queries,
                                    "note": "All queries listed were found captured in the input materials. No live query was issued by this pipeline."})
    write_json(st / "status_queries.json", {"stage": "queries", "state": "ok", "gaps": []})
    print(json.dumps({"queries_found": len(queries)}, ensure_ascii=False))
    for q in queries:
        ps = json.dumps(q["params"], ensure_ascii=False) if q["params"] else "(not embedded)"
        if len(ps) > 160:
            ps = ps[:160] + "..."
        print("  %s %-10s hits=%s returned=%s %s" % (q["query_id"], q["source"], q["hits"], q["returned"], ps))


def load_normalized(st):
    return read_jsonl(st / "normalized.jsonl")


def title_sim(a, b):
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def author_overlap(a, b):
    fa = {x["family"].casefold() for x in a if x.get("family")}
    fb = {x["family"].casefold() for x in b if x.get("family")}
    if not fa or not fb:
        return None  # one side missing -> allowed with note
    return sorted(fa & fb)


def year_compatible(ya, yb):
    if ya is None or yb is None:
        return True, "one year missing"
    if abs(ya - yb) <= 1:
        return True, "|year diff| <= 1"
    return False, "year diff %d > 1" % abs(ya - yb)


class UnionFind:
    def __init__(self, items):
        self.parent = {x: x for x in items}

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        lo, hi = sorted([ra, rb])
        self.parent[hi] = lo
        return True


def cmd_dedup(args):
    st = state_dir(args.work)
    rules = load_rules()
    recs = load_normalized(st)
    if not recs:
        write_json(st / "clusters.json", {"rule_version": RULE_VERSION, "clusters": [], "arbitration": [],
                                          "stats": {"records": 0, "clusters": 0, "exact_edges": 0, "fuzzy_edges": 0,
                                                    "arbitration_total": 0, "arbitration_resolved": 0,
                                                    "arbitration_unresolved": 0}})
        write_jsonl(st / "arbitration.jsonl", [])
        write_json(st / "status_dedup.json",
                   {"stage": "dedup", "state": "failed",
                    "gaps": [{"kind": "no_records", "detail": "no normalized records; nothing to deduplicate"}]})
        print(json.dumps({"records": 0, "clusters": 0, "arbitration_unresolved": 0, "arbitration_resolved": 0}))
        return
    by_id = {r["rec_id"]: r for r in recs}
    nt = {r["rec_id"]: norm_title(r["title"]) for r in recs}
    guard = rules["dedup"]["identifier_exact"]["title_similarity_guard_threshold"]
    auto_thr = rules["dedup"]["fuzzy"]["auto_merge_threshold"]
    band_lo, band_hi = rules["dedup"]["fuzzy"]["arbitration_band"]

    exact_edges, fuzzy_edges, arbitration = [], [], []
    # exact identifier edges
    for idtype in ("doi", "pmid", "pmcid", "arxiv_id"):
        index = {}
        for r in recs:
            v = r["native_ids"].get(idtype)
            if v:
                index.setdefault(v, []).append(r["rec_id"])
        for v, members in sorted(index.items()):
            members = sorted(set(members))
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    a, b = members[i], members[j]
                    sim = title_sim(nt[a], nt[b])
                    if idtype == "doi" and sim < guard and nt[a] and nt[b]:
                        arbitration.append({
                            "arb_id": "A%03d" % (len(arbitration) + 1),
                            "type": "identifier_conflict", "rec_a": a, "rec_b": b,
                            "evidence": {"shared_doi": v, "title_similarity": round(sim, 4),
                                         "titles": [by_id[a]["title"], by_id[b]["title"]]},
                            "default": "keep_separate",
                            "reason": "shared DOI but divergent titles (possible metadata error or notice record)",
                            "resolution": None})
                    else:
                        exact_edges.append((a, b, {"basis": "exact_id", "id_type": idtype,
                                                   "id_value": v, "title_similarity": round(sim, 4)}))
    # fuzzy edges (blocked)
    ids = sorted(by_id)
    if len(ids) <= 300:
        pairs = [(ids[i], ids[j]) for i in range(len(ids)) for j in range(i + 1, len(ids))]
    else:
        blocks = {}
        for rid in ids:
            toks = title_tokens(by_id[rid]["title"])[:4]
            key = " ".join(toks)
            blocks.setdefault(key, []).append(rid)
            y = by_id[rid]["year"]
            if y:
                blocks.setdefault("Y%d" % y, []).append(rid)
        seen = set()
        pairs = []
        for _, members in sorted(blocks.items()):
            members = sorted(set(members))
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    e = (members[i], members[j])
                    if e not in seen:
                        seen.add(e)
                        pairs.append(e)
    exact_pair_set = {(min(a, b), max(a, b)) for a, b, _ in exact_edges}
    for a, b in pairs:
        if (a, b) in exact_pair_set:
            continue
        ra, rb = by_id[a], by_id[b]
        sim = title_sim(nt[a], nt[b])
        if sim < band_lo:
            ta, tb = nt[a], nt[b]
            if not (ta and tb and (ta.startswith(tb) or tb.startswith(ta)) and sim >= 0.85):
                continue
        yc, ynote = year_compatible(ra["year"], rb["year"])
        ov = author_overlap(ra["authors"], rb["authors"])
        author_ok = ov is None or len(ov) > 0
        evidence = {"basis": "fuzzy", "title_similarity": round(sim, 4),
                    "year_check": ynote, "author_overlap": ov,
                    "titles": [ra["title"], rb["title"]]}
        if ra["flags"].get("preprint") != rb["flags"].get("preprint"):
            arbitration.append({
                "arb_id": "A%03d" % (len(arbitration) + 1),
                "type": "preprint_published_pair", "rec_a": a, "rec_b": b,
                "evidence": evidence, "default": "keep_separate",
                "reason": "one record is a preprint and the other a published version: distinct publication events; merge only if the case explicitly asks for work-level collapsing",
                "resolution": None})
        elif sim >= auto_thr and yc and author_ok:
            fuzzy_edges.append((a, b, evidence))
        elif band_lo <= sim < band_hi and yc and author_ok:
            arbitration.append({
                "arb_id": "A%03d" % (len(arbitration) + 1),
                "type": "fuzzy_borderline", "rec_a": a, "rec_b": b,
                "evidence": evidence, "default": "keep_separate",
                "reason": "title similarity in arbitration band [%.2f, %.2f)" % (band_lo, band_hi),
                "resolution": None})

    # apply existing arbitration resolutions (agent/human decisions)
    res_path = st / "arbitration_resolutions.jsonl"
    resolutions = {x.get("arb_id"): x for x in read_jsonl(res_path) if x.get("arb_id")}
    applied = []
    for arb in arbitration:
        res = resolutions.get(arb["arb_id"])
        if res and res.get("decision") in ("merge", "keep_separate"):
            arb["resolution"] = {"decision": res["decision"], "reason": res.get("reason", ""),
                                 "resolved_by": res.get("resolved_by", "agent")}
            applied.append(arb["arb_id"])
            if res["decision"] == "merge":
                exact_edges.append((arb["rec_a"], arb["rec_b"],
                                    {"basis": "arbitration_merge", "arb_id": arb["arb_id"],
                                     "reason": res.get("reason", "")}))

    uf = UnionFind(ids)
    edge_log = []
    for a, b, ev in sorted(exact_edges, key=lambda e: (min(e[0], e[1]), max(e[0], e[1]))):
        if uf.union(a, b):
            edge_log.append({"rec_a": a, "rec_b": b, **ev})
    for a, b, ev in sorted(fuzzy_edges, key=lambda e: (-e[2]["title_similarity"], e[0], e[1])):
        if uf.union(a, b):
            edge_log.append({"rec_a": a, "rec_b": b, **ev})
    groups = {}
    for rid in ids:
        groups.setdefault(uf.find(rid), []).append(rid)
    clusters = []
    for root_id in sorted(groups):
        members = sorted(groups[root_id])
        clusters.append({"cluster_id": "C%03d" % (len(clusters) + 1), "members": members,
                         "edges": [e for e in edge_log if e["rec_a"] in members and e["rec_b"] in members]})
    unresolved = [a for a in arbitration if a["resolution"] is None]
    write_json(st / "clusters.json", {"rule_version": RULE_VERSION, "clusters": clusters,
                                      "arbitration": arbitration,
                                      "stats": {"records": len(recs), "clusters": len(clusters),
                                                "exact_edges": len(exact_edges), "fuzzy_edges": len(fuzzy_edges),
                                                "arbitration_total": len(arbitration),
                                                "arbitration_resolved": len(applied),
                                                "arbitration_unresolved": len(unresolved)}})
    write_jsonl(st / "arbitration.jsonl", arbitration)
    write_json(st / "status_dedup.json",
               {"stage": "dedup", "state": "ok" if not unresolved else "degraded",
                "gaps": [{"kind": "unresolved_arbitration", "arb_id": a["arb_id"], "type": a["type"],
                          "detail": "kept separate by conservative default; resolve in arbitration_resolutions.jsonl"}
                         for a in unresolved]})
    print(json.dumps({"records": len(recs), "clusters": len(clusters),
                      "arbitration_unresolved": len(unresolved), "arbitration_resolved": len(applied)},
                     ensure_ascii=False))
    for a in unresolved:
        print("  ARBITRATION %s %s: %s vs %s" % (a["arb_id"], a["type"], a["rec_a"], a["rec_b"]))


def load_clusters(st):
    cl, err = load_json(st / "clusters.json")
    if cl is None:
        eprint("FATAL: run dedup first (%s)" % err)
        sys.exit(2)
    return cl


SOURCE_PRIORITY = {"crossref": 1, "europepmc": 2, "publisher": 3, "arxiv": 4, "generic": 5}


def pick_by_priority(members, field_get, priority_list):
    """Return (value, chosen_record, alternatives). alternatives: [{source,rec_id,value}]."""
    vals = []
    for r in members:
        v = field_get(r)
        if v not in (None, "", [], {}):
            vals.append((r, v))
    if not vals:
        return None, None, []
    def rank(rv):
        r, v = rv
        src = r["source"]
        pri = priority_list.index(src) if src in priority_list else len(priority_list)
        return (pri, r["rec_id"])
    vals.sort(key=rank)
    chosen_r, chosen_v = vals[0]
    alts = [{"source": r["source"], "rec_id": r["rec_id"], "value": v}
            for r, v in vals if json.dumps(v, ensure_ascii=False, sort_keys=True) != json.dumps(chosen_v, ensure_ascii=False, sort_keys=True)]
    return chosen_v, chosen_r, alts


def cmd_merge(args):
    st = state_dir(args.work)
    rules = load_rules()
    recs = load_normalized(st)
    cl = load_clusters(st)
    by_id = {r["rec_id"]: r for r in recs}
    fp = rules["merge"]["field_priority"]
    queries, _ = load_json(st / "queries.json")
    file_to_q = {}
    if queries:
        for q in queries.get("queries", []):
            file_to_q[q["file"]] = q["query_id"]

    works, conflicts = [], []
    for cluster in cl["clusters"]:
        members = sorted((by_id[m] for m in cluster["members"]),
                         key=lambda r: (SOURCE_PRIORITY.get(r["source"], 9), r["rec_id"]))
        ids_all = {}
        for idtype in ("doi", "pmid", "pmcid", "arxiv_id"):
            vals = sorted({r["native_ids"][idtype] for r in members if r["native_ids"].get(idtype)})
            if len(vals) > 1:
                conflicts.append({"field": "native_ids." + idtype,
                                  "values": [{"source": r["source"], "rec_id": r["rec_id"], "value": r["native_ids"][idtype]}
                                             for r in members if r["native_ids"].get(idtype)],
                                  "resolved_value": vals, "rule": "keep_all_distinct_identifiers",
                                  "note": "multiple distinct values for one identifier type; all retained, verify via arbitration if suspicious"})
            if vals:
                ids_all[idtype] = vals[0] if len(vals) == 1 else vals
        if ids_all:
            canon = "|".join("%s:%s" % (k, json.dumps(v, sort_keys=True)) for k, v in sorted(ids_all.items()))
        else:
            t = norm_title(members[0]["title"])
            canon = "t:%s:%s" % (t, members[0]["year"])
        work_id = "W" + sha1_12(canon)

        merged = {"work_id": work_id, "cluster_id": cluster["cluster_id"],
                  "native_ids": ids_all, "dedup_edges": cluster["edges"]}
        fprov = {}

        def scalar(field, getter, priority):
            v, r, alts = pick_by_priority(members, getter, priority)
            merged[field] = v
            if r is not None:
                orig = r["field_provenance"].get(field, {})
                p = dict(orig)
                p.update({"chosen_from": r["source"], "rec_id": r["rec_id"],
                          "source_file": r["source_file"], "raw_pointer": r["raw_pointer"],
                          "field_pointer": orig.get("raw_pointer", r["raw_pointer"])})
                fprov[field] = p
                if alts:
                    distinct = {json.dumps(a["value"], ensure_ascii=False, sort_keys=True) for a in alts}
                    if distinct:
                        conflicts.append({"field": field, "work_id": work_id,
                                          "values": [{"source": r["source"], "rec_id": r["rec_id"], "value": v,
                                                      "raw_pointer": r["raw_pointer"]}] +
                                                     [{"source": a["source"], "rec_id": a["rec_id"], "value": a["value"]} for a in alts],
                                          "resolved_value": v, "rule": "field_priority:" + field,
                                          "note": "alternatives retained"})
            return v

        scalar("title", lambda r: r["title"], fp["title"])
        scalar("type", lambda r: r["type"], fp["type"])
        merged["type_raw"] = {r["source"]: r["type_raw"] for r in members if r["type_raw"]}
        scalar("volume", lambda r: r["volume"], fp["volume"])
        scalar("issue", lambda r: r["issue"], fp["issue"])
        scalar("pages", lambda r: r["pages"], fp["pages"])
        scalar("url", lambda r: r["url"], fp["url"])
        # venue
        v, r, alts = pick_by_priority(members, lambda x: x["venue"]["name"], fp["venue_name"])
        issns = sorted({i for x in members for i in x["venue"]["issn"]})
        pubs = sorted({x["venue"]["publisher"] for x in members if x["venue"]["publisher"]})
        merged["venue"] = {"name": v, "issn": issns, "publisher": pubs[0] if pubs else None,
                           "name_alternatives": [{"source": a["source"], "value": a["value"]} for a in alts]}
        if r is not None:
            fprov["venue"] = {"chosen_from": r["source"], "rec_id": r["rec_id"],
                              "source_file": r["source_file"], "raw_pointer": r["raw_pointer"]}
        if alts:
            conflicts.append({"field": "venue.name", "work_id": work_id,
                              "values": [{"source": r["source"], "value": v}] +
                                        [{"source": a["source"], "value": a["value"]} for a in alts],
                              "resolved_value": v, "rule": "field_priority:venue_name",
                              "note": "journal name variants (full vs abbreviated) are common across sources"})
        # authors: most complete
        def completeness(r):
            return sum(1 for a in r["authors"] if a.get("family"))
        auth_candidates = [r for r in members if r["authors"]]
        if auth_candidates:
            auth_candidates.sort(key=lambda r: (-completeness(r), SOURCE_PRIORITY.get(r["source"], 9), r["rec_id"]))
            ar = auth_candidates[0]
            merged["authors"] = ar["authors"]
            fprov["authors"] = {"chosen_from": ar["source"], "rec_id": ar["rec_id"],
                                "source_file": ar["source_file"], "raw_pointer": ar["raw_pointer"],
                                "rule": "most_complete", "completeness": completeness(ar),
                                "variants": [{"source": x["source"], "n_authors": len(x["authors"])} for x in auth_candidates]}
            if len(auth_candidates) > 1:
                conflicts.append({"field": "authors", "work_id": work_id,
                                  "values": [{"source": x["source"], "rec_id": x["rec_id"],
                                              "n_authors": len(x["authors"]),
                                              "first_author": x["authors"][0]["full"] if x["authors"] else None}
                                             for x in auth_candidates],
                                  "resolved_value": "authors from %s (%d with family names)" % (ar["source"], completeness(ar)),
                                  "rule": "most_complete", "note": "all source variants retained in provenance"})
        else:
            merged["authors"] = []
        # abstract: longest
        abs_candidates = [(len(r["abstract"]), r) for r in members if r["abstract"]]
        if abs_candidates:
            abs_candidates.sort(key=lambda t: (-t[0], SOURCE_PRIORITY.get(t[1]["source"], 9), t[1]["rec_id"]))
            ar = abs_candidates[0][1]
            merged["abstract"] = ar["abstract"]
            fprov["abstract"] = {"chosen_from": ar["source"], "rec_id": ar["rec_id"],
                                 "source_file": ar["source_file"], "raw_pointer": ar["raw_pointer"],
                                 "rule": "longest_non_empty"}
        else:
            merged["abstract"] = None
        # year: earliest across semantics, alternatives kept
        year_alts = []
        for r in members:
            for sem, key in (("issued", "issued"), ("published_online", "published_online"),
                             ("published_print", "published_print"), ("first_publication", "first_publication")):
                y = year_of_iso(r["dates"].get(sem))
                if y:
                    year_alts.append({"value": y, "semantics": sem, "source": r["source"], "rec_id": r["rec_id"], "date": r["dates"][sem]})
            if r["dates"].get("pub_year"):
                year_alts.append({"value": r["dates"]["pub_year"], "semantics": "pub_year",
                                  "source": r["source"], "rec_id": r["rec_id"], "date": str(r["dates"]["pub_year"])})
        if year_alts:
            year_alts.sort(key=lambda a: (a["value"], a["source"], a["semantics"]))
            merged["year"] = year_alts[0]["value"]
            merged["year_semantics"] = "earliest_publication_year (%s, %s)" % (year_alts[0]["semantics"], year_alts[0]["source"])
            merged["year_alternatives"] = year_alts
            distinct_years = sorted({a["value"] for a in year_alts})
            if len(distinct_years) > 1:
                conflicts.append({"field": "year", "work_id": work_id,
                                  "values": year_alts, "resolved_value": merged["year"],
                                  "rule": "earliest_publication_year",
                                  "note": "sources use different date semantics (issued vs issue year vs online-first); all retained"})
            fprov["year"] = {"chosen_from": year_alts[0]["source"], "rec_id": year_alts[0]["rec_id"],
                             "rule": "earliest_publication_year", "alternatives": year_alts}
        else:
            merged["year"] = None
            merged["year_semantics"] = "no date provided by any source"
            merged["year_alternatives"] = []
        # dates per source kept
        merged["dates_by_source"] = {r["rec_id"]: r["dates"] for r in members}
        # references union
        refmap = {}
        for r in members:
            for ref in r["references"]:
                key = ("doi:" + ref["doi"]) if ref.get("doi") else \
                      ("k:" + (ref.get("key") or norm_title(ref.get("title")) or sha1_12(ref.get("raw") or "")))
                if key not in refmap:
                    refmap[key] = {"key": ref.get("key"), "doi": ref.get("doi"), "title": ref.get("title"),
                                   "year": ref.get("year"), "raw": ref.get("raw"), "sources": []}
                refmap[key]["sources"].append({"source": r["source"], "rec_id": r["rec_id"], "raw_pointer": r["raw_pointer"]})
                for f in ("title", "year", "raw"):
                    if refmap[key].get(f) in (None, "") and ref.get(f) not in (None, ""):
                        refmap[key][f] = ref[f]
        merged["references"] = [refmap[k] for k in sorted(refmap)]
        # citation counts per source
        cc = {}
        for r in members:
            for k, v in r["citation_counts"].items():
                cc.setdefault(k, {"value": v, "source": r["source"], "rec_id": r["rec_id"]})
        merged["citation_counts"] = cc
        # flags
        flags = {"retracted": False, "correction": False, "preprint": False}
        fev = []
        for r in members:
            for k in flags:
                if r["flags"].get(k):
                    flags[k] = True
            fev.extend(r.get("flag_evidence", []))
        merged["flags"] = flags
        merged["flag_evidence"] = fev
        # provenance & coverage
        merged["sources"] = [{"source": r["source"], "rec_id": r["rec_id"], "source_file": r["source_file"],
                              "raw_pointer": r["raw_pointer"], "query_id": file_to_q.get(r["source_file"])}
                             for r in members]
        merged["field_provenance"] = fprov
        fields_missing = []
        for field in ("title", "authors", "venue", "year", "abstract", "type", "volume", "issue", "pages", "references"):
            providers = []
            for r in members:
                if field == "venue":
                    has = bool(r["venue"]["name"])
                elif field == "authors":
                    has = bool(r["authors"])
                elif field == "references":
                    has = bool(r["references"])
                elif field == "year":
                    has = r["year"] is not None
                else:
                    has = r.get(field) not in (None, "", [])
                if not has:
                    reasons = [m["reason"] for m in r["missing_fields"] if m["field"] == field or m["field"].startswith(field + ".")]
                    providers.append({"source": r["source"], "reason": reasons[0] if reasons else "empty_in_source"})
            if len(providers) == len(members):
                fields_missing.append({"field": field, "by_source": providers})
        merged["fields_missing"] = fields_missing
        merged["normalization_notes"] = sorted({n for r in members for n in r["normalization_notes"]})
        core = {k: merged[k] for k in ("native_ids", "title", "authors", "venue", "year", "type", "volume", "issue", "pages")}
        merged["content_hash"] = sha1_12(json.dumps(core, ensure_ascii=False, sort_keys=True))
        works.append(merged)

    works.sort(key=lambda w: w["work_id"])
    unresolved = [a for a in cl.get("arbitration", []) if a.get("resolution") is None]
    out = {"rule_version": RULE_VERSION, "works": works, "conflicts": conflicts,
           "arbitration_unresolved": unresolved,
           "stats": {"works": len(works), "records": len(recs),
                     "multi_source_works": sum(1 for w in works if len(w["sources"]) > 1),
                     "single_source_works": sum(1 for w in works if len(w["sources"]) == 1),
                     "conflicts": len(conflicts),
                     "retracted_works": sum(1 for w in works if w["flags"]["retracted"])}}
    write_json(st / "merged.json", out)
    write_json(st / "status_merge.json", {"stage": "merge", "state": "ok", "gaps": []})
    print(json.dumps(out["stats"], ensure_ascii=False))
    for c in conflicts[:10]:
        print("  CONFLICT %s [%s] -> %s (%s)" % (c["field"], c.get("work_id", "-"),
                                                 json.dumps(c["resolved_value"], ensure_ascii=False)[:80], c["rule"]))
    if len(conflicts) > 10:
        print("  ... %d more conflicts in merged.json" % (len(conflicts) - 10))


def cmd_coverage(args):
    st = state_dir(args.work)
    recs = read_jsonl(st / "normalized.jsonl")
    merged, _ = load_json(st / "merged.json")
    if merged is None:
        eprint("FATAL: run merge first")
        sys.exit(2)
    fields = ["title", "authors", "venue", "year", "abstract", "type", "volume", "issue", "pages", "references", "doi", "pmid", "pmcid"]
    by_source = {}
    for r in recs:
        s = r["source"]
        d = by_source.setdefault(s, {"records": 0, "fill": {f: 0 for f in fields}})
        d["records"] += 1
        for f in fields:
            if f in ("doi", "pmid", "pmcid"):
                ok = bool(r["native_ids"].get(f))
            elif f == "venue":
                ok = bool(r["venue"]["name"])
            elif f == "authors":
                ok = bool(r["authors"])
            elif f == "references":
                ok = bool(r["references"])
            elif f == "year":
                ok = r["year"] is not None
            else:
                ok = r.get(f) not in (None, "", [])
            if ok:
                d["fill"][f] += 1
    matrix = {}
    systematic = {}
    for s, d in sorted(by_source.items()):
        n = d["records"]
        matrix[s] = {f: round(d["fill"][f] / n, 3) if n else None for f in fields}
        systematic[s] = [f for f in fields if n and d["fill"][f] == 0]
    single = [w["work_id"] for w in merged["works"] if len(w["sources"]) == 1]
    works_missing = {}
    for w in merged["works"]:
        for fm in w["fields_missing"]:
            works_missing.setdefault(fm["field"], []).append(w["work_id"])
    declared = None
    if args.case:
        case, _ = load_json(args.case)
        if isinstance(case, dict):
            for key in ("sources", "databases", "required_sources", "required_databases"):
                if key in case:
                    declared = case[key]
                    break
    available = sorted(by_source)
    declared_gap = []
    if isinstance(declared, list):
        declared_names = [str(x).lower() for x in declared]
        declared_gap = [d for d in declared_names if not any(d in a or a in d for a in available)]
    cov = {"source_field_fill_matrix": matrix,
           "systematically_missing_fields": systematic,
           "single_source_works": single,
           "works_with_missing_fields": works_missing,
           "declared_sources": declared, "available_sources": available,
           "declared_but_unavailable": declared_gap,
           "stats": merged["stats"]}
    write_json(st / "coverage.json", cov)
    gaps = [{"kind": "declared_source_unavailable", "detail": d} for d in declared_gap]
    write_json(st / "status_coverage.json", {"stage": "coverage", "state": "ok" if not gaps else "degraded", "gaps": gaps})
    print(json.dumps({"sources": available, "single_source_works": len(single),
                      "declared_but_unavailable": declared_gap}, ensure_ascii=False))
    for s in sorted(matrix):
        zero = systematic[s]
        print("  %-10s records=%d  zero-fill fields: %s" % (s, by_source[s]["records"], ", ".join(zero) or "(none)"))


def cmd_references(args):
    st = state_dir(args.work)
    merged, _ = load_json(st / "merged.json")
    if merged is None:
        eprint("FATAL: run merge first")
        sys.exit(2)
    works = merged["works"]
    doi_index = {}
    title_index = []
    for w in works:
        dois = w["native_ids"].get("doi")
        if isinstance(dois, str):
            dois = [dois]
        for d in dois or []:
            doi_index[d] = w["work_id"]
        title_index.append((norm_title(w["title"]), w["year"], w["work_id"]))
    edges, unmatched = [], []
    for w in works:
        for ref in w["references"]:
            matched, basis = None, None
            if ref.get("doi") and ref["doi"] in doi_index and doi_index[ref["doi"]] != w["work_id"]:
                matched, basis = doi_index[ref["doi"]], "exact_doi"
            elif ref.get("title"):
                rt = norm_title(ref["title"])
                best, best_sim = None, 0.0
                for t, y, wid in title_index:
                    if wid == w["work_id"] or not t:
                        continue
                    sim = title_sim(rt, t)
                    if sim > best_sim:
                        best, best_sim = (wid, y), sim
                if best and best_sim >= 0.92:
                    yc, _ = year_compatible(ref.get("year"), best[1])
                    if yc:
                        matched, basis = best[0], "fuzzy_title(sim=%.3f)" % best_sim
            edge = {"citing_work_id": w["work_id"], "ref_key": ref.get("key"),
                    "ref_doi": ref.get("doi"), "ref_title": ref.get("title"), "ref_year": ref.get("year"),
                    "matched_work_id": matched, "match_basis": basis,
                    "sources": ref.get("sources", [])}
            edges.append(edge)
            if matched is None:
                unmatched.append(edge)
    cited_by = {}
    for e in edges:
        if e["matched_work_id"]:
            cited_by.setdefault(e["matched_work_id"], []).append(e["citing_work_id"])
    out = {"edges": edges, "cited_by": cited_by,
           "unmatched_cited_works": unmatched,
           "stats": {"reference_edges": len(edges),
                     "matched_within_corpus": sum(1 for e in edges if e["matched_work_id"]),
                     "unmatched_cited": len(unmatched)},
           "note": "Unmatched cited works are coverage gaps: they are cited by corpus papers but not present in the provided materials. They are NOT fabricated into the result set."}
    write_json(st / "references.json", out)
    write_json(st / "status_references.json", {"stage": "references", "state": "ok", "gaps": []})
    print(json.dumps(out["stats"], ensure_ascii=False))


def cmd_incremental(args):
    prev, err1 = load_json(args.previous)
    cur, err2 = load_json(args.current)
    if prev is None or cur is None:
        eprint("FATAL: cannot load previous/current merged.json (%s / %s)" % (err1, err2))
        sys.exit(2)
    pw = {w["work_id"]: w for w in prev.get("works", [])}
    cw = {w["work_id"]: w for w in cur.get("works", [])}
    added = sorted(set(cw) - set(pw))
    removed = sorted(set(pw) - set(cw))
    updated, unchanged = [], []
    for wid in sorted(set(pw) & set(cw)):
        if pw[wid].get("content_hash") != cw[wid].get("content_hash"):
            changed_fields = [k for k in ("title", "authors", "venue", "year", "type", "volume", "issue", "pages", "native_ids")
                              if json.dumps(pw[wid].get(k), sort_keys=True, ensure_ascii=False) != json.dumps(cw[wid].get(k), sort_keys=True, ensure_ascii=False)]
            updated.append({"work_id": wid, "changed_fields": changed_fields,
                            "previous_hash": pw[wid].get("content_hash"), "current_hash": cw[wid].get("content_hash")})
        else:
            unchanged.append(wid)
    out = {"added": added, "removed": removed, "updated": updated, "unchanged": unchanged,
           "stats": {"added": len(added), "removed": len(removed), "updated": len(updated), "unchanged": len(unchanged)},
           "note": "Diff by stable work_id + core-field content hash. Identity is deterministic, so re-imports are idempotent."}
    dest = Path(args.out) if args.out else state_dir(args.work) / "changelog.json"
    write_json(dest, out)
    print(json.dumps(out["stats"], ensure_ascii=False))
    for u in updated:
        print("  UPDATED %s: %s" % (u["work_id"], ", ".join(u["changed_fields"])))


def cmd_screen_sheet(args):
    st = state_dir(args.work)
    merged, _ = load_json(st / "merged.json")
    if merged is None:
        eprint("FATAL: run merge first")
        sys.exit(2)
    batch_size = args.batch_size or 10
    works = sorted(merged["works"], key=lambda w: w["work_id"])
    rows = []
    for i in range(0, len(works), batch_size):
        batch = works[i:i + batch_size]
        rows.append({"batch_id": "B%03d" % (len(rows) + 1),
                     "works": [{"work_id": w["work_id"], "title": w["title"],
                                "venue": w["venue"]["name"], "year": w["year"], "type": w["type"],
                                "authors_first": w["authors"][0]["full"] if w["authors"] else None,
                                "n_authors": len(w["authors"]),
                                "abstract_snippet": (w["abstract"] or "")[:400] or None,
                                "sources": sorted({s["source"] for s in w["sources"]}),
                                "flags": w["flags"]} for w in batch]})
    write_jsonl(st / "screening_sheet.jsonl", rows)
    print(json.dumps({"works": len(works), "batches": len(rows),
                      "sheet": str(st / "screening_sheet.jsonl"),
                      "decisions_file_expected": str(st / "decisions.jsonl"),
                      "decision_schema": {"work_id": "W...", "decision": "include|exclude|borderline",
                                          "relevance": "0-3 (3=most relevant)", "reason": "tied to the case research question"}},
                     ensure_ascii=False))


def cmd_screen_apply(args):
    st = state_dir(args.work)
    merged, _ = load_json(st / "merged.json")
    decisions = read_jsonl(st / "decisions.jsonl")
    if merged is None:
        eprint("FATAL: run merge first")
        sys.exit(2)
    works = {w["work_id"]: w for w in merged["works"]}
    dmap = {}
    bad = []
    for d in decisions:
        wid = d.get("work_id")
        if wid not in works:
            bad.append({"decision": d, "error": "unknown work_id"})
            continue
        if d.get("decision") not in ("include", "exclude", "borderline"):
            bad.append({"decision": d, "error": "invalid decision value"})
            continue
        if not str(d.get("reason", "")).strip():
            bad.append({"decision": d, "error": "missing reason"})
            continue
        dmap[wid] = d
    uncovered = sorted(set(works) - set(dmap))
    def rank_key(wid):
        d = dmap[wid]
        w = works[wid]
        tier = 0 if d["decision"] == "include" else 1
        rel = -int(d.get("relevance", 0) or 0)
        strength = -(len(w["sources"]) + sum(1 for v in w["native_ids"].values() if v))
        year = -(w["year"] or 0)
        return (tier, rel, strength, year, wid)
    included = sorted([w for w in dmap if dmap[w]["decision"] == "include"], key=rank_key)
    borderline = sorted([w for w in dmap if dmap[w]["decision"] == "borderline"], key=rank_key)
    excluded = sorted([w for w in dmap if dmap[w]["decision"] == "exclude"], key=lambda x: x)
    out = {"ranking_rule": "tier(include,borderline) -> relevance desc -> evidence strength desc -> year desc -> work_id asc",
           "included": [{"rank": i + 1, "work_id": wid, "decision": dmap[wid],
                         "title": works[wid]["title"], "year": works[wid]["year"],
                         "doi": works[wid]["native_ids"].get("doi"),
                         "sources": works[wid]["sources"]} for i, wid in enumerate(included)],
           "borderline": [{"work_id": wid, "decision": dmap[wid]} for wid in borderline],
           "excluded": [{"work_id": wid, "decision": dmap[wid]} for wid in excluded],
           "uncovered_works": uncovered, "invalid_decisions": bad,
           "stats": {"works": len(works), "decided": len(dmap), "included": len(included),
                     "borderline": len(borderline), "excluded": len(excluded),
                     "uncovered": len(uncovered), "invalid": len(bad)}}
    write_json(st / "screened.json", out)
    state = "ok" if not uncovered and not bad else "degraded"
    write_json(st / "status_screen.json",
               {"stage": "screen", "state": state,
                "gaps": [{"kind": "unscreened_work", "work_id": w} for w in uncovered] +
                        [{"kind": "invalid_decision", "detail": b} for b in bad]})
    print(json.dumps(out["stats"], ensure_ascii=False))


def cmd_pdf_meta(args):
    st = state_dir(args.work)
    inv = load_inventory(st)
    root = Path(inv["input_root"])
    tool = shutil.which("pdftotext")
    out = {"tool_available": bool(tool), "pdfs": []}
    for e in inv["files"]:
        if e["role"] != "document_pdf":
            continue
        entry = {"path": e["path"], "sha256": e["sha256"], "dois_found": [], "first_page_text": None, "status": "ok"}
        if not tool:
            entry["status"] = "degraded"
            entry["note"] = "pdftotext not available; PDF registered as auxiliary evidence only"
        else:
            try:
                txt = subprocess.run([tool, "-f", "1", "-l", "2", str(root / e["path"]), "-"],
                                     capture_output=True, timeout=60, check=True).stdout.decode("utf-8", "replace")
                entry["first_page_text"] = txt[:6000]
                entry["dois_found"] = sorted(set(re.findall(r"10\.\d{4,9}/[^\s\"<>]+", txt)))
            except Exception as exc:  # noqa: BLE001
                entry["status"] = "error"
                entry["note"] = str(exc)
        out["pdfs"].append(entry)
    write_json(st / "pdf_meta.json", out)
    print(json.dumps({"pdfs": len(out["pdfs"]), "tool_available": out["tool_available"]}, ensure_ascii=False))


def cmd_xml_refs(args):
    st = state_dir(args.work)
    inv = load_inventory(st)
    root = Path(inv["input_root"])
    import xml.etree.ElementTree as ET
    out = {"files": []}
    for e in inv["files"]:
        if e["role"] != "fulltext_xml":
            continue
        entry = {"path": e["path"], "references": [], "status": "ok"}
        try:
            tree = ET.parse(root / e["path"])
            for ref in tree.iter("ref"):
                doi, title, year = None, None, None
                for pid in ref.iter("pub-id"):
                    if pid.get("pub-id-type") == "doi":
                        doi = norm_doi(pid.text)
                at = ref.find(".//article-title")
                if at is not None:
                    title = clean_text("".join(at.itertext()))
                y = ref.find(".//year")
                if y is not None and (y.text or "").isdigit():
                    year = int(y.text)
                mc = ref.find(".//mixed-citation")
                raw = clean_text("".join(mc.itertext())) if mc is not None else None
                entry["references"].append({"doi": doi, "title": title, "year": year, "raw": raw})
        except Exception as exc:  # noqa: BLE001
            entry["status"] = "error"
            entry["note"] = str(exc)
        out["files"].append(entry)
    write_json(st / "xml_refs.json", out)
    print(json.dumps({"xml_files": len(out["files"]),
                      "references": sum(len(f["references"]) for f in out["files"])}, ensure_ascii=False))


def cmd_status(args):
    st = state_dir(args.work)
    stages, gaps = {}, []
    for name in ("inventory", "normalize", "queries", "dedup", "merge", "coverage", "references", "screen"):
        s, _ = load_json(st / ("status_%s.json" % name))
        if s is None:
            stages[name] = {"state": "not_run"}
        else:
            stages[name] = {"state": s.get("state", "unknown")}
            gaps.extend(s.get("gaps", []))
    merged, _ = load_json(st / "merged.json")
    screened, _ = load_json(st / "screened.json")
    norm_recs = read_jsonl(st / "normalized.jsonl")
    if not norm_recs:
        overall = "failed"
    elif gaps or (merged and merged.get("arbitration_unresolved")) or (screened and screened["stats"]["uncovered"]):
        overall = "partial"
    else:
        overall = "complete"
    completed = [k for k, v in stages.items() if v["state"] in ("ok", "degraded")]
    unfinished = [k for k, v in stages.items() if v["state"] == "not_run"]
    out = {"overall": overall, "stages": stages, "gaps": gaps,
           "completed": completed, "unfinished": unfinished,
           "uncertainty": [
               "Publisher/generic adapters use heuristic schema detection; verify field_provenance for those records.",
               "Fuzzy dedup thresholds are conservative; borderline pairs remain separate unless arbitrated.",
               "Citation counts are per-source and not comparable across databases.",
               "Coverage is bounded by the provided materials; no claim is made about global literature coverage."
           ]}
    if merged and merged.get("arbitration_unresolved"):
        out["uncertainty"].append("%d arbitration entries unresolved; affected records kept separate." % len(merged["arbitration_unresolved"]))
    write_json(st / "status.json", out)
    print(json.dumps({"overall": overall, "gaps": len(gaps), "completed": completed, "unfinished": unfinished}, ensure_ascii=False))
    for g in gaps[:15]:
        print("  GAP %s" % json.dumps(g, ensure_ascii=False)[:160])


def cmd_run(args):
    for stage in (cmd_inventory, cmd_normalize, cmd_queries, cmd_dedup, cmd_merge):
        stage(args)
    cmd_coverage(args)
    cmd_references(args)
    cmd_status(args)


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="Deterministic multi-source literature federation pipeline (offline-first).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, need_work=True):
        p.add_argument("--input", help="input materials root (e.g. /input)")
        if need_work:
            p.add_argument("--work", required=True, help="work directory (e.g. /app/work)")

    p = sub.add_parser("inventory"); common(p); p.set_defaults(fn=cmd_inventory)
    p = sub.add_parser("normalize"); common(p, False); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_normalize)
    p = sub.add_parser("queries"); common(p, False); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_queries)
    p = sub.add_parser("dedup"); common(p, False); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_dedup)
    p = sub.add_parser("merge"); common(p, False); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_merge)
    p = sub.add_parser("coverage"); common(p, False); p.add_argument("--work", required=True); p.add_argument("--case"); p.set_defaults(fn=cmd_coverage)
    p = sub.add_parser("references"); common(p, False); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_references)
    p = sub.add_parser("status"); common(p, False); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("run"); common(p); p.add_argument("--case"); p.set_defaults(fn=cmd_run)
    p = sub.add_parser("incremental"); p.add_argument("--previous", required=True); p.add_argument("--current", required=True); p.add_argument("--out"); p.add_argument("--work", default="."); p.set_defaults(fn=cmd_incremental)
    p = sub.add_parser("screen-sheet"); p.add_argument("--work", required=True); p.add_argument("--batch-size", type=int, default=10); p.set_defaults(fn=cmd_screen_sheet)
    p = sub.add_parser("screen-apply"); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_screen_apply)
    p = sub.add_parser("pdf-meta"); common(p, False); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_pdf_meta)
    p = sub.add_parser("xml-refs"); common(p, False); p.add_argument("--work", required=True); p.set_defaults(fn=cmd_xml_refs)

    args = ap.parse_args()
    if getattr(args, "input", None) is None and args.cmd in ("inventory", "run"):
        ap.error("--input is required for %s" % args.cmd)
    args.fn(args)


if __name__ == "__main__":
    main()