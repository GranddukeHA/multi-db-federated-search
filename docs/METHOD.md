# METHOD — 多数据库联合检索联邦管线方法说明

Version 1.0.0 (rule_version in outputs). 本文档描述 `scripts/federate.py` 的实际算法与规则，
与 `config/*.json` 一一对应；所有行为可在 `tests/test_edge_cases.py` 中复核。

## 1. 总体架构

```
/input (case.json, task.md, materials/*)
   │  inventory        文件清点：角色/来源/格式/sha256/解析状态
   ▼
normalize              按源适配器 → 统一记录 schema（逐字段 provenance + 缺失原因）
   │  queries          从响应内嵌元数据提取查询账目（source, params, hits, returned）
   ▼
dedup                  标识符精确匹配（带标题守卫）→ 受限模糊匹配 → 仲裁队列
   ▼
merge                  簇内按字段优先级/特则合并；冲突显式消解并保留备选
   │  coverage         源×字段填充矩阵、单源著作、系统性缺失、声明未提供
   │  references       引文边构建与语料内匹配；未匹配被引文献 = 覆盖缺口
   ▼
status                 各阶段状态汇总 → complete | partial | failed + gaps
```

模型（Agent）只承担四类判断：契约解析与结果装配、相关性筛选、仲裁裁决、缺口表述。
其余全部由确定性脚本完成，保证可重复、可审计、低 token 成本。

## 2. 源检测与适配器

- **Crossref**：`message.items[]`（work-list）或 `message`/裸 work 对象。
- **Europe PMC**：`resultList.result[]` 或含 `pmid/pmcid`+`authorString/journalTitle` 的单记录。
- **publisher**：启发式——含 title/doi 类键的 JSON 对象，或 `article/metadata/record/data/result/item`
  包装；检测依据与置信注记写入 inventory。出版商模式不统一，启发式结果必须经 provenance 核对。
- **arxiv**：Atom-JSON feed；通用 JSON 记录数组按 generic 处理。
- 无法识别的 JSON：登记 `unrecognized_schema` 缺口，不猜测、不丢弃。

每条原始记录定位到 **文件 + JSON Pointer**（如 `/message/items/3`），统一记录的
`field_provenance` 进一步给出字段级指针（`field_pointer`）。

## 3. 字段归一与语义

标识符：DOI 去 URL 前缀、小写、正则截取 `10.\d{4,9}/\S+`；PMID 仅数字；PMCID 统一 `PMC` 前缀；
arXiv id 去版本后缀用于身份匹配（版本保留在原始值）。

标题：NFKC → 去 HTML/JATS 标签 → 空白折叠（显示保留原大小写）；匹配用 casefold+去标点。

作者：Crossref given/family/ORCID/affiliation 结构化直取；Europe PMC authorList 优先，
authorString（"Smith J, Doe A"）启发式解析并注记；出版商字符串/对象列表启发式解析并注记。

**年份语义是跨库不等价的核心字段**：
- Crossref `issued` = 最早已知发表日期（在线或印刷取早）；`published-print`/`published-online` 分列。
- Europe PMC `pubYear` = 卷期年；`firstPublicationDate` = 首次（常为在线优先）日期。
- 合并规则 `earliest_publication_year`：取各语义年份最小值，记录提供该值的源与语义；
  所有备选（值+语义+源+指针）保留于 `year_alternatives`；≥1 年差异登记为冲突。
  这避免了"在线 2020 / 卷期 2021"被静默覆盖或误判为不同论文。

缺失三态：`not_provided_by_source`（该源 schema 无此字段，如 Crossref 无 PMID）、
`empty_in_source`（字段存在但为空）、`unparsed`（存在但解析失败）。
合并字段为 null 当且仅当所有源都未提供，且逐源记录原因。

类型：统一词表 journal-article / proceedings-article / preprint / book-chapter / book /
report / dataset / other；未映射类型保留 raw 并注记。Crossref `posted-content` → preprint；
Europe PMC `source=PPR` 或 pubType 含 Preprint → preprint。

撤回/更正：Crossref `update-to[].type ∈ {retraction, withdrawal}`；Europe PMC
`commentCorrectionList` 类型含 Retraction/Correction，或标题以 Retraction/Withdrawn 开头；
出版商 retracted 字段。任一源标记即置位，证据逐源保留，记录不删除。

引用计数：`is-referenced-by-count`（Crossref 语料）与 `citedByCount`（Europe PMC 语料）
语义不同，**永不跨源求和/平均**，按源保留。

## 4. 去重算法（可解释、保守、确定性）

1. **标识符精确边**：共享归一化 DOI/PMID/PMCID/arXiv-id → 同一著作。
   **守卫**：共享 DOI 但归一化标题相似度 < 0.60 → 不合并，进入 `identifier_conflict`
   仲裁（可能是 DOI 复用、元数据错误或撤回通知共享 DOI）。
2. **模糊边**：≤300 条全配对；更大语料按标题前 4 显著词与年份分块。
   相似度 = difflib.SequenceMatcher（归一化标题）。
   自动合并条件：sim ≥ 0.92 且年份兼容（|Δ|≤1 或缺失）且作者兼容
   （≥1 共同姓氏，或一方无作者）。前缀包含且 sim ≥ 0.85 视为候选。
   sim ∈ [0.75, 0.92) → `fuzzy_borderline` 仲裁。
   **作者守卫**：双方作者列表非空且零重叠 → 禁止模糊合并（同名论文不同作者的误并防线）。
   **预印本守卫**：一方 preprint 另一方非 preprint → `preprint_published_pair` 仲裁，
   默认分离（不同发表事件；仅在案例明确要求 work 级折叠时裁决合并）。
3. **仲裁**：队列写入 `arbitration.jsonl`；Agent/人工以
   `arbitration_resolutions.jsonl`（arb_id, decision, reason）裁决；重跑 dedup+merge 生效。
   未裁决默认 keep_separate，并在 status 中报告。
4. **确定性**：记录按 rec_id 排序；并查集按排序边序合并；簇/著作 ID 由内容哈希导出
   （work_id = "W"+sha1(排序标识符集 或 归一化标题+年份)[:12]），不含时间戳/随机量。
   每条合并边记录证据（basis、匹配标识符、相似度、年份检查、作者重叠）。

## 5. 合并与冲突消解

字段优先级（config/dedup_rules.json）：DOI/title/venue 等 Crossref > publisher > Europe PMC；
PMID/PMCID Europe PMC 优先；authors 取**最完整**（有姓氏的作者数，平局按源优先级）；
abstract 取最长非空；references 按 DOI（否则 key/标题/原文哈希）并集，逐源 provenance；
citation_counts 按源字典；flags 任一源为真即真。

冲突定义：两源对同一标量字段给出不同非空归一化值。消解：按字段规则取值，
冲突条目记录 {field, values(含源/记录/指针), resolved_value, rule, note}，备选值全部保留。
venue 全名 vs 缩写、作者列表详略、年份语义差异是三类高频冲突，均按此处理。

## 6. 覆盖比较与缺口

- 源×字段填充率矩阵（13 个关键字段）；填充率 0 的字段 = 该源系统性缺失
  （如 Crossref 无 PMID/PMCID，Europe PMC lite/core JSON 无 deposited references）。
- 单源著作清单（只在单库收录的文献）。
- 案例声明但材料未提供的源 → `declared_but_unavailable`，状态 partial。
- 引文图：被引文献不在语料内 → `unmatched_cited_works`（覆盖缺口，不补造）。

## 7. 失败降级与诚实状态

每阶段写 status_<stage>.json（ok/degraded/failed + gaps）。汇总规则：
无记录 → failed；存在缺口/未决仲裁/未筛记录 → partial；否则 complete。
坏文件（JSON 解析失败）登记缺口后管线继续；BOM 容忍；非 UTF-8 回退 Latin-1 并注记；
空输入产出诚实 failed 状态与零记录，不崩溃、不补造。

## 8. 筛选与排序（Agent 判断，脚本编排）

脚本生成 ~10 条/批的紧凑筛选工作表（标题/期刊/年/类型/首作者/摘要片段/源/标记）。
Agent 对每条给出 include|exclude|borderline + relevance(0–3) + 与案例研究问题绑定的理由。
排除记录保留在候选集中附排除理由（可审计过滤，非删除）。
排序：tier → relevance 降序 → 证据强度（源数+标识符完备度）降序 → 年降序 → work_id。
缺理由/未知 work_id 的决策判为 invalid；未覆盖著作显式报告。

## 9. 增量导入与迭代

work_id 与 content_hash（核心字段哈希）稳定：同一批输入重跑字节级一致（已测试）。
`incremental` 子命令按 work_id 对齐前后两批 merged.json，输出
added/removed/updated(字段级)/unchanged 变更日志，支持组织方本地增量导入状态的复核。

## 10. 与基础 Agent 的差异（能力边界）

基础 Agent 典型行为：同一查询复制到各库 → 拼接 → 无法去重/无法回溯/缺口静默。
本 Skill 的差异能力：逐源查询账目与语法/额度文档、字段语义映射表、带守卫的可解释去重、
仲裁入口、确定性冲突消解合并、字段级 provenance、覆盖矩阵与显式缺口、增量变更日志、
契约自适应装配与自检门。边界：不做单库全文阅读、不绕过服务限制、不声称全球覆盖；
出版商模式为启发式检测需人工核对；模糊阈值保守，宁可仲裁不冒进。