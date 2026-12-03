# 使用、方法与维护说明

## 1. 独立使用

将本目录作为 Skill 工作副本，设 `SK` 为该目录的绝对路径。输入目录必须包含 `case.json`、`task.md` 和实际材料；以下是本地路径示例，不是正式评测案例：

```bash
python "$SK/scripts/prepare.py" \
  --case ./example-input/case.json --input ./example-input \
  --work ./case-work --output ./case-output --spec ./case-work/spec.json

# 回读 case-work 中的材料，按 docs/SPEC.md 完成 spec.json 后：
python "$SK/scripts/run_case.py" \
  --case ./example-input/case.json --input ./example-input \
  --work ./case-work --output ./case-output --spec ./case-work/spec.json
```

`case.json` 至少包含 `case_id` 和对象形式的 `output_contract`。`task.md` 记录目标图型、指定源文件、尺寸和导出要求。解析阶段与最终图的 `partial` 含义不同：即使材料全部读出，在尚未生成和检查图稿时也不会标记成功。重新执行 `prepare.py` 会清除输出目录中上一轮同名最终产物，防止旧的成功报告与新 stub 混用；需要保留历史版本时应使用新的 work/output 目录。

## 2. 依赖与版本条件

- Python 3.10 及以上；本工作副本使用 Python 3.11 实测。
- 核心清单、CSV/TSV/JSON 绑定、SVG 构建、编辑和核对全部使用标准库，不需要联网。
- PDF 文本按 PyMuPDF、`pdftotext -layout`、pypdf 顺序探测；DOCX 使用 ZIP/XML 提取。无文本层的扫描件不会被臆测或伪造 OCR 结果。
- SVG 导出按 CairoSVG、`rsvg-convert`、Inkscape、PyMuPDF/MuPDF、Chromium/Chrome/Edge 顺序探测。任一后端都必须渲染实际 SVG；不使用简化重绘冒充正式导出。
- PyMuPDF 2.0 已实测：PDF 保持矢量，页面按 96 CSS px/in 与 72 PDF pt/in 换算；PNG 按请求 DPI 形成目标像素并写入 DPI 元数据。对原始 SVG marker 或未几何展开的虚线，PyMuPDF 会被跳过，因为其后端可能静默丢弃这些语义；只有保真后端成功时才可交付。
- Pillow 和 PyMuPDF 可用于独立像素、灰度、PDF 页数与真实 `preview_pdf.png` 检查；`pdffonts` 存在时记录字体嵌入信息。
- 脚本不自动安装软件。若所有导出后端都缺失，交付 SVG 和失败报告，状态为 partial/failed；不得把扩展名改写当作导出。

## 3. 方法分工

处理链为“原始材料与契约 → Agent 审阅的 spec → 确定性 SVG → 真实导出 → 独立核对 → 契约交付”。自动证据候选只用于定位，自动拓扑只用于排版，二者都不形成科研结论。

可复核性由五组记录共同支持：

1. `input_inventory.json` 和源 SHA256 固定输入版本；
2. `spec.json` 固定实体、关系、数据、样式和不确定性的显式决定；
3. `resolved_charts.json` 的 `row_map` 固定源行、公式和值；
4. `content_map.json` 固定最终 SVG ID 与证据/源行的对应关系；
5. `change_records.json`、`export_report.json`、`checks.json` 和 `run_record.json` 固定修改、实际导出和失败。

相同 spec 与输入重复构建的 SVG 必须字节一致。PNG/PDF 不做跨后端字节一致性承诺，因为字体和生成器元数据可能不同；它们必须分别通过实际文件、像素/页数和渲染检查。

## 4. 单命令调试

材料画像：

```bash
python "$SK/scripts/data.py" profile --input ./example-input/measurements.csv --out ./case-work/table-profile.json
```

解析某个已写好的图表面板：

```bash
python "$SK/scripts/data.py" resolve --spec ./case-work/spec.json \
  --panel-id activity-chart --input ./example-input --out ./case-work/chart-resolution.json
```

只生成 SVG 和来源映射：

```bash
python "$SK/scripts/render.py" --spec ./case-work/spec.json \
  --input ./example-input --work ./case-work
```

只导出当前 SVG：

```bash
python "$SK/scripts/export_svg.py" --svg ./case-work/figure/figure.svg \
  --outdir ./case-work/figure --dpi 300 --formats png,pdf --timeout 120
```

这些命令用于定位问题；正式案例应使用 `run_case.py` 以保留完整状态和契约。

## 5. 状态解释

- `success`：实际 SVG、请求导出、第二次 SVG 复现、必需契约字段和机器检查均通过，且没有科学/单位未决项或文字截断。
- `partial`：有真实图稿，但存在未解决的科学不确定性、缺单位、文字截断、导出、源保留或契约问题。
- `failed`：未形成可交付 SVG，或发生阻断性输入/运行错误。

`success` 仍不表示机器证明了论断与引文的语义蕴含；Agent 必须进行最终科学和视觉复核。位图保源编辑可以成功，但能力字段明确区分“原始像素保留”与“仅叠加层可编辑”。

## 6. 可复用与维护范围

可复用资源包括四要素/数据/机制 spec 骨架、Okabe–Ito 配色、显式关系几何、分层语义 ID、数据行级溯源、SVG 编辑操作、导出后端探测和提交预检。资源均按 Skill 相对路径调用，不依赖作者个人目录、API 密钥或手工搬运。

当前边界：

- 支持机制/流程、bar/line、文字面板；不支持任意复杂化学结构绘制、统计显著性检验或自动科研结论。
- 文本宽度使用确定性 CJK/Latin 估算；复杂字体整形仍需查看真实 PNG。无法容纳时记录截断，不静默缩小到不可读。
- SVG 保源核对针对带 ID 的非目标元素语义；无 ID 元素的复杂外部 SVG 和 CSS 动画不在保证范围内。
- 位图编辑保持原始字节，但不会把原图内部文字或物体转换为独立矢量元素。
- 自环机制边需改写为材料支持的不同实体/过程；复杂反馈路线应拆面板或明确布局。

维护修改后必须重新运行合成回归和包预检，并检查默认、非默认画布、SVG 编辑、位图叠加与所有负例。真实固定案例成绩只能由平台评测给出，不在文档中预写。

## 7. 验证命令

```bash
python "$SK/scripts/selfcheck.py"
python "$SK/scripts/precheck.py" --root "$SK"
```

如需在 Skill 目录之外保留合成检查产物用于视觉复核：

```bash
python "$SK/scripts/selfcheck.py" --keep ./synthetic-review
```

`--keep` 目录必须不存在，避免覆盖既有材料。测试成绩不是平台 benchmark 成绩。
