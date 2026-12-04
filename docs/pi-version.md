# Pi 版本开发边界

2026-12-04，Owner 确认单独创建 `Pi-ver`，存放使用 Pi 的 ReviewForge 版本；当前手写 v5 系列暂停优化、保持原状，未来单独继续。

## 分支与源码起点

- 分支精确名称：`Pi-ver`。
- 起点：`dev` 已提交的 `0ac6fa73aaea33525922847dd1bc302d3b6a4039`，包含 contract-7 和 verification-5；它不是 behavior-3 实验的完整源码。
- 原手写版目录 `E:/ReviewForge` 继续保持 `dev`，其未提交的 behavior-1/2/3 实验、早先 v4 工作和评测产物原样保留，没有转移、stash 或提交到 Pi 分支。
- 原工作区 65 份非忽略的改动/新增文件另备份于 `E:/ReviewForge/.reviewforge/pi-transition-20261204/original-wip.zip`，对应逐文件身份见 `original-state.json`。被忽略的运行产物仍保存在原目录。
- `v3-final-50pr-baseline-20260730`、`v5.0.0`、`dev` 和 main 的指针不因本次建立分支而移动。后续 Pi 代码只在本分支开发，不自动向它们合并或发布。

## 已确认的架构方向

Pi Coding Agent 承担持续调查、模型和工具循环、会话持久化、恢复与必要的分支。语义变更用于导航和覆盖索引，不再直接映射为大量局部会话和逐请求轮转。

Python 提供固定 base/head 的只读工具、原文与候选存储、请求计量，以及既有 Finding、EvidencePacket、Citation 和批准绑定。发现与独立核验都由 Pi Coding Agent SDK 运行，不串接手写版的多次核验循环。Pi 维护会话历史，SQLite 维护产品证据与候选的权威状态；调用通过稳定运行/会话/工具身份关联。原始证据、模型实际收到的材料和摘要明确区分，摘要不能代替证据。当前输出仅为本地 review_comments。

所有角色继续固定当前 OpenCode Go `deepseek-v4.1-flash`。该端点与 TCyber 的 DeepSeek 配置、`deepseek-v4.1-flash-free` 或其他别名分别报告，凭据由本地环境注入。

## 当前完成与后续验收

已实现独立的 [TypeScript 运行入口](../pi-runtime/README.md)，固定完整 Coding Agent SDK 1.7.0：每个变更集一个连续发现会话，每个候选一个独立核验会话。Python JSON-lines 网关统一工具协议及校验，读取固定 Git objects，保存实际送达、原文、问题、候选、判决及请求用量。SDK 与适配器重试关闭；压缩同样经过计量入口。已提交的工具回执可在原生会话中恢复，未知请求保留预占并停止，不自动改提示继续请求。

本地 TypeScript 检查、5 项完整 SDK/子进程集成、77 项 Python 联合专项、全树 Ruff/格式和 spec-check 通过。主动审计复现并修复了仅置信度/省略默认值不同导致同一主张重复建候选的问题，身份改用已有 claim_digest。最终真实 Go 合成校准两例均 completed：明确金额回归形成 1 条独立确认的本地评论，等价改动 0 评论；合计 7 请求、17,959 已知 tokens、0 未知/在途、已知 Go 额度 0.00278861 USD。两例真实终态重启均零请求、数据库/结果/原生会话字节和时间戳不变。前三轮及全部费用单独保留，详见 [初版验证](pi-runtime-validation-20261204.md)。

这是运行机制校准，不是完整 PR 或质量验收。远程 `Pi-ver` 专用 CI 检查 Linux 后端全量回归和 Pi 集成；自动部署流程不变。原 v5 工作区 65 份文件、分支、HEAD 和状态逐项核对未变。

下一步在固定模型、快照和判分标准下从空白完整 PR 发现并独立核验，同时记录提案命中、额外有效发现、未匹配评论、未消费原文、未完成调查和总费用。原文缺口、未答必要问题、未知请求及预算停止仍为 partial；非必要范围说明独立记录为 limitations。机制通过不等于胜过手写版或 Qodo；不得以放宽确认或完成定义提高成绩。

参考：[TCyber 第二版源码对照](tcyber-v2-reference-20261204.md)、[行为发现三轮失败复盘](v51-behavior-discovery-20261203.md)、[发现组织与取材调研](discovery-architecture-followup-20261203.md)。这些报告里的 `.reviewforge/` 原始回执仍位于原手写工作区，未复制为本分支的新实验。
