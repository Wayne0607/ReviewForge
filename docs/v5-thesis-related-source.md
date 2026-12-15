# 跨文件审查时，模型能看到调用和定义吗？

2026-12-15 · `codex/v5-thesis` · 与第二轮 `2134b70` 对照

历史任务分组回放中，776 个正确性审查请求有 151 个带上调用和定义片段。按 PR 内完整记录去重，得到 **31 组静态关系，其中 11 组含完整定义**。收益集中在 Sentry 系列的 8 个 PR 和 Grafana 的 2 个 PR。样本覆盖有限，本实验可用来说明上下文如何变化，无法据此推断缺陷召回率或 F1。

## 设计与边界

原有 Context Engine 按符号顺序查找引用。一个高频符号就可能用完四次外部文件读取，多个符号还可能重复读取同一文件。即使读到了定义，审查提示在超限时也会优先删除 Wiki 原文。V3 额外附加的全 PR 语义摘要可独自占满预算，导致原实现最终只返回版本和截断标志。

本轮保留原调度、校准、核验与发表条件。代码路径为 [构建上下文](../backend/src/reviewforge/engine/context_engine.py) → [配对与选取](../backend/src/reviewforge/engine/related_source.py) → [审查员](../backend/src/reviewforge/engine/reviewers.py) → [请求渲染](../backend/src/reviewforge/engine/prompt.py)。

1. 继续最多检查 16 个变更文件、搜索 4 个符号、读取 4 个外部文件。改动调用使用别名时优先检索原名。候选路径优先考虑导入匹配，按符号轮流取材，同一文件只读一次。检索结果会影响共用的 Wiki 和导航信息。
2. 在本次运行已读的 head 原文上配对。支持 Python 具名导入及别名、JS/TS 相对路径具名导入与直接调用。要求调用行、导入行或定义范围与新增行相交。忽略可识别的成员调用、本地同名定义和索引内的多解。索引和配对不写入状态快照，重建时清空，渲染时再对照 head SHA。
3. 每个调用文件至多形成 8 条关系。每条带调用行、定义位置和原文。定义按现有符号提取器的范围度量，超过 780 字符则退到声明行并明确标记不完整。调用行或退化声明行超过 300 字符则跳过。静态匹配不能确认所有运行时绑定，尤其是动态导入、遮蔽、重导出或索引外同名模块。缺失原文也无法证明某段代码不存在。
4. 只有 correctness 的单轮和工具调用模式接收配对。按任务文件轮流分配，同文件优先完整定义，整个配对数组上限 1,650 字符，计入原有 3,500 字符的 Impact Manifest。系统提示另加一句使用说明。字符界限不能保证相同 token 消耗。
5. 有配对且超限时，保留全局计数，语义单元先按任务路径过滤并最多展示 8 项。删除低优先级导航，再按空间压缩 Wiki、额外的仅声明提示及语义单元，显式标注截断。操作只影响当前请求的副本。历史图和静态关系都不能直接批准评论。

## 回放方法

[离线脚本](../backend/scripts/audit_related_source.py) 校验 `input-audit.json` 中的 50 个输入 SHA-256。归档有 673 条文件记录，其中 670 条存在可计数的变更块。按冻结输入的 head 仓库和提交读取本地 HTTP 缓存，拒绝不同仓库、不同提交及冲突内容。仅有 280 份匹配的 UTF-8 源码，其中 211 份属于变更路径，186 份实际进入检查。19 个 PR 没有匹配的变更文件缓存。检索只做本地子串匹配，显式标为不完整，禁止网络回退。

- **历史分组**取 `optimized/prs` 下已有 correctness 任务的文件列表，核对 PR 编号、base/head SHA、任务路径和 legacy + V3 配置。10 个归档项的工作负载仓库名为 `calcom/cal.com`，冻结输入为 `calcom/cal.diy`。输入摘要和两端提交均吻合，读取仍只接受实际 head 仓库。保留重复分组及历史上的 1 个失败任务，共 716 个单文件、60 个多文件任务。调用原编排器重建规划前的 V3 摘要，无历史发现、裁判、任务理由或后续覆盖状态注入。
- **逐文件对照**给每条文件记录单独构造一个请求，不加 V3 摘要。用于观察文件独占预算时的结果。两组的任务数、分组和摘要同时变化，不能用组间差值单独估计某一项改动的贡献。
- 两组均通过实际 Context Engine 和单轮 CorrectnessReviewer 构建消息，模型替身返回空数组。未复原数据库、完整工作区、每轮工具历史、真实模型调度或最终评论。`prompts` 表示模拟请求数。

## 结果与代价

| 指标 | 历史分组 + V3 | 逐文件对照 |
|---|---:|---:|
| 有配对的请求 | 151/776 | 33/673 |
| 有配对的 PR | 10/50 | 10/50 |
| 送达次数，含重复 | 210 | 54 |
| 其中含完整定义 | 80 | 17 |
| PR 内去重后的配对 | 31 | 40 |
| 其中含完整定义 | 11 | 13 |
| 原版本已显示配对全部非空行的次数 | 3 | 3 |
| 原版本已显示完整定义配对全部非空行的次数 | 0 | 0 |
| 按请求累加的新增可定位行 / 丢失行 | 871 / 0 | 280 / 0 |
| 外部文件读取次数，改前 → 改后 | 53 → 46 | 53 → 46 |

历史分组中，11/60 个多文件任务收到 18 次配对，其中 9 次含完整定义。全体 50 项共构造 55 条可选关系，受路径和空间限制，最终送达其中 31 条。按请求对比，210 次中有 207 次补齐了此前至少缺一行的片段。重复任务可能反复展示同一处原文，送达次数不能作为独立样本数。两组读取变化均为 5 个 PR 减少、1 个增加、44 个不变，单 PR 均未超过 4 次。

| 历史分组中实际显示的内容 | `2134b70` | 本轮 |
|---|---:|---:|
| 含 V3 摘要的请求 | 257 | 372 |
| 任务范围内语义单元，按请求累计 | 677 | 1,325 |
| Wiki 页面 | 0 | 65 |
| 引用导航项 | 343 | 290 |
| 风险信号项 | 92 | 78 |
| 文件元数据项 | 109 | 94 |

最初直接插入配对会使含摘要的请求降至 245 个。最终方案保留原有 257 个请求的摘要，另有 115 个请求可见。按请求和单元 ID 逐项核对，槽位 04 仍有 2 个原有任务内单元未显示。原文增量伴随导航信息减少，后续模型实验应检查这项取舍对补查和误报的影响。

[逐项数据](v5-thesis-related-source.csv) 每个槽位两行，`before_` 表示 `2134b70`。`files` 是清单里的文件元数据项，`paths` 是变更路径数。行指纹取路径、行号和归一化空白后的文本。原版本只比较可解析的 RIGHT 侧 diff 行与同 SHA 的 Wiki 事实，新版还计入逐行与缓存核对过的配对非空行。压缩标记之后无法可靠定位的行可能漏计。零丢失只适用于这些行指纹，不能推断所有信息均无损。

## 可执行的开发对照

[专项测试](../backend/tests/test_related_source.py) 固定 `checkout` 调用方补丁和输入空列表，只改变 `aggregate` 的依赖实现。三组缺陷版分别实际触发 `TypeError`、`IndexError`、`ZeroDivisionError`，对应修复版均返回 1。六个模拟请求均包含各自版本的调用行和完整依赖实现。只执行测试内写死的样例，不执行缓存中的项目代码。这些对照只证明输入具有区分两种行为的材料，需排除在后续独立盲测之外。

## 复现

在仓库根目录使用 Python 3.12 和同一套冻结依赖。需要另备归档，仓库只保存汇总数字。以下命令在独立 PowerShell 进程执行，先从 Git 导出对照版本的 Python 包，再用同一份审计脚本分别调用新旧代码。

```powershell
$env:PYTHONUTF8 = '1'
$archive = 'E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201'
$python = 'backend/.venv/Scripts/python.exe'
$script = 'backend/scripts/audit_related_source.py'
$out = New-Item -ItemType Directory -Path ".reviewforge/replay-$([guid]::NewGuid())" -Force
git archive --format=zip --output="$out/control.zip" 2134b70 backend/src/reviewforge
& $python -m zipfile -e "$out/control.zip" "$out/control"
foreach ($mode in 'grouped', 'single') {
    $flags = @()
    if ($mode -eq 'grouped') { $flags = @('--grouped') }
    $env:PYTHONPATH = "$out/control/backend/src"
    & $python $script $archive @flags --output "$out/$mode-old.json" --record-baseline "$out/$mode-base.json"
    Remove-Item Env:PYTHONPATH
    & $python $script $archive @flags --output "$out/$mode-new.json" --compare-baseline "$out/$mode-base.json"
}
```

## 工程验证

Windows / Python 3.12 后端全量 4,585 项通过、1 项跳过、6 条警告，包含 24 项跨文件专项。另有严格评分器测试 2 项通过，Ruff 检查和格式检查通过，占位配置的离线 spec-check 通过。按上方命令重跑后，两组对照共四份结果 JSON 的 SHA-256 均与原输出一致。未执行 Linux CI、真实模型调用、部署或对外评论投递。
