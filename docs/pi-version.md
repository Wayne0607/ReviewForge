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

Python 继续提供固定 base/head 的只读工具、原文与候选存储、请求计量和既有独立核验及交付。Pi 维护会话历史，SQLite 维护产品证据与候选的权威状态；调用通过稳定运行/会话/工具身份关联。原始证据、模型实际收到的材料和摘要明确区分，摘要不能代替证据。

所有角色继续固定当前 OpenCode Go `deepseek-v4.1-flash`。该端点与 TCyber 的 DeepSeek 配置、`deepseek-v4.1-flash-free` 或其他别名分别报告，凭据由本地环境注入。

## 当前完成与后续验收

当前仅建立隔离开发分支和本说明，保存研究与失败复盘作为设计背景。尚未接入 Pi 运行入口，也没有新的 Pi 质量成绩；继承的手写运行入口不应被标作 Pi 成果。

后续先验证完整 Coding Agent SDK、真实 Go 协议及原生历史、工具网关、实际原文送达、用量与重试计数、中断恢复和终态零新增调用。压缩与工具装载策略使用新的明确绑定，不改变既有 checkpoint 语义。

完整链路验证后，在固定模型、快照和判分标准下从空白 PR 发现并独立核验，同时记录提案命中、额外有效发现、未匹配评论、未消费原文、未完成调查和总费用。机制通过不等于胜过手写版或 Qodo；不得以放宽确认或完成定义提高成绩。

参考：[TCyber 第二版源码对照](tcyber-v2-reference-20261204.md)、[行为发现三轮失败复盘](v51-behavior-discovery-20261203.md)、[发现组织与取材调研](discovery-architecture-followup-20261203.md)。这些报告里的 `.reviewforge/` 原始回执仍位于原手写工作区，未复制为本分支的新实验。
