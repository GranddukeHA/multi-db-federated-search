# Minimal invocation example（最小调用示例 — 示例，非正式案例）

> **EXAMPLE / 示例声明**：本目录的案例定义（`input/case.json`，case_id `demo-minimal-001`）、
> 筛选决策（`decisions_example.json`）与输出（`example_output/result.json`）均为**示意**，
> 用于说明接口与完整使用流程，不是平台三个固定案例的答案，也不冒充正式测评结果。

## 输入

- `input/case.json` — 合成案例：研究问题为「2012–2013 年确立可编程 CRISPR-Cas9 基因组编辑的
  奠基论文及其跨库书目身份」；声明源 crossref/europepmc/publisher/arxiv；禁止联网；
  output_contract 含 5 字段：merged_records, dedup_report, coverage_report, evidence, status。
- `input/task.md` — 示例任务文本。
- `input/materials/` — 6 份响应文件：
  - `crossref_search_cong.json`、`crossref_work_jinek.json`、`crossref_work_cong.json`、
    `europepmc_search_jinek.json`、`europepmc_search_mali.json`：
    **2026-12-16 抓取自 Crossref / Europe PMC 公开 API 的真实响应**（作为示例材料使用）。
    其中 Crossref 书目查询真实返回了 3 条 Faculty Opinions 推荐记录（type=dataset）而非原文，
    示例保留该噪声以展示类型处理与作者守卫。
  - `publisher_record_cong.json`：**出版商形态接口夹具**，由真实 Crossref 元数据
    （DOI 10.1126/science.1231143）构造，文件内 `_fixture_note` 已注明；非捕获的出版商响应。

## 调用方式（完整流程，可复现）

```bash
python3 examples/minimal/run_example.py --work <任意临时目录>
```

运行器依次执行（与 SKILL.md 工作流一致）：

1. `federate.py run --input input --work <work> --case input/case.json`
2. `federate.py screen-sheet` → 写入示例决策 `decisions.jsonl` → `screen-apply`
3. `contract.py scaffold`（早期诚实骨架）
4. 按示例契约映射从证据装配 `result.json`
5. `contract.py validate` + `selfcheck.py`（质量门）

## 示意输出（EXAMPLE OUTPUT）

`example_output/result.json` 由上述真实运行产生，要点：

- 8 条原始记录 → **6 个去重后著作**：Jinek 2012（Crossref+Europe PMC，DOI 精确合并）、
  Cong 2013（Crossref+出版商夹具，DOI 精确合并）、Mali 2013（仅 Europe PMC）、
  3 条 Faculty Opinions 推荐（独立，type=dataset，作者守卫阻止了与 Cong 原文的模糊误并）。
- 4 处字段冲突按规则消解并保留备选（标题大小写/连接符变体、期刊名、作者详略）。
- 覆盖报告：crossref 系统性缺失 pmid/pmcid；europepmc 缺失 references；
  **arxiv 声明但材料未提供 → 显式缺口**，status=partial（诚实部分完成）。
- 引文图：79 条引文边，Cong→Jinek、Cong→Mali 两条语料内精确 DOI 匹配；
  77 条被引文献不在材料中 → 列为覆盖缺口，未补造。
- 筛选：3 纳入（奠基论文，relevance=3）/ 3 排除（推荐记录，附理由），排序确定。
- 自检：契约 5 字段全覆盖；42 个字段级 provenance 指针全部可解析；content_hash 一致。

## 预期复核方式

任何人可用相同输入重跑运行器，得到字节级一致的 merged.json（确定性已测试），
并沿 `sources[].source_file + raw_pointer` 回到原始响应逐字段核对。