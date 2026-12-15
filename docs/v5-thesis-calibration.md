# 从新增调用到候选核验的证据传递

2026-12-15 · `codex/v5-thesis` · 基于 `5ed63e4`

[第三轮实验](v5-thesis-related-source.md) 验证了正确性审查员能看到哪些调用与定义。本轮继续检查两个问题。新增导入的小改动能否进入正确性审查？发现候选后，对抗验证和争议裁决能否看到相关依赖实现？

## 两处断点

[规划器](../backend/src/reviewforge/engine/planner.py) 在 `57d06437` 中对小型导入改动增加了提前返回。原设计希望减少低价值审查，将此类改动交给跨 PR 分析。这个分支也会跳过在当前 PR 内已经能定位到调用和定义的改动。现在首次规划会对照 head SHA、文件路径、RIGHT 侧新增行号与整行内容。匹配成功时直接为匹配文件生成正确性任务，无需调用规划模型。只有导入、缺少可映射的 diff、过期原文或已执行过任务时保留跳过行为。产生任务会带来额外审查开销。

[编排器](../backend/src/reviewforge/engine/orchestrator.py) 从 `41c36733` 起将 Wiki 投影作为公共校准材料。没有 Wiki 页面时，校准上下文为空。第三轮的调用与定义保存在单次运行内，原来没有传到校准器。现在[校准器](../backend/src/reviewforge/engine/calibrator.py) 在实际发出每一批请求时选择片段。

- 只为正确性审查员的候选关联同一 head 的片段。候选文件必须属于关系的变更范围，行号必须在调用行或对应定义区间内。每条关系列出对应的候选 ID。同一批的模型仍能看到整批材料。
- 拆分重试和争议裁决按各自的实际候选重新选择。没有匹配关系时沿用原 Wiki 内容。保留原有静态过滤、升级核实、共识判定和发表条件。走升级核实的候选不进入这两轮校准。
- 配对数组沿用 1,650 字符上限，整个校准上下文仍限 3,000 字符。优先保留完整 Wiki 页面。出现空间不足时，保留源版本、路径、行号和证据文本，合并同页同位置的重复文本。仍超限时按完整事实截去尾部，标注截断。静态关系只提供核对输入、返回值、异常和保护条件的线索。

## 对照与结果

[编排入口测试](../backend/tests/test_calibration_related_source.py) 用同一条 `aggregate(values) + 1` 调用搭配两种依赖实现。输入为空时，一种返回 `None`，另一种返回 `0`。分别模拟修改既有调用和新增导入及调用，强制不提供 Wiki。改前 4 例均失败，其中 2 例漏掉正确性任务，另 2 例的校准请求缺少依赖原文。改后 4 例均将正确版本的原文送到两轮请求。模型替身固定制造争议，不能据此计算缺陷判断准确率。

[回放脚本](../backend/scripts/audit_calibration_handoff.py) 校验 50 份归档输入哈希和工作负载版本，复用第三轮的本地源码缓存与不完整搜索。取归档 `optimized` 状态中的 372 条正确性记录，只保留审查角色和文件、行号，以统一候选文本替换历史判断。每条位置都强制通过两轮请求构建，包含历史上可能已过滤、合并或达成共识的记录。对照组在同一实现中关闭配对传入，只提供原 Wiki 上下文。两组使用同一批次及 diff，不重放裁判、工具会话或真实模型决策。

| 按历史位置构建的请求 | 对照 | 启用配对 |
|---|---:|---:|
| 两轮请求合计 | 110 | 110 |
| 两轮均含关联片段的候选记录 | 0 | 41/372 |
| 对应的不同位置，按 PR、文件、行号去重 | 0 | 19/252 |
| 两轮均含完整定义的候选记录 | 0 | 13/372 |
| 有配对的 PR | 0 | 9/50 |
| Wiki 行记录，逐请求去重后累计 | 830 | 830 |
| 校准上下文 JSON 累计字符 | 138,690 | 151,204 |

[逐 PR 数据](v5-thesis-calibration.csv) 中有 20 个请求的上下文发生变化，两轮共展示 32 次配对。同一对片段可以关联多个候选。41 条记录中有 19 条来自槽位 03，重复位置不能按独立缺陷计数。其余 331 条未获得匹配片段，可能没有适用的跨文件关系，也可能受缓存、静态分析范围、精确行号或预算影响。不能据此确定漏报数。50 份归档中没有触发小型导入提前返回的样本，该项修复仅由构造用例验证。

初版按整页删除 Wiki 会丢失 68/830 条行记录。最终按来源提交、路径、行号和证据文本对照，本次没有观察到原有行记录丢失。压缩会省略部分标题、事实类型及检索得分。累计上下文增加 12,514 字符，约 9.02%，未计入提示说明、diff 和输出。真实 token、费用、缺陷召回和误报变化仍待固定端点的独立样本检验。

## 复现

在 `backend` 下运行，使用 Python 3.12 和原有冻结依赖。归档由本机另备。脚本只读取本地文件，输出计数，不发起模型或 GitHub 请求。

```powershell
$archive = 'E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201'
.venv/Scripts/python.exe -m scripts.audit_calibration_handoff $archive --output ../.reviewforge/calibration.csv
.venv/Scripts/python.exe -m pytest tests/test_calibration_related_source.py tests/test_related_source.py tests/test_calibrator.py tests/test_agentic_routing.py tests/test_escalation_integration.py tests/test_context_engine.py tests/test_planner_resilience.py tests/test_review_task_splitting.py tests/test_v3_orchestrator.py -q
```

## 工程验证记录

Windows / Python 3.12 下，压缩调整前启动的全量测试为 4,598 通过、1 跳过、6 条警告。最终版另跑上面的 218 项专项，全部通过，含本轮新增的 18 项。两项评分器检查、Ruff、格式和占位配置的离线 spec-check 通过。最终回放两次导出的 CSV 文件 SHA-256 一致。未执行 Linux CI、真实 DeepSeek Flash 请求或真实评论投递。

后续从 `5ed63e4` 单独导出原校准器并复用其 Wiki 上下文构造代码。50 项逐一核对，候选数、不同位置数、请求数、Wiki 行数及上下文字符数均与关闭配对的对照组一致。`557a027` 启动的 Windows 全量测试为 4,603 项通过、1 项跳过。后续小改动分派验证见[配对实验](v5-thesis-pairs.md)。
