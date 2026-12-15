---
name: multi-db-federated-search
description: Federated literature search across academic databases (Crossref, Europe PMC, publisher captures, arXiv). Use when a case asks to search/screen/merge bibliographic records from multiple sources with traceable evidence. Offline-first on provided source responses; performs per-source query accounting, cross-source field normalization with semantics, explainable dedup (exact identifiers + guarded fuzzy + arbitration), deterministic conflict-resolved merge with per-field provenance, coverage/gap reporting, reference-graph matching, incremental import diffs, and contract-adaptive result.json assembly with a self-check gate.
---

# Multi-Database Federated Search Skill

## 1. Purpose and scope

Turn heterogeneous responses from multiple academic databases into ONE deduplicated,
field-usable, fully traceable record set, and state explicitly what is NOT covered.

This skill solves the failure mode where an agent copies one query to every database,
concatenates the responses, and delivers a list that cannot be deduplicated, cannot be
audited, and hides coverage gaps. Concretely it provides:

1. **Query accounting per source** — every captured response is linked to its source,
   embedded query parameters, sha256, hit/return counts (`config/sources.json` documents
   each database's syntax, field capabilities, rate limits, authorization).
2. **Field normalization with semantics** — unified schema; authors/venues/identifiers
   normalized; year semantics kept per source (Crossref `issued` = earliest known date,
   Europe PMC `pubYear` = issue year, `firstPublicationDate` = online-first);
   missing vs unknown distinguished (`not_provided_by_source` / `empty_in_source` / `unparsed`).
3. **Explainable dedup** — exact normalized DOI/PMID/PMCID/arXiv-id with a title-similarity
   guard; guarded fuzzy matching (title similarity + year compatibility + author overlap);
   borderline pairs and identifier conflicts go to an arbitration queue, never silently merged.
4. **Deterministic merge** — per-field priority / special rules (authors: most complete;
   abstract: longest; year: earliest with alternatives; citation counts: per-source, never
   summed); every conflict logged with values, rule, and retained alternatives.
5. **Provenance chain** — every merged field traces: source → query_id → raw file + JSON
   pointer → normalized rec_id → dedup edge evidence → merged work.
6. **Coverage and failure degradation** — source×field fill matrix, single-source works,
   systematically missing fields, declared-but-unavailable sources, unparseable files,
   unresolved arbitrations: all reported, none swallowed.

Scope limits: no paywall/robots bypass, no single-database full-text reading claims,
no aggregation of unauthorized data to unapproved services, no global-novelty or
latest-publication claims. Coverage is bounded by the provided materials.

## 2. Runtime layout and budget discipline

Evaluation runtime (Linux): inputs at `/input` (`case.json`, `task.md`, materials),
work under `/app/work`, final deliverables under `/app/output`. This skill is installed
at `/skills/weekly-skill`; set `SKILL_DIR` to the directory containing this file.

Budget: 64 model requests / 900 s / 16384 tokens per response. The deterministic scripts
do the heavy lifting; the model only parses the contract, judges relevance, resolves
arbitrations, and assembles the result. Rules:

- NEVER print whole raw responses or merged.json into context; scripts emit compact
  summaries. Inspect specific records with targeted reads (e.g. `python -c` slices).
- Save an honest partial `result.json` skeleton EARLY (step 1), improve incrementally.
- Target ≤ 25 model requests for a full case.

Python ≥ 3.8, standard library only; no installation, no network access by the scripts.
All commands below are cross-platform; paths use the Linux evaluation layout.

## 3. Workflow (execute in order)

```bash
SKILL_DIR=/skills/weekly-skill          # directory containing this SKILL.md
WORK=/app/work
OUT=/app/output
mkdir -p "$WORK" "$OUT"
```

### Step 0 — Read the actual inputs (1–2 requests)

Read `/input/case.json` and `/input/task.md` (and any material README). Extract:
`case_id`, research question, required sources/databases, constraints (network allowed?),
material locations, and the **output_contract** (authoritative; shapes vary).
Do not assume content from file names or domain labels. If `required_fields` from
`inspect` looks inconsistent with the raw contract spec printed alongside it, trust the
raw spec and handle those fields manually — the contract text in case.json always wins.

```bash
python3 "$SKILL_DIR/scripts/contract.py" inspect --case /input/case.json
```

### Step 1 — Early honest skeleton (1 request)

```bash
python3 "$SKILL_DIR/scripts/contract.py" scaffold \
  --case /input/case.json --out "$OUT/result.json"
```

This writes `case_id` + every contract field as null + `status.state="partial"` + a
`_fill_guide`. It is a placeholder to be filled from evidence, never a final answer.

### Step 2 — Run the federation pipeline (1 request)

```bash
python3 "$SKILL_DIR/scripts/federate.py" run \
  --input /input --work "$WORK" --case /input/case.json
```

Stages: inventory → normalize → queries → dedup → merge → coverage → references → status.
Outputs under `$WORK/federation/`: `inventory.json`, `normalized.jsonl`, `queries.json`,
`clusters.json`, `arbitration.jsonl`, `merged.json`, `coverage.json`, `references.json`,
`status.json`. Read the printed summary; if a stage reports gaps, note them for the result.

If materials live outside `/input` (check the case's materials hint), either point
`--input` at the common root containing case.json + materials, or copy the materials
under `/app/work/input/` together with case.json/task.md and run there. Inventory must
see every evidence file; never run on a subset silently.

If inventory reports `unrecognized_schema` for a file that clearly contains bibliographic
records (e.g. an unusual publisher JSON), do not drop it: read the actual file, convert
its records into a JSONL of record objects (keys: doi/title/authors/year/journal/abstract/
volume/issue/pages/type/url as available), save it next to the original under the input
tree with a note referencing the original file, and re-run `run`. The JSONL becomes the
raw provenance source; record the conversion in the result's uncertainty/changes.

Optional auxiliaries (run when relevant materials exist):
- PDFs present: `python3 "$SKILL_DIR/scripts/federate.py" pdf-meta --work "$WORK"`
  (first-page text + DOIs via pdftotext; auxiliary identity evidence, not full-text analysis).
- Europe PMC full-text XML present: `... xml-refs --work "$WORK"` (extracts ref-list DOIs/titles).

### Step 3 — Resolve arbitrations (0–2 requests)

If `arbitration.jsonl` is non-empty, judge each entry (types: `identifier_conflict`,
`fuzzy_borderline`, `preprint_published_pair`). Compare titles/authors/years/venues from
the evidence fields; decide `merge` or `keep_separate` with a reason. Default is
keep_separate — merge only on positive evidence. Write:

```bash
# $WORK/federation/arbitration_resolutions.jsonl, one JSON object per line:
# {"arb_id":"A001","decision":"merge|keep_separate","reason":"...","resolved_by":"agent"}
python3 "$SKILL_DIR/scripts/federate.py" dedup --work "$WORK"
python3 "$SKILL_DIR/scripts/federate.py" merge --work "$WORK"
```

Unresolved entries stay separate and are reported in status — do not hide them.

### Step 4 — Relevance screening against the research question (2–6 requests)

```bash
python3 "$SKILL_DIR/scripts/federate.py" screen-sheet --work "$WORK"
```

Read `$WORK/federation/screening_sheet.jsonl` (batches of ~10 compact work summaries).
For EVERY work decide `include|exclude|borderline` with `relevance` 0–3 and a `reason`
tied to the case research question and explicit criteria (topic match, document type,
time window, any case constraints). Excluded works stay in the candidate set with their
exclusion reason — auditable filtering, not deletion. Write all decisions to
`$WORK/federation/decisions.jsonl` (one object per line:
`{"work_id":"W...","decision":"include","relevance":3,"reason":"..."}`), then:

```bash
python3 "$SKILL_DIR/scripts/federate.py" screen-apply --work "$WORK"
```

Ranking is deterministic: tier → relevance → evidence strength → year → work_id.
If the case asks for ALL records without relevance filtering, mark every work include
with reason "case requires full candidate set; no relevance exclusion requested".

### Step 5 — Case-specific workflows (0–3 requests)

- **Citation chasing / reference graph**: `references.json` already contains edges,
  `cited_by`, and `unmatched_cited_works` (cited by corpus papers but absent from materials
  = coverage gaps; NEVER fabricate them into the result). If the case asks to expand the
  corpus via references and provides additional captured responses, add them to the input
  materials tree and re-run step 2.
- **Incremental import / iteration**: when the case provides multiple batches or import
  states, run the pipeline per batch (separate work dirs) and diff:
  `python3 "$SKILL_DIR/scripts/federate.py" incremental --previous <prev>/federation/merged.json --current <cur>/federation/merged.json --out "$WORK/federation/changelog.json"`.
  Include added/updated/unchanged/removed with field-level changes in the result.
- **Live retrieval (ONLY if the case explicitly authorizes network access)**: the scripts
  never touch the network. If authorized, issue queries per `config/sources.json` syntax
  and rate limits using available HTTP tools, save each raw response under
  `/app/work/live/<source>/<n>.json`, record query params alongside, then re-run step 2
  with `--input` covering both /input and the live directory (copy live files into a
  materials subdir). Any failure (429/5xx/timeout) is a recorded gap, not a silent skip.
  Default and fixed-case mode: OFFLINE — captured materials are the only evidence.

### Step 6 — Assemble result.json per the output_contract (2–4 requests)

The contract in case.json is authoritative. For EACH required field:

1. Consult `_fill_guide` (hint only) and the evidence files under `$WORK/federation/`.
2. Fill the field with computed evidence (merged works, clusters, coverage, queries,
   reference edges, screening, changelog) or with recorded agent judgments (screening
   reasons, arbitration decisions). Keep the structure the contract describes.
3. If a field cannot be computed from the materials, set it to null AND add
   `status.unavailable_fields["<field>"] = "<reason>"`. Never fabricate values.
4. Set `case_id` exactly as in case.json. Remove `_fill_guide` and `_contract_spec`.
5. Set `status`: `state` (complete|partial|failed) consistent with `status.json`;
   `completed` / `unfinished` parts; `gaps`; `uncertainty`; change records if iterative.

Also copy the key evidence files next to result.json for review:

```bash
for f in merged.json clusters.json coverage.json queries.json references.json status.json screened.json selfcheck_report.json; do
  cp "$WORK/federation/$f" "$OUT/"
done
# plus arbitration.jsonl / changelog.json when non-empty
``` Binary runtime artifacts are
retained by the platform independently; result.json must be valid JSON.

### Step 7 — Self-check gate and repair (1–3 requests)

```bash
python3 "$SKILL_DIR/scripts/contract.py" validate --case /input/case.json --result "$OUT/result.json"
python3 "$SKILL_DIR/scripts/selfcheck.py" --work "$WORK" --case /input/case.json --result "$OUT/result.json"
```

Checks: contract coverage, case_id, null-with-reason, DOI identity uniqueness, raw-pointer
and field-provenance resolvability, content-hash determinism, conflict resolutions,
arbitration reporting, screening reasons, status honesty. Fix every FAIL and re-run until
pass; if something cannot be fixed within budget, keep the honest partial result and
document the limitation in `status` (a partial result must identify its limits).

## 4. Output requirements (every case)

`/app/output/result.json` MUST contain:

- `case_id` — exactly the input case identifier.
- Every field named in the case `output_contract` — filled from evidence, or null with an
  explicit reason in `status.unavailable_fields`.
- `status` — `state: complete|partial|failed`, `completed`, `unfinished`, `gaps`,
  `unavailable_fields`, `uncertainty`. Empty results, conflicts, permission/interface
  anomalies are stated explicitly; no fabricated records.
- Evidence alongside: merged records carry `sources` (source, rec_id, source_file,
  raw_pointer, query_id) and `field_provenance`; dedup carries edge evidence; coverage
  carries the fill matrix and gaps. Anyone must be able to re-verify each record along
  source → query → raw response → mapping → dedup → merge.

## 5. Failure handling

| Situation | Behavior |
|---|---|
| Source declared in case but no materials | `coverage.declared_but_unavailable`; status partial; never invent records |
| Unparseable / unrecognized file | inventory gap with error; pipeline continues; reported in status |
| Encoding anomaly (BOM, non-UTF-8) | BOM tolerated; Latin-1 fallback noted; unparseable → gap |
| Missing field in a source | `missing_fields` reason (`not_provided_by_source`/`empty_in_source`/`unparsed`); merged null only if NO source provides it |
| Same DOI, divergent titles | `identifier_conflict` arbitration; kept separate unless resolved |
| Borderline title similarity | `fuzzy_borderline` arbitration; conservative default keep_separate |
| Preprint vs published version | `preprint_published_pair` arbitration; distinct publication events, not silently merged |
| Retraction / correction notice | flagged with per-source evidence; record retained, never silently dropped |
| Year disagreement across sources | conflict logged with each source's date semantics; earliest-publication rule; alternatives kept |
| Citation counts differ across sources | per-source dict; never summed/averaged (different corpora) |
| Rate limit / timeout (authorized live mode) | backoff, then recorded gap; other sources continue |
| No records at all | status failed; explicit empty-result explanation; no fabrication |
| Budget exhausted mid-case | keep honest partial result.json; status lists unfinished parts |

## 6. Hard rules

1. Actual input files and captured responses are the only factual basis. Never fabricate
   records, fields, citation counts, retraction status, or full-text content.
2. Missing ≠ unknown: record which source lacked a field and why.
3. Every merged record and key field must be traceable to source + raw pointer.
4. Deterministic: same inputs → same outputs; no timestamps/randomness in identities.
5. Offline-first; live queries only with explicit case authorization; respect rate limits
   and authorization; never bypass service restrictions.
6. No credentials or API keys in any output or log.
7. Do not replace actual runs with prepared answers; examples in this package are labeled
   illustrations, not case results.

## 7. Resources in this package

- `scripts/federate.py` — pipeline (subcommands: inventory, normalize, queries, dedup,
  merge, coverage, references, status, run, incremental, screen-sheet, screen-apply,
  pdf-meta, xml-refs).
- `scripts/contract.py` — inspect / scaffold / validate the case output contract.
- `scripts/selfcheck.py` — pre-submission quality gate.
- `config/field_map.json` — cross-source field mapping + semantics + unified schema.
- `config/sources.json` — source registry: syntax, capabilities, limits, authorization.
- `config/dedup_rules.json` — thresholds, merge priorities, conflict rules (versioned).
- `docs/METHOD.md` — method details and rationale; `docs/USAGE.md` — standalone usage.
- `examples/minimal/` — labeled minimal invocation example (synthetic case + real public
  API captures + reproducible runner + example output).
- `tests/test_edge_cases.py` — 33 assertions on synthetic edge cases (run anytime).

Version 1.0.0. Maintained as part of the Playground challenge-5c918ff0 submission.