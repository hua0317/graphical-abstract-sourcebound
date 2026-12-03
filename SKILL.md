---
name: graphical-abstract
description: 依据论文、实验记录、真实数据表或既有科研图生成与编辑单页图形摘要（Graphical Abstract、图文摘要、TOC figure），交付来源可核验的分层可编辑 SVG、真实 PNG/PDF 和 result.json。用于“画图形摘要”“把研究材料整理成问题—方法—结果—结论图”“按真实数据绘制结果面板”“编辑 figure03/既有 SVG/位图并保留未修改内容”。采用 Agent 科学审阅的显式 spec、确定性绘图、独立数据/引文/导出核对；不适合论文正文写作、统计分析、实验设计、无来源的机制臆造或脱离原始材料的纯艺术创作。
---

# 来源约束的图形摘要

## 1. 目标与边界

把当次实际材料转换成一张可读、可改、可复核的图，而不是根据文件名套用答案。研究问题、方法、核心结果和结论由 Agent 回读材料后写入 `spec.json`；脚本只负责解析、稳定排版、真实数据映射、保源编辑、导出和机器核对。

本 Skill 不做统计分析、显著性推断或实验设计。均值、中位数、求和及 SD/SE/近似 CI95 仅在任务或源文明确需要时作为图表数据整理使用；不得自行选择聚合方式制造结论。机器检查能证明文件、数值、引文定位和几何的一致性，**不能替代科学语义判断**。

## 2. 正式运行约定

- Skill 目录：`/skills/weekly-skill`，下文为 `$SK`。
- 原始输入：`/input/case.json`、`/input/task.md` 及材料文件。
- 工作目录：`/app/work`；最终交付：`/app/output`。
- 必须保留 `case_id`、原始 `output_contract` 的全部字段、真实状态、来源、不确定性、修改记录和实际产物。
- 默认画布为 1600×900 CSS px、300 dpi；若工单指定尺寸、格式、语言、字体或图型，以工单为准并在 `spec.canvas` 明确设置。不要为迎合错误的领域标签补造内容。
- 900 秒总预算内先保留诚实部分结果，再改进图稿；不得虚构基准得分、软件状态或人工确认。

## 3. 最短执行路径

### 第一步：读契约并解析真实材料

```bash
SK=/skills/weekly-skill
python $SK/scripts/prepare.py \
  --case /input/case.json --input /input \
  --work /app/work --output /app/output --spec /app/work/spec.json
```

`prepare.py` 一启动即写出 `partial` 的 `result.json`，之后生成：

- `summary.json`：任务原文、输入版本和警告；
- `input_inventory.json`：材料路径、大小和 SHA256；
- `text_sources.json`：带真实页码或段落定位的提取文本；
- `evidence_candidates.json`：机械候选句，仅供回读，不是科研结论；
- `data_profiles.json`：全表字段、缺失、重复键和数值范围；
- `figure_sources.json`：既有 SVG 的 ID/文字/资源或位图尺寸。

退出码 2 表示材料解析有警告；先读警告，不得忽略。已有 `spec.json` 不会被覆盖。

### 第二步：Agent 回读材料并编写 spec

先读 `/input/task.md`、`/input/case.json`、`summary.json`，再按任务需要回读全文上下文、完整数据画像和源图结构。按照 [docs/SPEC.md](docs/SPEC.md) 填写 `/app/work/spec.json`；骨架字段不得留空后冒充完成。

路由只有两类：

1. `mode=abstract`：从材料生成四要素单页摘要。每个角色至少由一个面板承载；材料确实缺失时使用 `not_in_material` 并说明理由。
2. `mode=edit`：任务要求修改既有图时，`edit.source_file` 必须精确指定工单目标和实际文件。禁止生成一张替代图后改称“保源编辑”，禁止默认选择字典序第一个 SVG。

图表必须显式绑定文件、列、筛选、分组和聚合。重复类别在 `aggregation=none` 时是错误，不得静默取首行。每条科学陈述、实体、关系和修改均引用 `evidence` 中的真实来源定位与原文；`inferred` 不能绕过证据门禁。相关性或假设关系使用 `undirected` 或 `putative=true`，不得画成已证实因果。

### 第三步：渲染、真实导出、独立核对和交付

```bash
python $SK/scripts/run_case.py \
  --case /input/case.json --input /input \
  --work /app/work --output /app/output --spec /app/work/spec.json
```

该命令依次完成 spec/引文核对、确定性 SVG 构建、图表重算比对、源保留核对、PNG/PDF 导出与实测、第二次 SVG 字节复现、契约字段映射和最终产物哈希。退出码：

- `0`：`status=success`，仍需执行下面的视觉复核；
- `2`：已保留真实部分产物，但科学不确定性、单位、截断、导出或契约有未解决项；
- `1`：未形成可交付 SVG 或发生失败。

不要通过删除检查、改写报告或接受空字段来追求退出码 0。修复 spec 后重跑同一命令。

## 4. 科学内容与图面规则

### 四要素与视觉主线

- `problem`：研究对象、缺口或需要回答的问题，不写材料未提出的宏大背景。
- `method`：关键样本、处理、机制或技术路线；空间层级与方向必须来自材料。
- `result`：优先呈现任务指定的核心对比或真实数据，不自动选择“最大柱”作为结论。
- `conclusion`：只概括证据支持的范围；假设、相关性和材料缺失不得改写为确定结论。

默认 `hero` 布局把问题与结论放在横向短区，把方法和结果放在中部主视觉区；`data_focus` 扩大数据结果，`balanced` 用于四区信息量相近的情况。正文避免长段复制，完整上下文留在来源文件而非挤进图内。

### 实体、关系与辅助信息

- 节点类型：`molecule/process/sample/cell/organelle`；区室用 `compartment`，排序用显式 `rank/lane` 或稳定拓扑。
- 关系类型：`activates/inhibits/binds/transport/undirected`。箭头、T 形抑制端和虚线均使用显式几何，保证 SVG 与 PNG/PDF 一致。
- 图例只显示实际使用的视觉语义；数据单位写入 `unit` 和轴标签。材料未给单位时保留未知并降级，禁止猜测。
- 比例尺只有在材料提供真实标定时才能加入；不得用固定像素长度冒充物理尺度。
- 使用 Okabe–Ito 色系并辅以形状、线型和文字，不仅靠颜色区分类别。

### 源保留编辑

SVG 支持 `set_text/set_fill/set_stroke/set_marker/move/delete`，每个目标 ID 必须唯一；删除还需 `allow_delete=true`。脚本保存目标前后值、语义哈希、原因和证据，并检查非目标 ID 的规范化 XML 未改变。相对图片资源内嵌以防丢图。

PNG/JPEG 采用“原始字节不变底图 + 可编辑叠加层”。位图本体没有矢量化，结果必须保留 `raster_base_editable=false` 和限制说明，不能宣称全元素均可编辑。

## 5. 必须执行的最终复核

1. 打开 `/app/output/figure.png`，必要时对照 `preview_pdf.png` 与 `figure_gray.png`。检查裁切、重叠、字号、图例、箭头/T 端/虚线、单位和结论范围。
2. 对照原始论文或记录检查每个实体和方向；对照源表检查每个类别、系列和值；编辑任务对照原图检查未修改区域。
3. 读取 `checks.json`、`export_report.json`、`change_records.json` 和 `result.json`。确认所有引用的文件存在，PNG/PDF 是本次真实导出，契约字段非空且类型符合原说明。
4. 若发现问题，修改 spec 并重跑；不要把机器 `pass` 当作免除视觉和科学复核的理由。无法看图或无法确认的项目写入 `uncertainties/human_confirm` 并降级。

## 6. 输出文件

`/app/output/` 至少保留存在的真实文件：

| 文件 | 内容 |
|---|---|
| `result.json` / `result.md` | 原始契约、case_id、状态、来源、不确定性、能力和产物哈希 |
| `figure.svg` | 分层、语义 ID、文字可编辑的源文件 |
| `figure.png` / `figure.pdf` | 实际后端渲染并独立检查的导出件 |
| `spec.json` | 本次科学内容与数据绑定的可重跑规格 |
| `content_map.json` | 最终 SVG 真实 ID 到证据或源数据行的映射 |
| `checks.json` | 引文、数值、布局、源保留、导出和契约核对 |
| `export_report.json` | 后端版本、请求与实测 DPI/像素、PDF 页和字体信息 |
| `change_records.json` | 输入版本、排版决定或逐项编辑前后记录 |
| `run_record.json` | 真实阶段、耗时和错误，不含虚构成绩 |

## 7. 异常与预算

| 情况 | 处置 |
|---|---|
| 材料缺关键内容或扫描件无文本 | 明确缺失与限制，保留 partial，不补造 |
| 实体或方向有歧义 | 回读上下文；仍不明则删减或记录人工确认，不猜方向 |
| 重复数据、非法数值、缺单位 | 拒绝静默映射；显式聚合或说明，缺单位不得 success |
| 文字溢出 | 精简文字、调整布局或画布；截断会保留全文并阻止 success |
| 字体缺失 | 使用实际可用字体并重导出，检查乱码；无法确认则 partial |
| 导出后端失败 | 保留 SVG 和每次后端错误，绝不改名伪造 PNG/PDF |
| 契约含未知字段 | 在 `spec.contract_values` 按原字段说明显式填写；否则保持 null+partial |
| 时间不足 | 冻结最小四要素或指定编辑，优先 SVG、真实导出、检查和 result，不做额外装饰 |

建议在 600 秒前形成首版 SVG，720 秒前完成首次导出，剩余时间只修复核对和视觉问题。`run_case.py` 默认脚本预算 780 秒并预留最终组装时间；Agent 的 spec 阅读与撰写也应纳入整体 900 秒安排。

## 8. 可复用资源与验证

- [docs/USAGE.md](docs/USAGE.md)：依赖、独立调用、输出和限制。
- [docs/SPEC.md](docs/SPEC.md)：字段、数据绑定、编辑操作和契约适配。
- [docs/VALIDATION.md](docs/VALIDATION.md)：实际合成回归、视觉复核、模拟编辑和未消除风险。
- [examples/minimal_example.md](examples/minimal_example.md)：明确标注的合成最小示例，非正式案例答案。
- `scripts/selfcheck.py`：合成正反例，含真实 PNG/PDF 导出、缺单位、重复值、错误证据、未知契约、源编辑、位图叠加和复现检查。
- `scripts/precheck.py`：提交文件的类型、大小、frontmatter、引用和凭据检查。

本地开发验证（不是正式评分）：

```bash
python $SK/scripts/selfcheck.py
python $SK/scripts/precheck.py --root $SK
```
