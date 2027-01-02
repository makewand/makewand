# Security Policy

## Security Model / 安全模型

makewand hands work to coding CLIs that are signed in on this machine. Read this before pointing makewand at a repository you do not fully trust.
makewand 把工作交给本机已登录的编码 CLI。在让 makewand 处理你不完全信任的仓库前，请先读这一节。

### Release status / 发布状态

This document describes `v4.0.0` and `master`. v4.0.0 removed the Go TUI and server, the Go engine and the Python pipeline; they stay in the tag `archive/pre-trim-20261105`, whose copy of this file describes them.
本文描述 `v4.0.0` 与 `master`。v4.0.0 移除了 Go 的 TUI、server、引擎和 Python 流水线；它们保留在 tag `archive/pre-trim-20261105`，该 tag 里的本文件描述的是它们。


### Provider CLIs run in a sandbox / 提供方 CLI 在沙箱内运行

When a subscription CLI provider (`claude`, `codex`, `gemini`/`agy`, `grok`, `muse`, or `aider`) produces or reviews code, makewand physically isolates that CLI process via `wrap_bwrap(is_provider=True)` applying tailored `PROVIDER_PROFILES`:
当由订阅制 CLI provider（`claude`、`codex`、`gemini`/`agy`、`grok`、`muse` 或 `aider`）生成或审查代码时，makewand 通过 `wrap_bwrap(is_provider=True)` 并在定制的 `PROVIDER_PROFILES` 规则下物理隔离运行该 CLI：

- **System & Root Isolation**: System binaries and utilities (`/usr`, `/bin`, `/lib`, `/etc`, etc.) are mounted strictly read-only (`--ro-bind`). Installed system software cannot be tampered with.
  **系统只读与环境隔离**：系统二进制与底层工具（`/usr`、`/bin`、`/lib`、`/etc` 等）以严格只读方式挂载，无法篡改系统软件与全局配置。
- **Ephemeral & Masked HOME**: User home directories and sensitive root paths (`/home`, `/root`, `/mnt`, `/media`, `/srv`) are hidden and masked. An isolated, empty `tmpfs` is mounted as `$HOME`, preventing access to the host's private user files or unrelated repositories.
  **临时 HOME 与敏感根屏蔽**：敏感宿主目录（`/home`、`/root`、`/mnt`、`/media`、`/srv`）被物理隐藏。沙箱内以全新空白 `tmpfs` 挂载为 `$HOME`，阻断对宿主机个人文件和跨项目代码的读取。
- **Private per-run provider home (`PROVIDER_PROFILES`)**: the host provider directory (e.g. `~/.claude`, `~/.codex`, `~/.gemini`, `~/.config/muse`, `~/.grok`) is never bound writable. Each launch gets a private `0700` directory (under `$XDG_RUNTIME_DIR` or the cache directory) bound at the provider's path:
  - Only the allowlisted credential and seed files are copied in. Agent instructions, MCP configurations, hooks, plugins, skills and binary paths (e.g. `CLAUDE.md`, `GEMINI.md`, `settings.json`, `hooks.json`, `skills/`, `commands/`, `agents/`, `bin/`) that exist on the host are bound **read-only**; writes to missing ones land only in the discarded private copy.
  - After the run, only a same-account token refresh is merged into each host credential file: the access, refresh and id tokens of objects that hold tokens (grok's JWT `key` included) and, as part of such a refresh, the token type and the expiry and last-refresh times; every other field keeps its host value. Anything else refuses the whole file and is reported once, naming the file and the field, never a value: a host file that was absent at launch, or a host or sandbox document that is not a strict JSON object (duplicate keys, NaN, lone UTF-16 surrogate escapes, depth over 64); a token or token-holding object removed, emptied or retyped; a changed protected field (e-mail, API key, secret, client id, endpoint/issuer/URL, auth mode or mechanism, account/user/org/team id, e-mail- or URL-shaped values); a JWT replaced by an opaque token or carrying other account claims; a refresh token changed without its access token; an access token changed in an object without a refresh token (a new login); a changed Google refresh token (`1//…`, which a refresh never rotates). Protected fields the sandbox adds or removes are not written (reported) while the refresh is. The write is atomic, only to regular files, never through symlinks, under an exclusive `flock` on the sidecar `.<name>.makewand-lock` created next to the file (10 s wait, then skipped with a warning; the lock file is not opened through a symlink, nor on Windows through a reparse point, and when it cannot be opened the write-back goes on without the lock), and only if the host file still has its launch content and is still the file the merge read. Read-only reviews write back too. `flow_auth.json` is copied in only; session history and other provider state are discarded. See [Credential write-back residuals](#credential-write-back-residuals--凭据回写的残余风险).
  - agy ≥ 1.5.5 keeps its login in the desktop keyring, which the sandbox cannot reach, and reads the file token `~/.gemini/antigravity-cli/antigravity-oauth-token` instead; a host agy run deletes that file whenever it refreshes the keyring login. makewand therefore keeps its own copy at `~/.config/makewand/credential-backups/agy/antigravity-oauth-token` (`0600`, directories `0700`): each launch copies the host file there when they differ, and while the host file is gone the copy is copied in and receives the run's write-back under the same rules. The copy is hidden in every sandbox: `$HOME` is a tmpfs and `~/.config/makewand` is re-masked when `$HOME` is exposed; where a workspace, repo root or extra bind contains the directory (spelled or resolved, also through a symlinked workspace) it is created first and masked, and a mount inside it is refused. The copy is not used when any directory on its path below `$HOME` is a symlink (which could move it into a workspace or a toolchain directory every sandbox mounts, such as `~/.local/bin`), or when it resolves outside `$HOME` and the masked host roots. It is read and written back without following a symlink, and the launch copies the host file into it under its lock. Signing out of agy on the host does not remove it: delete that file to stop makewand's agy runs from using the login.
  - Claude can run on a long-lived token instead of a copy of the interactive login. A copy refreshed inside the sandbox spends the refresh token the host sessions still hold, so the host is asked to log in again or the run fails. Save the output of `claude setup-token` as `~/.config/makewand/credential-backups/claude/setup-token` (`0600`, one line): while that file exists, `~/.claude/.credentials.json` is not copied in and nothing is written back; the run's private home gets a `.credentials.json` made from the token (access token only, nothing to refresh). The token is never put on a command line or in the environment, and admission fingerprints both the token file and the interactive login: a sandboxed run checks the token and ignores the login, so a host session refreshing its login while a call waits for a slot does not refuse the launch, while a token changed, added or removed after admission does; a run on the host (no sandbox) keeps checking the login and ignores the token. The token must belong to the account logged in on the host (quota is attributed to it). It is not used when `CLAUDE_CONFIG_DIR`, `ANTHROPIC_API_KEY` or `CLAUDE_API_KEY` selects another login. A file that is a symlink, wider than `0600`, not a single-line token, in a directory a sandbox could see, or that cannot be examined at all (only a missing file or directory means "no token") refuses the launch; delete it to go back to the copied login. The file is hidden in every sandbox like the agy copy above; the token itself is readable by the sandboxed Claude process, as the copied login was, and is valid for a year: revoke it in the Claude account settings if a run may have leaked it.
  - Other providers' credentials, host SSH keys (`~/.ssh`), GPG keys (`~/.gnupg`), cloud tokens (`~/.aws`, `~/.kube`) and host Unix domain sockets — including sockets anywhere in the workspace such as under `node_modules` — are masked. In a writable sandbox, existing `.git` metadata (including linked-worktree/bare `gitdir`/`commondir` and `modules`) is read-only; newly planted `.git` or `.gitmodules` entries inside writable subdirectories are flagged after the run, and host git commands ignore repository hooks, `fsmonitor`, and filter drivers.
  **每次运行的私有 Provider 家目录**：宿主上的 provider 目录（如 `~/.claude`、`~/.codex`、`~/.gemini`、`~/.config/muse`、`~/.grok`）不再可写挂载。每次调用都在 `$XDG_RUNTIME_DIR` 或缓存目录下创建 `0700` 私有目录，挂载到 provider 的路径上：
  - 只复制白名单内的凭据与种子文件。宿主上已存在的 Agent 指令、MCP 配置、hooks、插件、技能和可执行路径（如 `CLAUDE.md`、`GEMINI.md`、`settings.json`、`hooks.json`、`skills/`、`commands/`、`agents/`、`bin/`）只读挂载；对不存在条目的写入只落在用完即弃的私有副本中。
  - 运行结束后，只有同一账号的令牌刷新会合并进宿主凭据文件：含令牌对象的 access、refresh、id token（含 grok 的 JWT `key`），以及作为这次刷新一部分的令牌类型与过期/最近刷新时间；其他字段一律保留宿主值。其余改动整份拒绝并提示一次（指明文件和字段，绝不显示值）：启动时宿主没有该文件，或宿主/沙箱任一方不是严格的 JSON 对象（重复键、NaN、孤立的 UTF-16 代理转义、深度超过 64）；令牌或含令牌的对象被删除、清空或改变类型；受保护字段被改值（邮箱、API key、secret、client id、端点/issuer/URL、认证方式、账号/用户/组织/团队 ID，以及邮箱或 URL 形态的值）；JWT 被换成不透明令牌或带有其他账号的声明；只换 refresh token 而不换对应的 access token；在没有 refresh token 的对象中更换 access token（这是新登录）；更换 Google refresh token（`1//…`，刷新从不轮换）。沙箱新增或删除的受保护字段不写回（会提示），刷新照常写回。写回是原子的，只写普通文件、不跟随符号链接，在文件旁创建的 `.<文件名>.makewand-lock` 上持有排他 `flock`（最多等 10 秒，超时跳过并提示；不经符号链接打开该锁文件，Windows 上也不经重解析点，无法打开时不加锁继续写回），且宿主文件内容仍与启动时相同、仍是合并时读取的那个文件。只读审查也会写回。`flow_auth.json` 只拷入；会话历史与其他 provider 状态全部丢弃。见[凭据回写的残余风险](#credential-write-back-residuals--凭据回写的残余风险)。
  - agy 1.5.5 起把登录存在桌面密钥环里，沙箱连不到，这时 agy 改读文件令牌 `~/.gemini/antigravity-cli/antigravity-oauth-token`；宿主上的 agy 每次刷新密钥环登录都会删掉这个文件。所以 makewand 自己保管一份 `~/.config/makewand/credential-backups/agy/antigravity-oauth-token`（文件 `0600`，目录 `0700`）：每次启动时宿主文件和它不同就复制过去；宿主文件不在时，拷入的是这份副本，运行后的写回也按同样的规则写进它。这份副本在所有沙箱里都看不到：`$HOME` 是 tmpfs，`$HOME` 暴露时 `~/.config/makewand` 会重新屏蔽；工作区、仓库根或额外挂载包含这个目录时（按原写法或解析后的路径，经软链接的工作区也算），先建好目录再屏蔽，挂载点位于它里面则拒绝启动。它的路径在 `$HOME` 以下只要有一级是符号链接（可能把它挪进工作区或每个沙箱都挂载的工具链目录，如 `~/.local/bin`），或解析后不在 `$HOME` 和被屏蔽的宿主目录下，就不使用这份副本。读取和写回都不跟随符号链接，启动时在它的锁内从宿主文件复制。在宿主退出 agy 登录不会删掉它：要让 makewand 的 agy 不再用这个登录，请删除这个文件。
  - Claude 可以改用长期令牌，不再拷贝交互登录。沙箱里的副本一旦刷新，就用掉了宿主会话手里的刷新令牌，结果是宿主被要求重新登录，或这次调用失败。把 `claude setup-token` 的输出存成 `~/.config/makewand/credential-backups/claude/setup-token`（`0600`，单行）：只要这个文件在，`~/.claude/.credentials.json` 不再拷入、运行后也不写回；这次运行的私有目录里放一份用令牌生成的 `.credentials.json`（只有访问令牌，没有可刷新的内容）。令牌不出现在命令行和环境变量里。准入时同时记录令牌文件和交互登录的指纹：沙箱运行只核对令牌、不看交互登录，所以排队期间宿主会话刷新登录不会导致拒绝启动，令牌在准入后被换掉、新增或删除则拒绝；不经沙箱在宿主上运行时照旧核对交互登录、不看令牌。令牌必须属于宿主登录的同一账号（额度记在它名下）。设置了 `CLAUDE_CONFIG_DIR`、`ANTHROPIC_API_KEY` 或 `CLAUDE_API_KEY`（选了别的登录）时不使用它。文件是符号链接、权限宽于 `0600`、内容不是单行令牌、所在目录沙箱可能看得到，或根本无法检查时（只有文件或目录不存在才算“没有令牌”）拒绝启动；删掉文件即改回拷贝登录。这个文件和上面 agy 的副本一样在所有沙箱里都看不到；令牌本身对沙箱里的 Claude 进程可读，与此前拷入的登录相同；它有效期一年，怀疑某次运行泄露了它时，到 Claude 账号设置里撤销。
  - 其他 Provider 凭据、宿主 SSH 密钥（`~/.ssh`）、GPG（`~/.gnupg`）、云凭据（`~/.aws`、`~/.kube`）以及宿主 Unix domain socket（包括工作区内任何位置、如 `node_modules` 下的套接字）完全屏蔽。可写沙箱中，已存在的 `.git` 元数据（含链接工作树/裸仓库的 `gitdir`/`commondir` 与 `modules`）只读；运行后若在可写子目录中新出现 `.git` 或 `.gitmodules` 改动会触发告警，且宿主侧 git 命令会屏蔽仓库 hooks、fsmonitor 与 filter 驱动。
- **Launcher integrity, seccomp and limits**: `bwrap` (and `systemd-run`/`prlimit`) are resolved only from root-owned, non-writable system directories, never from `$PATH`; set `MAKEWAND_BWRAP_PATH` to an absolute path for other installs. A seccomp filter blocking `ptrace`, `bpf`, `keyctl`, `process_vm_readv/writev`, `userfaultfd` and the x32 ABI is **required** on x86-64 and arm64 (`MAKEWAND_ALLOW_NO_SECCOMP=1` opts out with a warning). Where a systemd user manager is reachable, sandboxed launches run in a transient user scope with a memory cap (`MAKEWAND_SANDBOX_MEMORY_MAX`, default `8G`; swap off; never `RLIMIT_AS`); the scope also caps tasks (`MAKEWAND_SANDBOX_TASKS_MAX`, default `512`). Without a user manager, makewand falls back to `prlimit` limits on open files and file size only, and with neither the launch has no resource cap (a warning is printed once). Writable workspaces at `/`, `/tmp`, `/home`, system roots, `$HOME` or an ancestor of `$HOME` are refused, and a writable workspace that cannot be scanned completely (more than 1,000,000 entries by default, `MAKEWAND_SANDBOX_SCAN_ENTRY_LIMIT`; or an unreadable directory you own) fails closed; another user's directory you cannot enter is skipped because the sandbox cannot reach it either.
  **启动器完整性、seccomp 与资源上限**：`bwrap`（以及 `systemd-run`/`prlimit`）只从 root 拥有、不可写的系统目录解析，绝不经 `$PATH`；装在其他位置时用 `MAKEWAND_BWRAP_PATH` 指定绝对路径。x86-64 与 arm64 上**强制**启用 seccomp 过滤器，屏蔽 `ptrace`、`bpf`、`keyctl`、`process_vm_readv/writev`、`userfaultfd` 与 x32 ABI（`MAKEWAND_ALLOW_NO_SECCOMP=1` 可显式关闭并告警）。能连上 systemd 用户管理器时，沙箱进程运行在临时用户 scope 中，受内存上限约束（`MAKEWAND_SANDBOX_MEMORY_MAX` 默认 `8G`，禁用 swap，不使用 `RLIMIT_AS`）；scope 还限制进程数（`MAKEWAND_SANDBOX_TASKS_MAX` 默认 `512`）。连不上时退回到 `prlimit`，只限制打开文件数与文件大小；两者都不可用时没有资源上限（只提示一次）。拒绝以 `/`、`/tmp`、`/home`、系统根目录、`$HOME` 或其上级目录作为可写工作区；可写工作区无法完整扫描时（默认超过 1,000,000 个条目，可用 `MAKEWAND_SANDBOX_SCAN_ENTRY_LIMIT` 调整；或含有当前用户自己的不可读目录）fail-closed；其他用户的、无法进入的目录会被跳过，因为沙箱同样无法访问。
- **No unsandboxed launch without acknowledgement**: without bubblewrap, *every* provider launch — read-only reviews included — requires `MAKEWAND_UNSAFE_HOST_EXEC=1` plus the recorded acknowledgement and is audited. Provider CLIs launched by makewand carry `MAKEWAND_PROVIDER_WORKER=1`, and makewand allows only `search`, `repomap` and static help/version under it (administrative commands are refused), so nested dispatch cannot recurse.
  **无确认不在沙箱外启动**：没有 bubblewrap 时，**所有** provider 调用（包括只读审查）都需要 `MAKEWAND_UNSAFE_HOST_EXEC=1` 加已记录的确认，并写入审计日志。makewand 启动的 provider CLI 带有 `MAKEWAND_PROVIDER_WORKER=1`，在此环境下 makewand 仅允许 `search`、`repomap` 和静态帮助/版本，管理命令也被拒绝，嵌套调用不会形成递归。
- **Network Namespace & Socket Boundaries (`--unshare-net`)**: In trusted mode (the default), subscription CLI providers require outbound network access to communicate with cloud model endpoints, and therefore operate within the host network namespace. Filepath sockets under `/tmp`, `/var`, `/run`, and `$HOME` are masked, and GUI/D-Bus environment variables (`DISPLAY`, `XAUTHORITY`, `WAYLAND_DISPLAY`, `DBUS_*`) are stripped. Under Linux kernel architecture, abstract AF_UNIX sockets (`@/tmp/.X11-unix/X0`) and loopback services (`127.0.0.1`, `::1`) are scoped to the network namespace rather than filesystem mounts. In `--repo-trust=untrusted` mode (or when `MAKEWAND_SANDBOX_UNSHARE_NET=1` is configured), `--unshare-net` is strictly enforced to isolate the network namespace, completely blocking access to all host abstract sockets and loopback ports.
  **网络命名空间与套接字隔离边界（`--unshare-net`）**：在默认可信模式下，订阅制 CLI 需要访问外部模型 API，因此在宿主网络命名空间中运行。沙箱屏蔽了 `/tmp`、`/var`、`/run`、`$HOME` 下的文件路径套接字，并剔除了 GUI 与 D-Bus 环境变量（`DISPLAY`、`XAUTHORITY`、`WAYLAND_DISPLAY`、`DBUS_*`）。但由于 Linux 内核将抽象 AF_UNIX 套接字（如 `@/tmp/.X11-unix/X0`）和回环服务（`127.0.0.1`）绑定在网络命名空间而非文件系统挂载点，在允许联网时它们保持可达。在不可信仓库模式（`--repo-trust=untrusted` 或设置 `MAKEWAND_SANDBOX_UNSHARE_NET=1`）下，沙箱强制启用 `--unshare-net`，建立全新网络命名空间，彻底阻断对宿主抽象套接字与本地回环服务的连接。
- **Fail-Closed Sandbox Enforcement**: For writable generation and code review tasks, bubblewrap sandbox isolation is mandatory. If `bwrap` is missing or probe fails, makewand fails closed and refuses execution unless `MAKEWAND_UNSAFE_HOST_EXEC=1` is explicitly set AND authenticated via a recorded one-time host acknowledgment. When authorized to fall back to the host, the provider process inherits the host environment as it is (other credentials in it are not removed), and each host execution is appended to `unsafe_exec_audit.jsonl` with its full arguments; a failed audit write is reported as a warning and does not stop the run.
  **失败即停沙箱契约**：对于代码生成与审查任务，Bubblewrap 沙箱物理隔离均为强制约束。若系统无可用 `bwrap` 或探测失败，除非显式设置 `MAKEWAND_UNSAFE_HOST_EXEC=1` 且已完成记录的一次性本机授权确认，否则一律失败即停（fail-closed）拒绝执行。经授权降级至宿主执行时，provider 进程原样继承宿主环境变量（其中的其他凭据不会被剔除），每次宿主执行连同完整参数追加到 `unsafe_exec_audit.jsonl`；审计写入失败只告警，不阻止运行。

### Credential write-back residuals / 凭据回写的残余风险

Only a same-account refresh is written back, but which account a token belongs to can be checked offline only for JWTs, and the sandboxed provider process holds your tokens anyway. A sandboxed agent can still:
只有同一账号的刷新会写回，但只有 JWT 能离线核对令牌属于哪个账号，而且沙箱内的 provider 进程本来就持有你的令牌。沙箱内的 agent 仍能：

- **Substitute opaque tokens and unverified JWTs.** Claude's tokens, Google `ya29.` access tokens, codex and grok refresh tokens and muse's tokens are opaque and cannot be tied to an account offline. JWT signatures are not verified, and account claims (`sub`, `email`, `user_id`, `principal_id`, `team_id`, `account_id`, `chatgpt_account_id`, `chatgpt_user_id`, `chatgpt_account_user_id`, at any depth) are compared only where the host token has them: a host JWT without them can be replaced by any JWT, and claims can be added. So another account's tokens can be planted consistently: both Claude tokens; the Google access token until it expires (Google refresh tokens are pinned); and for codex and grok a forged access JWT carrying your claims plus another account's refresh token passes, and the host switches accounts at its next refresh.
  **替换不透明令牌、利用不校验签名的 JWT**：Claude 的令牌、Google `ya29.` access token、codex 与 grok 的 refresh token 以及 muse 的令牌都是不透明的，无法离线对应到账号。JWT 签名不校验，账号声明（`sub`、`email`、`user_id`、`principal_id`、`team_id`、`account_id`、`chatgpt_account_id`、`chatgpt_user_id`、`chatgpt_account_user_id`，任意深度）只在宿主令牌带有时才比较：宿主 JWT 不含这些声明时可被任意 JWT 替换，也可以新增声明。因此可以一致地植入其他账号的令牌：Claude 的两个令牌；Google access token（在其过期前有效，Google refresh token 已固定）；codex 与 grok 则可用带有你的账号声明的伪造 access JWT 加上其他账号的 refresh token 通过校验，宿主在下次刷新时切换到该账号。
- **Log you out; denial of service cannot be prevented.** A token can be replaced by any non-empty string: opaque tokens set to `" "` are written where a refresh could change them (Claude's tokens, muse's OAuth tokens in the shape that has a refresh token, muse's minted `api_key`) and log the host out; a JWT set to `" "` is refused, so for codex and grok it takes a forged JWT plus any refresh token. With a refresh, any later expiry (even the year 9999) is accepted. An agent can also use up a rotating refresh token inside the sandbox and then make the write-back refuse; the host keeps a token the server has invalidated. Any skipped write-back after a real rotation (a concurrent host change, a lock timeout, a write failure) loses the refresh the same way.
  **让宿主登出（无法防止拒绝服务）**：令牌可以被换成任意非空字符串：在刷新可能改变它们的位置，不透明令牌设为 `" "` 会被写回并使宿主登出（Claude 的令牌、muse 带 refresh token 的 OAuth 形态令牌、muse 铸造的 `api_key`）；JWT 设为 `" "` 会被拒绝，所以 codex 与 grok 需要伪造的 JWT 再配任意 refresh token。伴随刷新时，任何更晚的过期时间（甚至 9999 年）都会被接受。agent 还能在沙箱内用掉会轮换的 refresh token，再让写回被拒，宿主就留下服务端已作废的令牌。真实轮换之后任何被跳过的写回（宿主同时被修改、等锁超时、写入失败）同样会丢失这次刷新。
- **Replace muse's minted key.** muse mints `api_key` itself only in its OAuth login record (an object with an OAuth `access_token` whose `mechanism` and `obtained_via` do not name a key); a changed key there is written back alone as a re-mint if it stays a non-empty string with the host's JWT shape and claims, so it can be replaced by another value. A key saved with `muse auth set --api-key-stdin` or pasted (`pasted_key`), and any `api_key` without an OAuth access token beside it, at the top level or nested, is protected: a change is refused, a removal keeps the host key and is reported.
  **替换 muse 铸造的 key**：只有在 muse 的 OAuth 登录记录里（对象含 OAuth `access_token`，且 `mechanism`、`obtained_via` 都不指向 key），`api_key` 才算 muse 自行铸造；那里变化的 key 视为重新铸造单独写回，只要求保持非空字符串及与宿主相同的 JWT 形态和声明，因此可被换成别的值。用 `muse auth set --api-key-stdin` 保存或粘贴（`pasted_key`）的 key，以及旁边没有 OAuth access token 的任何 `api_key`（顶层或嵌套）都受保护：改动被拒绝，删除则保留宿主的 key 并提示。

Further limits:
其他限制：

- **Token type and times**: the token type may change only in letter case (`Bearer` → `bearer`); expiry and last-refresh times are written only with a new access token in the same object or one below it, and only forward; a backward, unreadable or retyped time refuses the file.
  **令牌类型与时间**：令牌类型只允许改变大小写（`Bearer` → `bearer`）；过期与最近刷新时间只在同一对象或其下层对象出现新 access token 时写回，且只能往后；往前、无法解析或改变类型的时间会使整个文件被拒绝。
- **Refused documents**: a host file that itself contains a lone surrogate escape (Node can write one) is refused on every run, with a warning. Field names in the warnings are printed as the sandbox copy spells them.
  **被拒绝的文档**：宿主文件本身含孤立代理转义时（Node 可能写出这种文件）每次运行都会被拒绝并提示。提示中的字段名按沙箱副本的写法原样打印。
- **Skipped write-backs**: a copy that existed at launch and is deleted, replaced by a symlink, FIFO or directory, larger than 4 MiB or unreadable at the end is not written back and is reported (log in again on the host if the provider rotated its tokens). A login made in the sandbox is reported and never written back, also when the provider's whole directory (e.g. `~/.gemini`) is missing on the host: it gets an empty private copy wherever bubblewrap can create the mount point; where the workspace shows `$HOME` read-only, a login there fails inside the sandbox. Without a warning: a credential absent at launch that stays absent, an unchanged copy, and changes without a new access token, which are dropped.
  **被跳过的写回**：启动时存在的副本在结束时被删除、换成符号链接/FIFO/目录、超过 4 MiB 或不可读时不回写，并会提示（若提供方已在沙箱内轮换令牌，请在宿主重新登录）。沙箱内新建的登录会提示且从不写回；provider 的整个目录（如 `~/.gemini`）在宿主不存在时也一样：bubblewrap 能创建挂载点的地方会给它一个空的私有副本，工作区让 `$HOME` 只读可见时，在那里登录会在沙箱内失败。不提示的只有：启动时不存在且一直不存在的凭据、未改动的副本，以及不带新 access token 的改动（直接丢弃）。
- **Timing**: the write-back finishes before the provider launch returns. Concurrent runs of one provider copy the same host file at launch; the later write-back finds the host changed and keeps it (reported), losing its own refresh. A process killed during a run never writes back.
  **时序**：写回在 provider 启动调用返回前完成。同一 provider 的并发运行在启动时复制同一宿主文件，较晚的写回发现宿主已变化就保留宿主版本（会提示），自身的刷新因此丢失。运行中被杀死的进程不会写回。
- **The lock window**: a writer that does not take makewand's lock (the provider CLI on the host, the user, another tool) can still change the host file between the final re-check and the rename; that write is lost. Where `flock` is unavailable, or the lock file cannot be opened (a symlink planted at its path is not followed), the re-check alone applies.
  **锁窗口**：不使用 makewand 锁的写入者（宿主上的 provider CLI、用户或其他工具）仍可能在最后一次复核与重命名之间修改宿主文件，那次写入会丢失。不支持 `flock`、或锁文件无法打开（不跟随放在该路径上的符号链接）的地方只做复核。


### Guidance / 使用建议

- **Your own code**: the trusted default is appropriate. The provider CLI runs within the bubblewrap provider sandbox on your repository. If your host runs sensitive loopback services without authentication (e.g. unauthenticated databases, local Ollama, or X11 servers), ensure they require authentication, run with `--repo-trust=untrusted`, or execute makewand in an isolated container/VM.
  **你自己的代码**：默认的可信模式即可，Provider CLI 在面向该仓库的 bubblewrap 沙箱中运行。若宿主机在本地回环上运行无认证的敏感服务（如无密码数据库、本地 Ollama 或 X11 服务），请为其配置鉴权，或使用 `--repo-trust=untrusted`，或在独立容器/虚拟机中运行 makewand。
- **Untrusted third-party code** (a cloned repo you do not control): pass `--repo-trust=untrusted`. In that mode writable operations are denied and network access inside the sandbox is disabled (`--unshare-net`). A local CLI is allowed only for read-only work inside the sandbox and is refused without bubblewrap. `makewand sandbox` applies the same three limits to the command it runs. The network cut-off covers what runs inside the sandbox: a model request that makewand itself sends from the host (the local endpoint, a cloud API when the API policy allows one, the Codex relay when it is switched on) is outside it. Such a request runs no repository code and writes nothing, but it still sends the prompt to its endpoint. For genuinely hostile code, still run makewand inside a VM, container, or a separate low-privilege user. makewand does **not** claim to safely execute arbitrary hostile third-party code.
  **不可信的第三方代码**（你无法掌控的克隆仓库）：请加 `--repo-trust=untrusted`。该模式下禁止可写操作，沙箱内断网（`--unshare-net`）。只允许本地 CLI 在沙箱内做只读工作，没有 bubblewrap 时直接拒绝。`makewand sandbox` 对它运行的命令落实同样三条限制。断网管的是沙箱里运行的进程：makewand 自己从宿主发出的模型请求（本地端点、API 策略允许时的云端 API、开启时的 Codex 接力）不在沙箱内。这类请求不运行仓库里的代码、不写入文件，但提示词仍会发往对应的端点。处理真正敌对的代码，仍请在 VM、容器或独立低权限用户下运行。makewand **不**声称能安全执行任意敌对的第三方代码。

### Review verdicts and billing / 审查裁决与费用边界

`makewand review` counts a verdict only when it carries the task's nonce (an
un-nonced verdict line never counts, and no setting re-enables it) and comes from a
reviewer that received the whole prompt with the complete diff: diffs over
`MAKEWAND_REVIEW_DIFF_MAX_BYTES` (256 KiB by default, measured as dispatched) are
never reviewed truncated, agy is never given a review prompt over 31 KiB,
placeholder engines (cursor, copilot) never review, and a read-only local model
answer counts only when its token counts show the whole prompt was processed. A
server that cuts a prompt yet reports at least one token per 6 bytes cannot be
detected. See [reviewer capacity](docs/EXECUTION_CONTRACT.md#reviewer-capacity).
`makewand review` 的裁决只有带本任务 nonce（不带 nonce 的裁决行一律无效，没有任何设置能恢复）、且来自收到完整提示和完整 diff 的审查方时才有效：超过 `MAKEWAND_REVIEW_DIFF_MAX_BYTES`（默认 256 KiB，按实际派发的文本计量）的 diff 从不截断审查，超过 31 KiB 的审查提示从不交给 agy，占位引擎（cursor、copilot）从不审查，本地模型的只读回答只有在 token 计数表明处理了完整提示时才有效；截断提示却仍报告每 6 字节至少 1 个 token 的服务端无法被发现。

A direct `makewand <tool>` dispatch checks no verdict: the caller accepts or rejects
the result and records that with `makewand outcome`.
直接 `makewand <工具>` 派发不检查裁决：由调用方验收，并用 `makewand outcome` 记录。

Direct cloud APIs and API fallback are disabled by default, including in untrusted
repository mode. Explicitly set `MAKEWAND_API_POLICY=allow_paid` or `api_policy` to
`allow_paid` to enable them. Third-party CLIs retain their own billing policies. A
configured key alone neither authorizes a call nor makes an engine usable: under
`subscription_only` the claude, codex, agy, grok and muse adapters never relay a
limited, logged-out or missing CLI to the API (a logged-out CLI still runs; the other
cases fail, naming the policy), and `status --probe` reports an engine whose CLI is
missing and whose key the policy blocks as missing. All five adapters share the same
policy and dispatch-route reporting helper. The one exception is the opt-in Codex
relay described below, which has its own switch and leaves `api_policy` untouched.
环境中存在 API key 本身不再授权 Makewand 发起云 API 调用，也不会让引擎变为可用：`subscription_only` 下，claude、codex、agy、grok、muse 的适配器从不把限额、登录失效或未安装的 CLI 转给 API（登录失效时仍运行 CLI，其余情况直接失败并说明被 API 策略阻止），`status --probe` 把未安装 CLI、key 被策略阻止的引擎报告为 missing。五个适配器共用同一策略与派发路线记录入口。唯一的例外是下面这条须单独开启的 Codex 接力，它有自己的开关，不改 `api_policy`。

**Codex direct-API relay (opt-in, off by default).** When `config.json` sets
`codex_free_api.enabled` together with both confirmations (`server_hard_limit_confirmed`
and `zero_paid_balance_confirmed`) and a dedicated key file exists at
`~/.config/makewand/credential-backups/codex/free-api-key` (owned by the user, mode
`0600`), a *read-only* Codex dispatch whose subscription is limited is answered by one
request to the OpenAI Responses API instead, while `api_policy` stays
`subscription_only`. Know what it does before enabling it:

- Only the prompt text is sent. The model gets no tools and cannot read the
  repository, and the request does not say so: a review whose task names files rather
  than containing them is answered without the code having been read. The answer
  comes back on stdout with exit code 0 and the engine is still reported as `codex`.
  The relay shows only in two stderr lines, in `source: "api"` of the execution
  evidence and `route: "api"` of the usage ledger. The call budget ledger names it
  (`account_ref: "codex:api:…"`) only when the relay began after the Codex CLI had run
  and was admitted as a call of its own; a relay chosen before launch stays on the
  original row.
- It starts on what the Codex CLI prints for a used-up quota and also for a
  rate-limit (429) refusal, and before launch when the official quota reading is at
  its limit. Writable tasks never relay. High-risk reviews relay only with
  `codex_free_api.allow_high_risk_review`.
- The key is read from that file alone, never from environment variables, and the
  directory is masked in every sandbox. `monthly_cap_usd` and `per_call_reserve_usd`
  bound a local estimate in `codex-free-api-ledger.json`: it keeps totals only, a
  call that was sent and returned no usage is charged its whole reservation, and
  removing the file resets the month. The limit that binds is the hard spend limit
  set on the provider's side.

**Codex 直连 API 接力（须单独开启，默认关闭）。** `config.json` 里设置了
`codex_free_api.enabled` 和两项确认（`server_hard_limit_confirmed`、
`zero_paid_balance_confirmed`），并且存在专用密钥文件
`~/.config/makewand/credential-backups/codex/free-api-key`（属主为当前用户，权限
`0600`）时，订阅受限的**只读** Codex 派发改由 OpenAI Responses API 的一次请求回答，
`api_policy` 仍是 `subscription_only`。开启之前请了解它实际做什么：

- 发出去的只有提示词文本。模型没有工具、读不到仓库，请求里也不会告诉它这一点：
  任务只给文件路径而不附内容的审查，是在没读代码的情况下作答的。答案从标准输出
  返回，退出码 0，引擎仍显示为 `codex`。能看出走了接力的只有标准错误里的两行提示、
  执行证据的 `source: "api"` 和用量账本的 `route: "api"`。调用预算账本只在 Codex CLI
  已经跑过、接力另算一次调用时才记有 `account_ref: "codex:api:…"`；启动前就改走接力的，
  账本里仍是原来那一行。
- Codex CLI 打印额度用完时触发，打印限流（429）拒绝时同样触发；启动前官方额度读数
  已到上限时也触发。可写任务从不接力。高风险审查只有设置了
  `codex_free_api.allow_high_risk_review` 才接力。
- 密钥只从这个文件读取，从不读环境变量，该目录在所有沙箱里都被遮蔽。
  `monthly_cap_usd` 与 `per_call_reserve_usd` 约束的是
  `codex-free-api-ledger.json` 里的本地估算：账本只有合计；已发出但没有返回用量的
  调用按整笔预留记账；删除该文件会使当月清零。真正起作用的是在服务商一侧设置的
  硬性消费上限。

Windows code remains in the package but no CI gate runs it since v4.0.0, and native
Windows execution has never had the Linux sandbox's file, credential or network isolation.
Windows 代码仍在包内，但 v4.0.0 起没有 CI 门禁运行它；原生 Windows 执行本来也没有 Linux 沙箱的文件、凭据和网络隔离。

## Supported Versions

| Version | Supported | Notes |
| --- | --- | --- |
| `master` (source install via `scripts/install.sh` / `makewand-deploy`) | Yes | Receives all current security fixes |
| `v3.3.x` and earlier (tagged releases) | No | Superseded by `master`; no further fixes |

仅支持从 `master` 源码安装（`scripts/install.sh` / `makewand-deploy`）；更早的版本与历史 Release 不再提供修复支持。

## Reporting a Vulnerability

Please do not open public issues for security vulnerabilities.

Use GitHub Private Vulnerability Reporting for this repository:

- Go to `Security` tab in this repo
- Click `Report a vulnerability`

Include:

- Affected version/tag
- Reproduction steps or proof of concept
- Impact assessment
- Suggested fix (if available)

## Response Targets

- Initial triage response: within 3 business days
- Status update cadence: at least every 7 days until resolution
- Coordinated disclosure: after fix is released and users can upgrade
