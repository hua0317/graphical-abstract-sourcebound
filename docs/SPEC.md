# `spec.json` 规格

## 1. 顶层结构

规格是 Agent 对当次材料作出的显式科学绘图决定，不是自动生成的科研答案。必须使用 UTF-8 JSON，数值有限，不使用注释或 NaN。

```json
{
  "schema_version": "source-bound-ga/3.0",
  "case_id": "与 case.json 一致",
  "mode": "abstract",
  "canvas": {
    "width": 1600,
    "height": 900,
    "dpi": 300,
    "background": "#FFFFFF",
    "font_family": "Arial, Noto Sans CJK SC, sans-serif",
    "exports": ["png", "pdf"]
  },
  "layout": "hero",
  "title": null,
  "narrative": {},
  "panels": [],
  "evidence": {},
  "edit": {"source_file": "", "operations": [], "overlays": []},
  "contract_values": {},
  "uncertainties": [],
  "human_confirm": [],
  "limitations": []
}
```

画布范围：宽 640–5000、高 400–3000 CSS px，72–1200 dpi；目标图像不得超过 100 百万像素。`exports` 至少包含 `png` 或 `pdf`，本题通常两者都需要。`layout` 可选 `hero/balanced/data_focus`。`title` 为 `null` 或 `{ "text": "…", "eid": "E…" }`。

## 2. 证据与四要素

证据键为稳定 ID，值必须含相对输入路径、真实定位和保存在 `text_sources.json` 中的逐字原文：

```json
"evidence": {
  "E01": {
    "source_file": "paper.pdf",
    "locator": "page 2",
    "quote": "Activin A increased reporter activity in treated cells."
  }
}
```

`quote` 必须回读上下文后复制。排版归一仅用于定位，不会把近似语义当作同一句话。同一来源的相同数字不能代替对特定论断的支持。`task.md` 作为带 SHA256 的 `workorder_text_source` 保存，可用于支持明确要求的文字、样式和结构编辑；工单不能替代论文对科学机制或结果的证据。

```json
"narrative": {
  "problem": {"text": "How activin A regulates the reporter", "eid": "E01"},
  "method": {"text": "Cells received activin A or inhibitor B", "eid": "E02"},
  "result": {"text": "Reporter activity increased under activin A", "eid": "E03"},
  "conclusion": {"text": "The data support pathway involvement", "eid": "E04"}
}
```

每个非空角色还需至少一个同 `role` 面板。仅在完整材料审查后确实没有该要素时，才写：

```json
"conclusion": {"status": "not_in_material", "reason": "The supplied record reports no conclusion."}
```

`uncertainties` 记录尚未解决的科学不确定性；`human_confirm` 记录需要人工决定的事项。任何这类事项都会阻止无保留的 `success`，这是预期行为。

## 3. 文本、机制与流程面板

文本面板：

```json
{
  "id": "takeaway",
  "role": "conclusion",
  "kind": "text",
  "title": "Interpretation",
  "eid": "E04",
  "items": [{"text": "Further perturbation is required", "eid": "E04"}]
}
```

机制或流程面板：

```json
{
  "id": "pathway",
  "role": "method",
  "kind": "mechanism",
  "title": "Perturbation pathway",
  "eid": "E02",
  "nodes": [
    {"id": "a", "label": "Activin A", "kind": "molecule", "rank": 0, "lane": "upper", "compartment": "extracellular", "eid": "E02"},
    {"id": "r", "label": "Reporter", "kind": "process", "rank": 1, "lane": "upper", "compartment": "cell", "eid": "E02"}
  ],
  "edges": [
    {"id": "activation", "source": "a", "target": "r", "relation": "activates", "putative": false, "label": "reported", "eid": "E03"}
  ]
}
```

节点 `kind` 为 `molecule/process/sample/cell/organelle`。`rank` 是阅读列，`lane` 是同列排序；二者不是实验变量。未写时采用稳定拓扑。`compartment` 表示真实空间区室，不得仅用于装饰分组。

关系语义固定为：

| `relation` | 几何与使用条件 |
|---|---|
| `activates` | 有向箭头；材料支持激活或上游促进 |
| `inhibits` | T 形端；材料支持抑制 |
| `binds` | 无向结合线，不表示激活 |
| `transport` | 有向转运箭头 |
| `undirected` | 无向关系；结合 `putative:true` 表示相关性或假设 |

每条边必须显式写出 `putative:true/false`，省略会被拒绝，避免默认形成确定因果。`putative:true` 表示未确立或假设，使用虚线并在图例说明。`label` 可选。自环不受支持，应改成材料中实际存在的不同实体或过程。

比例尺可写 `scale_bar: {"label":"100 μm","eid":"E05"}`，但 E05 必须支持像素—物理尺度标定；仅知道图像中有“100 μm”字样而不知道当前像素映射时，不应重画比例尺。

## 4. 真实数据图表面板

```json
{
  "id": "activity-chart",
  "role": "result",
  "kind": "chart",
  "title": "Reporter activity",
  "eid": "E03",
  "chart": {
    "type": "bar",
    "x_label": "Treatment",
    "y_label": "Reporter activity",
    "unit": "a.u.",
    "show_values": true,
    "data": {
      "file": "measurements.csv",
      "x_column": "condition",
      "y_column": "activity",
      "group_column": "treatment",
      "filters": [{"column": "endpoint", "equals": "24h"}],
      "category_order": ["control", "treated"],
      "aggregation": "mean",
      "error": {"kind": "se"}
    }
  }
}
```

必填绑定决定：

- `file`：输入目录内的 CSV、TSV 或 JSON；禁止绝对路径和 `..` 逃逸。
- `x_column/y_column`：真实列名；`group_column` 无分组时显式写 `null`。
- `filters`：不筛选时写 `[]`；每条只允许 `column + equals` 精确匹配。
- `aggregation`：`none/mean/median/sum`。`none` 遇同系列同类别重复立即失败；缺失单元格不会补零。
- `category_order`：可选；未列出的已观察类别不会被悄悄删除。
- `series_name`：仅无分组时可用，默认取 `y_column`；有分组时由源组值命名。

误差定义：

| `error.kind` | 条件与含义 |
|---|---|
| `none` | 不画误差线，可省略整个 `error` |
| `sd` | 重复观测样本标准差，$n\geq 2$ |
| `se` | 样本标准差除以 $\sqrt n$，$n\geq 2$ |
| `ci95` | $1.96\times SE$ 的正态近似，不是精确 Student-t 区间 |
| `source_column` | 另给 `column`，只在 `aggregation=none` 时逐行读取，避免错误传播 |

均值或其他聚合是否适合实验设计由 Agent 依据材料决定，脚本不会自动选择。每个类别—系列单元格的源行号/JSON 指针、原始值、$n$、公式和结果进入 `row_map`；第二次独立重算不一致会阻止成功。最终 SVG 还会核对柱高比例、折线仿射映射和显示值，图内注明 `Mean ± SE, n=…/cell` 等实际误差定义。

单位缺失时保留空字符串并将状态降级。不要从数值大小、列名或领域标签猜单位。

## 5. 既有 SVG 保源编辑

将顶层改为 `mode:"edit"`，并精确指定源文件：

```json
"edit": {
  "source_file": "source/figure03.svg",
  "operations": [
    {"type": "set_text", "target": "title", "text": "Revised title", "reason": "Workorder item 2", "eid": "E01"},
    {"type": "set_fill", "target": "treated-box", "value": "#E69F00", "reason": "Workorder legend"},
    {"type": "set_stroke", "target": "edge-1", "value": "#0072B2", "reason": "Workorder item 3"},
    {"type": "move", "target": "label-1", "dx": 12, "dy": -4, "reason": "Remove overlap"},
    {"type": "set_marker", "target": "edge-1", "marker": "arrow-existing", "position": "marker-end", "reason": "Direction specified in workorder"},
    {"type": "delete", "target": "obsolete-key", "allow_delete": true, "reason": "Explicitly requested removal"}
  ],
  "overlays": []
}
```

`target` 也可写 `target_id`。每次操作只能命中一个 ID。`set_text` 直接修改目标内唯一可见的 `<text>/<tspan>` 宿主并检查最终文字；`set_fill/set_stroke` 更新授权子树中实际绘制元素的内联样式，避免组属性被子路径覆盖。`move` 在原 `transform` 后追加平移。科学内容或编码相关的 `set_text/set_fill/set_stroke/set_marker/delete` 以及 `arrow/inhibition` 叠加均必须有 `eid`；仅几何整理可显式写 `purpose:"layout_only"`。

新 marker 只有在 `allow_new_definition:true` 且 `definition` 为完整 `<marker id="…">…</marker>` XML 时才允许。未授权删除、0 个命中、多重命中和失效引用都会失败。

核对以“非目标 ID 的规范化 XML 不变”为标准，不宣称 XML 字节完全不变。原文件 SHA256、每项 before/after 和语义哈希均进入修改记录。

## 6. 位图底图与叠加编辑

`source_file` 为 PNG/JPEG 时，`operations` 必须为空。原图字节直接嵌入，不重新压缩；坐标使用源图像素：

```json
"edit": {
  "source_file": "source/figure03.png",
  "operations": [],
  "overlays": [
    {"id": "key-label", "type": "label", "x": 30, "y": 24, "width": 240, "height": 34,
     "text": "Treatment", "font_size": 20, "fill": "#0072B2", "eid": "E02", "reason": "Workorder label"},
    {"id": "activation-arrow", "type": "arrow", "x": 120, "y": 90, "x2": 280, "y2": 130,
     "stroke": "#0072B2", "reason": "Direction stated in source", "eid": "E03"},
    {"id": "region", "type": "rect", "x": 40, "y": 180, "width": 160, "height": 90,
     "stroke": "#E69F00", "fill": "none", "reason": "Highlight requested region"},
    {"id": "stop", "type": "inhibition", "x": 200, "y": 300, "x2": 310, "y2": 300,
     "stroke": "#D55E00", "reason": "Inhibition stated in source", "eid": "E04"}
  ]
}
```

叠加类型只有 `label/arrow/rect/inhibition`。位图没有被矢量化，因此 `fully_vector=false`、`raster_base_editable=false`；成功状态只表示原始像素保留和叠加层可编辑，不表示每个原始像素元素可独立编辑。

## 7. 原始输出契约

`case.output_contract` 原样保留。已实现的精确别名包括：

- `editable_source/editable_svg/source_svg/figure_svg/edited_svg`；
- `edit_report`：真实的 `change_records.json` 文件及编辑/保源记录；
- `export_artifact/export_artifacts/exported_files/figure_exports`；
- `content_map/content_mapping`；
- `compliance_checks/checks/check_report`；
- `exceptions/sources/evidence/uncertainties/change_records/human_confirm` 等同名字段。

其他字段必须在 `contract_values` 中用原字段名显式提供：

```json
"contract_values": {
  "figure_caption": "Source-supported caption written for this case",
  "review_notes": ["Actual visual review completed against the supplied materials"]
}
```

不得把预期的文件路径、人工确认或检查结论写成 `contract_values` 来绕过实际失败。未知字段默认 `null + partial`，不会用模糊字段名匹配冒充完成。
