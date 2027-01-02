# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

本项目所有重要变更记录于此。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

- 成绩账本里有一行读不出来时，只拦可能记着本请求的那一行。原来 `route` 带请求 ID 时要把整个 `outcomes.jsonl` 严格读一遍，任何一行坏了（比如写到一半留下的半行），之后每一个带请求 ID 的 `route` 都报错退出，直到有人手工修文件。现在坏行的文本里出现本请求的 ID、或者解析后属于本请求时才报错，并写明文件和行号；别的请求留下的坏行跳过。半行如果断在请求 ID 之前就无法归属，会被跳过：这类行只有 `outcome` 写，写入失败时调用方当场已收到报错。含非法 UTF-8 的文件照旧整体报错。

- 命令行给带请求 ID 的调用补上的默认上限 3，不再把已经调高的上限收回去。原来用 `budget request --set-limit` 调高之后，下一条没写 `--max-model-calls` 的派发会把上限压回 3，随即以超额拒绝。现在只有明确写出的 `--max-model-calls`（以及调用方自己传入的另一个上限）才会收紧有人选定的上限（建账时写明，或之后改过）；没写时 `route` 打印的命令和 `--json` 里的上限取账本里现有的值，闲置超过账本保留期、计数器本该清掉的请求不算。没人选定的上限不在此列：请求如果是由不带上限的入口建账的（例如启用了容量策略时，继承了请求 ID 的真实探活按 200 建账），补上的默认 3 照旧把它收紧，`route` 也不打印它。只继承请求 ID（`MAKEWAND_TASK_ID`）而没写 `--request-id` 的 `route` 同样取账本里现有的值。

- 模型启动之后登记进程、登记结束，以及结算（含撤销没启动的预留）时，最多等账本锁 60 秒（原来 5 秒）。原来别的进程占着账本锁超过 5 秒时，正在运行的模型会被结束，已经答完的结果会被记成“结果未知”而丢掉。登记运行中的进程时，等待不超过该命令自己的期限，也不少于原来的 5 秒。登记结束时等满一次 60 秒仍拿不到锁就放弃：不再重试，也不因此丢掉已经得到的答案，占用由随后的结算核对进程后释放。启动之前的记账（标记启动、账号或额度在启动前拒绝时的退回）照旧只等 5 秒，准入本身的等待规则没有变。

- 沙箱启动失败的识别认得 makewand 自己拼出的 bwrap 命令。命令是直接接在 bwrap 参数后面的，没有 `--`，而原来的识别条件要求有 `--`，所以这类失败一直没有被归为沙箱启动失败。

- 在 Claude Code 会话里跑测试不再有 25 项假失败。命令行会从调用方的会话变量推断 `--caller`，测试隔离原来没有清掉 `CLAUDE_CODE_*`。

- 文档与实现对齐。SECURITY.md 写明 Codex 直连 API 接力的开关、触发条件、发出去的内容和辨认办法，宿主降级时环境变量原样继承并逐次审计，以及不可信模式的断网不含 makewand 自己从宿主发出的模型请求。README 和技能说明里的审查档位、时限按现在的实际值改写（审查一律第 3 档，5400 秒，Codex 审查 1800 秒）。`docs/EXECUTION_CONTRACT.md` 删去讲 v4.0.0 已移除功能的段落，预算一节按现行行为改写。SUPPORT.md 的版本表更新为主线受支持、`v3.3.x` 不再受支持。删除 23 个讲已移除功能的评估和验证文档，仍可在 git 历史里查看。本地负载检查的进程关键字去掉一个主机专有的名字。

- 交给各家 CLI 的提示词和沙箱里的命令参数原样传递。给沙箱加内存上限用的是 `systemd-run --user --scope`；systemd 258 起默认会改写 scope 的命令参数：`${名字}` 换成调用方环境里的值（未定义则换成空），`$$` 换成 `$`。不超过 32 KiB 的提示词作为命令行参数交给 `agy`、`codex`、`claude`、`muse`、`grok`、`aider` 时会被改写，且提示词中出现的环境变量名可能被替换为宿主环境值发给外部模型。现在在支持 `--expand-environment`（systemd 254 起）时对 scope 与可用性探测统一加上 `--expand-environment=no`；仅当 `systemd-run --help` 成功返回含 `--scope` 且不含 `--expand-environment` 的帮助时才省略该选项，探测异常或非零退出时仍按带 `--expand-environment=no` 探测 scope 且不降级为无保护 scope。Muse 自带的 scope 复用同一选项并在无法确认安全时 fail-closed 拒绝启动。Go 侧 `internal/processjob` 的同类调用暂未修改。

- `route` 不再推荐已用 `makewand disable` 停用的工具。原来只有高风险审查会跳过它，普通路由照样列出，到派发时才被拒绝。有登录失败或启动错误记录且未过期的工具，在普通路由里排到后面并注明原因，照样可以派；同时有额度标记的，两条原因都写出来。停用期间留下的“已停用”记录，在工具重新启用后不再算数。

- Codex 周额度用完时，`route` 重新能自动兑现账号里的赠送重置。检查用的口径取错了：有已存的拒绝记录时（额度用完时通常都有）先返回那条记录，文字对不上，兑现就不会发生。

- `makewand probe` 对 AGY 的真实探活改用本机目录里现有的原生 Gemini 型号。原来写死的 `gemini-3.8-flash-low` 已经不在 AGY 的目录里，用它探活说明不了登录和地区封禁是否已恢复。目录读不到时用 `gemini-4-hydrogen-low`。

- `makewand sandbox --repo-trust untrusted` 落实不可信模式：工作区只读、沙箱内断网、没有 bubblewrap 时拒绝执行。原来这个参数被收下，却没有传给执行层，命令照样可写、可联网。执行层收到不可信级别时自己强制只读和断网，不依赖调用方另外传参。

- 不可信仓库的 `makewand review`（包括 `--local-only`）在没有 bubblewrap 时一律在开始前拒绝。原来设了 `MAKEWAND_UNSAFE_HOST_EXEC=1` 时会先在宿主上对仓库运行 git，派给 Codex、AGY 时才被拒绝，`--local-only` 则会照常审完。

- `dispatch/` 下的 `ai-dispatch` 和 Muse 包装给 `systemd-run` 加上 `--expand-environment=no`，与主程序一致（见上一条）。

- 以下十条是 11-30 到 12-15 合并时没有记入的改动，按提交补记。`route --simple` 从本机型号目录选型号，并保留审查的排除项。

- Gemini 4 各型号按家族分档；AGY 里第三方模型的 429 只影响那个模型，不连带原生 Gemini；Codex 的错误写入遥测；`status` 和账本压缩的几处修复。

- `budget request --set-limit` 不必再重复写 `--max-model-calls`。

- 新增 Codex 直连 Responses API 接力，须单独开启，默认关闭：Codex 订阅额度用完或被限流时，只读任务的提示词改发到配置的 API 端点。开关、范围和辨认办法见 SECURITY.md。

- 复审路由可以带 `--exclude-review-family`，并能选到当前的强档型号；Claude 的额度拒绝按整个账号记，不再只算单个型号；成绩与调用记录关联时跳过已回收的行。

- 审查相关的参数放宽，Muse 的拒绝记录保留更久，审查判 fail 的记账加了防护，慢的候选降权，`--caller` 可以从调用方的环境推断，以及其他几处命令行改进。

- 模型没启动就失败的启动错误退回这次调用的计数；bwrap 自身的退出归为沙箱启动失败；账本里进程已退出却停在“已启动”的行会被压缩；只读环境下也能用 `budget request` 查看预算。

- 审查一律从第 3 档（强档）起选，不再按难度从低档起；`route` 打印的审查时限随之为 5400 秒，Codex 审查 1800 秒。文档和 CI 与主线对齐。

- 已退出的进程留下的容量占用行会被回收，不再占着并发名额；配置了容量策略时默认使用分层调用账本。

- 宿主侧运行的 git 命令不再执行仓库配置里的钩子、fsmonitor 和外部差异驱动；裸仓库加链接工作树的布局可以进沙箱；API 和本地模型的回答默认只作为文本返回，不自动写进工作区。

- `budget request` 查一个还没有放行过调用的请求时，报错写明原因和做法：这个账本里还没有它的调用；上限在第一次派发时按 `--max-model-calls` 建立（带 `--request-id` 时默认 3），之后才能查看或调整；派发时用了 `--call-budget-file` 的要带同一个；再核对 ID 拼写。报错里会显示查的是哪个账本。原来只有一句“request ID is not present in the shared ledger”，10-21 到 11-29 各会话约 36 次在派发前去查或调预算，碰到后反复重试。预算的行为没有改。

- 同一项目、同一请求里的只读调用（审查）可以并行。原来每个项目、每个请求同时都只放行一个调用，两个审查方审同一改动时只能一个接一个跑：11-28 23:07 另一个项目的一次审查因此多等了 17.6 分钟。现在只读调用之间不再互相等待；可能改文件的调用仍然独占它的项目和请求，它运行时只读调用照样等待，它也要等正在运行的只读调用结束。排队时，只读调用排在比它先到、可能改文件的同项目或同请求调用后面，不会因为只读调用接连到来而一直插队。没有只读标记的调用（旧版本写下的排队票、读不到账本时缓存的记录、账本里缺这个字段的调用）一律按可能改文件处理。总并发和各工具的并发上限不变。

- 派发和 `review` 没写 `--timeout`、`--total-timeout` 时，单次时限从 300 秒改为 1800 秒，和 `route` 给普通审查的值、Codex 审查的上限一致。11-22 到 11-29 的审查耗时中位数：Claude Fable 605 秒（九成超过 300 秒），agy gemini-4-carbon-high 956 秒。agy 的派发约 5% 没写时限，撞上 300 秒时模型已经跑完一段，结果却记为超时（退出码 16），还要换审查方重派（11-27 21:12 有一次）。Claude Code 和 Codex 发起的派发几乎都写了时限，不受影响。
- `outcome` 的档位也认 `route` 自己用的词：难度 `mechanical`/`normal`/`hard` 和 `cheap`/`strong`、`便宜档`/`中档`/`强档`。各会话一周里约 8 次写成 `strong`、`hard` 被拒（11-06 那次修改的注释里提到见过 `strong`，但没把它加进去）。写错时提示参数顺序 `outcome <工具> <档位> <任务类型> <pass|fail>`，最常见的错是把工具名放到档位的位置。
- `outcome`、`budget`、`mark`、`status` 等不派发模型的命令带了 `--review-author`、`--exclude-review-family`、`--allow-same-family-review` 时，打印一行“用不到，已忽略”后照常执行。此前报“审查约束需要提供方命令同时使用 --risk high 和 --readonly”，调用方是从派发命令照抄过来的，这个提示指错了方向（约 16 次）。派发命令带这些参数仍须同时有 `--risk high` 和 `--readonly`。
- `outcome --candidate-hash` 接受大写和 `sha256:` 前缀，记入时统一成小写。传入 40 位 git 提交号时，提示要的是完整候选差异的 SHA256，并说明可以用 `git diff <基线>...<候选> | sha256sum` 计算（约 12 次）。
- 同一请求里同一工具审第 2、3 轮时，`outcome` 也能从调用账本补上实测的 `--seconds`/`--calls`。条件是这个工具的调用都已结束、它的每次早先调用各有一条成绩，且最新那条成绩之后它只起过一次调用（成绩总在调用之后记）。此前只在这个工具整个请求只调用过一次时才补，第二轮带 `--candidate-verdict` 记账会被拒，调用方只好手填数字（约 18 次）。证明不了的情况仍然拒绝，例如两次调用都在上一条成绩之前、上一条成绩之后起过两次调用、还有调用没结束、或者型号不符。

- 沙箱里有进程把内存用到上限时，只杀掉那一个进程，模型会话照常继续。原来沙箱的 systemd scope 用默认的 `OOMPolicy=stop`：内核杀掉超限的进程后，systemd 接着停掉整个 scope，会话随之结束。11-28 21:29 一次审查就这样白费了 17 分钟：审查方自己跑的实验用满了 8G，makewand 只看到退出码 -15、报“结果未知”，给出的原因是 agy 的一行无关警告。现在 scope 带 `OOMPolicy=continue`（systemd 253 起支持，旧版本照旧不带），内存上限不变，内核仍杀占用最多的进程，其余进程收到“该进程被杀”后继续。scope 改为有名字（`makewand-sandbox-<16 位十六进制>`），进程异常结束时按名字查用户日志：systemd 记录了内存上限或 systemd-oomd 杀进程的，失败说明第一行写明原因和调大上限的变量 `MAKEWAND_SANDBOX_MEMORY_MAX`，provider 自己的最后几行跟在后面。结果仍记为“结果未知”，因为模型可能已经运行过。Muse 自带的 scope 同样处理。
- Grok 的 `Couldn't set model '<型号>': ... Run 'grok models' to see available models.` 和 Claude Code 的 `There's an issue with the selected model (<型号>). It may not exist or you may not have access to it.` 改记为已知失败（退出码 10），不再是“结果未知”：两者都在发出提示词之前。Claude 这一条按型号记录，`route` 把该型号排到后面；Grok 不记录，因为 10-30 出现的两次正赶上 Muse 和 Codex 也取不到各自的型号列表，“unknown model id”很可能是 Grok 取不到列表，而不是型号没了。
- 只读审查读不到受管理文件的问题补完（接下一条）。没扫到的目录超过 512 个、需要合并成上级目录来遮蔽时，现在先在未纳入版本管理的目录分叉的地方合并：最深的分叉先合并，数量够了就停，不合并到含受管理文件的目录和 `.git` 里；这样仍不够时才按原来的方式合并。下一条里还读不到的受管理文件（两个项目各 105 个、184 个）在本机实测降到 0，四个大项目都是 0。合并改为排序后一遍完成，耗时不随目录层数增加（几千个目录约 0.1 秒）。没有 `.git` 目录的工作区和可写会话仍按原来的方式合并；有 `.git` 但索引读不出来时，只保证不合并到 `.git` 里。
- 只读审查在大工作区里能读到的受版本管理的文件多了，`.git` 不再缺。只读沙箱启动前要把工作目录走一遍找套接字，没走到的目录用空目录遮住。原来按层走、整个过程限 15 秒，工作区里有几十万个未纳入版本管理的文件（工作树副本、虚拟环境、数据目录）时，审查方看到的源码目录和部分 `.git` 是空的。现在先走 git 索引列出的目录和 `.git`（直接读索引文件，不运行 git），这一段不计时、只受条目上限限制，15 秒从其余目录开始算。11-28 在本机四个大项目上实测，读不到的受管理文件：9787 个里从 501 个降到 105 个，2671 个里从 226 个降到 184 个，3219 个里从 16 个降到 0；两个项目原来各缺一部分 `.git`，现在都完整。还读不到的那些出在另一步：没扫到的目录超过 512 个时要合并成上级目录来遮蔽，合并当时仍按原来的方式，会连带遮住含受管理文件的上级目录（这一步在上一条里改了）。扫描没走完时的提示改为写明原因、被遮住的目录数、受管理的文件和 `.git` 有没有受影响，以及该调高哪个环境变量（时限 `MAKEWAND_SANDBOX_SCAN_TIMEOUT_SECONDS` 或条目上限 `MAKEWAND_SANDBOX_SCAN_ENTRY_LIMIT`）。索引超过 16 MB、用了拆分索引或读不出来时按原来的顺序扫描。可写会话和没有 git 索引的目录行为不变。
- Muse 当场给出的两种拒绝不再记成“结果未知”。`API error 402 … Billing verification failed`（账单问题）记为整个订阅受限，`model … does not exist or you lack access` 记为该型号受限；两种都按已知失败结束（退出码 10），调用方可以直接换下一个候选。11-23 到 11-27 这两种答复在本机出现 11 次，每次都记成了 UNKNOWN（退出码 17，按规则要用户批准才能重试）。
- `observe` 的建议不再推荐已删除的命令（`makewand run`、`makewand race`）。主机负载的提示改为负载高于 CPU 数时才出现；原来固定为 15，104 个 CPU 的机器在六分之一负载时就建议限流。
- “本机记录只提醒、不拦截”补上四处（站主 11-28 定，见下面 11-27 那一条里写明没改的地方）：
  - `makewand review` 的默认审查顺序不再跳过只有“额度受限”记录的工具：先试没有这类记录的，再试它；经 Python 接口 `run_review(engine=...)` 指定的审查引擎也不再因这类记录被拒（命令行的 `makewand review` 没有指定引擎的参数）。`status` 的推荐分工在别的工具都不可推荐时会用它，不再显示“都不可用”。官方当前额度读数（15 分钟内）显示已用完时仍然跳过，这时启动本来就会被拒。
  - Muse 高风险审查在沙箱里的模型目录快照和本机当前目录不一致，或本机用了自定义数据目录时，打印一行提醒后照常启动。派发的型号、推理档与校验时不一致仍然拒绝。
  - `route review` 新增 `--rereview`：复审轮（第 2、3 轮）把 Grok 也列入候选。不带这个参数时审查仍不派 Grok；`--risk high` 无论哪一轮都排除 Grok。
  - 高风险审查直接派发时，推理档按该工具实际执行的值校验：Claude 的 `ultra` 按 `max` 执行，Codex 按型号支持的最高档执行，并打印一行提醒。此前这类派发在启动前被拒，提示是“型号或推理档已变化，请重新核对目录”。要求的是高推理档而型号最高只到中低档时仍拒绝，并写明最高档位；没带 `--model` 时提示要指定型号，不再报“模型家族未知或已排除”。
  - `route` 的“跳过”里，只有部分型号被排除、其余型号仍在候选里的工具，原因前加“部分型号：”。此前高风险审查的输出里 agy、Muse、Claude 都读起来像整家被跳过，其实都在候选里。
- 技能补充两条（站主 11-27 定）：审查派发遇到 429、额度用完、超时或结果未知时自动换另一个审查方，不重派同一个，也不为此停下来问用户，只有 3 次调用用完或所有候选都失败才问；复审轮（第 2、3 轮）本机任何已登录的模型都可以用，实现方不是 Claude 家族时优先 `claude-opus-5-5` 高推理档，首轮审查仍不派 Grok。代码没有改。
- 技能改为同一改动最多审 3 轮（站主 11-27 定，替代 11-12 的按收益续审）：复审只核对上一轮“必须改”的问题；审查意见分 必须改 / 应该改 / 细节 / 原有问题，只有“必须改”可以判 fail；调用方逐条核实后再修，修复只做最小改动；每请求 3 次调用的上限不再因续审自动提高。依据：近 7 天 98 个改动审了 589 次，每轮打回率都在八成以上，最多 54 轮；抽样的两个长循环里九成以上的后续意见出在修复新加的代码上或是重复项。代码没有改。
- 高风险审查不再把所有 Claude 模型判为“型号未列入当前目录的最新强档，或缺少高推理档证据”。Claude Code 在目录缓存 `~/.claude/cache/model-catalog/` 里新写了一个 `*-cc.badges.json`，结构相同但只有模型 ID、没有推理档；它和目录文件修改时间相同，而读取逻辑只取“最新的一个文件”，两者时间相同时会读到它（11-27 19:59 起出现）。现在读最新的、带模型描述的那个文件，三处读取共用同一逻辑。
- 本机记录只提醒、不拦截（站主 11-27 定）。额度标记（`makewand mark`）和供应商以前的拒绝记录不再让 `route` 跳过工具或模型，也不再让派发在启动前被拒：`route` 把它们排在所有没有提醒的候选之后，文本多一行“提醒（不拦截…）”，JSON 多一个 `reminders` 字段；直接派发时打印一行提醒后照常启动，能不能用以供应商当场的答复为准。高风险审查直接派发时，本机模型目录没把该型号列为最新强档也只提醒（`route review hard --risk high` 的推荐列表仍只列已核实的强档；同家族规则、派发的型号与校验时不一致仍然拒绝）。各家适配器里“状态为 limited 就拒绝或接力”的旧判断一并去掉。高风险审查直接派发仍要求明确的推理档（`--effort`，agy 用带档位后缀的模型 ID）。仍会拒绝的只有：官方当前额度读数（15 分钟内）显示已用完或越过配置的阈值、暂停配置、本请求内的失败冷却、预算、并发和沙箱检查（含 Muse 高风险审查的目录快照检查）。自动选择引擎的流水线（`makewand review`/`run`）仍把 limited 当作不可用，本次没改。以前的拒绝记录也不再触发付费 API 接力，只有官方当前读数才会。起因：11-27 Claude 周额度提前恢复后，一条“到 11-29 20:00”的记录和一个额度标记仍把它挡在所有路由之外。
- 拒绝记录的提醒会自己消失：Codex、Claude 的拒绝记录，在记录之后的官方额度数据显示同一额度池（按重置时间对应）已用不超过 95% 时作废。官方数据里没有的额度池（如 5 小时窗口）的记录不受影响。额度标记没有创建时间，无法判断读数在它之前还是之后，所以标记只在到期或被覆盖（`makewand mark <工具> 1s`）时结束。
- 调高 `capacity-policy.json` 的并发后，旧任务一结束新上限就生效。此前并发下限按 key 保存并被后来的每个租约继承，只要该工具一直有任务在跑就永远是旧值（11-27 从 2 调到 8 后新租约仍是 2，只能手工改账本）。现在每个租约记录自己准入时的上限，下限取正在运行的租约和本次请求中的最小值。
- Claude 可以用专用长期令牌派发：把 `claude setup-token` 的输出存成 `~/.config/makewand/credential-backups/claude/setup-token`（`0600`）后，沙箱不再拷贝 `~/.claude/.credentials.json`，改用由令牌生成的私有登录（令牌不进命令行和环境变量）。此前每次派发都拷一份交互登录，沙箱和宿主会话各自刷新同一个刷新令牌，后刷新的一方失效：宿主被要求重新登录，或这次调用失败（11-26 17:49 和 11-27 09:52 两次看到两边都改了凭据）。没有这个文件时行为不变。
- Codex 和 Claude 默认可用完订阅额度，周用量达到 100% 或供应商拒绝时停止。Codex 的低额度提醒不会按默认策略触发限流，仍可显式配置保留阈值。
- 高风险审查按本机目录校验精确模型 ID、版本、推理档和实际家族，路由生成的只读命令在派发时复核。无跨家族候选时，同家族回退需要显式批准。
- `route`、`review` 和直接派发支持 `--no-capacity-wait`。名额已满时只尝试一次准入，减少长时间排队。观察报告区分调用方的重试批准声明，并排除没有实际准入的后续预约。
- AGY 官方目录中无推理后缀的原生模型按原始 ID 进入强档，使用 CLI 默认推理设置。
- `route` 在派发命令、升档提示和额度查询中继承不可信仓库设置。调用账本保存发起方及显式重试声明，路由读取 UNKNOWN/超时回执并提示核对授权。
- `review` 的最终裁决同时决定退出码和 JSON 状态。候选在审查期间变化或有效裁决缺失时，结果为未验证，省去只凭原答复补写裁决的第二次调用。
- `route` 不再推荐 agy 没有的模型名。agy 列出的 `gemini-pro-orchestrator` 和 `gemini-pro-orchestrator-argon` 不带推理深度后缀，路由目录却照常拼上 -low/-medium/-high，一共 6 个名字；照着派发时 agy 约 7 秒报错，这次调用仍计入请求的次数（11-15 出现 1 次）。现在只推荐 agy 列表里带后缀的模型；这两个模型仍可按名字直接派发。
- makewand 自己保管一份 agy 的文件令牌（`~/.config/makewand/credential-backups/agy/antigravity-oauth-token`），宿主文件被删掉时改用它。agy 1.5.5 起把登录存在桌面密钥环里，沙箱连不到，只能读文件令牌；宿主上的 agy 每次刷新密钥环登录都会删掉这个文件（11-13 用 strace 看到），之后经 makewand 派给 agy 的调用全部卡在登录，等满 60 秒失败，还扣次数（11-11 22:18 起 6 次全失败）。现在每次启动时宿主文件和副本不同就复制过去，宿主文件不在就拷入副本，刷新后的令牌写回副本，写回规则不变。副本在所有沙箱里都看不到。在宿主退出 agy 登录不会删掉它，要停用就删这个文件。
- 技能补充续审的依据（站主 11-13 定）：加次数之前，先用 `makewand outcome … review pass --candidate-verdict fail --request-id <ID> --candidate-hash <SHA256>` 记下上一轮，没有这条记录不续审。11-12 后有两个请求提高了上限却没有每轮验收记录，无法核对。代码没有改。
- 技能里的审查轮数改为按收益决定，取消 11-06 定的“同一改动最多审 2 轮”（站主 11-12 定）。上一轮判 fail 且核实出新的实质缺陷，就修好后再审；判 pass、一轮没有核实出新的实质缺陷，或同一缺陷修过两次仍被指出时停。续审沿用同一请求 ID，用 `makewand budget request --set-limit` 每次只加下一轮需要的次数，不另开请求 ID。代码没有改。
- agy 登录失败或超时（`error: authentication failed or timed out`，agy 1.5.5 起 11-11 出现 5 次）改记为未能验证（11），不再记成结果未知（17）。这时模型还没启动，调用方可以直接重试或改派，`makewand review` 会换下一个审查方；Agy 不会被标成需要重新登录。失败日志会留下 agy 的登录步骤（`kind: auth`）。这次调用仍计入请求的次数。
- 工作目录经软链接到达（如 Agy 放在 `~/.gemini` 下的克隆）时，各工具改用真实路径启动。此前沙箱按真实路径挂载仓库，却按软链接的写法进入目录，模型启动不了，这次调用还计入请求的次数（11-09 到 11-10 出现 3 次）。
- 派发前的 socket 探针时限从 3 秒放宽到 30 秒：机器瞬时卡顿时它会超时，模型没启动，这次调用却照样计入请求的次数（11-06 到 11-08 出现 3 次）。
- `outcome` 不填 `--seconds`/`--calls` 时，如果这个工具在本请求里只调用过一次、还没记过成绩，且账本里这个请求的调用都还在（没被压缩），就从调用账本补上测得的秒数并提示；手填的调用次数不是 1、指定的模型对不上或缺实测秒数时都不补，带裁决的成绩照旧要求自己填。此前漏填就报错，两周 7 次。
- `outcome` 的档位也认 fast、standard、deep（写错时提示正确写法）；`budget` 不写动作时给出用法，`show`、`status` 等同 `request`。两周里这两处写错 16 次。
- 没启动模型就失败时（启动预检失败、沙箱建不起来）把 makewand 自己的原因写进 `unclassified-cli-failures.jsonl`（带 `kind`）；Agy 额度被拒时也存它的原话尾部，看它有没有给重置时间。此前这类 0.1 秒内结束的失败什么都没留下。
- 排队提示从每 15 秒一行改成每分钟一行：等满 5 分钟原来会往调用方的上下文里打 20 行。
- 技能说明：审查按风险选档位，不是高风险的用 `review normal`；Agy 被拒只标记那个模型；`outcome` 可以从账本补秒数。
- 审查不再派给 Grok：`route` 的审查候选跳过它并写明原因，`makewand review` 的默认顺序改为 Codex → Agy，只有 `--provider grok` 才会用它；`status` 的推荐分工也不再推荐它审查。11-04 修复后它仍有一半审查没给出结论（10 次里 5 次）。
- 技能说明加上审查轮数：同一改动默认最多审 2 轮，第 2 轮仍不通过就把剩下的问题交给用户决定。
- Muse 的订阅额度拒绝覆盖整个订阅，不再只算当前模型：`muse-wonder-1.0` 和 `muse-wonder-full-1.0` 被拒时给的是同一个重置时间。
- 容量排队写入 `capacity-waits.jsonl`：等了 1 秒以上才入场的和最终被拒的，含当时谁占着名额。此前半小时采样看不出等了多久、谁放弃了。

## [4.0.0] - 2026-11-05

破坏性版本：Go 的 TUI、server、引擎和 Python 流水线移除，见下。不再发布预编译包；用源码安装。

- `status` 在额度读数超过 10 分钟时自己刷新，此前 15 分钟没人跑 `route` 就显示额度未知。
- 官网改成一页说明。`SECURITY.md` 和命令行帮助改成只描述现在的功能。
- 删除没有调用方的 `collision.py`、`protected_files.py` 和未使用的 import。
- 主线移除 Python 流水线：`run`、`race`、`merge`、`ensemble`、`plan`、`aci`、`mcp`、`daemon`、`sessions` 和候选命令（`candidates`、`inspect`、`apply`、`discard`），以及 `benchmarks/`，保留在 tag `archive/pre-trim-20261105`。`makewand "<任务>"` 不再把任意文字当成任务启动流水线，无子命令时只显示帮助。`--daemon`、`--no-daemon`、`--allow-collision`、`--protect`、`--workflow`、`--judge-reserve-seconds` 随之移除。保留 `review`（只审当前改动）、直接派发、`route`/`mark`/`outcome`、`budget`、`status`、`sandbox`、`search`、`repomap`。
- Windows 门禁改为每周、手动和发版时运行，不再跑在每个 PR 和 master 推送上。
- `route` 和 `status` 在 Codex、Claude 周额度按目前速度会在重置前到线时给出预计时间。
- `status` 显示额度标记和正在拒绝的模型；额度恢复后不再显示“达到保护阈值”和旧读数；推荐分工注明实际派发以 `route` 为准。
- `route` 给 Codex 审查的默认时限从 5400 秒降到 1800 秒（两周内成功调用最长 692 秒），调用方指定 `--total-timeout` 时不变。
- `makewand mark` 新增 `--model`，只标记一个模型，同一工具的其他模型照常参选；此前一条标记会跳过整个工具。
- 没有重置时间的额度拒绝，同一账号和模型连续被拒时保留时间从 2 小时延长到 6 小时、24 小时；这个模型有真实成功或在保留结束后安静 1 天就重新从 2 小时算。Grok 和 Muse 不再把估计的 2 小时当成官方重置时间。使用记录新增 `model` 字段。
- Grok 只读任务的轮数上限从 25 提高到 80；`Error: max turns reached` 现在记为已知失败，不再记成结果未知。
- 主线移除 Go 的 TUI、server 套件、引擎、路由与它们的命令（`serve`、`chat`、`new`、`preview`、`doctor`、`setup`、`token`、`audit`、`usage`、`user`、`state`、`completion`），以及原生发行流程和 Windows 门禁，保留在 tag `archive/pre-trim-20261105`。`makewand-server` 只剩 `quota`；这些命令现在报“已归档”并退出，不会被当成任务提示词。近 7 天 385 次调用里没有用到它们。
- `route` 在 Codex 被标记或门禁拦住时也会检查赠送重置，启用成功后清除标记；此前 route 跳过 Codex 就不会有派发，重置永远触发不了。重置前的周窗口证据不再算成“额度已用完”。
- `route` 不再把只有部分模型受限的工具显示成整家受限：Agy 的 Gemini 用完而 Claude、GPT 还在时，显示“部分模型受限”。
- Codex 周额度实时读数到 100% 时，自动启用账号里赠送的额度重置（不调用模型，同一窗口最多用 1 次，记入 `codex-reset-credit-audit.jsonl`）；makewand 自身的保留线、过期缓存和短窗口都不会触发。设 `MAKEWAND_CODEX_RESET_CREDIT=off` 可关闭。
- 没有提示词要写入 stdin 时，提供方子进程改用 `/dev/null`。此前继承调用方的 stdin：Claude Code 里含 heredoc 的命令 stdin 不会关闭，`codex exec` 会一直等 EOF，跑满时限并占住全机唯一的 Codex 名额。
- Grok 余额耗尽（`API error (status 402 Payment Required)`，包在多行 JSON 报告里）现在识别为额度限制，不再记成结果未知（退出码 17），Python 与 Go 共用的目录同步更新。
- 执行证据新增 `process_output`：输出字节数、运行时长、首次输出耗时和最后一次输出后的静默时长（只记大小和时间，不记内容；Windows 暂无）。用于定位跑满时限的调用卡在哪，不改变调用行为，也不会中断静默的进程。
- 启动前就结束（容量忙、预算用完、时限已到、额度预检、沙箱不可用、API 策略阻断等）、模型没有启动的调用不再计入用量窗口。此前直接命令 `makewand codex` 等每被拒一次就记一条失败，调用方循环重试时会抬高看板次数和失败率，也会抬高自动选模型用的削峰惩罚。
- Grok JSON 错误里的额度或登录消息现在能被识别（此前 stderr 分开捕获时读不到）；没有 `text` 但 `stopReason` 为 cancelled 的回复也记为失败。只读放行规则去掉 `file`，并拒绝 `sort` 缩写的 `--co`、`rg --hostname-bin` 和带名称参数的 `git branch`。
- Grok 只读任务遇到需要审批的命令时，整轮会被取消且退出码为 0，此前被记为成功；现在读取 JSON 输出的 `stopReason`，这类未完成的结果如实记为失败（`--stream` 仍是纯文本，无法识别）。同时放行常用只读命令（含管道）并拒绝其中能执行程序或写文件的用法，减少这类取消；沙箱仍是只读边界。
- 没有 `HEAD` 的 `.git` 目录不再算仓库，空目录不会把无关目录并成一个项目。CLI 自动填入的 3 次上限记为 `maximum_source: default`。升级当天已计入旧键的调用不并入新键，次日恢复一致。
- 项目每日上限改按 Git 仓库计：同一仓库的工作树和子目录共用一个额度（`MAKEWAND_PROJECT_ROOT` 仍可指定项目），批量任务换工作目录不再绕过上限，单仓库当天调用达到 200 次（可用 `MAKEWAND_PROJECT_DAILY_CALLS` 调整）会被拒绝。任务计数器新增 `initial_maximum` 和 `maximum_source`，上限事后被调小也能看出任务当初拿到的上限和它是否由调用方指定。
- 模型级限流继续遵守已有 API 接力策略，禁止付费时不启动 API，真实接力仍计入派发预算；Codex 额度查询在 Windows 校验文件 ID 和变更时间，拒绝恢复原字节与 mtime 的账号切换；无法验证文件世代时保留未知与被动证据。
- 额度拒绝按当前账号和模型隔离，旧 AGY Google 原生模型限流不再误拦仍可用的 Opus/Sonnet；已知 AGY 限流不再触发额外模型探活，重置后无新证据时显示未知。Codex 增加不生成内容的官方只读额度查询，保留实际窗口时长与未知桶范围；路由和 Python CLI 启动共用额度保护规则。
- 缺少官方额度时不再用本地调用数推算百分比，无当前账号/窗口关联的旧百分比文字也按未知处理；确认未启动传输的额度拒绝不消耗模型调用预算，真实启动、失败、超时和 UNKNOWN 仍计数。请求模型、解析模型与 CLI 实际观察模型分开记录；Muse 使用各模型实际声明的推理档位。
- UNKNOWN CLI 失败只保留已知提供者自身独立 stderr 的脱敏末尾，完整分类后再截取，日志超限保留最新记录；`observe` 增加请求上限和 UNKNOWN/超时后续调用的授权核对提示。
- 识别 Muse 实际的订阅额度 429 报错，并保留句末标点前 ISO 重置时间的时区；Python 与 Go 共用一致的 CLI 消息目录和回归语料。
- 新的候选批准记录要求有效审查、实测用量、候选 SHA256 和可关联请求；保留旧成绩记录，路由提示补齐请求 ID、发起工具及候选哈希。原生 Windows 门禁纳入日志、预算提示及审计边界回归。
- Windows 成绩关联复用已持锁的同一文件句柄读取历史，避免强制字节锁拒绝本进程的第二句柄；普通盘符/UNC 路径的扩展命名统一规范化，保留设备路径、保留名称、数据流、身份及私有文件检查。

## [3.3.0] - 2026-10-25

- 候选验证归因与依赖取回收口（E2 / PR #91）：依赖、构建、测试、快速检查及可信验收子进程在隔离沙箱内启动后（含 slirp4netns 挂载完成后），发生命令超时、等待延迟超期、输出超限截断或非 ExitError 等待错误时，统一记为 `ExecutionIncomplete`（Strength 0，算作候选失败并记录模型质量扣分），仅启动前的宿主或沙箱设置故障保留 `EnvironmentError`；未识别的调用方自定义依赖命令在联网取回前即拒绝，不再整条放入带公网出口的沙箱执行；`Cargo.toml` 显式声明在点号隐藏目录下的 workspace 成员与本地 `path` 依赖在清单上限内一并拷入取回目录。
- 调度效率：按稳定 `--request-id` 跨 CLI 共用请求总上限，默认 3 次，可查询并在用户批准后保留已用次数调整上限；`--caller` 标注发起工具。审查工作验收与候选代码裁决分开记账，支持候选哈希、耗时、调用数及失败类别；路由避开本请求已记录的启动/认证/额度失败，UNKNOWN 与超时重试须明确批准。统一技能说明为按风险和验证充分性派审，不再按改动行数触发。
- 依赖取回兼容性：Cargo 的 examples/tests/benches 隐式目标也只复制空 stub；pip 从 requirements、pyproject 和 wheel 读取的括号版本要求统一规范化，配置存在却无法安全读取时拒绝联网取回，避免换用默认 PyPI；Go workspace 的 use/replace 由可信工具离线解析，保留工作区内替换及其优先级，拒绝外部替换，无法解析时只在回环步骤报告错误。
- 路由热路径不再反复解析登录身份文件：在 Linux、macOS 与 BSD 上，额度来源按身份文件的路径、设备号、inode、大小、修改时间与状态变更时间（ctime，纳秒）复用上次读取，每次 Snapshot 对每个来源只取一次身份。长期使用的 `~/.claude.json` 有数百 KB，此前每个候选要读取解析约 4 次（本机每个候选约 12 ms，现约 0.4 ms）。用户无法设置 ctime，所以大小不变、恢复了修改时间的改写，以及复用 inode 号的新文件都会被重新读取；修改或变更不足 2 秒的身份文件每次重读。Windows 的文件信息没有变更时间，不复用，每次重读；准入与记账仍每次重读。
- Codex 额度来源（Go 与 Python 一致）只读每个会话日志最后 4 MiB 的完整行，外加日志第一行（Codex 在此写会话的 `session_meta`，限 64 KiB 内的完整行），所以转录超过 4 MiB 的长会话里不带账号 ID 的近期事件仍按该 `session_meta` 绑定账号；只解码含 `rate_limits` 或 `session_meta` 的行，并在逐行扫描中检查超时。只有普通文件参与“最新 8 个日志”的选取：FIFO 等非普通文件从不打开，也不会挤掉真正的日志（此前 Python 读取器遇到 FIFO 会一直阻塞）。
- 用量、审计与团队账单/预算告警 CSV 导出（`makewand usage --csv`、`makewand audit --csv`、管理端 `?format=csv`）给以 `=`、`+`、`-`、`@`、制表符、回车、换行或全角 `＝`、`＋`、`－`、`＠` 开头的单元格（纯 ASCII 十进制数字除外）加单引号前缀，客户端提供的值（如被拒绝的模型名 `=HYPERLINK(...)`）在电子表格中只按文本显示。
- `makewand serve` 的持久预算：已结算的预留在过期一天后连同其 scope 行删除（每次用量写入最多删 256 条，旧库的积压分批清理），预留表不再随请求数无限增长。没有上限适用的请求仍照常预留，重复的用量回调凭预留 ID 只结算一次；预留删除后才到达的重复回调找不到预留，这次用量写入返回错误并整体回滚，不会重复记账或扣费。
- `go test ./...` 不再连接公网和宿主 DNS 解析器：依赖安装网络实测中的 DNS 与公网出口检查、以及在沙箱中真实运行 `npm install`（会访问 npm 注册表）的构建流程子测试，只在设置 `MAKEWAND_TEST_LIVE_NETWORK=1` 时运行。
- `--workflow single` 的帮助与文档如实说明：由写代码的同一引擎在单独的只读调用中自审，没有独立引擎审查。
- 模型发现写出 `discovered.json` 时，Go 路由器要求定价的 provider（claude、gemini、openai）的档位只在模型有价目（同一文件的 costs，或包旁 `router/defaults.json` 的内置价目）时写出；Go 本就忽略的未定价条目（如 agy 的 `gemini-4-argon` 写进 gemini 档位）不再写出。
- 内部清理：`NON_AGENTIC_CHAT_MODELS` 由 `API_ONLY_ENGINES` 推导；审查裁决读取函数不再接受 `allow_legacy` 参数，读取旧的无 nonce 格式只能不带 nonce。
- 执行证据（用户缓存下的 `makewand/execution-evidence`）不再无限增长：已结算的记录（账本已结算该尝试并释放租约，或没有账本，记录中 `settled: true`）保留 48 小时，同一引擎、账号与额度池最多保留最新 256 条，记录与其 `.lock` 在该锁内一起删除；未结束的尝试、账本未结算或租约仍在的记录从不删除，旧版本写入且结果仍为 UNKNOWN 的记录也保留。清理在尝试结算后运行（每个目录每小时最多一次），从不在读取路径上运行。额度合并与模型发现改读追加式索引 `index.jsonl`，只取该账号（模型发现为该引擎）最新 64 条，不再列举并 stat 整个目录；每次尝试仍是一个 `<attempt_id>.json`，旧版本照常读取。Go 与 Python 规则相同（共享测试向量 `tests/testdata/evidence_retention_cases.json`）。详见 [执行证据](docs/provider-execution-evidence.md)。
- CLI 启动前的首条证据在发布前写不进去（目录不可写、磁盘满）时按降级遥测处理：调用照常进行并保留真实结果，每个进程提示一次；此前 `makewand serve` 会因此返回 503，也不回退到其他 provider。CLI 可能已运行之后的证据写入失败仍记为 UNKNOWN。
- 测试不再写入真实用户缓存的执行证据：Go 的 `execution`、`router`、`cmd/makewand`、`internal/tui` 测试的 TestMain 与 Python 的 `tests/_isolation.py` 改用临时证据目录，并清除从 shell 继承的账本与事件路径；各包的守护测试在隔离缺失时失败。
- 原生 Windows 上两个不稳定测试改为确定性：账本锁的期限只限制等待其他持有者，空闲的锁即使打开文件已用完预算也照样取得（此前开始事件的 100 毫秒预算耗在 Windows 文件与 ACL I/O 上，多报一次记录失败），已过期的事务不做任何 I/O（Go 与 Python 一致）；Python 没有执行期限的准入像 Go 一样等待账本，不再在其他进程占用账本 5 秒后报告“执行期限已过”。
- 健康探测在慢主机上启动时就已超过 4 秒时限时（例如新二进制正被杀毒扫描），按与“启动后卡住”相同的超时策略处理：订阅 CLI 软放行、自定义探测仍判不可用。此前 Windows CI 上 gemini 会被误判为不可用。
- 模型发现写出的 `discovered.json` 改为参考性输入：其中本构建无法定价的 API 模型条目被丢弃（该档位保留内置模型），合并或校验仍失败的整个文件被忽略；此前一个未定价的发现模型（如 agy 的 `gemini-4-argon` 写进 gemini 档位）会让 TUI、headless 与 serve 全部启动失败。用户自己的 `routing.json` 仍然严格校验。
- 有界派发改用 Go/Python 共享的机器账本 `call-budget.json`；任务上限之外，项目每日默认 200 次、机器每日默认 1000 次，按 Asia/Shanghai 午夜重置。已结算记录保留 48 小时，写入时清理；未结束记录、活动租约和预留所引用的计数保留，旧 lifetime 上限不因清理退款。详见 [预算与租约](docs/layered-call-admission.md)。
- 账号与订阅池默认并发 1，provider 默认并发 64；无可用回退时最多等待 30 秒（`MAKEWAND_LEASE_WAIT_SECONDS`）。busy 不启动 provider、不计费、不降低可靠性，返回 FAILED/退出码 10；真实预算耗尽返回退出码 13。某并发键没有活动租约后可重新配置并发上限。
- quota cache v2 按账号及订阅池绑定；未知账号不作为独立池。Claude 登录绑定仅投影 `.claude.json` 的账号 ID，正常项目历史/计数写入不使绑定失效；启动前账号校验拒绝不计费。Python Codex 使用 `codex exec --json` 提取协议证据。
- provider worker 采用严格命令白名单，仅允许 `search`、`repomap`、静态 `help`、`completion <shell>` 和单独的帮助/版本参数；`quota`、`status`、`route`、`mark`、`outcome` 等管理命令均拒绝。详见 [worker 策略](docs/PROVIDER_WORKER_GUARD.md)。
自动派发与统一派发（#81–#85）：

- 新增 `makewand route`、`makewand mark`、`makewand outcome`（#81）：route 为子任务在完整的模型 × 推理深度目录中从够用的最便宜档位起选工具、模型与推理深度，跳过暂停中、`mark` 标记期内与官方周额度过线的工具，按 `outcome` 记录的成绩做 Thompson 采样排序，打印可照抄的派活命令，不调用模型；mark 记录一家工具额度受限到何时，outcome 记录一次派活的验收成绩。Go 入口把这三个命令交给 Python 引擎。用法见 README。
- agy 从不花 G1 credits（#81）：两个沙箱的私有家目录里，agy 的两个设置文件（`~/.gemini/settings.json`、`~/.gemini/antigravity-cli/settings.json`）一律写成 `useG1Credits=false`；没有 bwrap 时，只有宿主这两个文件都证明 `useG1Credits` 为 false 才运行 agy，否则 fail-closed 并说明。
- agy 在 makewand 沙箱中能执行命令（#82）：agy 每次 run_command 前要写 `~/.gemini/antigravity-cli/bin/agentapi`，两个沙箱此前把该目录只读挂载；现在它是 tmpfs，宿主自带的文件只读绑定回去，不向宿主写回任何内容。
- 派活时限（#83）：provider 子命令（`makewand codex|claude|agy|grok|muse ...`）与 review、run、race、ensemble 未给 `--timeout` 时单次时限跟随 `--total-timeout`，两者都给取较小值，都不给时默认值不变（300 秒，ensemble 900 秒）。此前照抄 route 的建议（不带 `--timeout`）会让重活在 5 分钟时以退出码 16 结束。route 按任务类型与难度打印 `--timeout`/`--total-timeout`（review/test/research/doc 为 900/1800/5400 秒，implement 为 1200/3600/10800 秒），review 加 `--readonly`，`--json` 同样包含。守护进程跟随请求的期限（不再封顶 600 秒，安全上限 6 小时），拒绝长预算的旧守护进程改为独立运行；观察器只在任务自身的截止时间之后才判定挂起；交互会话重新标记为派发方；`--total-timeout` 为 0 或负数时明确报错。
- 有界派发改用 Go/Python 共享的机器账本 `call-budget.json`；任务上限之外，项目每日默认 200 次、机器每日默认 1000 次，按本地时区午夜重置（`MAKEWAND_BUDGET_TIMEZONE` 可指定时区）。已结算记录保留 48 小时，写入时清理；未结束记录、活动租约和预留所引用的计数保留，旧 lifetime 上限不因清理退款。详见 [预算与租约](docs/layered-call-admission.md)。（#84）
- 账号与订阅池默认并发 1，provider 默认并发 64；无可用回退时最多等待 30 秒（`MAKEWAND_LEASE_WAIT_SECONDS`）。busy 不启动 provider、不计费、不降低可靠性，返回 FAILED/退出码 10；真实预算耗尽返回退出码 13。某并发键没有活动租约后可重新配置并发上限。（#84）
- quota cache v2 按账号及订阅池绑定；未知账号不作为独立池。Claude 登录绑定仅投影 `.claude.json` 的账号 ID，正常项目历史/计数写入不使绑定失效；启动前账号校验拒绝不计费。Python Codex 使用 `codex exec --json` 提取协议证据。（#84）
- provider worker 采用严格命令白名单，仅允许 `search`、`repomap`、静态 `help`、`completion <shell>` 和单独的帮助/版本参数；`quota`、`status`、`route`、`mark`、`outcome` 等管理命令均拒绝。详见 [worker 策略](docs/PROVIDER_WORKER_GUARD.md)。（#84）
- 其他账号的 `CODEX_HOME`/`CLAUDE_CONFIG_DIR` 在 provider 沙箱中被屏蔽：不存在的外部根目录只有在可证明位于所有可写挂载之外时才跳过，首段之后含 `..` 的值视为有歧义而拒绝（两引擎一致）；运行期间切换登录时结果记为 UNKNOWN，不记到错误的账号；无 bwrap 直接运行的 codex 保留用户的 `CODEX_HOME`（配置、技能、hooks），并在运行前后核对账号绑定（#84）。
- Go/Python 统一支持 `proxy.default` / `proxy.no_proxy` 和 `MAKEWAND_DEFAULT_PROXY` / `MAKEWAND_DEFAULT_NO_PROXY`：缺少调用方代理变量时供所有 provider CLI 与 API 路由使用，不内置代理地址；Gemini 仅显式开关绕过代理，移除 muse guard 的固定端口，状态安全显示代理来源。（#84）
- 执行证据写入改用账本结算的写入时限（5 秒，原为固定 1 秒）：证据是持久的记账，写入失败会把已结算的结果变成 UNKNOWN；CI 中依赖时间窗的测试改为事件驱动（#85）。

### Security

- Go 工具链指令升级到 `1.26.10`（含 GO-2026-6809：crypto/x509 不再信任被攻破的中间证书）；Docker 构建镜像同步。

修复 2026-10-10 安全审计的全部未闭环项（Python 与 Go 两个引擎）：

- **启动器完整性**：`bwrap`、`systemd-run`、`prlimit` 只从 root 拥有、不可写的系统目录解析，不再经 `$PATH`（仓库内的 `.venv/bin`、`node_modules/.bin` 无法再冒充 bwrap）。
- **私有 provider 家目录**：宿主 `~/.claude`、`~/.codex`、`~/.gemini` 等不再可写挂载；每次调用使用私有副本，只把变化的凭据文件经校验后写回。
- **无沙箱时一律需要确认**：没有 bwrap 时，只读审查也需要 `MAKEWAND_UNSAFE_HOST_EXEC=1` 加确认并写入审计日志（Python 与 Go 一致）。
- **seccomp 默认强制**，Go 的 engine 启动器也已接入；Go 沙箱内 `.git` 元数据只读；工作区内的 Unix 套接字（含 `node_modules` 下）全部屏蔽；扫描不完整时可写会话 fail-closed。
- **应用与审查完整性**：候选应用改用 `renameat2` 交换/不覆盖，并发保存不再被覆盖；审查的 diff 原样传入并与交付绑定 sha256；AST 合并拒绝冲突的 import 绑定；交付指纹覆盖 `.makewand_*` 与依赖目录；任务产生的 `__pycache__`/`.pyc` 不再进入交付补丁。
- **计费与服务端**：组合调用计入失败尝试的花费；可选开启 `MAKEWAND_SCALED_BUDGET_RESERVATION=1`，让 HTTP 预算预留按定价、输出上限和扇出放大，并在流式输出超出预留时停止（默认仍为固定预留）；SSE 事件总量有上限；SQLite 默认 `synchronous=FULL` 与 `_txlock=immediate`。

2026-10-21 评估修复（`makewand serve`；详见 docs/SERVER_ALPHA.md 与 router/README.md）：

- **只配 API key 的部署中 Power 模式不再绕过预算**：未安装 codex CLI 时，codex 路线（Power 的生成方与裁判）改为调用配置的 `OPENAI_MODEL`（默认 `gpt-4o`），按 API 访问类型计价与估算；OpenAI transport 从不把 `codex-cli` 这类 `-cli` 占位模型发往上游。此前 Docker 镜像形态下每个 Power 代码/修复请求都把 `codex-cli` 发往上游并记为 $0，绕过 token、组织与项目的美元预算。开启 `MAKEWAND_SCALED_BUDGET_RESERVATION=1` 时，预留所按的最高价也计入这类按需构建的路线，并按它实际调用的模型（`OPENAI_MODEL`，或 `routing.json` 给 codex 模型表配的模型）计价，而不是表中 $0 的 `codex-cli` 占位，也不必先有请求构建过它；嵌入方可用新增的 `RegisterProviderFactoryWithModel` 声明工厂所建 provider 调用的模型，计价从不为此构建 provider。
- **OpenAI 模型名在只配 API key 的部署中可用**：注册了 `openai` 而没有 `codex` 时，`gpt-*`、`o1*`、`o3*`、`o4*`、`codex-mini*` 由 OpenAI API 按指名的模型调用并按其价格计费（须有价目或就是 `OPENAI_MODEL`，否则 400，因为其花费无法纳入预算；`routing.json` 给 `openai` 配的模型表不会替换指名的模型），`codex` 调用 `OPENAI_MODEL`；此前一律 400。`OPENAI_MODEL` 去掉首尾空白后使用，并像请求中的模型名一样不区分大小写地匹配与列出；有价目的模型名按价目表的写法（小写）调用，没有价目的 `OPENAI_MODEL` 被指名时按配置的写法调用。指名模型的上游错误（如 429，或账号、端点没有该模型时的 404）只阻断或熔断该模型自己的路线（`openai:<模型>`），`openai` 继续服务其他请求，此时的 503 与跳过追踪也指明 `openai:<模型>` 而不是 `openai`；`openai` 路线本身被阻断或熔断时，指名模型同样被拒绝。`GET /v1/models` 只列出客户端确实能发送的模型（`OPENAI_MODEL` 不属于这些系列时不列出，经 `openai` 访问）；流式与非流式请求对未知模型返回相同的错误文本。OpenAI 推理模型（`o1*`、`o3*`、`o4*`、`gpt-5*`、`codex-mini*`）的输出上限改用 `max_completion_tokens` 发送：api.openai.com 对它们拒绝 `max_tokens`，此前列出的 `o1`、`o3-mini`（以及配置为 `OPENAI_MODEL` 的推理模型）流式与非流式请求都返回上游 400；其他模型仍用 `max_tokens`，兼容 OpenAI 的端点不受影响。
- **远端会话存储限额**：每个账号默认最多 1000 个会话、256 MiB（超出分别返回 429、413），保存后会话所在磁盘剩余空间将低于 1 GiB 时返回 507，单个 `sessions:write` 令牌不能再写满状态数据库所在的磁盘。替换会话只计大小差。新增 `--sessions-per-owner`、`--session-mib-per-owner`、`--session-min-free-mib` 与对应的 `MAKEWAND_SERVER_*` 环境变量，0 表示不限。各账号的保存经各自的 `.quota-<hash>.lock` 串行（只设剩余空间下限时也是），不同账号互不等待；剩余空间在加锁前检查一次，并在该锁下按此前保存留下的空间再检查一次，同一账号的并发保存不能一起越过下限；507 不向客户端透露磁盘剩余空间（审计日志记录下限与剩余），账本无法解析时的错误只给文件名、不含服务器数据目录。

2026-10-12 P1 修复批次（Python 与 Go 两个引擎；行为细节与残余风险见 SECURITY.md、docs/VERIFICATION_CONTRACT.md 与 docs/EXECUTION_CONTRACT.md）：

- **凭据回写只合并同账号的令牌刷新**：两引擎使用同一套规则和共享测试向量（`_credential_writeback_merge` / `cliMergeCredential`），以宿主文档为基础只拷入令牌刷新字段。登出、换账号或重定向（删除/清空令牌，改动邮箱、API key、端点、认证方式、账号 ID 等受保护字段）、JWT 换成他人账号或不透明令牌、更换 Google refresh token、时间倒退、令牌类型除大小写外的变化、非严格 JSON（含孤立的 UTF-16 代理转义）都整份拒绝，并提示一次（指明文件和字段，不显示值）。muse 只有 OAuth 登录记录中的 `api_key` 视为其自行铸造、可单独写回，保存或粘贴的 key 受保护；`flow_auth.json` 只拷入。写回在宿主文件旁的 `.<文件名>.makewand-lock` 上取 `flock`（最多等 10 秒；两引擎都不经符号链接打开该锁文件，Windows 上也不经重解析点，无法打开时不加锁、只靠复核）并在重命名前复核宿主文件；副本被删除/替换/超过 4 MiB/不可读、沙箱内新建登录（含宿主缺少整个 provider 目录）都会提示，不再静默跳过。Go 的审查与远端（`makewand serve`）会话也使用私有副本并经同一合并写回；`Chat` 与流式调用（包括因取消或超过期限而结束的）都等写回完成才结束（最多 15 秒），Router 的流式调用另预留 1 秒的进程退出/管道收尾时间（总等待上限 16 秒），尝试超时后的回退要等超时的流结束才开始；API provider 的流式调用不等待。不透明令牌无法离线绑定账号、JWT 签名不校验、登出无法防止等残余风险见 SECURITY.md。
- **依赖安装网络**：Go 候选验证的每个步骤都在独立网络命名空间中运行。依赖安装（及 Rust 检查前的 `cargo fetch`）在有可信的 `slirp4netns`、`nsenter`、`ip` 时获得只能访问公网的用户态网络：私网、回环、链路本地（云元数据）、CGNAT、组播、保留网段与本机地址在命令运行前即被路由屏蔽，不启用 IPv6，可选的 `tc`/`nft` 再丢弃组播与 IPv6；网络配置失败时沙箱在命令运行前被终止，步骤改为仅回环重跑。安装失败只有经 makewand 确认才算环境问题：联网时由 makewand 自身可执行文件在全新沙箱中探测默认注册表（go 按 go 命令的 `,`/`|` 规则遍历 `GOPROXY` 与校验和数据库：遇到 `direct` 时直连数据库，遇到 `off` 或列表结束时只有此前每个代理都回答 404/410 才直连，因此 `|` 越过一次失败之后数据库与 go 一样不可用，探针也不再访问它），离线时须由项目文件证明确有未安装的注册表依赖（go 依据宿主工具链 `go mod edit -json` 解析的 go.mod、go.sum、imports 与两处模块缓存）。候选代码打印的文字不能再伪造环境错误：go 的项目字符串取自项目中所有 go.mod、go.work 与 Go 文件，包括任何 `.makewand` 目录下的，只跳过 `.git` 与 makewand 的沙箱 HOME `.makewand/sandbox-home`，直接生成文件的写入受路径保护限制，测试与自动修复进程仍使用后者作为 HOME，并可写入缓存。
- **宿主模式交付**：只核查本次任务新建、修改或删除的路径（按类型、权限与内容判断，单纯 ctime/inode 变化不算修改）。审查 diff 之外的改动——被忽略文件的新建或改动、二进制/可执行产物、`.env*`/`.envrc`/`*.pth`/`sitecustomize.py`/`.husky`/`.githooks`、子模块或嵌套仓库中的文件、本检出及其子模块私有 hooks 目录中的新 hook——阻断交付并回滚。新 hook 移入 `rejected_*/quarantine/git-hooks/` 并附 `mv` 恢复命令，不再删除；链接工作树或仓库外 `core.hooksPath` 等共享 hooks 目录只报告、不阻断。用户的 diff 配置（外部 diff 与 textconv、颜色、`diff.relative`、路径前缀、`diff.context` 等）不再影响审查 diff、交付核查与导出补丁；回滚改用字面路径（`[ab].txt` 不再连带恢复 `a.txt`）。未备份的既有文件按 SHA-256 摘要与抽样指纹核对，内容无法确认时按“无法确认”阻断。
- **审查完整性**：竞速裁决行绑定本任务 nonce（`MAKEWAND_RACE_VERDICT_<nonce>`），候选 diff 中回显的裁决行无效；审查与竞速只认带本任务 nonce 的裁决行，不带 nonce 的行在任何环境下都不算，3.2.0 中未写入文档的 `MAKEWAND_ALLOW_LEGACY_VERDICT`、`MAKEWAND_STRICT_NONCE` 开关与测试环境（`MAKEWAND_TEST_ISOLATION_ROOT`）豁免均已移除。Winner-Take-All 胜者以及裁判选中的与其同一提供方的候选，都须经其他提供方只读复审通过；裁判与这位复审方按同一规则选择，都优先选独立于双方选手的提供方，复审方没有这样的选择时由另一位选手担任，从不由胜者自己的提供方担任。只采纳收到完整提示的裁决：超过 31 KiB 的提示不交给 agy（流水线改由下一位可用审查方接替），占位引擎（cursor、copilot）从不审查，本地模型的只读回答须由 token 计数证明读到了完整提示，OpenRouter 请求关闭提示压缩（`transforms: []`）。
- **测试不再改动源码树**：设置 `MAKEWAND_TEST_ISOLATION_ROOT`（测试环境）时，宿主事务、流水线、竞速、DAG（含单任务）与 `apply` 一律拒绝以 makewand 源码树、其子目录或上级目录为工作区（单一定义 `git_helper.harness_source_tree_conflict`）；测试只能连接自身绑定的回环端口，代理变量被清除，pytest 结束时列出被拦截的连接。
- **不经模板链接写仓库元数据**：makewand 建立的隔离副本（竞速、DAG 暂存区）与临时基线仓库在 `git init` 之后先把从 `init.templateDir` 复制来的 `config` 链接换成本仓库的普通文件，再写入 makewand 的 `user.name`/`user.email`（DAG 还有 `core.excludesFile`）；DAG 暂存区的 `info/exclude` 与临时仓库标记总写成新的普通文件，从不写穿符号链接或硬链接，makewand 自己不再改写共享的模板文件。`.git/info/attributes.mw_gate` 不经链接打开，那里有链接时 makewand 的 git 命令 fail-closed（`Cannot shield Git attributes`）。`info` 目录本身是链接时也先换成本仓库的空目录，属性屏蔽锁与临时文件不会写入共享模板；原生 Windows 的重解析点（含 junction）同样拒绝作为元数据根目录，并在子路径处替换。`git init` 自身仍会经链接写入其 core 设置，见 docs/VERIFICATION_CONTRACT.md。

2026-10-21 评估修复（Python 宿主侧 Git；详见 docs/VERIFICATION_CONTRACT.md）：

- **属性屏蔽覆盖 commondir**：按 git 自身的仓库发现规则读取文件（`.git` 文件、`.git` 目录、隐式裸仓库及各自的 `commondir`，逐字节按 git 的格式解析），`.git` 是目录时也屏蔽 `commondir` 所指公共目录的 `info/attributes`；`.git` 文件或 `commondir` 无法读取时拒绝运行 git。此前植入的 clean/smudge filter 可在宿主审查 diff 时执行。
- **审查 diff 不再进入嵌套仓库**：顶层 `git diff --submodule=short` 为给出 submodule 的 `-dirty` 后缀会在其中运行 `git status`，而该子进程读取嵌套仓库自身 `commondir` 的 config 与 `info/attributes`、哈希其跟踪文件时会在宿主执行 filter——这条下探路径既拿不到 `--attr-source` 也不经属性屏蔽（git 不带这两者 spawn 子进程），单靠向上走的屏蔽覆盖不到。现为 `DIFF_FORMAT_FLAGS` 增加 `--ignore-submodules=dirty`：submodule 的提交指针照常进入审查，脏工作树改由 `get_git_diff_status` 的分仓库递归（带屏蔽）单独审查。覆盖有无 `.gitmodules`、且嵌套仓库自带索引并同尺寸改写（迫使子进程必须哈希）的情形。
- **`git apply` 不再执行 filter**：工作树模式的 apply 带任何属性来源都会使 git（2.55）段错误、在仓库外直接退出，因此每次 apply 都以命令级配置（`GIT_CONFIG_COUNT`）禁用全部已配置的 filter 驱动（含名称带 `=` 或为空的驱动），`--index`/`--cached`/`--3way` 另以空树为属性来源。API 中转的 diff 块改经 `run_git_cmd` 应用，获得安全配置参数、属性屏蔽、filter 禁用与工作区外的 git 二进制（不再经继承的 `PATH` 执行工作区内的 `git`）。
- **影响提示**：API 中转 apply 经 `run_git_cmd` 后也带 `core.autocrlf=false`（交付按审查字节逐字节落盘的既有约束）；在 `core.autocrlf=true` 的 CRLF 检出（Git for Windows 默认）上，模型输出的 LF diff 块可能 `patch does not apply` 而被静默丢弃——仅在 `MAKEWAND_API_POLICY=allow_paid` 且模型给出 diff 块时触发。`_valid_git_head` 改用非阻塞 open + fstat（同 `_read_git_pointer`），避免 lstat 之后 HEAD 被并发换成 FIFO 时在 git 启动前永久阻塞。
- **宿主 git 不在嵌套仓库中运行 `git status`**（交叉审查第二至四轮）：已提交的 gitlink 使私有索引上的 `git add -A`、`git status` 与影子交付的暂存/状态检查在嵌套仓库里运行 `git status`，执行其自身 config 与 `info/attributes` 选定的 filter。现 `git status` 也带 `--ignore-submodules=dirty`（命令行选项压过 `.gitmodules` 的 `submodule.<name>.ignore`，配置项压不过）；`git add -A` 统一走 `git_helper.add_all`：add 期间 gitlink 临时标为 assume-unchanged（add 不再查看它们，结束即取消标记），改由只读嵌套 `HEAD` 的 `git update-index` 更新（`git add` 不读 `diff.ignoreSubmodules`）；每条宿主 git 命令经 `GIT_CONFIG_COUNT` 带 `diff.ignoreSubmodules=dirty`、`submodule.recurse=false`、`fetch.recurseSubmodules=false`、`push.recurseSubmodules=no`，git 派生的子进程同样生效（用户全局 `submodule.recurse=true` 曾使 `reset --hard`/`checkout` 在 submodule 中按其 filter 检出）。影子克隆一律 `--no-checkout`，随后在新仓库内经 `run_git_cmd` 检出，不受仓库 `.gitattributes` 选中的全局 filter 影响。宿主事务回滚改用 `git rm --cached -f` 取消暂存：无 `-f` 时 git rm 的最新性检查会在任务暂存的嵌套仓库中运行 `submodule foreach` 与 `git status`（执行其 filter），且因暂存内容与 HEAD、工作区都不同而拒绝，使回滚中止。影子副本以 `checkout -q` 检出 submodule：切换后报告本地改动会在 `.gitmodules` 标 `ignore = none` 的嵌套 submodule 中运行 `git status`。影子交付只在 submodule 内确有暂存内容时才提交（与主仓库的交付提交一致）：`git add -A` 之后无可提交内容时 `git commit` 打印的完整状态同样会在这类嵌套 submodule 中运行 `git status`；这种 submodule（如暂存改动又被工作区改回）此前还会以“子模块提交失败”拒绝交付，现照常进入提交核验。仍在嵌套仓库中启动 git 的只有 `git submodule status --recursive`（各已初始化 submodule 中的 `git describe` 与递归 `submodule--helper status`）、影子副本的 `git submodule update --init --recursive`（在副本新克隆中检出，继承空树属性来源）以及与用户 submodule 之间的传输（`upload-pack`/`receive-pack`）；它们都无法执行仓库自身文件定义或选中的 filter，见 docs/VERIFICATION_CONTRACT.md。
- **已注册 submodule 的改动照常检出**：原先依赖 `git status` 下探发现 submodule 内改动之处（工作区隔离检查、脏文件列表、宿主事务的任务前基线与回滚核验、影子交付的干净检查、DAG 暂存区的检查点与封存、候选改动列表）改为由 `dirty_submodule_paths` 在每个已注册并检出的 submodule 内（逐层递归）各自运行带屏蔽的 `git status`。可观察变化：`.gitmodules` 未注册的嵌套仓库内的未提交改动不再上报（提交指针移动仍上报）；`submodule.<name>.ignore`（无论来自 `.gitmodules` 还是仓库自身 config）不再对这些检查隐藏已注册 submodule 的改动：构建或测试往 submodule 写入未跟踪产物、仓库因此标 `ignore = untracked` 时，现视为脏，隔离检查改用影子副本，影子交付的干净检查与 DAG 检查点在其恢复干净前拒绝。
- **交付预检与 `apply_delivery.sh` 不执行 filter**：`check_delivery_patch` 与生成脚本的每次 `git apply` 都先以同一命令与环境列出目标仓库的 filter 驱动并经 `GIT_CONFIG_COUNT` 禁用；脚本的 apply 改由内嵌的私有助手执行（`delivery_check apply`）。
- **SHA-256 仓库**：空树属性来源（及无 HEAD 时的 diff 基准）按仓库自身对象格式取完整 id——从公共目录 `config` 的 `extensions.objectFormat` 按 git 的仓库格式检查读取（不跟随 include）。此前 SHA-256 仓库中每条带属性来源的命令都报 `bad --attr-source`，而名为 SHA-1 空树 id 的分支可把属性来源换成攻击者的树并执行 filter。git 无法解析的 config 或未知格式 fail-closed。
- **全局选项与环境**：`run_git_cmd` 按 git 的规则定位子命令，拒绝 `-C`、`--git-dir`、`--work-tree`、`--namespace`、`--bare`、`--attr-source`、`--exec-path`、`--config-env` 与 `include`/`includeIf` 段的 `-c`（调用方改传 cwd；非 git 目录的 ignore 探测改为以探测仓库为 cwd、`core.worktree` 指向目标）；克隆判定改用解析出的子命令。继承环境中的 `GIT_CONFIG`（只有 `git config` 读它、且只读它，filter 驱动列表因而漏掉 apply 照常运行的仓库驱动）、`GIT_ATTR_SOURCE`（曾使工作树模式 apply 段错误）、`GIT_CEILING_DIRECTORIES`、`GIT_DISCOVERY_ACROSS_FILESYSTEM`、`GIT_NAMESPACE` 被清除。apply 的 filter 驱动改在属性屏蔽就位后、git 启动前列出；同一时刻并发改写仓库 config 加入驱动的残余窗口见 docs/VERIFICATION_CONTRACT.md。
- **被忽略或经符号链接的目录下的 gitlink**（交叉审查第五轮）：`add_all` 此前以排除 pathspec 把 gitlink 排除在 `git add -A` 之外，而 gitlink 的上级目录被 `.gitignore` 忽略（如 `vendor/`、dotfiles 仓库的 `*`）时 git add 以退出码 1 拒绝，上级目录是符号链接时以 128 拒绝，使审查 diff、影子副本、影子交付、DAG 检查点与基线暂存全部失败。现改为 add 期间临时标记 assume-unchanged，暂存结果与普通 `git add -A` 一致：符号链接之后的 gitlink 不经读取直接移出索引；用户自己标为 assume-unchanged 或 skip-worktree 的 gitlink 保持不动。`.gitmodules` 改以 `git config -z` 读取，名称或路径含空白、引号、非 ASCII 字符的已注册 submodule 不再被脏检查漏掉（此前名为 `my lib` 的脏 submodule 使隔离检查判为干净、任务在用户未提交改动上原地运行）；submodule 路径经 junction 时同样不进入。自动修复的脏文件捕获与恢复不再看到仅有内部内容改动的 submodule（见 docs/VERIFICATION_CONTRACT.md）。Go engine 的 `GitCommit`/`GitStatus`/`GitDiff` 也按仓库对象格式取空树属性来源（`git rev-parse --show-object-format`），不再在 SHA-256 仓库中把 SHA-1 id 当作引用名解析。
2026-10-21 修复批次（Go 引擎 `internal/engine`；行为细节与取舍见 SECURITY.md 与 docs/VERIFICATION_CONTRACT.md）：

- **依赖步骤只有下载走网络，且联网取回看不到工作区（GEC-1021-1，PR #91；第七轮改为结构性设计）**：候选验证的依赖步骤拆成两段。联网的“取回”只做不执行项目代码的下载——严格 PEP 508 具名需求的 `pip download --only-binary=:all:`（需求/约束文件与 `pyproject.toml` 由 makewand 静态解析，跟随嵌套的 `-r`/`-c`；含本地项目的 build requires、静态依赖与 extras 选中的可选依赖组，以及本地 `.whl` 的 `Requires-Dist`；绝不传 URL、VCS、路径或 `name @` 目标）；只在不带包参数的 `npm ci`/`npm install` 下进行、只安装 makewand 解析并检查过的纯注册表锁文件的 `npm ci --ignore-scripts`（`allow-git=none`）；固定到具名 rustup 工具链的 `cargo fetch`；`go mod download`/`tidy`。取回在宿主为每次取回新建、位于工作区与沙箱 HOME 之外的私有目录（`$XDG_CACHE_HOME/makewand/dep-fetch` 下，`0700`）中运行，工作区路径被空 tmpfs 覆盖；宿主只经 `os.Root` 句柄把清单与锁文件以普通文件复制进去（cargo 另加空的目标占位文件，go tidy 另加只含 import 的 Go 占位文件，pip 只复制本地 find-links 目录里的 wheel），拒绝符号链接与非普通文件。取回只运行在宿主上解析到工作区之外的可信工具，`PATH` 只含工作区之外的目录；下载落在宿主自有的共享缓存（`GOMODCACHE` 含 `cache/vcs`、cargo `CARGO_HOME`、npm 缓存），取回读写、之后每个回环步骤只读，回环步骤运行的项目代码因此无法给之后的联网取回留下任何东西。随后的构建/安装一律只在回环网络下从取回物进行（`pip install --no-index --find-links <wheelhouse>`，含 `-e .`；`cargo build --offline`），`go.mod`/`go.sum`、`Cargo.lock`、解析出的锁文件与 `node_modules` 由宿主在取回后经工作区的 `os.Root` 句柄放入。宿主对沙箱路径的写入（沙箱 HOME、Go telemetry 的 `mode` 文件、setuptools 的 `egg_base` 配置、取回目录）一律经检查时所用的句柄进行，不再按路径重新打开。pip 配置（项目的 `pip.conf`/`pip.ini`、沙箱 HOME 的、全局的与可信 pip 的 site 配置）和需求文件中的私有索引、trusted host 与本地 find-links 照样交给取回；取回无法接收的来源会拒绝联网取回，绝不悄悄换成 PyPI。判定：pip 取回失败只在所用索引（由同样用户态网络中的探针读取 PEP 691/503 页面、不运行代码、按 PEP 440 匹配）显示匹配的发布都只有源码分发时才算环境问题，不存在的项目或版本（如 `requests==999999`）算候选失败；声明的 VCS/URL 依赖只在其 marker 对解释器成立时，才在回环安装失败后判为环境问题；回环构建的其他失败一律算候选。没有 slirp4netns（或其网络无法接入）时整个计划不拆分、仅回环运行；非安全宿主选项保留不分阶段的行为。前几轮的工作区密钥屏蔽、工作区内的 `.makewand/fetch-*` 目录与只问项目是否存在的索引检查随之移除。详见 SECURITY.md 与 docs/VERIFICATION_CONTRACT.md。
- **沙箱 go 步骤关闭遥测（eng-1021-4）**：任何沙箱 go 步骤前，向沙箱 HOME 写入 `go telemetry off` 的 mode 文件（`<home>/.config/go/telemetry/mode`=`off`），默认 `local` 模式下 go 会在步骤返回后异步写计数/`upload.token`、与 `t.TempDir` 清理竞争而偶发使无关运行变红的问题随之消除；`goSandboxForTest` 的宿主探测 HOME 同样关闭遥测。

### Added

- 递归保护：makewand 启动的 provider CLI 带 `MAKEWAND_PROVIDER_WORKER=1`，在其中仅允许 search、repomap、静态帮助/版本和 completion，管理命令也被拒绝。
- 新环境变量：`MAKEWAND_BWRAP_PATH`（非系统目录安装的 bwrap）、`MAKEWAND_ALLOW_NO_SECCOMP=1`（显式关闭 seccomp）、`MAKEWAND_SANDBOX_MEMORY_MAX`（默认 `8G`）、`MAKEWAND_SANDBOX_TASKS_MAX`（默认 `512`）、`MAKEWAND_SANDBOX_SCAN_ENTRY_LIMIT`（工作区扫描上限，默认 1,000,000）、`MAKEWAND_SQLITE_SYNCHRONOUS`（`FULL`/`EXTRA`/`NORMAL`）、`MAKEWAND_SCALED_BUDGET_RESERVATION=1`（`makewand serve` 按定价放大预算预留）。
- 新环境变量（2026-10-12 批次）：`MAKEWAND_REVIEW_DIFF_MAX_BYTES`（复审 diff 上限，默认 262144 字节，原固定为 64 KiB；无效值回退默认并警告一次）；`MAKEWAND_FINGERPRINT_FILE_LIMIT`、`MAKEWAND_FINGERPRINT_TOTAL_LIMIT`、`MAKEWAND_FINGERPRINT_SECONDS`（宿主模式摘要与抽样指纹上限，默认 64 MiB、512 MiB、20 秒）；`MAKEWAND_SLIRP4NETNS_PATH`、`MAKEWAND_NSENTER_PATH`、`MAKEWAND_IP_PATH`、`MAKEWAND_TC_PATH`、`MAKEWAND_NFT_PATH`（依赖安装网络工具不在 root 拥有的系统目录时，指定可信的绝对路径）。
- `makewand/cli_message_catalog.json`：各 CLI 自己打印的限额、限流、过载、登录与地区消息目录；Go 路由器内嵌字节相同的 `router/cli_message_catalog.json`，两侧共用对照语料 `tests/testdata/cli_message_parity.json`。Go 加载目录时校验各条目的流：会读到模型回答（`answer_streams`）的捕获不得使用逐行（`lines`）选择，否则拒绝加载。
- Go SDK `ExecResult.Note`：makewand 自己的说明（例如输出疑似注册表故障但未被确认的原因），也附在候选验证的 `DepsError`/`QuickCheckError` 之后。
- 使用账本按每次派发记录 `route`：claude、codex、agy、grok、muse 由适配器报告实际走订阅 CLI（`cli`）还是转用 API（`api`，包括 CLI 触发限额后再转用的），纯 API 引擎记为 `api`，直接命令（`makewand claude` 等）按同样规则记录；aider 的适配器尚不报告路线，只在配置不允许转用 API 时记为 `cli`，否则不记录（本地模型不记录）。经 API 完成的成功不会清除 CLI 的失败记录；配置了 API key 时，只有记为 `cli` 的成功才清除 needs_auth 记录。
- Python SDK：`CandidateManager.apply_candidate` 返回 `ApplyResult`，仍可按 `(ok, files, message)` 解包，`status` 给出类型化结果（`PASSED`、`APPLY_CONFLICT`、`TIMEOUT`、`UNVERIFIED`、`UNKNOWN`、`FAILED`）。
- 源码安装器完成后，若 `makewand` 命令找到的不是这次安装（安装目录，默认 `~/.local/bin`，不在 `PATH` 中，或 `PATH` 上更早的位置有另一个 makewand），打印要加入 shell 配置的确切 `export PATH=...` 行；官方安装脚本（makewand.org/install.sh）的最后一句随之改为先加 PATH 再运行 `makewand status`。
- `makewand budget clock` 查看共享调用账本的时钟领先量、最新日期桶与时钟超前时写下的租约/预留（只读）；`--repair` 在账本锁内让它们回到实际时间（租约改为 30 秒后到期；超前创建的预留按各自的领先量移回、时长不变，没有创建时间的旧预留最多 24 小时；日期桶回到今天，后面日期的计数同时计入今天，那些日期桶里的预留随之改计入今天；不退还已计次数），`--json` 输出机器可读结果；provider worker 中拒绝运行。新环境变量 `MAKEWAND_BUDGET_TIMEZONE`：每日计数桶的 IANA 时区，Go 与 Python 共用。

### Changed

- 行为变化：拒绝以 `/`、`/tmp`、`/home`、系统根目录、`$HOME` 或其上级目录作为可写工作区；provider 的会话历史不再持久化到宿主；Go 沙箱内的 agent 不能再修改 `.git`。
- 重写 agent skill `makewand-orchestrator`：按 CLI 实际行为说明命令、退出码 0–17、影子工作树交付与递归规则，收紧触发条件。
- 宿主模式交付被阻断时返回 UNVERIFIED（退出码 11，原为 10），失败原因列出未能恢复的文件；有文件无法复核时，回滚标题不再声称已恢复基线。
- 复审 diff 上限提高到 256 KiB；超出时不截断审查，结论为 UNVERIFIED，完整补丁保存为可直接 `git apply` 的 `unverified.patch`（`--binary --full-index --unified=3`，子模块补丁列入 `manifest.json`）。审查 diff 与导出补丁总带三行上下文。
- 测试产物只有一个定义（`git_helper.is_test_output_path`），测试关卡与交付核查共用：`coverage/`、`playwright-report/` 只在仓库根、任务目录或包根计，被 Git 跟踪的文件永远是测试输入。`run_local_tests` 删除本次运行在默认位置生成的测试产物（不进入审查与交付）；可作为代码执行的产物或链接使关卡失败并写明原因；测试前已存在的目录（含空目录）保留，被忽略的目录即使只含被测试删除的被忽略文件也保留（它们只记录、不展开，其下的子目录在这种情况下仍可能被删除）；被重写的既有测试产物只在是纯数据（含 Playwright 的 `.zip`/`.webm`）或字节不变时保留。
- 多阶段 DAG（`makewand plan`）在一份私有暂存副本中逐阶段执行，累积结果作为候选 `dg_…` 的 `A` 只交付一次；只读子任务审查此前的累积改动，其写入一律丢弃；原生 Windows 上多阶段 DAG 拒绝执行（请用 WSL2）。暂存区绑定的每份清单都受 `MAKEWAND_WORKSPACE_SNAPSHOT_MAX_FILES`、`MAKEWAND_WORKSPACE_SNAPSHOT_MAX_BYTES`、`MAKEWAND_WORKSPACE_SNAPSHOT_TIMEOUT_SECS`（默认 100,000 个文件、512 MiB、每份 10 秒）约束：文件数与字节数在计算摘要前统计，超限的仓库在复制任何内容前即被拒绝，不执行任何子任务，结果为 UNVERIFIED（退出码 11），消息指明超出的上限（如 `无法建立 DAG 私有暂存工作区…: 工作区 <根目录> 中需要计算摘要的文件超过 536870912 字节 (MAKEWAND_WORKSPACE_SNAPSHOT_MAX_BYTES)；可用 .gitignore 忽略数据、依赖与构建输出，或调高该上限`；慢盘上第一次读取可能超过时间上限）。冻结检查不再绑定被 gitignore 的未跟踪文件（被忽略目录中正在写入的日志不再中止 DAG），未改动文件的摘要在同一次运行的各阶段复用。
- 候选封存清单覆盖 Git 跟踪或会添加的全部文件（含依赖/构建目录名下的文件），旧记录仍可应用。候选新建而工作区已有的条目视为冲突（确认后才用 `--force`）；apply 无法写入的工作区条目（目录、符号链接、特殊文件等）即使加 `--force` 也报告冲突（退出码 14）。apply 的冲突检查把未跟踪目录中的每个文件都算作未提交的改动（与顶层的未跟踪文件一样，按提示先提交或确认后用 `--force`），文件名按原字节比较（首尾空格、非 UTF-8 文件名、暂存重命名的两侧都不再丢失）。`makewand candidates`/`inspect` 按实际情况标注主裁推荐、Winner-Take-All 胜出、旧版记录与 DAG 结果，只列出可行的操作。
- `makewand apply` 的退出码取自类型化结果，不再看消息里有没有“冲突”二字：测试环境拒绝与受保护文件校验失败为 11 UNVERIFIED（原 10），提交结果无法确定为 17 UNKNOWN（原 10），冲突检查之后、写入之前目标被改动为 14 APPLY_CONFLICT（原 10），`--merge` 合成失败（如语义合并冲突）为 10 FAILED（原 14）；每种失败都记录类型化结果。多阶段 DAG 的交付报告同样的状态：结果未知与受保护文件校验失败不再记为 FAILED，消息里只是出现“冲突”二字也不再算作冲突。
- 没有可用引擎时，流水线、解释/问答、REPL 与 `ensemble` 都不派发任何任务并逐个列出原因，结果为 UNVERIFIED（退出码 11，错误为 `No usable execution provider: <引擎>: <原因>; …`）。
- API 转用需要允许的 API 策略：限额、登录失效（needs_auth）或未安装的 claude/codex/agy/grok/muse 只在 `MAKEWAND_API_POLICY=allow_paid`（或 `api_policy` 为 `allow_paid`）时转用已配置的 API key；默认的 `subscription_only` 下从不转用：登录失效时照常运行 CLI，其余情况直接失败，配置了 key 时说明它被 API 策略阻止。路由、审查方选择与 `ensemble` 只在允许转用时才把这类引擎算作可用，只有被策略禁止的 key 时按不可用处理（全部不可用时退出码 11）；`status --probe` 把未安装 CLI、key 被策略阻止的引擎报告为 missing，不再报告为纯 API 模式健康。五个适配器共用同一策略与路线记录入口。
- `--provider X`（`run` 与自然语言入口；`run --workflow race --provider X` 中为选手 A）在工作区准备、路由与任何派发之前判定，解释/问答、流水线、审查与竞速路径一致：X 须满足路由对任何引擎的要求（已启用、没有生效的失败记录，除非适配器可把该状态转给允许的 API；纯 API 引擎须有 API 策略允许使用的 key）。不可用时不派发，结果为 UNVERIFIED（退出码 11，错误为 `Requested engine X is not usable: <原因>`）；可用时总会运行，即使其他引擎都不可用（此时作为唯一工具，按单工具的审查规则）；在审查路径上它是唯一的审查方。`auto` 不算指定。未知或占位引擎直接拒绝；没有健康记录的 CLI 引擎仍须通过安装或允许的 API key 检查；交互式 REPL 中 `/model X` 之后的问答仍不经这一检查直接派发给 X。
- `makewand race` 让 claude、codex、grok、muse、local、agy 中任意两个不同的已启用且健康的引擎组成一对选手（如 codex 与 muse、grok 与 muse；agy 只要不处于已知失败状态），每个位置按自己的偏好顺序选取，此前 muse 与 codex 不能担任选手 B；无法组队时列出每个可参赛引擎（含被禁用的）以及其他已接入的引擎，各附原因。
- `status --probe`、`probe`、`quota --probe` 在 agy 有未过期的失败记录或额度限制时做一次真实的 `agy -p "echo ok" --mode plan` 调用，只有成功或新的明确结论才替换旧记录。
- 限额与登录判定只依据各 CLI 自己的消息（上述目录）：两引擎读取相同的输出流与行，跳过 glog、代码块、缩进行、codex 的提示回显与转发的命令输出；流式模式（含原生 Windows）把 stderr 与回答分开捕获。Go 只读 stderr 末尾 8192 行/1 MiB；目录中没有的自定义 CLI 使用通用锚定模式，`token limit exceeded` 之类的措辞也可能把它封停 30 分钟。
- 依赖安装：没有锁文件的 npm 加 `--no-package-lock`；含 `pyproject.toml` 或 `setup.py` 的 pip 安装加 `--use-pep517`，egg-info 写到工作树外；有 `Cargo.lock` 时所有 cargo 步骤带 `--locked`，没有时删除 cargo 生成的 `Cargo.lock`；声明了依赖的 Rust 项目先 `cargo fetch`。TUI 在依赖无法下载时跳过测试，不扣分、不自动修复。
- 安装器只安装一份 `makewand-orchestrator` 技能；仍声明同名的旧 `trio-orchestrator` 副本会保持更新并提示删除。
- 文档：SECURITY.md 与 README 写明 v3.2.0 之后加入的保护（#75、#80–#85）在 `master` 源码中、随 v3.3.0 发布，v3.2.x 构建（Release 压缩包、Homebrew、Scoop）没有；支持版本表与“v3.1+”的说法相应更正。SECURITY.md 也写明候选的测试与自动修复轮次以 `.makewand/sandbox-home` 为 HOME，会写入其中。
- CI/发布：Release 的 test 作业改为调用 CI 的 verify 作业（`workflow_call`），未经 CI 的标签也要通过 PR 必须通过的全部检查（gofmt、golangci-lint、shell 语法、契约与 trusted acceptance 等），标签须等于 `v` + `__version__`；govulncheck 固定为 v1.9.0（漏洞库仍实时获取）；网站部署后在同一个 3 分钟期限内核对 makewand.org、www.makewand.org、makewand.com、www.makewand.com 与 makewand.pages.dev 上的 install.sh；`make prelaunch` 改用 Go 的私有用户缓存（原为任何本机用户都能预先写入的 `/tmp/makewand-gocache`），并与 CI 一样运行全部三个离线基准脚本。
- 文档：README、`makewand-orchestrator` 技能与网站文档补上 route/mark/outcome；PACKAGE_DISTRIBUTION（tap 与 bucket 已是 v3.2.0）、Cloudflare 部署手册（实际发布路径是 deploy-site.yml）、RELEASE_STRATEGY（Release 还等待原生 Windows 关卡）与 PRELAUNCH 按实际情况更正；GITHUB_HARDENING 区分已生效的分支保护与 `scripts/github_hardening.sh` 的目标基线，脚本中的 CodeQL 检查名更正为实际上报的 `Analyze (go)`，并把 Release 需要的 `native-windows / verify` 列入目标基线。
- 行为变化：调用账本的每日计数桶改按本地时区午夜划分（原固定为 Asia/Shanghai；本地时区为上海时间的机器上已有账本含义不变）；设置 `MAKEWAND_BUDGET_TIMEZONE=Asia/Shanghai` 可保留原边界，无效时区名拒绝准入。

### Fixed

- 依赖取回复审修复：独立注册表/pip 索引探测始终携带原工作区边界；shebang 检查区分原生程序与无法解析的脚本并校验 env 启动器及解释器，拒绝不支持的 env 选项/赋值；extras 保留重复条件分支并有界处理循环；npm 锁解析保留 legacy-peer-deps 等依赖选择参数。

- 证据写入同步 pending 标记，账本结算前保持 UNKNOWN，最终才发布 `settled: true` 的结果；读取不会把显式未结算的 PASSED 当作已验证模型。重命名后同步失败、最终标记创建失败和纠正写入失败均不会留下可采信的错误成功记录。
- 普通非 Git 目录的忽略规则探测在外部临时仓库运行时，Git 可执行路径仍排除原工作区；每个子命令重新校验缓存与符号链接，防止工作区内假 Git 在宿主执行。

- 宿主 Git 从仓库子目录启动时也排除整个工作区内的可执行文件；三方应用覆盖自定义 `merge.default`，保持 Git 内置文本合并和冲突行为，不执行仓库的默认合并驱动。
- 宿主 Go 环境探测和 go.mod 解析统一用排除工作区的 PATH 校验及执行，避免 env 包装器再从原 PATH 运行工作区解释器；缓存绑定 PATH，离线依赖与注册表探测同样保留工作区边界。

- Go 路由：#84 起普通 CLI 退出一律算结果未知，回退停止，Power 模式丢弃已有回答。现按证据区分：CLI 自己打印、由消息目录识别的拒绝（未登录或凭据被拒，agy 拒绝参数）是结果已知的失败（状态 FAILED，退出码 10），照常回退并计入熔断（熔断后的半开探测失败也会回退，冷却时间逐次加倍）；可能写入工作区的运行只有在 stdout 没有回答、且 stderr 上拒绝之前只有 agy 自己的提示行（消息目录的 notices 与 generic_notice）时才算拒绝：glog 诊断（agy 的工具与模型调用，以及启动时的静默登录）或状态行之后的拒绝可能发生在工作之后，运行途中登录失效同样仍为未知并停止重派。`cmd/versus` 的原始 CLI 对比按同一规则记账，`router.ClassifyCLIExecutionError` 为此增加 stdout 参数。只读运行（沙箱内的审查、未指定 WorkDir 的 `serve` 远端请求）的未识别退出仍记为未知，但可回退到下一个 provider；宿主机上的审查、指定了 WorkDir 的远端请求以及其他可写运行的未识别退出仍为未知并停止重派。Power 模式某个生成方或裁判结果未知时返回其他生成方的回答，未知尝试保留在 trace 与用量中；有生成方被预算或记账拒绝，或某个生成方或裁判的登录在准入后被切换到其他账号（安全拒绝，不计为 provider 故障）时，仍结束请求。
- Go 路由：凭据准入快照改在拿到账号租约之后拍摄，并按账号（codex `account_id`、Claude `accountUuid`）与准入时比对，持有租约的运行刷新同一账号的令牌不再让排队的运行报 "selected login changed after admission"；等待期间换成其他账号仍拒绝，并在启动前释放预留。快照之后，codex 的令牌与 `account_id` 同在 `auth.json` 中，同账号刷新照常放行；Claude 的令牌（`.credentials.json`）与 `accountUuid`（`.claude.json`）分开存放，无法证明属于同一账号，令牌有变即拒绝启动；凭据拷入私有 HOME 之后、启动之前再读一次账号与令牌，拷贝期间发生的切换同样拒绝。
- Go 配额缓存按来源逐个读穿：仍新鲜的条目直接使用，只读取缺失或过期的来源；"无证据"的读取（原装 Codex 日志、未安装 agy、未知 Claude 账号）沿用 10 分钟，缓存新鲜时 `makewand quota`、TUI 与 `serve` 启动不再全量读取；运行中的后台刷新每次都重新读取自己上一次读过的有证据来源，其他进程此后的读取仍直接使用；其他账号的缓存条目从不使用。旧版本程序改写缓存会丢掉这些读取记录，之后的刷新重新读取各来源。
- agy：启动时的 glog 行 "not logged into Antigravity" 不再被误判为需要重新登录（此前 agy 任意一次失败后都会被停用 30 分钟）；深度档不再传 agy 不支持的 `--effort max`；参数被拒按"结果已知的失败"处理，审查会换下一个审查方。
- 无沙箱的宿主路径改用环境变量传递 provider 标记，Windows 上不再依赖不存在的 `env` 命令。
- 3.2.0 的说明中网络隔离开关应为 `MAKEWAND_SANDBOX_UNSHARE_NET=1`（并无 `MAKEWAND_DISABLE_UNSHARE_NET`）。
- 计费（`makewand serve`）：流式 API 调用按实际调用的模型计价（OpenAI、Claude、Gemini API provider 报告所调模型，SSE `model` 字段改为模型 ID）；没有价目的 API 模型按每百万 token $3/$15 的保守价计费，不再为 $0；不返回 usage 的非流式回复按估算计费；未测得的费用记为 `cost_estimated=1`；估算输出不超过该次调用的 `max_tokens`，除非文本可证明更长。`MAKEWAND_SCALED_BUDGET_RESERVATION=1` 的预留按所有已注册 API 模型中的最高价计算（固定 provider 的请求也可能回退到它们），流式守卫按 token 下界计数，`max_tokens` 之内的回复不再被截断；上游忽略 `max_tokens` 时的超支残余见 SECURITY.md。
- 健康状态：重置时间解析支持带时区的日期、周限额与时长；`error`/`needs_auth` 记录缺少有效时间戳（缺失、无法解析或超前 5 分钟以上）时立即过期，`ttl_seconds` 最多 24 小时；处于 error 状态的引擎不再被选为裁判或审查方。
- agy：地区封锁、登录失效与参数错误只按 agy 自己的输出判定（提示与警告取自其二进制中的格式串），退出码 0 却没有回答算失败；`agy models` 刷新失败后 1 小时内不重试，缓存目录不可写时不刷新，不含 gemini-/google- 模型的输出不覆盖旧目录。Muse 不再因回答中的通用 429 行被判限流；codex 自己的 ERROR 事件、退出时的致命错误与额度警告，Claude 的组织额度消息，以及 Gemini CLI 的错误报告都能被识别。
- 模型发现：grok 快速档不再默认 2 倍计价的 build-fast 变体，价格措辞只在价格语境中解析。
- 非 UTF-8 文件名：消息、审查提示与产物中显示为 `\xNN`，不再抛出异常；影子交付脚本与打印的 apply 命令使用 `$'\xNN'` 写法并按字节写出；含此类文件名的候选元数据可封存并按原字节应用。
- 从子目录启动时，子模块改动纳入审查与交付。
- 单个凭据文件写回出错只提示，不影响其他文件与本次运行；私有 provider 目录的清理不再因极深目录树抛出异常。
- Go：内存作用域包装器不再把含 `=` 的目标路径当作 `env` 赋值（此前退出码 127）。
- Homebrew 公式不再把构建时的 `PATH` 写死进 `bin/makewand`（下一次发布生成的公式生效）。
- 测试关卡的 `.gitignore` 回退（`git check-ignore` 无法运行时使用，如工作树外或子模块内的路径）改为按 git 自己的规则逐字节匹配：`*`、`?` 不匹配 `/`，`**/`、`/**`、`/**/` 跨目录，字符集支持范围、取反与 `[:class:]`，`\` 转义，尾随空格、CRLF 与 UTF-8 BOM 按 git 的方式处理，被忽略目录中的内容不能被 `!` 重新包含（原先的 fnmatch 近似常与 git 的结论不同）。含大量 `**/` 或 `*` 段的病态模式遇到很深或很长的路径时，回退可能非常慢，或以内部错误结束运行。
- 宿主模式指纹：任务开始时的摘要与抽样指纹按大小预算接纳的顺序读取（摘要从小到大，抽样按大小分组轮流），时间预算用尽时丢下的文件与字节预算用尽时相同，大文件不再只因路径排序靠后而拿不到抽样。
- 复审 diff 上限、提示完整性上限与本地模型的上下文窗口统一按实际派发的文本计量（`review_contract.dispatched_size`：无法解码的文件名字节按其 4 字节的 `\xNN` 转义计算），此前三处的计法各不相同。
- `status --probe` 的帮助写明 agy 做真实调用的两种情形：额度限制尚未重置，或真实派发、此前的真实探活记录的登录/地区失败仍然有效。
- TUI：因依赖无法下载而跳过测试时，进度步骤的说明按界面语言显示（中文为“已跳过（依赖无法下载）”）。
- Python 测试关卡（CI、Release、`make prelaunch`，以及装有 pytest 时的 `make test-py`）改为 `python3 -I -m pytest -q -p no:cacheprovider tests`，pytest 固定为 9.0.2：原先的 unittest 发现收集不到只有模块级 pytest 测试的 10 个模块（96 个函数、416 个用例，多为 #83/#84 的回归测试），它们从未在任何关卡运行。只用标准库的 `scripts/test_python.py` 遇到 unittest 跑不到的 pytest 风格测试、没有测试的指名模块或一个测试也没收集到时以失败退出，不再静默通过。
- 每次发布说明中的源码安装命令改为 `curl -fsSL https://makewand.org/install.sh | bash`：原先的 `curl …/scripts/install.sh | bash` 从管道读取时 `BASH_SOURCE[0]` 未设置，安装根变成 `/`，什么也装不上。`scripts/install.sh` 经管道、`bash -s` 或 `/dev/fd` 运行时先于任何工具检查退出，并给出这条命令。
- `makewand route --not/--self` 同时按候选所带模型判断家族（与流水线判断审查独立性的 `discovery.model_family` 一致）：agy 代理的 `claude-opus-5-5-high`、`claude-sonnet-5-5-*` 属于 claude，`gpt-oss-120b` 属于 codex，`--not` 跳过它们、`--self` 把它们排到最后；跳过列表写明被跳过的模型。此前 `--not claude` 仍可能派 agy 上的 Claude 审查 Claude 的改动。
- 本地测试关卡：Python 用 pytest 还是 unittest 改由沙箱内的只读探测决定，不再看宿主解释器：探测只执行 `python -B -c "import pytest"`，先用运行测试的解释器，再用宿主 `pytest` 脚本首行指定的 Python 解释器（解释器在沙箱内启动不了、或首行不是 Python 解释器的脚本排除），不再运行加载插件与 conftest.py 的 `pytest --version`；没有 bubblewrap、经宿主执行授权时探测与测试一样在宿主上运行。测试无法运行（配置了 pytest 但沙箱内无法导入、pytest/unittest 退出码 5、pytest 因自身的导入错误（带或不带引号的 `No module named pytest`）根本没有启动、unittest 失败的只是导入不了 pytest 的测试模块）结论为 UNVERIFIED，关卡时间预算耗尽为 TIMEOUT，`run` 与 `race` 都不再把它们当作测试失败触发自动修复或以 EXIT_FAILED 结束：`race` 中这样的候选不能胜出，没有候选通过测试时以 UNVERIFIED 结束，有候选的关卡超时（包括生成预算耗尽、关卡未能启动）则为 TIMEOUT。此前的测试套件已报告失败、或测试运行修改了待交付输入时仍为失败（原先后一个套件没有执行测试会掩盖前一个套件的失败）；测试实际运行并失败时也仍为失败，即使输出里有这句导入错误；这类运行生成的测试产物同样删除。
- 调用账本时钟：系统时钟一度超前时写下的账本不再阻断派发和租约清理。日期回拨不再拒绝准入，继续计入已见过的最新一天（计数从不清零）；在实际日期到达那一天之前，项目与机器的每日上限按从今天到那一天的各日期桶（含预留）合计检查，回拨前后当天的调用合计不超过上限（这些调用到那一天会再计一次，偏保守）。租约与预留到期、清理和账本时钟本身最多信任领先实际时间 300 秒的部分并在首次遇到时警告一次，下一次准入把更超前的租约到期时间改按刚续租处理，崩溃 worker 的租约在实际时间越过其到期后即可回收（仍需证明进程已退出）。预留按同一账本时钟计时并记录创建时间（原按墙钟，账本时钟在允许的领先范围内时，新预留会在自身保存时就被清理），超前创建的预留在下一次准入时保持原时长改从当前账本时钟算起。Go 与 Python 同一规则。

## [3.2.0] - 2026-10-09

### Security & Hardening

- **Bubblewrap 物理沙箱全线加固与跨平台支持**：
  - 解决 Codex 0.162+ 在 `readonly=True` 审查模式下写 SQLite WAL/SHM 锁文件的只读文件系统报错（`os error 30 EROFS`），引入 tmpfs 内存写层并安全只读绑定宿主配置凭据。
  - 影子工作树使用 `git clone --shared --dissociate` 解耦克隆，消除宿主仓库根目录挂载泄露风险。
  - 非信任仓库更新子模块时严格封锁 `protocol.file.allow=always`，阻断本地文件窃取风险（CVE-2022-39253）。
  - 宿主工作区事务备份区分纯依赖缓存与构建产物，感知 gitignore 状态，确保未被忽略的代码文件在事务回滚中完整保全。
  - 家目录逃逸防护：`find_git_root` 终止于用户家目录和文件系统根边界；提供多账号凭据变体（如 `.codex-2`, `.codex-3` 等）动态掩码屏蔽。
  - 环境隔离与宿主脱敏：自动剥离桌面 GUI/DBus 环境变量，防止进程通过 IPC 逃逸；支持 `MAKEWAND_DISABLE_UNSHARE_NET` 便携适配无 CAP_NET_ADMIN 容器环境。
  - macOS 与无 bwrap 宿主友好降级：提供安全执行提示与 `--approval` 显式授权门禁。
- **发布与 CI 流水线解封**：
  - 修复 GitHub Actions runner 限制（relax `kernel.apparmor_restrict_unprivileged_userns`），打通端到端 live sandbox smoke 验证。
  - 升级 Go 工具链指令至 `1.26.9`，全面消除 Go 标准库已知 CVE 漏洞。

### Fixed

- Native Go and Python dispatches now share execution outcomes, task identity,
  deadlines, an atomic call budget and expiring workflow capacity holds. Unknown
  results stop automatic fallback and replay; race reserves judge calls and time in advance.
- Conservative workflow selection retains independent tests and sealed review.
  Opt-in stage events report timing without logging prompts or credentials;
  unknown token, cost and memory measurements remain null. A fixed 12-task
  repeated offline suite verifies independent acceptance and early-exit refusal.
  Its 72 stub trials validate the evaluator; live workflow/model effectiveness
  was not remeasured. This phase adds zero live calls to the exhausted 12/12 budget.

- Python daemon isolates every request in a worker, preserves argv/stdin/client
  policies, bounds IPC resources, and never replays a sent request after losing
  its result. Cancellation and versioned request status have regression coverage.
- Hybrid candidates retain complete three-way changes, file modes and deletions;
  tests and independent review bind to the sealed baseline and artifact. Git
  replacement refs and moving HEAD cannot hide changes from approval.
- Race stages, composite test suites and test fallbacks share their remaining
  time budget. Verification does not write workspace playbook state or Python
  bytecode; isolated copies retain tracked and deliverable cache-directory
  source while respecting ignored files in nested repositories.
- Subscription task admission uses a locked cross-process budget; failures,
  review follow-ups and live health probes count. Benchmarks independently verify
  child results, reject early exits, bound output and record evidence provenance.
- Login source/account/global limits and a shared password-hash concurrency cap
  bound resource use; JSON user writes serialize across processes. SQL usage
  aggregation, indexed paging, asynchronous webhook delivery, readiness and
  request/database metrics replace unbounded reads and blocking notification.
- Source installation freezes both engines and embedded assets, verifies matching
  versions and both public entry points, then switches atomically. Failed upgrades
  preserve a runnable previous version. A shared command registry prevents
  delegation drift, including global working-directory arguments.
- Go candidate fan-out, timeout and cost thresholds are configurable; workspace
  copies use safe filesystem-aware reflinks with ordinary-copy fallback. Output
  limits drain discarded bytes without turning successful commands into failures.


- **Release and CI pipelines unblocked on GitHub-hosted runners / 发布链与 CI 解锁
  (eng-delivery#1, #2).** Every 3.x tag failed in the `test` job, so no 3.x
  artifacts or Homebrew/Scoop updates were ever published: Ubuntu 24.04 runners
  set `kernel.apparmor_restrict_unprivileged_userns=1`, which strips bubblewrap's
  capabilities inside its user namespace (`bwrap: loopback: Failed RTM_NEWADDR:
  Operation not permitted`). CI and Release now relax that sysctl right after
  installing bubblewrap and run a `bwrap --unshare-net` diagnostic with a
  readable error; the `MAKEWAND_REQUIRE_BWRAP=1` hard gate is kept. All jobs have
  `timeout-minutes`.
- **Secret scanner / 密钥扫描 (eng-delivery#4).** `scripts/check_secrets.sh`
  passes every pattern with `git grep -e` (the PEM rule used to be parsed as an
  option and silently skipped), fails closed on scanner errors, ships built-in
  rules for current Anthropic/OpenAI/AWS/GitHub/GitLab/Slack/Google key formats,
  JWTs, private keys, private-network IPv4 hosts (CIDR ranges ignored) and
  workstation home paths without needing `~/.config`, and redacts findings.
  Regression corpus: `scripts/test_check_secrets.sh` (in `make test` and CI).
- **Version consistency / 版本一致性 (eng-delivery#9).** `scripts/check_version.sh`
  checks README, website, welcome card, CHANGELOG and the Go `dev` default against
  `makewand.__version__`; the Release workflow also requires the tag to equal
  `v` + `__version__` and stamps binaries without the `v`, so source and release
  installs print the same `makewand version X.Y.Z`.
- **Release docs and local gates / 发布文档与本地门禁 (eng-delivery#10, #11, #12).**
  Release notes install the prebuilt archive instead of the Go source installer;
  `make lint` / `make vuln` run golangci-lint and govulncheck under the go.mod
  toolchain; `make prelaunch` now matches docs/PRELAUNCH.md; the release-metadata
  workflow no longer hardcodes a personal account and defaults to a dry run.

### Changed (merged after 3.1.0, 2026-09-24 – 2026-09-27)

- Interactive console redesigned after Claude Code: minimalist prompt, multiline
  input, path completion, terminal Markdown highlighting, quota bars in `status`.
- Portable multi-model `dispatch/ai-dispatch` layer with a Muse egress guard.
- Dynamic quota pacing and adaptive effort modulation; `--max-fix` flag; diffs
  against the empty tree in empty repositories.
- Project website (`site/`) with Cloudflare/Vercel deployment configs.
- Security and reliability remediation from the 2026-09-27 assessments (F01–F06,
  hardlink and fork-bomb P0s, deadlocks, candidate symlink pruning, readline
  history, sanitized absolute paths).

## [3.1.0] - 2026-09-24

### Added

- **Universal tool adaptation / 主流工具自适应接入.** Provider adapters for Claude
  Code, Codex CLI, Antigravity (`agy`), Grok Build, Muse Code and Aider; OpenAI-
  compatible cloud APIs (DeepSeek, Qwen/DashScope, GLM, Kimi/Moonshot, OpenRouter,
  SiliconFlow) and self-hosted models (Ollama, vLLM, LocalAI, llama.cpp).
- **Dynamic runtime topology.** Detects the active tool pool at start-up: two or
  more tools run a cross-model red-team review pipeline, a single tool runs a
  shadow-worktree self-critique pipeline, none prints setup guidance.
- **Usage governance.** 4h/24h/7d sliding-window burn-rate tracking, soft
  anti-burst penalties and host concurrency back-pressure.
- `status` dashboard listing the active tool pool and not-yet-configured tools
  with one-line activation hints.

### Security

- Bubblewrap isolation enforced for local test runs, non-bypassable unit-test
  quality gate, transactional rollback and collision-free shadow worktrees.

> No prebuilt artifacts were published for this tag: the Release workflow failed
> at the bubblewrap gate (fixed under Unreleased). The GitHub release is empty.

## [3.0.2] - 2026-09-23

### Security

- `run_local_tests()` runs inside the bubblewrap sandbox with networking
  disabled, a tmpfs `HOME` and provider credentials masked.
- The test-delivery quality gate can no longer be overridden by a plain-text
  "LGTM" review.
- Go → Python delegation no longer imports modules from the current directory
  (cwd hijack), and `--repo-trust` is validated before delegation.
- Explicit read-only constraints survive the natural-language CLI entry point.

> `makewand.__version__` still reported 3.0.0 in this tag (now caught by
> `scripts/check_version.sh --tag`). No prebuilt artifacts were published.

## [3.0.1] - 2026-09-23

### Fixed

- Unified execution safety across providers, strict review-verdict gates, a
  single local test runner, and a dual-stack Go/Python CLI bridge.

> `makewand.__version__` still reported 3.0.0 in this tag. No prebuilt artifacts
> were published.

## [3.0.0] - 2026-09-23

### Added

- **Makewand v3 unified multi-model orchestrator (Python engine).** Autonomous
  planning, code generation and cross-model red-team review; quota-window
  burn-rate routing with hard circuit breakers; bubblewrap sandbox with a
  transparent repository mount; multi-session worktree isolation guard with
  ephemeral shadow branches; open-source sanitization pre-push gate
  (`scripts/check_secrets.sh`).
- **Quota-aware routing / 配额感知路由.** Routing now reads each subscription's
  remaining usage (5-hour session window + weekly cap) and steers work toward the
  pool with headroom before a cap is hit.
  - Predicted headroom is a *soft* signal — a near-limit pool is deprioritized in
    candidate ranking (new `QuotaBand` sort key, orthogonal to the Thompson
    quality score) but never removed, so quota prediction alone cannot cause a
    routing failure.
  - Confirmed exhaustion (a real quota/429 error) *hard-blocks* the pool at the
    execution boundary until its window resets.
  - `makewand quota` (with `--json`) shows the current picture per provider.
  - Data is read locally or via already-stored credentials (Claude OAuth usage
    endpoint, Codex session logs, agy login state); nothing is uploaded, and an
    unreadable source degrades to neutral.
  - Quota reads are cached to disk (`~/.cache/makewand/quota-snapshot.json`,
    120s TTL) and shared across processes, so repeated invocations don't re-hit
    the rate-limited usage endpoints; a stale cache still serves as last-good
    when a source is momentarily unavailable. 429-seals are never persisted.
  - Disabled by default for library embedders: `NewRouterFromConfig` is quota-free
    unless `RouterConfig.Quota` is set.
- **Antigravity CLI (`agy`) support.** Personal Gemini subscriptions now route
  through `agy` (the successor to the retired individual `gemini` CLI OAuth). When
  installed, `agy` takes the Gemini provider slot automatically; `MAKEWAND_AGY_MODEL`
  overrides the model.
- **Untrusted-repository mode (`--repo-trust=trusted|untrusted`).** For cloned
  third-party repositories you do not control, `--repo-trust=untrusted` routes
  generation only to direct API providers (never a local repo-aware CLI) and fails
  closed if none is configured, stops injecting the repo's `.makewand/rules.md` as
  trusted instructions, and skips local-CLI health/quota probes in the repo's cwd.
  The flag is validated globally and honored by `serve`, `doctor`, and `quota`.
  Default is `trusted` (unchanged behavior). See SECURITY.md for the boundary.

### Security

- **Candidate verification is sandboxed and fail-closed.** Test/build/dependency
  commands for generated candidates run inside a bubblewrap sandbox (read-only
  root, writable workspace, cleared environment, `--unshare-net` for test/build
  steps); when strong isolation is unavailable, verification does not execute
  unless `MAKEWAND_UNSAFE_HOST_EXEC=1` is set. Baseline `*_test.go` and npm test
  scripts are restored before judging, "no tests" cannot reach a passing strength,
  and `.git`/CI config/scripts are protected write paths. Static preview serves via
  `python3 -I` so a repo-local `sitecustomize.py`/`http` package cannot execute.
- **Router instance isolation.** Strategy/pricing tables and provider factories are
  per-`Router` (no shared mutable package state); overrides deep-merge at field
  granularity with strict validation, and hot-reload recomputes from immutable
  defaults.
- **Multi-user server authorization.** Remote sessions are namespaced per
  user/org/project; delegated tokens cannot widen scopes/allowlists/quota beyond
  their issuer; self-registration creates inactive accounts in a single write;
  login rate-limiting ignores forwarded-IP headers unless a `--trusted-proxy` is
  configured. Public registration is a separate opt-in (`--enable-registration`).
- Trust boundary documented in SECURITY.md (verification/preview are sandboxed;
  generation runs provider CLIs on the host), with a one-time runtime notice on
  first local-CLI generation.

### Changed

- The metered `gemini -p` path is now a fallback used only when `agy` is not
  installed, avoiding accidental pay-per-token charges on personal subscriptions.

> No prebuilt artifacts were published for 3.0.0 (Release workflow failed at
> the bubblewrap gate).

## Earlier releases

0.1.x releases (last: v0.1.10, 2026-03-06) are described in their
[GitHub release notes](https://github.com/makewand/makewand/releases).

[Unreleased]: https://github.com/makewand/makewand/compare/v3.3.0...HEAD
[3.3.0]: https://github.com/makewand/makewand/compare/v3.2.0...v3.3.0
[3.2.0]: https://github.com/makewand/makewand/compare/v3.1.0...v3.2.0
[3.1.0]: https://github.com/makewand/makewand/compare/v3.0.2...v3.1.0
[3.0.2]: https://github.com/makewand/makewand/compare/v3.0.1...v3.0.2
[3.0.1]: https://github.com/makewand/makewand/compare/v3.0.0...v3.0.1
[3.0.0]: https://github.com/makewand/makewand/compare/v0.1.10...v3.0.0
