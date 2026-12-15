# 可执行配对实验与小型 Python 变更的任务分派

2026-12-15 · `codex/v5-thesis`

## 实验问题

正确性审查员能否拿到需要检查的变更？历史 50 PR 中没有一项触发小型导入改动的提前返回，无法测量这条路径。本轮增加了 20 组可执行对照，发现一组共同的漏审条件。8 个并发版本都包含 `import asyncio`，原规划器将它们视为简单转发，跳过了正常审查。

## 样本与可验证行为

[生成器](../backend/scripts/thesis_pairs.py) 创建 20 个缺陷版本和对应的 20 个修复版本。每组增加一个 `change.py`，跨文件组还提供一份不在 diff 内的 `rules.py`。同组两个版本共享行为约定和探针，每次在独立临时目录运行内置样例，核对具体返回值及其类型或异常名。生成器只接受输出目录，不执行外部归档或传入的源文件。

| 分类 | 四组目标行为 |
|---|---|
| 边界 | 零长度尾切片、整块计费、相邻半开区间、负数分桶 |
| 返回值 | 零值配置、原地排序、列表别名、首字符位置 |
| 异常 | 缺失键、缺失输入、清理逻辑吞掉异常、误重试 |
| 跨文件 | 页号起点、时间单位、未知与否定状态、闭区间终点 |
| 并发 | 更新丢失、异步写入完成、取消传播、提前返回释放锁 |

20 个缺陷版本均复现预期的错误行为，20 个修复版本均通过同组目标断言。探针只验证特定输入。修复版本未获得人工干净标记，不能据此报告干净 PR 误报率。并发样例基于 Python 3.12 的 asyncio 任务调度，未覆盖多线程或多进程竞争。所有样本都已用于开发，应与新的独立盲测分开计分。

## 分派修改与对照

[规划器](../backend/src/reviewforge/engine/planner.py) 原本用变更长度和是否新增导入来识别小型转发改动。第四轮加入了有直接调用配对时的确定性补审。本轮进一步约束 Python 的提前返回条件。对单文件、小规模、无删除的新增代码解析语法树，只有导入语句或符合限制的直接转发函数才继续走原有快捷路径。调用必须直接指向导入的名称，参数按声明顺序传入，允许字面量。存在控制流、嵌套调用、返回值计算、无法单独解析等情况时进入正常规划。非 Python 的原有识别规则未改动。该判断只检查新增片段，不能证明运行时绑定或函数行为正确。

[回放脚本](../backend/scripts/audit_pair_routing.py) 只读取 `inputs.json`，校验输入哈希，调用 Context Engine、Planner 和单轮 CorrectnessReviewer。规划模型替身固定返回空任务，审查模型替身固定返回空发现。检查实际审查消息中的整份补丁及依赖原文。每个版本使用相同 40 份输入，逐项结果见 [CSV](v5-thesis-pair-routing.csv)。

| 指标 | 第三轮 `5ed63e4` | 第四轮 `557a027` | 第五轮 |
|---|---:|---:|---:|
| 规划模型模拟请求 | 24 | 24 | 40 |
| 正确性审查模拟请求 | 24 | 32 | 40 |
| 消息含完整补丁 | 24/40 | 32/40 | 40/40 |
| 跨文件消息含完整依赖定义 | 0/8 | 8/8 | 8/8 |
| 并发样本进入正确性审查 | 0/8 | 0/8 | 8/8 |

第四轮直接补派 8 个跨文件任务。第五轮的 8 个跨文件版本和 8 个并发版本都走正常规划，因此相对第四轮多了 16 次模拟规划、8 次模拟审查。真实请求成本与缺陷检出率还需固定模型实测。原有评分器的机械检查中，空评论对应 20 个漏检。给 20 条目标位置各一条匹配记录并重复第一条，得到 20 个匹配与 1 个重复误报。位置和类别匹配仍需人工复核因果关系。

## 离线复现

在工作树的 `backend` 目录内使用 Python 3.12、冻结依赖和独立的 PowerShell 会话。输出目录需为新目录。`inputs.json` 只含编号、哈希、源码和 diff。`manifest.json` 含目标行、行为探针、结果和分组，仅用于评分。两个文件按输入内容的哈希排序，禁止把答案文件交给被测审查员。

```powershell
$env:PYTHONUTF8 = '1'
$python = '.venv/Scripts/python.exe'
$out = "../.reviewforge/pairs-$([guid]::NewGuid())"
& $python -m scripts.thesis_pairs --out $out
& $python -m scripts.audit_pair_routing "$out/inputs.json" --output "$out/current.csv"
foreach ($ref in '5ed63e4', '557a027') {
    git archive --format=zip --output="$out/$ref.zip" $ref src/reviewforge
    & $python -m zipfile -e "$out/$ref.zip" "$out/$ref"
    $env:PYTHONPATH = (Resolve-Path "$out/$ref/src").Path
    & $python -m scripts.audit_pair_routing "$out/inputs.json" --output "$out/$ref.csv"
    Remove-Item Env:PYTHONPATH
}
& $python -m pytest tests/test_thesis_pairs.py tests/test_calibration_related_source.py tests/test_live_benchmark.py -q
```

复现两次的输入 SHA-256 为 `f2211a901ed1348673852fa6845c13f112ad1430841e072ec7622ab07ec53b4a`，评分清单 SHA-256 为 `aaf21ccf1041de9827359f9525530a41172616e25df89b4ea15e0781934c9f36`。输入、清单和本轮回放结果均逐字节一致。

## 验证范围

Windows / Python 3.12 全量后端测试 4,615 项通过、1 项跳过、6 条警告。规划、校准、配对与评分相关的 234 项专项全部通过。Ruff 检查及格式检查通过。实际环境缺少 `LLM_API_KEY` 与 `GITHUB_TOKEN`，未运行真实模型质量评测、在线 PR 审查、Linux CI 或部署。
