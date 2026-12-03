# 最小调用示例（合成，非正式案例结果）

本示例使用 [`synthetic/`](synthetic/task.md) 中的短篇合成研究描述和 6 行合成测量数据，演示从输入到完整交付的接口。它不是组织方固定案例、白板或预生成正式答案。

## 输入

- `case.json`：`case_id=synthetic-reporter-demo`，包含 5 个常见 `output_contract` 字段；
- `task.md`：要求四要素单页摘要、SVG、300 dpi PNG 和单页 PDF；
- `paper.md`：4 段明确标注为 synthetic 的研究描述；
- `measurements.csv`：Control 与 Treated 各 3 个重复；
- `spec.json`：Agent 回读上述材料后形成的示例规格，绑定 4 条原文证据和 CSV 行。

## 调用

设 `SK` 为 Skill 根目录，在工作目录执行：

```bash
python "$SK/scripts/prepare.py" \
  --case "$SK/examples/synthetic/case.json" \
  --input "$SK/examples/synthetic" \
  --work ./demo-work --output ./demo-output \
  --spec ./demo-work/generated-spec-skeleton.json

python "$SK/scripts/run_case.py" \
  --case "$SK/examples/synthetic/case.json" \
  --input "$SK/examples/synthetic" \
  --work ./demo-work --output ./demo-output \
  --spec "$SK/examples/synthetic/spec.json"
```

`prepare.py` 不覆盖示例 spec；这里将自动骨架另写为 `generated-spec-skeleton.json`，正式运行实际使用的是已经科学审阅的 `examples/synthetic/spec.json`。

## 示意输出说明

在依赖和检查均通过的环境中，预期生成 `figure.svg`、`figure.png`、`figure.pdf`、`content_map.json`、`resolved_charts.json`（位于 `demo-work/figure/`）、`export_report.json`、`checks.json`、`change_records.json` 和 `result.json`。CSV 的两组均值应分别为 10 和 18 a.u.，误差线为每组 3 个值的样本 SE；这些数值由脚本从合成 CSV 计算，不是硬编码图面答案。

最终状态以本次真实的 `result.json` 为准。缺少导出后端、字体或契约字段时可为 `partial/failed`，不得沿用本说明声称成功。本示例不包含也不声明任何平台分数。
