# OpenCode Go 五组配对预实验

2026-12-15 · `codex/v5-thesis` · Windows / Python 3.12

## 主要发现

三种方法都在最终输出中指出了五项可执行探针所验证的缺陷。单轮模型仅凭补丁已命中全部目标，这批小改动无法继续区分召回能力。毕设版用量为单轮的 39.65 倍，比冻结版多 3.49%。这组实验支持继续研究何时可以减少重复审查，尚无证据表明本轮优化提高了真实 PR 召回率。

| 方法 | 目标命中 | 修复版仍指称原问题 | 最终输出条数 | 请求 | tokens | Go 额度（USD） | 单项中位耗时 |
|---|---:|---:|---:|---:|---:|---:|---:|
| DeepSeek 单轮，仅 diff | 5/5 | 0/5 | 5 | 10 | 5,830 | 0.00326664 | 5.70 秒 |
| 冻结 v5.0.0 `9980719` | 5/5 | 0/5 | 8 | 85 | 223,368 | 0.05712312 | 52.77 秒 |
| 毕设版 `90f8590` | 5/5 | 0/5 | 6 | 89 | 231,163 | 0.06176227 | 55.61 秒 |

[逐项 CSV](v5-thesis-go-pilot.csv) 列出每个输入的初轮规划任务数、最终状态中的发现条数、实际评论行号、覆盖状态及消耗。单轮记录模型返回的 findings，两版系统记录本地评论接收器收到的评论。30 项全部运行结束。184 份请求记录均有成功回执，服务端均返回 `deepseek-v4.1-flash`、`billing_source=go`、`cost=0`。合计 460,361 tokens，回执中 `allowance` 合计 0.12215203 USD，余额扣费字段合计为零，未做账单对账。

## 如何判断命中

从[配对开发集](v5-thesis-pairs.md)按输入摘要排序，每类取首次出现的样本及其另一版本。先跑取消传播，再加入跨文件，最后补齐其余三类。单轮、冻结版、毕设版各运行一次。按最终文本逐条核对触发条件和错误结果，每个目标至多计一次。同一行上的其他问题不自动计分。下表的编号顺序为缺陷版、修复版。

| 编号 | 探针核对的目标 | 三种方法的最终输出与额外发现 |
|---|---|---|
| 8、1 | 取消异常应向外传播，实际返回空列表 | 三者均指出 `BaseException` 吞掉取消。冻结版另在修复版质疑主动取消任务，属于样本触发机制，未指称修复后仍吞异常。毕设版延伸到关停挂起，探针无法证实该后果。 |
| 29、6 | 已知不符合条件的用户不应进入未知状态队列 | 三者均指出 `False` 和 `None` 混用。单轮未看到 `rules.py`，从命名及注释推断出了正确契约。 |
| 30、9 | 位于字符串开头时应返回 0，实际返回 `None` | 三者均明确指出零值被当作假。冻结版另发一条未找到时返回 −1 的评论，毕设版合写在同一条。 |
| 34、5 | `bucket(-1, 10)` 应为 −1，实际为 0 | 三者均指出向零截断。毕设版另报大整数精度问题。复算 `10**18 + 1` 除以 1 确有误差，但其第二例 `2**53 + 1` 除以 2 再截断与整除结果相同。 |
| 37、4 | 回调异常应传播，实际被 `finally` 返回值覆盖 | 三者均指出异常被吞。冻结版另发一条成功返回值丢失的评论，毕设版在同一条中说明两种影响。 |

五组都参与过开发。修复版本仅通过对应断言，未经独立人工确认干净。冻结版在修复版有一条额外评论，另两种方法均为零。上述目标核对不能用来估算干净 PR 误报率或逐条评论精确率。样本缺少复杂上下文，单次运行也无法控制模型波动和服务端缓存差异。

## 规划与覆盖

冻结版在 10 个输入中有 6 个获得初轮规划任务，毕设版为 10 个。冻结版跳过的四项仍触发 V3 覆盖检查，两项缺陷最终均有评论。冻结版与毕设版分别保存 14 和 18 条发现，最终发出 8 和 6 条本地评论。V3 遥测中覆盖完整的输入分别只有 2/10 和 4/10。运行成功只表示任务、规划、发表及投递未报告执行失败。

首组四次系统运行的早期外层记录为 `unknown`，因为旧版 `RunHealth` 仅对未完成运行写入 `status`。保留原始文件，通过 `evaluation.telemetry`、`review.completed`、内部摘要和发现条数复核，四次均运行成功。之后修正了外层状态默认值。收集结束后补充了同步请求拦截和异常回执、单轮格式检查，未重跑或替换原始输出。

## 实验条件与复现

[运行脚本](../backend/scripts/run_thesis_go.py) 只读原有加密设置。使用 `https://opencode.ai/inference/go/openai/v1`，英文输出配置，单轮温度 0.1，系统沿用各角色 0.0 或 0.1，发表与分诊输出上限 8192。每个输入有独立会话，单轮最多 1 次，系统最多 24 次，SDK 关闭重试。每个输入内串行发送，不同进程曾并行，耗时包含服务端等待。两个系统使用相同 YAML、独立内存状态、本地文件快照和模拟 GitHub 评论接口，未接入生产数据库、跨 PR 历史、外部 GitHub 或真实投递。回答清单仅供离线审计使用。

在本轮分支的 `backend` 目录执行。设置 `REVIEWFORGE_SETTINGS_DIR` 指向已有 Go 加密设置目录。新运行会消耗套餐额度。下面按顺序执行以便复现，结果和时延都可能变化。

```powershell
$env:PYTHONUTF8 = '1'
$python = '.venv/Scripts/python.exe'
$out = "../.reviewforge/go-$([guid]::NewGuid())"
& $python -m scripts.thesis_pairs --out $out
$common = @("$out/inputs.json", '--settings', $env:REVIEWFORGE_SETTINGS_DIR)
& $python -m scripts.run_thesis_go @common --out "$out/single" --mode single --pr 1 8 29 6 4 5 9 30 34 37
if ($LASTEXITCODE) { throw 'Single run stopped' }
$previous = $env:PYTHONPATH
try {
    foreach ($arm in 'v500', 'thesis') {
        $ref = if ($arm -eq 'v500') { '9980719' } else { '90f8590' }
        git archive --format=zip --output="$out/$arm.zip" $ref src/reviewforge
        if ($LASTEXITCODE) { throw 'Archive failed' }
        & $python -m zipfile -e "$out/$arm.zip" "$out/$arm-source"
        $env:PYTHONPATH = (Resolve-Path "$out/$arm-source/src" -ErrorAction Stop).Path
        & $python -m scripts.run_thesis_go @common --out "$out/$arm" --mode pipeline --pr 1 8 6 29 4 34 9 37 5 30
        if ($LASTEXITCODE) { throw 'Pipeline stopped' }
    }
} finally {
    $env:PYTHONPATH = $previous
}
& $python -m scripts.audit_thesis_go $out "$out/manifest.json" --output "$out/pilot.csv"
```

[审计脚本](../backend/scripts/audit_thesis_go.py) 对照冻结清单，核验物理请求、模型、计费、token 合计和终态。它不自动判定评论根因。若中途缺回执，需保留失败并单独核对用量，不能只统计成功样本。Windows 上本轮运行脚本、配对、校准、评分相关测试 46 项通过，1 条既有 Pydantic 警告。未重跑全量 CI 或公开 50 PR。
