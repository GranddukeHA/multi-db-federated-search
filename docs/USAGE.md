# USAGE — 独立使用指南

任何人或 Agent 可按本文档独立完成一次多库联合检索。说明与提交版本 1.0.0 一致。

## 1. 运行条件

- Python ≥ 3.8，**仅标准库**，无需安装任何依赖，无需网络（离线优先）。
- 可选外部工具：`pdftotext`（PDF 辅助元数据）、无其他。
- 跨平台：Linux（评测沙箱）/ Windows / macOS。脚本强制 UTF-8 输出，容忍 BOM 与 Latin-1 输入。
- 输入：一个目录，含 `case.json`（案例契约）、任务文本、以及各库捕获响应（JSON/JSONL），
  可含 PDF/XML 辅助材料。目录结构不限，inventory 自动清点。

## 2. 快速开始（最小命令序列）

```bash
SKILL_DIR=<本包根目录>            # 评测环境为 /skills/weekly-skill
python3 "$SKILL_DIR/scripts/contract.py" inspect  --case /input/case.json
python3 "$SKILL_DIR/scripts/contract.py" scaffold --case /input/case.json --out /app/output/result.json
python3 "$SKILL_DIR/scripts/federate.py" run --input /input --work /app/work --case /input/case.json
python3 "$SKILL_DIR/scripts/federate.py" screen-sheet --work /app/work
#   → Agent 阅读 screening_sheet.jsonl，将逐条决策写入 /app/work/federation/decisions.jsonl
python3 "$SKILL_DIR/scripts/federate.py" screen-apply --work /app/work
#   → Agent 按 output_contract 将证据装配进 result.json（见 SKILL.md 第 3.6 节）
python3 "$SKILL_DIR/scripts/contract.py" validate --case /input/case.json --result /app/output/result.json
python3 "$SKILL_DIR/scripts/selfcheck.py" --work /app/work --case /input/case.json --result /app/output/result.json
```

完整可复现示例：`python3 examples/minimal/run_example.py --work <临时目录>`
（示例案例与输出均标注为示例，非正式案例答案）。

## 3. 命令参考

### federate.py

| 子命令 | 作用 | 关键参数 |
|---|---|---|
| inventory | 清点输入：角色/来源/格式/sha256/解析状态/缺口 | --input --work |
| normalize | 源适配器 → 统一记录（normalized.jsonl） | --work |
| queries | 查询账目（queries.json） | --work |
| dedup | 去重聚类 + 仲裁队列（clusters.json, arbitration.jsonl） | --work |
| merge | 确定性合并 + 冲突日志（merged.json） | --work |
| coverage | 源×字段矩阵/单源著作/声明缺口（coverage.json） | --work [--case] |
| references | 引文边/语料内匹配/未匹配被引（references.json） | --work |
| status | 阶段汇总 → complete/partial/failed（status.json） | --work |
| run | 依次执行以上全部 | --input --work [--case] |
| incremental | 前后两批 merged.json 变更日志 | --previous --current [--out] |
| screen-sheet | 生成 ~10 条/批筛选工作表 | --work [--batch-size] |
| screen-apply | 应用 decisions.jsonl → 排序结果（screened.json） | --work |
| pdf-meta | PDF 首页文本+DOI（辅助证据，需 pdftotext） | --work |
| xml-refs | Europe PMC 全文 XML ref-list 提取 | --work |

### contract.py

- `inspect --case`：case_id、研究问题候选、output_contract 原文、必需字段名、材料线索。
- `scaffold --case --out [--force]`：早期诚实骨架（全部契约字段 null + status.partial + 填充指引）。
- `validate --case --result`：契约覆盖/case_id/null 须有理由/骨架辅助键须移除。

### selfcheck.py

`--work --case --result [--input]`：身份唯一性、原始指针与字段级 provenance 可解析、
content_hash 确定性、冲突消解完备、仲裁报告、筛选理由、状态诚实性。
退出码 0=通过；报告写入 federation/selfcheck_report.json。

## 4. 输入输出解释

**输入记录**（统一 schema，见 config/field_map.json）：rec_id、source、source_file、
raw_pointer、native_ids{doi,pmid,pmcid,arxiv_id,publisher_id}、title、authors[]、
venue{name,issn,publisher}、dates{issued,published_print,published_online,first_publication,pub_year}、
year+year_semantics、type+type_raw、abstract、volume/issue/pages、references[]、
citation_counts（按源）、flags{retracted,correction,preprint}+flag_evidence、url、
field_provenance（逐字段源+指针+原值）、missing_fields（逐字段原因）、normalization_notes。

**合并著作**（merged.json works[]）：work_id、cluster_id、native_ids、title、authors、
venue（含备选）、year+year_semantics+year_alternatives、dates_by_source、abstract、
references（并集+逐源）、citation_counts（按源）、flags+flag_evidence、
sources[]（source/rec_id/source_file/raw_pointer/query_id）、field_provenance、
fields_missing、dedup_edges（合并证据）、conflicts 关联、content_hash。

**决策文件**（Agent 写入，JSONL）：
- decisions.jsonl：{work_id, decision: include|exclude|borderline, relevance: 0–3, reason}
- arbitration_resolutions.jsonl：{arb_id, decision: merge|keep_separate, reason, resolved_by}

## 5. 配置

- `config/sources.json`：源注册表（检索语法、字段能力、额度、授权、响应形态、身份语义、默认优先级）。
  新增数据库：在此登记 + 在 federate.py 增加适配器（detect_source/extract_records/normalize_record 分支）。
- `config/field_map.json`：跨库字段映射与语义、统一 schema 定义。
- `config/dedup_rules.json`：去重阈值（0.92 自动 / [0.75,0.92) 仲裁 / DOI 守卫 0.60）、
  合并字段优先级、冲突规则、筛选排序规则。修改阈值会改变 rule_version 语义，须同步文档。

## 6. 适用场景与限制

适用：多库捕获响应的联合检索/筛选/合并/覆盖比较；引文追踪（语料内）；增量导入复核；
案例契约自适应的结构化交付。

限制（如实声明）：
- 覆盖以提供的材料为界；不做全球新颖性/最新发表断言。
- 出版商/generic 适配器为启发式，需经 field_provenance 核对；未识别 schema 登记缺口。
- 模糊去重保守：边界对默认分离，需仲裁；不处理全文级实体消解。
- 不做单库全文阅读；PDF 仅首页辅助证据；XML 仅 ref-list 提取。
- 引用计数跨源不可比；预印本与正式发表默认视为不同发表事件。
- 实时检索默认关闭；仅案例明确授权时由 Agent 用可用 HTTP 工具执行并记录，脚本本身不联网。

## 7. 自查与故障排查

1. 运行 `tests/test_edge_cases.py`（33 断言，合成夹具）验证安装完整性。
2. 每次交付前跑 contract validate + selfcheck；FAIL 逐条修复。
3. 常见问题：
   - `run inventory first`：阶段顺序错误，先 inventory。
   - 某文件 0 记录：看 inventory.json 的 source/shape/note；未识别 schema 会登记缺口。
   - 合并结果疑似误并/漏并：查 clusters.json 边证据与 arbitration.jsonl；用裁决文件修正后重跑 dedup+merge。
   - Windows 控制台乱码：脚本已强制 UTF-8；如用管道捕获子进程输出，设 PYTHONIOENCODING=utf-8。
   - 空输入：status=failed 属诚实报告，不是崩溃。

## 8. 维护信息

版本 1.0.0；规则版本 rule_version=1.0.0（输出内嵌）。
提交于 Playground challenge-5c918ff0（多数据库联合检索）。
修改脚本/配置后请重跑测试集与最小示例，保持文档与实现一致。