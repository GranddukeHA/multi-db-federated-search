# Minimal example task (示例任务)

> EXAMPLE — this task text belongs to the minimal invocation example, not to a formal platform case.

Research question: Which foundational papers established programmable CRISPR-Cas9 genome
engineering (2012-2013), and what is the verified bibliographic identity of each across databases?

Materials: captured public-API responses under `materials/` (Crossref search + work lookups,
Europe PMC core searches, one publisher-shape interface fixture). Network access is forbidden;
work only from these files.

Required output (see `case.json` `output_contract`): `merged_records`, `dedup_report`,
`coverage_report`, `evidence`, `status` — written to `result.json` together with `case_id`.