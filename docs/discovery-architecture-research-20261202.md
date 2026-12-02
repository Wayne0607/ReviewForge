# 发现架构路线调研与选择（2026-12-02）

## 决策

优先在已修复的 legacy 上改造发现策略，采用“变更关系上下文 + 按行为契约调查 + 有选择的独立补查”，复用 v4.3 的固定版本原文、会话和逐发现身份机制。Pi Core 保留为可替换的执行适配器，暂不迁移整个产品。目标是提高初始提案对真实缺陷的覆盖，同时控制错误提案和最终交付成本。

这个判断来自本项目轨迹、固定版本的外部源码、论文原文及一个无模型调用的 Pi 接口实验。尚未做新策略的真实质量实验，不能宣称已经超过 legacy 或 Qodo。

| 路线 | 可以解决的主要问题 | 当前证据与代价 | 选择 |
|---|---|---|---|
| 直接复用 v4.3 发现层 | 持续调查、原文身份、恢复、发现独立流转 | 机制可靠性有验证；发现质量没有优势证明，行为导航三次均未用 | 选取底层机制，重做调查组织 |
| 直接换 Pi / Pi review | 原生工具循环、事件、会话接口 | 接口实验通过；没有我们的召回或 OpenCode 实测，增加 Python/Node 状态边界 | 作为候选执行器，不作为质量改进的前提 |
| 按论文和可检查实现改造 legacy | 有选择的关系上下文、主动取证、多角度发现 | 对现有漏检最直接；可利用现有 Python agentic 和 context engine 分项对照 | 第一优先 |

## 1. v4.3：值得复用的是什么

复核了 `review-delivery-v4.3.md`、`review-delivery-v4.3-redesign.md`、`v43-real3-retrospective-20261125.md` 和 `v43-direct-real3-20261125.md`，以及实际冻结的发现源码。当前与 `.reviewforge/v43-direct-20261125/backend/src/reviewforge/review_delivery/discovery.py` 内容相同，SHA256 都为 `a7a03560b74305fbf11f0d915bd0ee871b4222ad99bca4050036106956c78856`。

`behavior_changes()` 返回的是路径、region ID、diff section label 和按路径词汇生成的风险提示。`_risk_lenses()` 根据 auth、migration、schema、queue、tests 等名称提示检查角度。它没有计算真实调用图、生产者/消费者关系，也没有把具体待调查关系分配给一个必须消费它的任务。提示文案本身正确地声明：这些只是导航，读取不等于完成审查。

因此，“有行为导航”和“按行为调查”之间仍有执行空白。真实三 PR 主审均未调用 `read_behavior_changes`。把同一工具搬到另一个 runtime，并不能保证改变这个行为。

11 月 25 日 direct-review 三 PR 的最终参考匹配为：v4.3 TP/FP/FN = 4/6/10，legacy = 6/9/8，Qodo = 5/7/9。v4.3 与 legacy 的最终召回分别为 28.57% 和 42.86%；已知审查 tokens 为 56,190,031 对 2,512,659。它们是已知样本、历史输出重判和完整产品链结果，不能据此精确量化“发现层单独差多少”，但足以否定“已经证明 v4.3 发现更强”的说法。

建议保留：固定 base/head 原文、实际送达追踪、稳定追加历史、持久化会话、同一发现身份、独立反证与幂等投递。读取覆盖账本继续只表示材料送达。暂不移植完整交付内核，也不恢复逐段签署和反复核验内部理由。

## 2. Pi：运行基座与发现算法需要分别评价

本次固定 Pi 源码 `earendil-works/pi@c61040c273f36951e1df3fdd4338d6fc41239427`，提交时间 2026-12-02T00:43:04Z，源码包版本 1.7.0。检查 `packages/agent` 的 loop、Agent、类型与文档，以及 Coding Agent 的 SDK、RPC、会话管理、read/grep 和自定义供应商文档。

Pi Core 提供工具循环、上下文转换、请求准备、完成轮次钩子、工具前后钩子、并行工具执行和取消。完整 Coding Agent 还提供 SessionManager、会话文件、分支和压缩。这些是有用的执行设施；任务拆分、仓库契约、原文的 PR 版本身份和质量评价仍由集成方负责。[P1][P2]

两个审查扩展也核对了源码：

- `pi-review@f1de050504936046c0f85b21fec0e0a93ef394eb` 的 `executeReview()` 组织目标、rubric 和项目规则，再通过 `pi.sendUserMessage(fullPrompt)` 启动会话。它提供实际可用的审查入口；本次检查没有发现可直接替代我们发现调度器的专门任务图或本数据集召回证据。其严格 fail-fast 和风格偏好也不能直接作为 ReviewForge 的通用缺陷标准。[P3]
- `pi-review-loop@3822e126b8b9ec05d7796b7897512c773ba9a166` 是人工增量 diff 审阅窗口。提交反馈后保存 checkpoint，把文字放入 Pi 编辑器；反馈不自动发送。不能把这个名称中的 loop 误当成自动缺陷搜索循环。[P4]

### 实际接口实验

在隔离目录安装发布包 `@earendil-works/pi-agent-core@1.7.0`，使用 Node v24.15.0。脚本、依赖锁、checkpoint 和回执保存在 `.reviewforge/discovery-research-20261202/pi-spike/`。

8 项检查通过：自定义固定版本读取；base/head 原文进入下一请求；并行读取；工具结果按请求顺序进入历史；宿主保存与显式恢复；越界工具不执行；终止工具阻止多余跟进；取消后循环结束。5 次脚本供应商请求、0 次付费模型请求。

这只验证 Core 的接入可行性。没有测试真实 Go 端点、供应商原生续接、完整 Coding Agent SessionManager、崩溃期间重放、跨进程写入恰好一次或发现质量。实验中的持久化由宿主编写，不能说 Core 已替我们提供交付事务。

若后续选 Pi，优先走薄适配：Python 仍持有 PR 快照、工具执行、发现库与 outbox；Node Core 只持有会话循环并调用这些工具。保持唯一权威状态，通过任务/会话/工具调用 ID 对账；不同时让 Pi 默认工作区工具和 Python 网关各自读不同版本。Go 请求头、真实用量、错误回执和停止恢复需要单独验收。现有 `ReviewerAgent.execute_agentic()` 已有工具循环，`ContextEngine` 已有符号和引用组织，当前没有必须先迁移 runtime 才能试新策略的阻碍。

## 3. 外部产品与源码：哪些机制值得借鉴

### PR-Agent：最直接可参考的上下文构建代码

固定 `The-PR-Agent/pr-agent@e34269a5faca6de7c5ef29b0a8eee417ee3019d0`，2026-11-30。当前审查主入口已经在 `pr_agent/commands/pr_reviewer.py`；此前材料引用的 `pr_agent/tools/pr_code_suggestions.py` 在本快照不存在，不能继续把旧路径当作当前实现。

重点检查了 `scripts/review_context/graph_bundle_ts.py`：通过 tree-sitter tags、变更符号和引用组织函数签名/函数体、模块常量、被调用方、调用方、相邻实现、配置/提示/文档、被删除模式的残留用法、测试与 importers。文档说明约 12k token 的包上限、直接从固定 Git 对象取内容，并明确这是起点，只在 Python 上评分、Go/TypeScript 仅做 smoke test。[R1]

这比 v4.3 的路径关键词导航更接近实际缺口。建议借鉴它“按改变的关系挑原文”的做法，接到现有 ContextEngine；不复制整套 builder 或 12k 数字。语法解析/名称关联不是完备调用图，动态派发、别名和模板仍需显式承认不完整。它主要构建 head 上下文，我们应保留本项目双侧比较。

仓库 README 明确声明 PR-Agent 是社区维护的 Qodo 历史项目，与当前 Qodo 产品不同。[R2] Qodo 2.0 官方文章描述多仓库上下文、专业代理和统一流程，但没有开放足以复现其公开评测成绩的完整实现。[R3] 因此本次不能声称“照搬 PR-Agent 就能达到 Qodo v2”。

### Cursor Bugbot：主动调查与多次独立发现

2026-01-15 的官方工程文报告：将固定流程改为能自行选择取证步骤的 agentic 设计，是该次系统迭代中最大的单项改进；也描述了多次独立扫描、改动顺序变化与候选合并。他们试过若干复杂方案但无稳定收益，包括单独的规划步骤。[R4]

建议借鉴：真实工具可用、发现先独立进行、再合并同机制候选，并用标注评测选择策略。不要机械增加 planner 代理，也不把多票同意当证据。我们原配置曾记录工具循环更贵且召回不稳，所以必须对任务和上下文设计重新做对照，不能认为启用 agentic 开关已经足够。

2026-06-03 的更新将改善归因于运行框架和模型训练，未公开可复现其效果的全部细节。[R5] 本次交流中一度误述为“六月报告跨文件分析收益最大、工具收益较小”，已更正：这不是原文结论。

### Claude Code Review：发现与验证分工

当前官方文档描述：多个代理并行读取 diff 与周边代码，随后验证、去重/排序和发布。它还明确说明审查通过阅读进行，不构建或运行目标代码。[R6]

建议借鉴并行发现与独立验证的职责边界，不照搬不可见的内部提示或默认代理数量，也不把我们的执行检查建议说成该产品已有实现。ReviewForge 已有核验和去重，现阶段优先修复发现输入与调查策略。

## 4. 论文：结果及可迁移边界

| 论文 | 本次核对到的实际任务/方法 | 对本项目有用之处 | 不应推导出的结论 |
|---|---|---|---|
| ContextCRBench，arXiv:2511.07017v2，2025-12-30 | 67,910 条上下文增强数据，评估 hunk 质量判断、缺陷定位和评论生成；补充 Issue/PR 描述及双侧完整函数/类 | 将真实需求意图和代码原文分开提供；其定位实验显示上下文收益依模型而异 | 不是端到端 PR 缺陷召回实验，也不是主动检索系统的消融；分数不能与 Martian 混算 |
| LAURA，arXiv:2512.01356v2，2026-02-22 | 上下文扩展、历史审查示例检索、系统提示；评估审查评论质量 | 可试验仓库内已成立的契约、项目规则和历史审查的定向检索 | 不是多 agent 框架；有帮助的评论比例不等于 PR 缺陷召回 |
| SWE-PRBench，arXiv:2603.26130v1，2026-03-27 | 350 PR、8 模型、三种冻结上下文配置；作者报告加入更多结构上下文后仍出现退化 | 设计 diff、关系摘录、扩展调查的消融，并保留质量和开销曲线 | 不能把结果推广为工具检索无用，也不能用其排名保证当前 Go 模型表现 |

原文见 [A1]—[A3]。论文提供的是待验证机制，没有一篇能证明我们迁移某个 runtime 后会恢复这 22 项。

另查到 Magistrate 的 OpenReview 公开索引摘要，涉及依赖图任务分配和工具调查；本次完整 PDF 请求被访问校验阻断、SSRN 全文未取到。未将其数值或详细实现作为决策依据。

此前 `legacy-optimization-research-20261130.md` 的 LAURA 标题和“多代理”描述有误；ContextCRBench 的“code-grounded / context-grounded”分类及自动检索表述也不符合该论文实际设置。SWE-PRBench 的真实标题与旧材料的简称不同。本文给出经过重新核对的正式标题与版本，旧实验产物和评分保持原样。

## 5. 与 22 项漏提案证据逐类对应

12 月 2 日实际请求审计显示：21/22 的目标完整 patch 到达某名发现审查员，19/22 到达 correctness，相关 correctness 请求没有工具。接收 patch 并不表示接收完整函数和依赖。22 项是参考身份中的漏提案子集，部分参考适用性仍需核实，不能当成 22 个全部确定、必可恢复的缺陷。

| 已观察到的情况 | 需要的改进 | 不足以解决它的动作 |
|---|---|---|
| 调用与带参数定义已在同一输入，仍漏掉参数不匹配 | 函数签名/调用契约的专门检查角度；可用时进行双侧编译/类型诊断 | 单纯塞入更多文件或换会话库 |
| 锁修改已出现，但消费者/遍历实现未提供 | 从共享状态的写入追读读取方与同步边界 | 只按 diff 文件逐个审完 |
| 解析调用已提供，缺少错误如何映射到请求响应的调查 | 追到实际入口、异常边界和返回契约 | 只列安全/正确性两个泛角色 |
| 多个集合按位置配对，模型关注别的缺陷 | 按标识、顺序、过滤后对应关系独立补查 | 让同一提示原样重跑并多数投票 |
| 模板/非标准后缀的角色与覆盖缺口 | 全文件路由和解析能力显式覆盖，保留已有确定性修复 | 重建多 agent 工作流 |
| 外部兼容政策或“本 PR 引入”尚不成立 | 明确适用性和缺证，人工核实参考身份 | 为提高召回强行生成一条评论 |

## 6. 建议的发现流程

```mermaid
flowchart TD
    A[固定 base/head 变更] --> B[提取变更符号与行为关系]
    B --> C[提供函数与直接依赖原文]
    C --> D[围绕具体契约主动调查]
    D --> E[内部候选与明确缺口]
    C --> F[高风险关系的独立补查]
    F --> E
    E --> G[同机制合并]
    G --> H[现有独立反证与交付]
```

不是要求模型对每个标签写一张复杂证明图。一次调查可回答多个相关问题；一个问题未答完时保存具体下一步。轻量记录“调查问题、看到的关键原文、结论或缺口”，不以模型勾选或文件已读宣称审查完成。

具体步骤：

1. 复用 semantic changeset / ContextEngine，围绕变更的输入输出和消费者组织任务。不要重新添加同职责的 planner/账本。
2. 初始材料含相关完整函数和必要直接依赖，按问题选择追加取证。动态调用无法解析时记录限制，不能把近似图当作证明。
3. 允许私有疑点先保存，再补充触发和证据。最终公开 Finding 仍需精确可达触发与影响；缺证不发布，也不当作被反例推翻。
4. 对复杂跨文件、高风险或存在未答关系的区域，增加不同检查角度的独立发现。第一轮不要先把已有候选喂给第二轮，以免它只做附和；随后按根因合并，保留原始提案身份。
5. 局部编译、类型检查或最小执行反例可作为额外证据，但须固定依赖/环境并比较 base/head，排除原有失败。先接现有工具，不为每个基准答案写特例。

## 7. 验证顺序与决策规则

现有 22 项只作诊断和开发回归；从未参与本轮设计的新 PR 冻结验收集，不能把整个已反复分析的 50 池再叫盲测。参考答案不进入产品发现输入。

| 对照 | 唯一主要变化 | 要回答的问题 |
|---|---|---|
| A：修复后的 legacy | 固定基线 | 五项确定性修复后真实起点是什么 |
| B：A + 关系原文 | 改上下文，不改模型/runtime/下游 | 是否缺的是必要依赖材料 |
| C：B + 定向工具调查 | 改调查策略 | 模型能否利用工具解决尚未回答的契约 |
| D：C + 独立补查 | 改发现多样性 | 新增的是不同机制的有效候选还是重复与误报 |
| E：C 的 Pi 适配 | 同策略、同模型、同工具、同快照 | runtime 对协议、恢复和开销有无价值 |
| F：固定 C 输入/工具，换模型 | 只换模型 | 已送达关键证据仍漏读的能力差距有多大 |

分阶段运行，不同时启动所有实验。记录各阶段原始提案→合法候选→合并→核验→评论的身份映射。主要看初始候选参考召回、有效额外缺陷、错误/重复提案、核验误拒，再看最终评论的匹配和语义正确性。partial、失败、未知用量都保留。

同时提供相同发现开销的对照或质量—开销曲线，避免把增加调用得到的收益全归因于新架构。审查 tokens、缓存命中、真实已知 Go 用量、耗时和首条有效评论时间分开记录。小样本只用于筛选明显无效方向，最终在全部冻结验收 PR 上比较；准确性、召回和开销目标在运行前固定，不事后挑选。

如果 C 在正确原文已经可见时仍稳定漏掉局部契约缺陷，应优先进行 F；不能继续用更复杂的流程掩盖模型能力问题。只有 E 展示真实接口/维护收益且不破坏已有恢复边界，才讨论正式采用 Pi。

## 来源与复现材料

源码下载清单记录完整 SHA、成功/失败 HTTP 状态、内容 SHA256 和字节数：`.reviewforge/discovery-research-20261202/source-manifest.json`、`additional-source-manifest.json`、`pr-agent-extra-manifest.json`。404 明确保留，没有将未获得文件记作已读。GitHub API 一次限流后使用相同 SHA 的 codeload 包确认真实路径。Pi 发布包实验由 package-lock 固定，不将发布包强称为该 Git 提交的逐字构建。

- [P1] Pi Agent Core [固定源码与文档](https://github.com/earendil-works/pi/tree/c61040c273f36951e1df3fdd4338d6fc41239427/packages/agent)。
- [P2] Pi Coding Agent [SDK](https://github.com/earendil-works/pi/blob/c61040c273f36951e1df3fdd4338d6fc41239427/packages/coding-agent/docs/sdk.md)、[自定义供应商](https://github.com/earendil-works/pi/blob/c61040c273f36951e1df3fdd4338d6fc41239427/packages/coding-agent/docs/custom-provider.md)。
- [P3] [pi-review 固定版本](https://github.com/earendil-works/pi-review/tree/f1de050504936046c0f85b21fec0e0a93ef394eb)。
- [P4] [pi-review-loop 固定版本](https://github.com/earendil-works/pi-review-loop/tree/3822e126b8b9ec05d7796b7897512c773ba9a166)。
- [R1] PR-Agent [context builder 说明](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/scripts/review_context/README.md)、[实现](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/scripts/review_context/graph_bundle_ts.py)。
- [R2] PR-Agent [README](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/README.md)。
- [R3] Qodo [Introducing Qodo 2.0: Agentic Code Review](https://www.qodo.ai/blog/introducing-qodo-2-0-agentic-code-review/)。仅作为官方产品描述，不当作开放实现。
- [R4] Cursor [Building a better Bugbot](https://cursor.com/blog/building-bugbot)，2026-01-15。
- [R5] Cursor [Bugbot Updates: June 2026](https://cursor.com/blog/bugbot-updates-june-2026)，2026-06-03。
- [R6] Anthropic [Code Review 官方文档](https://code.claude.com/docs/en/code-review)，2026-12-02 读取。云产品的实现细节不可从文档推断；旧插件路径 404 没有用于源码结论。
- [A1] [Benchmarking LLMs for Fine-Grained Code Review with Enriched Context in Practice](https://arxiv.org/html/2511.07017v2)，数据集名 ContextCRBench。
- [A2] [LAURA: Enhancing Code Review Generation with Context-Enriched Retrieval-Augmented LLM](https://arxiv.org/html/2512.01356v2)。
- [A3] [SWE-PRBench: Benchmarking AI Code Review Quality Against Pull Request Feedback](https://arxiv.org/abs/2603.26130)。

本轮只新增研究报告、源码快照与隔离实验产物；未修改产品代码、未运行真实模型/PR 评测、未对外发布评论。
