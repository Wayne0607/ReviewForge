# Legacy 50 PR 复盘：召回损失发生在哪里（2026-12-01）

本轮优化有效，但没有解决决定跨文件审查质量的取证和任务覆盖问题。公开 173 条参考下，优化版 TP 54、Precision 50.94%、Recall 31.21%、F1 38.71%；配对基线 F1 32.37%，同轮 Qodo v2 F1 50.00%。下一步优先修复 **搜索没有绑定 PR 版本、工具截断丢掉候选代码、核验只有一轮读取、行为文件漏分配**。目前证据不支持直接降低发布标准，也不能承诺修完即可达到 Qodo。

分析对象是 Qodo v2 命中而优化版未命中的 **50 个参考身份**，不是优化版全部 119 个 FN，也不是 50 个均已独立证实的真实缺陷。原始成绩及裁判不改动，见 [配对结果](E:/ReviewForge/docs/legacy-paired-full50-20261201.md)。本次只增加离线分析与报告，没有修改产品、调用模型、重新评分或向 GitHub 写入。

## 逐条追踪结果

| 保存轨迹中的去向 | 数量 | 可以得出的结论 |
|---|---:|---|
| 已出现同一或相近机制的候选，后来被拒绝 | 27 | 22 条最终由 publication gate 拒绝，5 条在校准 judge 拒绝；不等于 27 条均为误拒 |
| 未找到同机制的候选 | 22 | 同时存在未分配任务和已分配但模型漏发现两类，不能全归因于检索或 gate |
| 发布了相关但机制不等价的评论 | 1 | 发出评论不代表准确覆盖参考问题 |

这是对保存的提案、最终状态及请求原文做的人工语义追踪。关键词检索只用于导航；同文件、同名函数或同一行均不足以判断等价。每个已有候选身份已核对到实际事件或状态。机读结果为 [50 条追踪](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/retrospective/manual-50-case-trace.json)，完整表格在文末。

## 问题一：核验要求追踪依赖，但实际只允许一轮工具读取

冻结配置 `publication_gate.max_steps=2`，循环把最后一步强制保留为无工具判决，因此最多只有一轮工具读取。提示同时要求先读取候选前后至少 100 行，涉及回归再读取 diff，参数/返回值问题还必须核对真实声明。这些要求在跨文件问题上无法顺序完成：第一轮读完候选，才知道缺哪个定义，此时已经只能判决。

审计重建了优化版 **219 个不同首提示的 gate 会话**，全部只有一轮带工具调用的 assistant 消息；219 次 read_file、211 次 read_diff、仅 8 次 search_code。基线重建 238 个会话，也全部只有一轮。优化版执行指标是 221 次 agentic_attempted；按首提示归组只能重建 219 个不同会话，因此下文工具统计的分母明确为 219，不冒充全部 221 次尝试。

| 实际候选 | gate 缺失的材料 | 材料实际在哪里 |
|---|---|---|
| 槽位 19，`finding_c56a41e7`，子类缺抽象方法 | 只读 grouptype.py，以没有父类 abstractmethod 定义为由拒绝 | 同一冻结 PR 的 detector.py 明确新增 `@abc.abstractmethod build_occurrence_and_event_data` |
| 槽位 47，`finding_cdcf053c`，将 safeParse 包装对象存入凭据 | 只读 Google Calendar 调用方，以没有 helper 返回形状为由拒绝 | 同 PR 新增 parseRefreshTokenResponse.ts，明确 `return refreshTokenResponse`，前面调用 `safeParse` |
| 槽位 04，`finding_adc18a1e`，datetime 被 floor | 未读调用方，以没有 datetime 排序前提为由拒绝 | 同 PR organization_auditlogs.py 明确选择 OptimizedCursorPaginator、`order_by="-datetime"` |

这证明的是**存在且可取得的证据没有进入判决输入**，不把事后补读当作模型当时已经取得的证据。某些候选还可能有被更早异常遮蔽等影响范围问题，最终发布仍应独立确认。

实现依据：[冻结 escalation.py](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/engine/escalation.py:129)、[强制最后一步](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/engine/escalation.py:323)、[配置](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/reviewforge.yaml:112)。实际输入与工具结果见 [gate 账本](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/retrospective/gate-evidence-ledger.json)。

**为什么这样设计，假设还成立吗？** `git blame` 指向 `d901e33b`：2026-07-29 用 planted-issue 回放中超过 95% 的判决一致性，将四步减为两步，假设歧义已有 verifier 处理。`85038485` 同日为避免额外第三次调用，把最后一步改成强制判决。节约调用的动机合理，但本轮历史 PR 中需要实际读取的父类、helper、调用方并没有随候选交给 gate，原假设不覆盖这些场景。

## 问题二：6000 字符静默截断，甚至截掉被审查的那一行

核验收到工具结果后直接执行 `str(result)[:6000]`，没有标注截断位置或提供续读指针。请求“候选前后 120 行”并不保证候选本身进入 6000 字符窗口，长行、长注释和大 diff 尤其容易触发。

| 实际保存的 gate 会话 | 基线（238） | 优化版（219） |
|---|---:|---:|
| read_file 返回恰好 6000 字符 | 135 | 118 |
| read_diff 返回恰好 6000 字符 | 77 | 62 |
| 候选文件的 read_file 未包含候选行号 | 7 | 10 |

优化版 118/219，即 **53.9%** 的读取文件回执触及字符上限。10 个未包含候选行号的会话中，6 个最终被拒绝、4 个发布；后者可能从 diff 读到了关键行，不能把这 10 个全部记成漏检。

最明确的现场是 Sentry #93824 的 `finding_357d6bf8`：

```text
候选：flusher.py 第 339 行，deadline 耗尽后 break，跳过剩余进程 terminate
请求：read_file(start_line=219, end_line=459)
实际送达：6000 字符，只到第 337 行
同时 read_diff：也被截为 6000 字符，未到 join 改动块
最终拒绝理由：没有看到循环、break 和 terminate，无法证明
```

完整冻结 patch 的 join 改动确有新增 `if remaining_time <= 0: break`，其后才是循环内 terminate。此处首先失败的是原文送达，而不是发现模型不会理解该控制流。证据：[实际请求](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/03/wire-bodies/e3f76897313548719085ce2b8390be11-request.json)、[冻结 patch 摘录](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/retrospective/frozen-patch-evidence.json)。

**设计假设：** `9e29fb74` 于 2026-06-29 加入上限以防 read_file 撑爆上下文；但“保留返回开头就保留关键证据”不成立。修复应围绕候选锚点和对应 diff hunk，报告实际送达范围与完整性，并支持有界续读，不能只把 6000 改成更大的常量。

实现依据：[budget.py](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/engine/budget.py:8)、[截断调用](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/engine/escalation.py:374)。

## 问题三：read_file 绑定历史 head，search_code 却没有绑定 PR SHA

legacy 的 `_search_code` 调用 GitHub `/search/code`，查询只有 pattern、repo、可选 path，没有传入 PR 的 head SHA；已存在的 PRHeadWorkspace 搜索只为非 legacy 模式启用。搜索还只返回路径，不提供声明原文。历史 PR 的文件读取和搜索因此没有使用同一份版本快照。

实际反例是槽位 47 `finding_2d22aa6e`：gate 搜索 `refreshOAuthTokens` 得到 `No results`，因没有函数声明而拒绝“第三参数把 credentialId 当 userId”。但冻结 PR 文件列表中已有新 helper，声明明确是：

```ts
const refreshOAuthTokens = async (
  refreshFunction: () => any, appSlug: string, userId: number | null
) => { /* ... */ }
```

槽位 08 的 `class PollFeed` 搜索则返回 `plugins/discourse-rss-polling/app/jobs/jobs/discourse_rss_polling/poll_feed.rb`，与本历史 PR 的 `app/jobs/scheduled/poll_feed.rb` 位置不同。这是实际取证版本不一致的线索，不只是对源码的静态推测。优化版 8 次 gate 搜索中 4 次返回 `No results`，不能把这些空结果当作历史快照内不存在的证明。

**对原评测审计的补充：** 产品源码、PR 元数据和 patch 的冻结审计仍然成立；“冻结 SHAs”不等于“所有动态导航均已固定到该 SHA”。两版共用检索实现与 GET 缓存，可以比较本轮实现的结果，但不能称为所有检索输入都严格固定在历史 head。既有分数保持原样，本复盘记录这一限制。

实现依据：[gateway.py](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/tools/gateway.py:428)、[github_api.py](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/tools/github_api.py:124)、[实际搜索回执](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/47/wire-bodies/8dc83bb0ae074c01afac6d4513d71cde-request.json)。

**设计假设：** 此搜索从最初 `697adb5` 的仓库级查询沿用，后续 gateway 又明确为兼容 legacy 保留旧路径。在审查历史 PR 或尚未进入默认分支的新 helper 时，该假设不成立。应复用现有固定 head 工作区能力，并明确搜索范围、版本和是否完整；不能以默认索引补出的路径作为同版证据。

## 问题四：文件类型白名单和闭合选择留下实际未审查的行为文件

`_correctness_files` 的后缀列表没有 `.es6`、`.erb`、`.hbs`、`.scss`，且最多选前 32 个文件。`_merge_tasks` 会把 LLM 提议的 correctness 文件列表重新替换成此确定性列表，因此不能指望 planner 自行补救。语义编译器仍可为未识别文件产生 fallback 单元；问题不是“完全没有单元”，而是这些单元未必获得任务。

槽位 37 Discourse #8 的分页参考提供了确定现场：

```js
// app/assets/javascripts/admin/controllers/admin-group.js.es6
return Math.floor(this.get("user_count") / this.get("limit")) + 1;
// user_count=100, limit=50 时得到 3 页，预期 2 页
```

原文件在冻结 PR 中，但最终全部 tasks 中没有任何任务分配该控制器，相关 group.hbs 也没有分配。执行冻结源码中的纯选择函数，实际只选出 routes、group.js、Ruby controller 等五个文件，复现了排除结果。后续 closure 集中在其他文件，没有补上这处覆盖。

此外，closure 先按风险阈值筛选，再取有限的 24 个单元；只有“零候选且没有选中项”才触发无视风险的 correctness fallback。`mandatory` 本身不绕过风险门槛。该机制可限制成本，但不能保证每个变化中的行为单元至少被审查一次。

此 PR 最终 `completed`，但覆盖回执为 48 个 mandatory、12 个 mandatory_success、21 个 abstained。优化版其余 48 个 completed PR 也都保留 abstained。源码注释本来就明确区分 operational terminality 和 coverage，故不能通过改状态标签消除缺口；应分别展示“运行结束”和“实际覆盖”。`mandatory_success` 也不是缺陷召回率，不能直接按其比例推算模型成绩。

实现依据：[planner.py](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/engine/planner.py:334)、[文件选择](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/engine/planner.py:568)、[closure 选择](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/source/backend/src/reviewforge/engine/orchestrator.py:2761)、[离线复现与 50 项覆盖记录](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/retrospective/offline-probes.json)。`77c61eb8` 的意图是为生产行为变化提供默认 correctness 覆盖，实际白名单却未覆盖这些历史前端/模板格式。

22 个未见同机制候选里也有已分配文件仍漏发现的实例，例如 UsernameForm.java 缺参数、Sentry 的 zip 顺序关联、webhook schema.parse 错误响应。修文件路由后，仍要针对参数绑定、数据关联、错误边界和生命周期验证发现能力，不能宣称覆盖修复包办全部召回。

## 问题五：缺证与误报共用终态，且不完整输入也会放行错误解释

gate 的提示明确要求“证据不足”也返回 `false_positive`，与“已经找到反证”的误报共用状态。上述一次读取与静默截断把取证失败压成了语义拒绝，后续无法从终态区分：问题是错的，还是证据没送到。缺证恢复应保留候选和具体缺口，满足后才重新判断；不应自动发布。

不完整上下文也会造成错误批准。槽位 09 的已发布 `finding_978efe65` 声称原始 guests 被传给 mailer，就会把黑名单地址当收件人。gate 承认未读下游函数仍批准。但同 PR email-manager.ts 的实际发送集合是 `calendarEvent.attendees.map(...)`，`newGuests.includes(...)` 用于选择模板，原始 guests 本身不是收件人遍历集合。这里“黑名单仍被发信”的因果解释缺乏支持；既有 attendee 是否会选错模板是另一项需准确描述的问题。提高可取得证据的质量有机会同时改善召回与准确性。

不能反过来把公开参考当成强制放行清单：

- 槽位 24 的参考称 `hash(tuple(sorted(project_ids)))` 会被每进程随机盐改变，但这里是整数 tuple。本地同 Python 运行时用四种 `PYTHONHASHSEED` 启动四个进程，示例值 hash 完全相同。该随机盐理由不成立；这不证明跨 Python 版本可移植，也不证明 hash 无碰撞，故保留原评分但不为提分学习这个理由。
- 槽位 12 的 Optional.get 风险在删除前代码已存在，拒绝其“本次新回归”的表述有依据。
- 被 monkeypatch 的 sleep、cache 二次检查、BlockedEmail 统计副作用等，存在参考范围与当前“足以打扰作者”的发布范围差异，必须单独讨论真实影响，不能混入已确认的取证故障数量。

## 这次优化修了什么，又留下什么

原始提案 1,149 条，解析并选择 1,145 条，4 条被 reviewer 维度规则排除。没有候选因为原 1000/2000 字符限制或 schema-invalid 被丢弃；并不意味着所有模型响应均合法，仍有格式错误事件。6 次 triage 截断均触发拆批，12 个子批恢复，最终 triage_failed=0。旧的长度与拆批问题不是本轮主要损失来源。

但发现阶段仍产生大量重复或不可发布提案，解析并选择不等于进入最终状态。159 个解析提案 ID 未出现在最终 findings 集合，closure 中存在按 `(file,line,category)` 直接跳过已有身份的代码。这里可能包含正常重复，不能称为 159 个缺陷丢失；目前缺少覆盖所有这类跳过的代表映射，需补可追踪原因和同位置不同机制反例。已记录的 root-cause-cluster 吸收项也不能直接当作错误合并。

本轮已知审查 tokens 只下降约 1.33%，队列时间反而增加约 3.96%。发现与 closure 仍是主要工作量；单纯取消最终 gate 没有质量或成本依据。本次不对四类结构问题分别能恢复多少 TP 作估计，因为尚未做受控修复对照。

## 建议的修复与验收顺序

| 顺序 | 修改目标 | 先做的离线验收 | 随后真实验证 |
|---|---|---|---|
| 1 | legacy 搜索、读取统一到冻结 base/head；导航和原文携带真实版本与范围 | 历史路径变动、新增 helper、默认分支不含该符号；空结果不得冒充完整不存在证明 | 固定小样本核对真实送达原文，不先重跑 50 PR |
| 2 | 原文围绕候选锚点、diff 围绕目标 hunk，显式截断与有界续读 | 用本轮第 339 行现场和长行/大 diff 反例，断言候选行一定送达或返回明确缺口 | 验证读到关键行后能结束，记录调用与用量 |
| 3 | 核验能取得必要依赖，并区分具体反证与可恢复缺证 | 父类抽象方法、safeParse 返回形状、第三参数声明；增加真实反例防止盲目放行 | 相同模型和判分下对照缺证恢复与误报，不全面放宽阈值 |
| 4 | 每个变化中的行为文件有明确任务或显式未覆盖原因；语言/模板分派与有限预算匹配 | `.js.es6`、`.erb`、`.hbs`、样式行为及超过 32 文件场景；已审单元不反复挤占未审单元 | 检查真实任务覆盖，再看参数、顺序、异常边界等发现质量 |
| 5 | 所有提案删除/合并均能回到代表与原因；压缩重复审查 | 同位置不同机制保留，同机制同修复合并；逐 ID 对账 | 对质量、重复率、费用和尾延迟做配对比较 |

前三项是紧密关联的取证修复，应先分项离线验证，再组合成一个明确冻结版本。具体缺证状态与恢复边界需要在实现前写清；本复盘没有擅自引入整套新工作流，也没有提高全局调查额度。完成小样本后，当前 50 PR 只能用作已知回归集，再预先冻结未参与本轮诊断的验证集，全部 partial/失败一并评分。

## 证据范围与可重复性

- 分析读取本轮冻结源码、100 项事件/状态、实际 wire 请求、400 项原评分；不读取当前工作区未提交改动来代表已运行版本。
- 已回查模块注释和 `git blame`。Issue 列表检索未找到 legacy/triage/候选/召回/去重的对应分析项；一次 GraphQL 查询失败后以 REST 列表复查，不能据此断言不存在其他历史讨论。
- Obelisk 检索主要返回当前任务的既有摘要，未作为独立历史证据；设计假设以冻结源码及提交注释为准。
- [工具统计](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/retrospective/gate-evidence-summary.json)、[流转统计](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/retrospective/flow-summary.json)、[离线探针](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/retrospective/offline-probes.json)、[patch 原文](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/retrospective/frozen-patch-evidence.json) 均可核对；重建脚本保存在同目录。

## 50 条参考的逐项去向

下面的 `golden_index` 从 0 开始；槽位与 `.reviewforge/benchmarks/legacy-paired-full50-20261201/inputs/NN.json` 一一对应。回执路径均相对于该运行目录；机读追踪含完整 PR URL、原始参考、候选正文、拒绝理由和精确事件行号。“已有相近候选后被拒”包含合理拒绝和待复核项，不代表已经证实误拒。

| # | PR 槽位 / 参考索引 | 问题 | 轨迹分类 / 最终处置 | 候选 | 证据与边界 |
|---:|---|---|---|---|---|
| 1 | 03 / 0 | shard / shards 指标标签不一致 | 已有相近候选后被拒 / publication-gate | `finding_a885c08e` | gate 承认标签不一致，但变更证明/用户影响不足；diff 回执截断。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/03/wire-bodies/512dc997eccf4f199f6faea62db108ce-request.json) |
| 2 | 03 / 1 | monkeypatch 令 sleep 失效 | 已有相近候选后被拒 / publication-gate | `finding_2b58288e` | gate 认为 join 仍可同步，按测试质量/风格拒绝；不能直接记作误拒。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/03/wire-bodies/f2a3be0b9dab4ee49e102368c50e3194-request.json) |
| 3 | 03 / 3 | shutdown break 跳过 terminate | 已有相近候选后被拒 / publication-gate | `finding_357d6bf8` | 候选行 339 未送达：read_file 219–459 被截至 337，diff 同样截断；gate 以缺证拒绝。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/03/wire-bodies/e3f76897313548719085ce2b8390be11-request.json) |
| 4 | 04 / 1 | member 为 None 时访问属性 | 已有相近候选后被拒 / judge | `finding_1008e008` | 校准拒绝；同块还有未定义 organization_context，可能先抛 NameError，参考缺陷归因需隔离。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/04/events/4e463567ea15.jsonl:15) |
| 5 | 04 / 2 | datetime 向下取整导致游标分页错误 | 已有相近候选后被拒 / publication-gate | `finding_adc18a1e` | gate 未读 audit logs 调用方/排序条件，以缺少前提拒绝。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/04/wire-bodies/e6b4610f39b449e1b3b40a12e646eac0-request.json) |
| 6 | 05 / 1 | TotalDocs 遍历 map 与并发写竞争 | 未见同机制候选 / — | `—` | 只有 nil/startup 等相关候选，未找到同一 map 遍历竞争的提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/05/state.json) |
| 7 | 07 / 2 | SQL 字符串插值风险 | 未见同机制候选 / — | `—` | 未找到同一插值链路提案，参考定位和完整数据流仍需独立确认。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/07/state.json) |
| 8 | 08 / 3 | ERB end if 语法错误 | 未见同机制候选 / — | `—` | 未找到同一模板语法错误提案；.erb 不进入默认 correctness 文件列表。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/08/state.json) |
| 9 | 08 / 4 | RSS content 为 nil | 已有相近候选后被拒 / publication-gate | `finding_792b97f6` | gate 以缺少 feed 输入契约/现有调用证据拒绝。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/08/wire-bodies/41a5c2bd67e94a0894b31819464c2829-request.json) |
| 10 | 08 / 5 | request.referer 进入 JavaScript 的 XSS | 未见同机制候选 / — | `—` | 其他 XSS 提案涉及不同输入/位置，不能当作该链路已发现。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/08/state.json) |
| 11 | 09 / 2 | newGuests 与完整 attendees 的模板映射 | 相关评论机制不等价 / publication-gate | `finding_978efe65` | 已发布相关候选声称会向黑名单收件人发信，未准确表达参考的模板映射机制；不是等价命中。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/09/wire-bodies/e761c1b1226342509b0561138825054e-request.json) |
| 12 | 09 / 4 | disableStandardEmails 开关未保持 | 未见同机制候选 / — | `—` | 未找到同一邮件开关提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/09/state.json) |
| 13 | 10 / 1 | updateEvent 使用未定义 credential | 未见同机制候选 / — | `—` | 未找到同一未定义变量提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/10/state.json) |
| 14 | 12 / 0 | Optional.get 无值时抛错 | 已有相近候选后被拒 / publication-gate | `finding_742dec89` | gate 指出删除前代码同样调用 Optional.get；可能是既有问题，不能为提分强制放行。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/12/wire-bodies/92a0eaa10ce34e0bbd40a0074bd994ba-request.json) |
| 15 | 12 / 1 | recovery credential id 遗漏 | 未见同机制候选 / — | `—` | 未找到同一标识符丢失提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/12/state.json) |
| 16 | 13 / 1 | getClientsWithPermission 查询条件混用 | 未见同机制候选 / — | `—` | 出现相反方向的 findByName/type 提案，未找到参考所述 findByType/name 机制。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/13/state.json) |
| 17 | 15 / 0 | BouncyCastle provider 选择 | 已有相近候选后被拒 / publication-gate | `finding_bdc99bec` | gate 未取得运行时 provider/调用契约，按未证明拒绝。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/15/wire-bodies/500486db4b5d47f18359a1c0c10e1e51-request.json) |
| 18 | 16 / 0 | group count 的 null 契约 | 已有相近候选后被拒 / judge | `finding_7d77d093` | 校准以接口/调用契约不足拒绝。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/16/events/6414580e5570.jsonl:50) |
| 19 | 17 / 0 | isConditionalPasskeysEnabled 缺参数 | 未见同机制候选 / — | `—` | UsernameForm.java 已分配 correctness/security，但未出现该参数提案，属于已路由仍漏发现。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/17/state.json) |
| 20 | 18 / 0 | zip(error_ids, events.values()) 顺序错配 | 未见同机制候选 / — | `—` | 文件已分配 correctness，未找到同一顺序关联提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/18/state.json) |
| 21 | 19 / 0 | MetricAlertDetectorHandler 缺抽象方法实现 | 已有相近候选后被拒 / publication-gate | `finding_c56a41e7` | gate 只读 grouptype.py；抽象方法定义在同 PR detector.py，未读取便以缺定义拒绝。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/19/wire-bodies/ce0db3e4231149df816de90af92c1d43-request.json) |
| 22 | 23 / 2 | datetime floor 游标问题另一 PR | 已有相近候选后被拒 / judge | `finding_8f9829e5` | 校准以未证明调用排序前提拒绝，未进入最终 gate。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/23/events/fba8b903bc97.jsonl:33) |
| 23 | 24 / 0 | 整数 tuple hash 被声称跨进程随机 | 已有相近候选后被拒 / judge | `finding_a4bc35ef` | 校准指出整数 tuple 不受 PYTHONHASHSEED 的字符串盐影响；离线多 seed 验证，拒绝有依据。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/24/events/cfd083fc7e30.jsonl:327) |
| 24 | 24 / 1 | dataset 与 scoped_dataset 混用 | 未见同机制候选 / — | `—` | 未找到同一作用域数据集提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/24/state.json) |
| 25 | 25 / 1 | 下划线拼接 cache key 碰撞 | 已有相近候选后被拒 / publication-gate | `finding_7ee18c52` | gate 要求证明租户/环境标识字符契约，现有材料不足。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/25/wire-bodies/600d1174f2e241239a803b15b470fb68-request.json) |
| 26 | 26 / 0 | OAuth state 固定值 | 未见同机制候选 / — | `—` | 仅有 URL 编码等不同问题提案，未找到同一 state 防护问题。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/26/state.json) |
| 27 | 26 / 1 | sender metadata 遗漏 | 已有相近候选后被拒 / publication-gate | `finding_be5dbedf` | 代表候选进 gate 后以 sender/metadata 契约不足拒绝，另有被合并的相关候选。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/26/wire-bodies/9a5b7c97a18a4cb2b6ea1d28bd993f48-request.json) |
| 28 | 28 / 1 | 数据库方法未实现 | 已有相近候选后被拒 / publication-gate | `finding_9775a579` | gate 将其判为既有 stub/尚未连通的实现范围；需单独复核需求边界。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/28/wire-bodies/375ad0cb10624f34aa76533317121649-request.json) |
| 29 | 29 / 0 | cache 缺 double check | 已有相近候选后被拒 / publication-gate | `finding_20551158` | gate 承认重复构建可能，但按微优化而非可证用户缺陷拒绝，属于范围差异。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/29/wire-bodies/1f4af3db387d4b96b3e272c97fc13f4a-request.json) |
| 30 | 31 / 1 | SilenceGrafanaRuleDrawer 无 ruler | 未见同机制候选 / — | `—` | 未找到同一数据源能力判断提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/31/state.json) |
| 31 | 33 / 0 | 设备数量上限 TOCTOU | 已有相近候选后被拒 / publication-gate | `finding_4604e231` | gate 未取得硬上限/并发要求的契约，拒绝理论竞态。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/33/wire-bodies/aef707db0b6e480bb9b87dfa3ad1d401-request.json) |
| 32 | 33 / 2 | RowsAffected 错误处置 | 已有相近候选后被拒 / judge | `finding_25ed1d30` | 同一 RowsAffected 机制在校准被视为有意行为；另一个 MySQL 分支代表到 gate 后因 DSN/驱动行为缺证被拒，二者不可混为一条。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/33/events/49ea5c5de3ae.jsonl:47) |
| 33 | 34 / 0 | localeString Symbol 行为 | 未见同机制候选 / — | `—` | 未找到同一 locale/Symbol 提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/34/state.json) |
| 34 | 35 / 1 | TestLogger.FromContext 创建新实例丢日志 | 已有相近候选后被拒 / publication-gate | `finding_778adab4` | gate 只读 fake.go，未读调用与日志断言契约，按缺证拒绝。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/35/wire-bodies/83fbf082679e4048899cc315bc111f23-request.json) |
| 35 | 37 / 1 | 分页整除时多出一页 | 未见同机制候选 / — | `—` | admin-group.js.es6 和 group.hbs 未被任何任务分配；floor(100/50)+1=3。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/37/state.json) |
| 36 | 38 / 0 | BlockedEmail 查询修改统计 | 已有相近候选后被拒 / publication-gate | `finding_3f4dcfac` | gate/校准认为统计更新是有意行为，不能直接认定误拒。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/38/wire-bodies/9b3030025af742ea96c2f697ef961f41-request.json) |
| 37 | 38 / 1 | BlockedEmail 大小写不一致 | 已有相近候选后被拒 / publication-gate | `finding_5568f848` | gate 搜索 should_block? 未找到结果，未补到真实历史调用契约。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/38/wire-bodies/5bce6281b71548dab5421990f6c61e9d-request.json) |
| 38 | 39 / 0 | noscript float/flex 布局 | 未见同机制候选 / — | `—` | 未找到同一布局提案；样式文件不在默认 correctness 列表。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/39/state.json) |
| 39 | 43 / 0 | Prisma 空 updateMany 触发 updatedAt | 已有相近候选后被拒 / publication-gate | `finding_72f85131` | gate 未确认实际 Prisma 版本/空更新语义；另有性能候选，不能据参考自动放行。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/43/wire-bodies/730a3ef9597f48b8aedac0a153c7ee6b-request.json) |
| 40 | 43 / 1 | generic Error 与 TRPCError | 未见同机制候选 / — | `—` | 未找到同一错误类型提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/43/state.json) |
| 41 | 45 / 0 | SMS retry OR 条件遗漏通知方式 | 已有相近候选后被拒 / publication-gate | `finding_4ad6ef86` | gate 认为非 SMS 重试语义未被证明，未读取足够调用契约。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/45/wire-bodies/eb270b8896ff45a193782e7c854b1738-request.json) |
| 42 | 46 / 0 | 组织没有子团队时成员遗漏 | 未见同机制候选 / — | `—` | 未找到同一组织成员查询提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/46/state.json) |
| 43 | 47 / 0 | refresh_token 字符串字面值 | 已有相近候选后被拒 / publication-gate | `finding_0dcae9a2` | gate 对 fallback/上游 token 契约缺证，未完成依赖追踪。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/47/wire-bodies/d498c6d03e5e43f9a028dcd2e2d9d52e-request.json) |
| 44 | 47 / 1 | 将 safeParse wrapper 当 token 保存 | 已有相近候选后被拒 / publication-gate | `finding_cdcf053c` | gate 未读同 PR parseRefreshTokenResponse.ts；该 helper 明确返回 safeParse wrapper。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/47/wire-bodies/bc17f5b35aa449998d3dbc6f3423af16-request.json) |
| 45 | 47 / 4 | credentialId 传给 userId 参数 | 已有相近候选后被拒 / publication-gate | `finding_2d22aa6e` | gate search_code(refreshOAuthTokens) 返回 No results；同 PR 新 helper 定义第三参数为 userId。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/47/wire-bodies/8dc83bb0ae074c01afac6d4513d71cde-request.json) |
| 46 | 47 / 5 | Salesforce statusText 判断 | 未见同机制候选 / — | `—` | 其他 helper 的 response.ok 提案不等价，未找到同一 statusText 机制。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/47/state.json) |
| 47 | 47 / 6 | Salesforce 仍使用旧 token | 已有相近候选后被拒 / publication-gate | `finding_3272a8fe` | gate 涉及既有行为及框架自动刷新推断，未形成完整依赖证据，结论需复核。 [wire](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/47/wire-bodies/7f8f148e06804ada935b0779a15e05b6-request.json) |
| 48 | 47 / 7 | webhook parse 失败返回 500 | 未见同机制候选 / — | `—` | 相关文件有三名 reviewer 任务，未找到同一错误响应提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/47/state.json) |
| 49 | 49 / 0 | backup codes 大小写转换 | 未见同机制候选 / — | `—` | 只找到时序等不同问题，未找到同一大小写机制。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/49/state.json) |
| 50 | 49 / 1 | object URL unmount 回收 | 未见同机制候选 / — | `—` | 只有缺测试的相关建议，未找到同一生命周期缺陷提案。 [事件/状态](E:/ReviewForge/.reviewforge/benchmarks/legacy-paired-full50-20261201/optimized/prs/49/state.json) |
