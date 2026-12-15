# SUBMISSION — 多数据库联合检索 Skill（challenge-5c918ff0）

作品：`multi-db-federated-search` Skill v1.0.0（本目录即提交包根目录，`SKILL.md` 为入口）。
公开仓库链接见 `GITHUB_URL.txt`（如缺失则该附加分项按 0 计，其余按原规则）。

## 好任务：解决什么真实问题，为什么值得做

同一科研问题需要查多个学术数据库，而各库的字段、论文身份、返回格式与覆盖范围互不一致。
基础 Agent 的典型做法是把同一条查询原样复制到每个库，把结构不同的响应直接拼接：
同一篇论文以不同标识符出现多次，作者/期刊写法不一，年份语义不等价（Crossref `issued`
是早期已知发表日，Europe PMC `pubYear` 是卷期年），合并后既数不清有多少篇不同论文，
也说不清每条记录来自哪个库、哪个字段被哪库覆盖，缺口被静默吞掉。

本题把判据定在三件事：**可靠归并成不重复、字段可用的记录集；关键字段可追溯到来源库与
原始响应；未覆盖的库与字段能被明确说出来**。这正是系统综述、证据图谱、立项查新等
科研流程的可复核性底线——一份无法核对的清单不能作为科学决策依据。值得做，是因为
它把"检索过了"变成"检索可审计"。

## 好作品：方案怎么用，关键流程、输入输出与适用条件

**形态**：可被 Agent 加载的 Skill（`SKILL.md` + 确定性 Python 管线 + 配置 + 文档 + 示例 + 测试）。
Python ≥ 3.8 仅标准库，无需安装、脚本不联网；跨平台（Linux 评测沙箱/Windows/macOS），
强制 UTF-8 输出，容忍 BOM/Latin-1 输入。评测时安装于 `/skills/weekly-skill`，
输入 `/input/case.json`+`task.md`+材料，工作区 `/app/work`，交付 `/app/output/result.json`。

**关键流程**（SKILL.md 第 3 节给出逐条命令）：

1. `contract.py inspect/scaffold`：解析案例 output_contract（形态自适应），早期写诚实骨架。
2. `federate.py run`：inventory（文件/来源/sha256/解析状态）→ normalize（逐源适配器→统一
   schema，逐字段 provenance+缺失三态）→ queries（查询账目：源/参数/hits/sha256）→
   dedup（标识符精确+标题守卫；受限模糊：相似度≥0.92 且年份兼容且作者兼容；边界对/标识符
   冲突/预印本-正式发表对进入仲裁队列，默认保守分离）→ merge（字段优先级+特则：作者最全、
   摘要最长、年份取早并保留各语义备选、引用计数按源永不跨源求和；冲突显式消解留痕）→
   coverage（源×字段矩阵、单源著作、系统性缺失、声明未提供）→ references（引文边+语料内
   匹配，未匹配被引=缺口不补造）→ status（complete/partial/failed+gaps）。
3. Agent 裁决仲裁（`arbitration_resolutions.jsonl`）、按研究问题逐条筛选并写理由
   （`decisions.jsonl`，排除不删除、可审计），`screen-apply` 确定性排序。
4. 按契约装配 result.json（每字段来自计算证据或记录在案的判断；不可计算→null+理由），
   `contract.py validate` + `selfcheck.py` 质量门（身份唯一性、原始指针/字段级 provenance
   可解析、content_hash 确定性、冲突消解完备、状态诚实性），FAIL 修复后重跑。

**输入输出**：输入为各库捕获响应（Crossref/Europe PMC/出版商/arXiv，JSON/JSONL，可含
PDF/XML 辅助）；输出为 case_id+全契约字段的 result.json 及证据文件（merged/clusters/
coverage/queries/references/status/screened）。每条合并记录沿
**库→查询→原始文件+JSON 指针→归一记录→去重边证据→合并字段 provenance** 全链路可回溯。

**适用条件与边界**：覆盖以提供的材料为界，不做全球新颖性/最新发表断言；不做单库全文阅读、
不绕过服务限制；出版商模式为启发式检测需经 provenance 核对；实时检索默认关闭，仅案例明确
授权时由 Agent 按 `config/sources.json` 的语法/额度执行并记录，失败记为缺口。
增量导入用 `incremental` 子命令输出字段级变更日志。他人可按 `docs/USAGE.md` 独立完成一次
联合检索；`docs/METHOD.md` 给出全部算法规则；`examples/minimal/` 为标注示例的最小调用
（真实公开 API 捕获+可复现运行器+示意输出）；`tests/test_edge_cases.py` 33 断言可随时复核。

## 好效果：对比与证据（均为本地真实运行，非平台分数）

**平台对照**：三个固定案例的基础 Agent/Skill Agent 对照由平台统一运行生成，本包不含
预制答案或预生成的正式结果；以下为本提交在本地可复核的实际运行证据。

**最小示例真实运行**（`examples/minimal/`，2026-12-16 抓取的真实 Crossref/Europe PMC 响应
+1 个标注的出版商形态夹具；运行器 `run_example.py` 可复现）：

| 指标 | 朴素拼接（基础做法，同一输入） | 本 Skill 实际输出 |
|---|---|---|
| 清单条目 | 8 条原始记录直接拼接 | 6 个去重后著作（8 条记录归并） |
| 重复 | Jinek、Cong 各以 2 个标识符重复出现（2/8=25% 冗余），无法自动识别 | DOI 精确合并 2 对，边证据（basis/id/相似度）留痕 |
| 误并防线 | 无；3 条 Faculty Opinions 推荐记录（type=dataset）与 Cong 原文标题高度相似，朴素模糊匹配易误并 | 作者守卫+类型处理保持独立；预印本/正式发表对默认分离入仲裁 |
| 字段可用性 | 各库 schema 混杂，年份语义混淆 | 统一 schema；年份按语义取早并保留备选；4 处冲突（标题变体/期刊名/作者详略）按规则消解且备选保留 |
| 可核验性 | 无来源定位 | 42 个字段级 provenance 指针全部解析通过；content_hash 重算一致；selfcheck 全过 |
| 覆盖缺口 | 静默 | arxiv 声明未提供→显式缺口，status=partial；crossref 缺 pmid/pmcid、europepmc 缺 references 列入系统性缺失；77 条被引文献不在材料中列为缺口未补造 |
| 筛选 | 无依据 | 3 纳入/3 排除，逐条理由绑定研究问题，确定性排序 |

**稳健性测试**：`tests/test_edge_cases.py` **33/33 通过**（合成夹具，运行时生成）：
年份语义冲突、标识符冲突仲裁、模糊自动合并+证据、边界仲裁与裁决生效、双源撤回标记且不删除、
坏 JSON 登记缺口后管线继续、BOM/Latin-1 编码、缺失字段三态、增量变更日志（added/updated/
unchanged）、**字节级确定性重跑**、空输入诚实 failed 不补造、预印本分离、作者守卫、
筛选缺理由判 invalid/未覆盖显式报告。

**效率**：重活全部由确定性脚本完成，模型只做契约解析/筛选/仲裁/装配，SKILL.md 规定
≤25 次模型请求的目标与"禁止整份原始响应入上下文"的纪律，适配 64 请求/900 秒预算；
重复运行零返工（确定性），增量导入免手工拼表。

**诚实声明**：上表"朴素拼接"列为同一输入下基础做法的确定性推演（8 条记录、2 对重复可直接
从材料数出），非平台白板；平台固定案例的实际增益以平台对照运行为准。本包所有数字均来自
上述真实本地运行，可复现。