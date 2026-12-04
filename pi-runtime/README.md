# ReviewForge Pi runtime

独立的 TypeScript + Pi Coding Agent SDK 入口。模型固定 OpenCode Go 的
`deepseek-v4.1-flash`，端点为 `https://opencode.ai/inference/go/openai/v1`。
SDK 固定 `@earendil-works/pi-coding-agent` / `pi-ai` 1.7.0。

当前入口审查本地 Git 仓库中两个完整 commit ID 之间的变化，输出本地评论候选。
这不是现有服务、GitHub webhook 或自动部署入口；远程部署仍由原分支管理。

## 安装与运行

需要 Node >=22.19、Python >=3.11、Git，先在 `backend` 安装锁定的 Python 依赖：

```sh
cd backend
uv sync --frozen --python 3.12
cd ../pi-runtime
npm ci --registry=https://registry.npmjs.org
```

通过环境变量注入 `REVIEWFORGE_PI_API_KEY`。也可设置 `REVIEWFORGE_PYTHON`，
或通过 `--python` 指定已安装 ReviewForge 依赖的 Python 解释器。

```sh
npm run review -- --repo /absolute/repo --base FULL_BASE_SHA --head FULL_HEAD_SHA \
  --state-dir /absolute/run-state --python ../backend/.venv/bin/python --preflight

npm run review -- --repo /absolute/repo --base FULL_BASE_SHA --head FULL_HEAD_SHA \
  --state-dir /absolute/run-state --python ../backend/.venv/bin/python
```

Windows 使用相应的绝对路径和 `.venv/Scripts/python.exe`。`--preflight` 检查
快照和绑定，不请求模型。同一参数移除 `--preflight` 即可执行。

审查真实 PR 时应额外传入 `--change-manifest /absolute/pr-scope.json`，把 PR 的
变更范围与双侧源码区分。base 分支在分叉后前进时，两个提交的整树差异会混入
其他变更，不能用它代替 PR 文件清单。清单来自可信的完整 PR 元数据，不包含参考答案：

```json
{
  "version": 1,
  "repo": "owner/repository",
  "base_sha": "FULL_BASE_SHA",
  "head_sha": "FULL_HEAD_SHA",
  "file_list_complete": true,
  "files": [
    {"filename": "src/app.py", "status": "modified", "patch": "@@ -1 +1 @@\n-old\n+new"}
  ]
}
```

重命名/复制还需要 `previous_filename`；`patch` 可省略，但会显式显示导航缺失。
上游 patch 的完整性不作保证，它始终只是导航。原文读取仍绑定原 base/head 的
真实 Git objects，范围文件及 patch 改变也会拒绝接续旧运行。不传清单时仍是普通
两提交整树比较。

默认整个变更集共享 15,000,000 tokens、200 次请求，每次最多输出 32,768 tokens；
可分别通过 `--max-tokens`、`--max-requests`、`--max-output-tokens` 设置。
较长推理可用 `--request-timeout-seconds` 调整单次请求超时（默认900秒）；该值
也绑定运行。SDK识别的输出上限与实际请求一致，截断原文保留并明确记为partial，
不自动把缺失判决当成通过。
额度是含输入历史的累计用量，不是上下文窗口。下一次请求先预估占额；实际超过
预估会如实保留并阻止后续超额请求，不能保证供应商绝对不会超过预估。

退出码：`0` 表示范围判断和所有候选核验完成；`2` 表示 partial，结果与已有发现仍保留。
无效配置或基础设施初始化失败使用普通非零错误退出。

## 核心边界

- Pi 维护一个连续发现会话，候选在发现工具批次之间及时独立核验；核验不继承主审推理。
- `save_question` 在切换调查目标时保存问题、进度和下一判别动作，读取自动关联。
  `read_work` 可分页回查旧查询及原文导航；blocked 保留必要缺口，不冒充已解决。
  `read_work(view="actions"|"sources")` 包含未绑定问题及失败的查询；独立核验只能
  查看自己的索引和提案证据，不继承主审问题。私有候选允许先提出有原文依据、具体
  触发和潜在影响的可检验疑点，独立核验再查反证，避免等全PR调查结束才保存。
- `read_related` 显式指定关系、双侧及起点；名字引用与动态关系仍是近似导航。
- `revise_candidate` 修订同一候选并使旧批准失效；新稿由新独立会话核验。
  `record_verdict confirmed` 引用输入中的 `approval={revision,claim_sha256}`，绑定整稿、
  严重程度和建议，无需重抄正文；较窄结论用 `revise` 退稿。核验可用
  `read_work(view="approval")` 回查准确版本与正文。
- Python 只读固定 Git objects，工作区修改不会改变审查原文。重命名及删除保留双侧路径。
- Python 提供一份 JSON 工具协议，Pi 装载和后端校验共用，不开放 shell、编辑或发表工具。
- diff 和搜索是导航。只有原文实际进入本会话的成功请求后才能支持候选或引用；
  同一回复里先读取再提交不算已经送达。核验批准绑定原文、完整主张和提交版本。
- `gaps` 保存必要事实缺口、失败或未解决行为问题；非必要范围说明保存在 `limitations`。
  未答问题、未核验候选、未知请求和预算停止不能因范围说明而变为 completed。
- SDK 自动重试及适配器重试关闭。每个物理请求，包括压缩请求，都经过同一计量入口。
  无法确认是否完成的请求保留预占，不自动补发。供应商内部重试不在客户端可见范围内。

`--context-target-tokens` 默认96000，通过 Pi 原生机制提前压缩工作历史；完整原文及
请求仍保留。摘要只能导航，新压缩周期须重新送达原文后才能引用，不因摘要保留了
source_id 就自动继承证据资格。压缩也计入共享预算。

`read_dependency` 支持 PyPI、npm、RubyGems 和 Go。精确版本须由固定快照的锁文件
建立，嵌套项目可指定 `lock_path`。来源按公开校验和验证，Go 对照固定 go.sum；
Python也识别分拆requirements文件、规范化包名、extras、环境标记及hash续行。
归档、完整性元数据和原文摘录独立保存，使用 Pi 专有证据包，不放宽 legacy 的单仓约束。

`run_probe` 只运行具体判别程序，固定输入挂载在 `/work/repo`。无网络、无宿主凭据、
无 Docker socket、目标只读，设有资源与输出上限。默认探测本地已有的官方 Python、
Node、Ruby、Go 镜像并冻结其实际 sha256 ID，不自动拉取或使用宿主 shell。
也可传 `--probe-images /absolute/images.json`，内容为语言到不可变 Docker image ID
的映射，例如 `{"python":"sha256:..."}`。镜像或版本不适用时须记录缺口；失败与超时
不自动确认或推翻缺陷。精确程序、输入哈希、运行时和结果回执保存在运行目录。

`state-dir` 包含 `review.sqlite`（权威证据/候选/请求账本）、`sessions/*.jsonl`
（Pi 原生会话）和 `result.json`（本地结果）。这些文件含仓库原文，应留在私有运行目录。
不要把 API key 写入参数或文件。

同参数重跑会恢复进程意外退出前的原生会话及缺失工具回执；已提交工具凭稳定 ID
重放。已完成或已明确停止的运行只读返回，不自动补预算。SIGINT/SIGTERM 停止当前
请求并阻止启动后续核验，保留 partial。模型、快照、预算、SDK、Python 证据实现或
工具协议改变时使用新 `state-dir`，不能把新实现接在旧实验上。

## 验证

```sh
npm run check
REVIEWFORGE_TEST_PYTHON=../backend/.venv/bin/python npm test
```

集成测试使用真实 Coding Agent SDK 和 Python 子进程、可控的离线模型响应，覆盖
独立送达、真实主链、终态零请求/写入、未知请求禁补发、进程中断工具回执恢复及停止。
真实 Go 校准、限制和后续验收见 [Pi 版本说明](../docs/pi-version.md)。
