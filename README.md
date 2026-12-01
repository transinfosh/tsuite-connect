# tSuite Connect

tSuite Connect（仓库及服务标识仍为 `tsuite-connect`）用于客户服务器无法被公司网络直接访问时，建立短时、可审计边界清晰的
SSH 反向隧道。客户只需执行一条由公司 CLI 生成的命令，无需另外输入会话码，后续操作由
公司运维人员通过堡垒机完成。

这是独立仓库，不依赖 Frappe、Bench、Ansible、Docker 或 `tsuite_deploy`。运行时使用系统 Python 标准库、OpenSSH、systemd；HTTPS 入口使用 Caddy，控制台还需要 qrencode。不会接管或修改现有 FRP 服务。FRP 与本模块可以
在同一堡垒机共存；两者不共用端口、Token、用户或配置文件。

仓库地址：[transinfosh/tsuite-connect](https://github.com/transinfosh/tsuite-connect)。
首次安装见[控制服务安装](control/README.md)，升级与发布见[运维手册](docs/operations.md)，原仓库迁移边界见[拆分记录](docs/migration.md)。

## 使用现有服务

日常远程支持与业务部署直接使用 `192.168.2.52` 上已部署的 TSuite Connect，
入口为[支持管理页面](https://edge.trinfo.net/connect/)。

登录页面创建会话，将客户执行命令交给客户，在支持机执行支持端命令；
两端操作系统可在命令页分别选择。交给 AI 时复制页面的操作说明，并在末尾补充任务。
操作完成后关闭会话。

现有环境无需再次安装。下文安装说明供新建环境与独立维护支持服务使用。

## 安全边界

- 客户入口通过 Caddy HTTPS 提供 15 分钟随机地址，enrollment 仍由专用 SSH
  用户的每会话强制命令完成；
- 下载链接包含 256-bit 随机凭据，默认 15 分钟失效；拿到完整链接即可领取，必须通过安全渠道交付；
- 每个会话使用独立的 enrollment key、隧道 Unix 用户、隧道 key、operator key 和回环端口；
- 反向端口固定为堡垒机的 `127.0.0.1:<port>`，不会暴露到公网；
- 客户和堡垒机的 SSH Host Key 均严格固定，禁止首次连接自动信任；
- Linux 客户端创建临时免密 root 运维用户；新 Windows 会话复用执行受控端命令的现有管理员账户，保留其账户和用户配置。默认闲置六小时后撤销本会话访问，实际输入会自动续期；
- 关闭或过期时，堡垒机会终止隧道连接、删除隧道用户和私钥，客户机清理本会话密钥、任务与本地会话配置；Linux 和旧 Windows 临时账户按原规则回收，复用的 Windows 账户不变。

这是一条临时的完整 root 运维通道。创建会话前应获得客户授权，并在工单中记录客户、用途、
创建人和会话 ID。不要把接入链接公开传播，也不要把私钥或 enrollment 响应写入聊天记录或普通日志。

## 前置条件

堡垒机需要 Ubuntu、OpenSSH Server、Python 3 和 systemd。另需准备：

1. 一个解析到堡垒机的长期独立域名，例如 `bastion-support.example.com`；
2. 客户网络能够访问该域名的 HTTPS 和 SSH 端口；
3. 公司电脑到堡垒机的密钥 SSH 登录。安装器会为该用户配置仅能管理支持会话的限定 sudo。

堡垒机需已安装 Caddy。安装器会为独立域名增加受管的 `/tsuite-support/`
静态下载路由，不改动现有 FRP 配置。以后切换堡垒机 IP 时只需更新 DNS；若服务器
SSH Host Key 也改变，新会话脚本会固定新的 Host Key。

## 安装堡垒机模块

从固定版本检出仓库后执行：

```bash
cd bastion
sudo ./install.sh \
  --bastion-host bastion-support.example.com \
  --operator-user tunnel-user
```

安装器会先校验 sshd 的语法和 `tsuite-enroll` 用户的有效策略，再 reload SSH，并安装过期回收
timer。它不会开放 22000–22999 到公网，这些端口只能通过堡垒机本机回环地址访问；现有 FRP、
FRP 和 FRP Token 均不会被修改或复用。Caddy 只会增加一个独立的受管 import，并在校验或
reload 失败时自动恢复旧配置。

## GitHub 支持管理页面

支持页面是可选模块，使用 GitHub OAuth 登录并限制到指定 GitHub 组织（默认
`transinfosh`），可选择进一步限制到某个团队。页面只提供创建、查看和关闭会话；服务账户通过
固定参数的受限桥接程序调用会话管理器，不能执行任意 Shell 或 SSH 命令。

先在 GitHub 中创建一个 OAuth App：Homepage URL 为 `https://edge.trinfo.net/connect/`，
Authorization callback URL 为 `https://edge.trinfo.net/connect/auth/github/callback`。应用需要
请求 `read:org` scope。Client Secret 只在部署控制机安装时通过隐藏输入或 root-only 文件提供，绝不
提交到仓库、粘贴到聊天或放入命令行参数。

生产环境中页面安装在内网部署控制机，堡垒机只安装 forced-command 桥接程序。控制机通过固定
Host Key 和专用 bridge key 调用堡垒机，bridge key 不能获得普通 Shell。具体安装方式见
[控制服务安装](control/README.md)。堡垒机同机页面已经停用，避免 Web 进程与会话私钥处于
同一权限边界。浏览器中创建会话后，页面仅显示一次客户执行命令；完整命令包含接入凭据，应通过安全渠道发送给客户。该页面不替代客户发起的出站连接，也不提供
浏览器终端；客户仍只需执行页面给出的那一条命令。

页面的支持用途可选；填写后保留在会话详情中。已认证 GitHub 登录名仍作为创建人写入堡垒机会话。控制机专用 broker 会为
每个会话生成独立 operator key。Web 服务不读取私钥，sudoers 不授予 `ssh` 或 `run`。
正常关闭已接入会话时，broker 先确认客户侧清理已调度，再撤销堡垒机连接。需要强制关闭时填写原因。
管理员可以强关在线会话；普通操作员只有在 Edge 持锁复查并确认隧道离线时可以强关。强关可能留下客户侧
配置，Edge 记录关闭身份、原因及恢复/强关尝试，并保留最初的关闭记录。

升级说明：会话管理器的 `create` 仍强制要求 `--created-by`，`--purpose` 可省略，缺省保存为空字符串。
页面、bridge、broker 和 CLI 的用途校验同步放宽，填写时仍限制为最多 200 个可见字符；关闭原因仍必填。
首页只展示尚未结束的会话及对应客户环境，统计也只计这些会话；已关闭/已过期记录保留供详情及后台审计查询。

## 控制台界面与登录有效期

新版使用 React + TypeScript + shadcn/ui 单页面工作台，支持客户环境分组、搜索、状态刷新、无整页刷新的详情、
创建及关闭进度，两端系统选择、AI 说明、本地用户邀请和 TOTP 流程均保留。

网页登录默认固定有效 7 天，配置 `session_ttl_seconds` 可设为 8 小时至 30 天；
退出、禁用本地用户及完成 TOTP 重绑会撤销相应登录。既有登录仍按原到期时间失效，
重新登录后生效。GitHub 组织/团队资格只在登录时校验，延长登录期也会延长其权限缓存窗口；
共用设备使用后应退出。网页登录期限不改变 SSH 闲置租约、客户授权或清理期限。

GitHub 登录页面说明实际配置的组织/团队要求，错误显示可读原因、处理建议和诊断编号。
关闭清理未确认时保留连接和重试入口，不自动强制关闭；网络超时需刷新确认状态。

前端构建需 Node.js 22.12+：`npm ci --prefix frontend`，再执行
`npm run build --prefix frontend`。部署前把 `console/static` 随源码一起传到控制机；
运行服务无需 Node 或 CDN。完整规则与验证范围见[控制台规格](docs/console/控制台-规格契约.md)、
[BDD 场景](docs/console/控制台-BDD场景.md)和[测试映射](docs/console/控制台-测试映射.md)。

## 任意 Linux / Windows 支持机接入

网页创建会话后分为“受控机”和“控制机”两步：受控机是客户服务器，控制机是发起远程操作的本机。命令默认按 Linux 生成；每步标题右侧提供 Linux/Windows 选择与复制按钮，当前选项高亮。两端分别显示更新进度，切换一端不会禁用另一端；连续选择会依次应用，保持双方命令一致。AI 操作说明位于控制机步骤内，可独立复制，不作为第三步。
被控机系统可在客户接入前切换；每次切换都会同步更新堡垒机配置和接入脚本，客户接入后系统选择锁定。
支持机系统可在会话命令页切换；页面只重新生成支持机命令和 AI 操作说明，不修改堡垒机上的被控机配置。
两条命令绑定同一个已经生成的完整会话 ID，并使用独立凭据。支持机先执行时会自动等待客户接入。Windows 支持机可维护 Linux 或 Windows 客户机。Linux 支持机需要 Python 3、OpenSSH Client、curl 和可用终端。

选择被控机系统后，命令页同时提供可直接复制的“交给 AI 的操作说明”，根据支持机与客户机的四种系统组合生成。
说明仅包含 AI 在支持机上的首次接入检查、后续远端命令调用方式及远端 Shell 语法，不包含客户侧接入步骤。
操作任务放在说明末尾，便于复制后补充，默认带入支持用途或保留任务占位符。
Windows 支持机首次命令带 `-Command 'hostname'`，Linux 支持机首次命令带 `--command 'hostname'`；
客户机为 Windows 时，两个支持机客户端的命令模式均自动编码为 PowerShell 执行。客户执行命令仍按
客户机系统生成。未填写支持用途时，说明保留具体任务占位符。AI 说明含一次性授权，与接入命令一样
只在会话命令页显示，不保存到页面历史、会话详情或后台状态。再次连接使用工具输出的实际脚本路径。

授权请求经 `https://edge.trinfo.net/connect/operator-claim` 转到控制机；终端输入输出直接经
Edge 的受限 SSH 代理到客户，不经过控制机。公开 `/connect/operator-client` 只提供通用程序，
不包含会话秘密。支持命令中的 256-bit 随机授权通过标准输入交给程序，并作为 HTTPS POST
正文提交；不出现在 URL、客户端 Python 进程参数或普通服务日志中。完整支持命令仍是临时
密码，会留在执行者的 Shell 历史中，不可公开或转交未授权人员。

支持机自动生成 Ed25519 私钥并保存在本机。控制机仅保存公钥，原始领取凭据只在创建结果
显示一次，持久状态保存其 SHA-256；领取期限与客户领取期限相同，默认 15 分钟，但两者
独立消费。并发领取由会话文件锁保护，只有一次成功领取；领取成功后不能换绑到另一把密钥。
控制机的系统切换、关闭和后台回收共用这把锁，避免其他状态写入恢复已消费的授权。
如领取响应丢失且本机未保存证书，关闭旧会话后重新创建，不回退到共享私钥或重复授权。

每个新会话的控制机 operator key 同时作为该会话专属 SSH CA。客户仍保留原 operator 公钥，
供控制机完成普通关闭；新增 CA 信任只接受完整会话 ID principal。Edge 的 CA 信任同样限定
principal，并强制执行该会话的 show/proxy，禁止 Shell、任意端口及转发。证书本身不设固定
总时长，实际有效期由 Edge/客户 CA 行的原生 `expiry-time` 限制，临时客户账号还受账号期限限制，跟随现有
闲置租约更新；没有全局 CA 信任。关闭开始时删除 Edge CA 信任，撤销隧道；客户清理删除
本会话的两条授权记录，临时账号按原规则回收。状态查询、等待和后台清理轮询均不续期。

本机连接程序会显示再次连接命令，例如：

```bash
python3 ~/.config/tsuite-connect/portable/SESSION_ID/connect.py --resume
# 执行一条远端 Shell 命令（Windows 使用 PowerShell 命令）
python3 ~/.config/tsuite-connect/portable/SESSION_ID/connect.py --resume 'hostname'
```

本机后台清理程序每 30 秒核对会话状态，确认结束或超过最后确认租约时删除本次会话目录。
Linux 与 Windows 支持端都将最新确认期限原子保存到本地会话文件；程序重启后临时断网也按此期限清理。
网络不可用时按最后确认期限清理，不自行续期；支持机休眠或进程退出会延迟本机文件删除，
但服务端到期/撤销仍生效。如已领取授权而客户没有接入，授权随客户领取窗口结束。

### Go 控制端

配置好发布制品后，控制台按控制机系统生成校验 SHA-256 并领取授权的一行命令。Linux amd64、
Windows amd64 和 macOS arm64 各使用一个原生二进制，无需安装 OpenSSH Client、Python 或 PowerShell
运行时来维持连接。Windows 下载命令可在 PowerShell 中运行。未部署对应制品时，Linux 和 Windows
继续使用下述脚本客户端。

```sh
# 操作端授权 JSON 只传给 claim，例如从私有文件读取。
tsuite-ctl claim < grant.json
tsuite-ctl status --resume 012345abcdef
tsuite-ctl exec --resume 012345abcdef --wait-timeout 5m --command 'hostname'
cat data.json | tsuite-ctl exec --resume 012345abcdef --command 'cat'
tsuite-ctl shell --resume 012345abcdef
tsuite-ctl close --resume 012345abcdef
```

仅有一份本地凭据时可以省略 `--resume`。等待进度写入 stderr，exec 的 stdout 及退出码来自远端；
等候超时保留已有凭据。已接入会话须先由客户端确认清理已调度，自关只撤销证书绑定的会话。
客户侧未确认时使用 Web 控制台检查状态，必要时提交带原因的强关。Edge 无法确认关闭结果时保留本地凭据。

会话创建者和管理员可以在详情中为尚未过期、支持便携操作端的会话重签 15 分钟内有效的一次性操作端授权。
仅替换旧的未领取授权。已签发证书沿用当前会话的信任和期限，旧设备在会话关闭前仍可访问。
重签不变更客户接入命令，也不会重启在线隧道。对领取失败，控制端显示错误码及诊断编号。

发布时在 `operator/ctl` 使用 `CGO_ENABLED=0 go build -trimpath` 构建下列目标，按固定文件名保存，
并以 `sha256sum tsuite-ctl-*` 生成同批制品的 `SHA256SUMS`。将制品和清单放入只有管理员可写的版本目录，
在控制台 `/etc/tsuite-connect-console/config.json` 中设置 `ctl_artifacts` 为该目录的绝对路径，再按运维手册
重启控制台。下载位于 `/connect/operator-ctl/<文件名>`，同路径下的 `SHA256SUMS` 提供核对。

| GOOS / GOARCH | 制品 |
| --- | --- |
| linux / amd64 | `tsuite-ctl-linux-amd64` |
| windows / amd64 | `tsuite-ctl-windows-amd64.exe` |
| darwin / arm64 | `tsuite-ctl-darwin-arm64` |

### 原生 Windows PowerShell / OpenSSH 支持机

在会话命令页将“支持机操作系统”选为 **Windows（原生 PowerShell / OpenSSH）**，在支持机执行生成的
PowerShell 命令。无需 WSL、Python、PuTTY、控制机登录权限或管理员权限。前置条件是 64 位
Windows PowerShell 5.1 或 PowerShell 7，以及 Windows 10 1809+、Windows 11 或 Windows Server 2019+。
OpenSSH Client 必须提供同目录下的 `ssh.exe` 和 `ssh-keygen.exe`；未安装时先通过 Windows 可选功能
安装客户端。不需要在支持机安装 OpenSSH Server。Server 2016 仍可作为客户机，不纳入原生支持机范围。

Windows AI 首次执行网页命令时，在末尾追加 `-Command 'hostname'`，避免进入交互终端。
授权领取后，工具输出本机再次连接命令，例如：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\TSuiteConnect\portable\SESSION_ID\connect.ps1" -Mode Resume -Command 'hostname'
# Linux 客户机命令由远端 Shell 执行；Windows 客户机命令自动编码给 PowerShell。
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\TSuiteConnect\portable\SESSION_ID\connect.ps1" -Mode Resume -Command 'Get-Service sshd'
# 人工交互时省略 -Command，需实际 Windows 控制台（非 ISE / 重定向终端）。
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\TSuiteConnect\portable\SESSION_ID\connect.ps1" -Mode Resume
```

AI 应使用独立 PowerShell 进程执行再次连接命令，按进程退出码判断成功；标准输出与错误输出分别返回，
输入和输出按字节转发。首次下载脚本在当前 PowerShell 中运行时也设置 `$LASTEXITCODE`。
交互连接使用 Windows ConPTY，转发真实输入、Ctrl+C 和窗口尺寸。输入及发起命令会触发活动上报；
输出、任务持续运行、SSH keepalive 和后台状态查询均不延长租约。

公开 `/connect/operator-client.ps1` 只提供通用 PowerShell 与 C# 终端程序，不包含会话凭据。客户端用
HTTPS POST 领取既有会话专属证书，拒绝重定向，并保持 Edge 与客户 Host Key 的严格固定。每会话目录
仅当前 Windows 用户可访问；私钥不出本机，领取凭据不写入文件或子进程参数。Windows 的支持命令同样
会进入 PowerShell 历史，不得分享。领取失败且无法恢复证书时，关闭旧会话后新建，不重用授权。
本机路径拒绝 reparse point 和 `%`、`!` 等可被代理命令 Shell 展开的字符。

后台清理每 30 秒查询状态，并持久保存确认过的最新期限。关闭、撤销或最后确认期限到期时删除本机会话
目录；网络故障不制造新期限。休眠或清理进程被终止会延迟本机删除，服务端租约与撤销仍生效。

兼容影响：新增公开下载地址与命令页 `operator_platform`，缺省 `linux`；原客户 `platform`、领取接口、
CA/会话结构及 Linux 接入命令保持兼容。部署时更新控制机 console 和两个 Windows operator 文件并重启
console 服务；安装器已包含这些文件。不需要为本次客户端扩展修改 Edge/客户的既有 portable 协议。
授权领取前可自由切换支持端命令；领取后若更换支持机或密钥，必须新建会话，不能再次领取同一授权。

验证：`python3 -m unittest discover -s tests -p 'test_*.py'` 验证网页与既有授权；
`powershell.exe -NoProfile -File tests/test_windows_operator.ps1` 在隔离目录验证原生权限、
真实 keygen、带空格路径、SSH 配置、命令编码、二进制转发、退出码、超时和清理。
Windows CI 已纳入此测试。Linux 上 pwsh 可验证语法、配置和命令转发，但不能代替真实 Windows 上的
ConPTY、证书经 Edge 登录、持续输入续期与关闭清理验收；发布前仍需完成这些系统集成验证。
2026-10-09 的完整 Windows CI 已通过，包括原生字节流、带 UTF-8 BOM 的宿主环境、管理员运行时
凭据所有权、租约清理及两套 OpenSSH 认证测试；100 项 Python 测试与真实 SSH 集成验证也已通过。
代码版本、部署备份、结果及验证边界见[本次修复验证记录](docs/validation/connect-session-review-fixes-20261009.md)。
具备 sudo 的 Linux 测试机还可运行 `python3 tests/verify_portable_ssh.py --operator-pwsh
<pwsh路径>`，用两个隔离 sshd 验证 PowerShell/C# 构造的证书连接、Edge 代理与主机密钥拒绝。

兼容影响：create 结果新增 `operator_claim_token`（只在创建返回），会话及 enrollment 增加
`portable_operator`；原 ID、原有命令和字段保持兼容。公司旧 CLI 创建的会话默认不启用 CA。
已接入会话不补发支持授权、不改客户信任；升级后新建会话才启用此功能。需要同步更新 Edge
manager/bridge/受限 Shell、Linux/Windows bootstrap/续期程序、控制机 broker/页面及精确 sudoers
中的 `claim` 与 `set-platform` 动作。`set-platform` 只允许尚未接入的会话更新被控机系统并重写
客户脚本；页面不能读取私钥或直接执行 ssh/run。

创建流程直接使用 `platform=linux` 并一次返回两端命令，不再创建 `pending` 中间态；CLI、bridge 与 broker
均在创建资源前拒绝新的 `pending` 请求。旧版已持久化的 `pending` 会话仍可通过 `set-platform` 选定系统，
无需迁移或修改已接入会话。更新须同步控制机 console/broker/Linux 支持端下载文件和 Edge manager/bridge；
已下载到支持端的旧程序不会被远程覆盖，下次新建会话获取修复版本。

验证范围：网页两条命令、先后执行顺序、错误/过期/重复及并发领取、跨会话隔离、Edge Shell
拒绝、原生到期、租约同步及普通关闭。真实 OpenSSH 验证命令：

```bash
python3 tests/verify_portable_ssh.py
```

该检查用本机临时目录和两个仅监听回环的独立 sshd，需免密 sudo，不修改系统 SSH 配置或账号。
Windows 专属 CA 信任和双授权记录续期还需在可丢弃 Windows Server 上完成真实验证。

## 安装公司端 CLI

```bash
cd operator
sudo ./install.sh
tsuite-connect configure --bastion company-bastion
```

`company-bastion` 建议配置在公司电脑的 `~/.ssh/config` 中，并固定堡垒机 Host Key。公司端
生成的会话私钥只保存在 `~/.config/tsuite-connect/sessions/`，关闭会话时删除。

## 日常流程

公司运维创建会话：

```bash
tsuite-connect create customer-code --purpose "升级 SRM"
```

命令输出一条 `curl ... | sudo bash` 客户执行语句（Windows 为管理员 PowerShell 命令），无需另输会话码。
URL 使用 256-bit 随机标识，下载文件禁止缓存，并在登记、关闭或最迟 15 分钟到期时回收。
脚本内的 enrollment key 仅限本次会话的强制登记命令，并固定堡垒机 Host Key。登记后不能换绑
客户 Host Key；原 nonce 与 Host Key 可在领取期限内幂等重取响应，不能用下载脚本开启第二个会话。
新会话的 `token` 创建结果字段暂为旧调用方保留，但不再用于认证或向客户展示。

如果客户机仍保留上一次会话的本地配置，bootstrap 会使用本次新会话的专用登记密钥向堡垒机核对旧
会话状态。只有旧会话在堡垒机上已经是 `closed` 或 `expired` 时，才会自动运行旧客户端的本机
清理并继续建立新会话；`issued`、`enrolled` 或 `revoking` 会话一律拒绝覆盖。核对动作不会消费
新会话，因此本机清理失败后仍可在领取有效期内重试。活动会话冲突会显示旧连接 ID 和客户环境名称，
可在 Connect 的“远程会话”中搜索并关闭，避免无法定位旧连接。旧会话状态不存在或本机配置不完整时，
系统也不会猜测性删除 root 运维凭据，需先人工核查。

客户完成 enrollment 后，公司端可执行：

```bash
tsuite-connect status SESSION_ID
tsuite-connect ssh SESSION_ID
tsuite-connect run SESSION_ID -- sudo tsuite-deploy
```

完成工作后立即关闭，不必等待自动过期：

```bash
tsuite-connect close SESSION_ID --closed-by alice
```

关闭命令只有在客户机确认清理任务已经调度后，才撤销堡垒机通道并删除公司本地 key；当前 SSH
连接随后中断属于预期行为。客户不可达时可用 `--force` 只撤销堡垒机端，但命令会明确警告客户
残留尚未确认，双方的原生 key 过期时间和 timer/GC 仍会兜底。强制关闭必须同时提供原因，例如：

```bash
tsuite-connect close SESSION_ID --force --closed-by alice \
  --reason "客户服务器已离线；工单记录了待到期回收的本地残留"
```

堡垒机会持久记录关闭人、正常/强制/到期关闭方式和关闭原因。堡垒机可用
`sudo tsuite-support-session list` 核对是否仍有活动会话。

## 活动续期与兼容

新会话使用 `schema_version=2`，增加 `auth_mode=enrollment-key`、`idle_timeout_seconds`、
`last_activity_at` 和客户专用 `lease_private_key`。续期私钥不会出现在 show/list、页面或运维凭据中。
`expires_at` 表示当前确认的截止时间：未接入时是领取期限，登记后是闲置期限，默认为六小时。
`--session-ttl` 配置闲置窗口（300–28800 秒），不是会话总时长；`--token-ttl` 保留参数名，配置领取期限。

六小时默认值为 21600 秒，适用于新安装及配置中未指定 `session_ttl_seconds` 的堡垒机。
已有安装若显式配置为 7200 秒，需将堡垒机配置中的该项调整为 21600 后，新建会话才使用六小时。
已有会话保留创建时保存的闲置窗口；领取期限与控制台网页登录期限不受此默认值变更影响。

管理员可在“系统设置”中调整全局默认闲置时长（5–480 分钟），保存后仅影响后续新建会话，
无需重启。普通操作员不能读写设置；并发保存时旧页面会提示重新加载。修改请求记录在堡垒机
状态目录的 `policy-audit.jsonl`，实际生效值以当前设置为准。
此页面功能需同步部署控制台、broker、Edge bridge/manager、前端产物及精确动作授权，详见
[控制台规格](docs/console/控制台-规格契约.md#ssh-全局闲置设置)。现有服务已部署此功能，见
[v0.4.2 上线记录](docs/validation/connect-idle-policy-v0.4.2-20261111.md)。

- 客户监控每 15 秒通过独立、绑定会话的 SSH key 请求租约。只有新的实际输入才把期限延长至当前时间加闲置窗口。
- CLI/broker 只上报终端/标准输入字节；发起一次 `run` 命令也算一次输入。输入会合并上报，正常网络下截止时间有约 30 秒内的采样延迟。
- 输出、错误输出、任务仍在运行、隧道保活、重连、页面刷新、show/list、停在提示符均不续期。
- 输入标记有效期最多 45 秒，同一标记只处理一次；运维端断开后不会依靠残留标记永久续期。
- 长任务若在最后一次输入之后持续超过闲置窗口，仍会到期，即使它一直输出日志。需要提前为此类任务配置更长的闲置窗口，或在期限内继续实际输入。
- 关闭、过期与续期共享互斥锁，关闭后不可复活。网络故障时不自行延长，按最后确认的截止时间清理。
- 堡垒机隧道与续期 key、Linux 运维 key、Windows 会话 key 随租约同步，旧 Windows 临时账号期限也同步更新。客户定时清理读取最新期限，后台任务不再有固定两小时/九小时运行限制。

升级需同步安装堡垒机管理器与受限 sudo 配置、Linux/Windows 客户脚本、控制机 broker/页面和公司 CLI，
新增的 `linux-client.py`、`tsuite_connect_activity.py` 必须随安装器一起交付。已接入的旧会话仍按原固定期限关闭，
不会远程改写旧客户资源；需要动态续期时关闭后重新创建。旧 `schema_version=1` 的状态与 Linux 码验证路径保留。
不能只覆盖 manager 文件而遗漏 sudoers：登记/续期 forced-command 需要受限 root 入口更新原生密钥期限。

验收场景：免码接入及防换绑、领取期限长于闲置窗口、活动跨越旧截止时间、长任务/持续输出无输入不续期、
闲置提示符回收、仅保活不续期、网络断开后的截止清理、关闭与续期竞争、过期不复活、重启清理、旧会话兼容。

## 首次客户实测顺序

首次接入客户生产环境时，先只读检查时间、系统、Docker、Compose、站点 volume、部署状态与
PostgreSQL 版本。确认备份能够由与服务端同主版本的 `pg_dump` 完成后，再执行升级。删除旧
Compose 容器和旧 volume 必须放在新部署健康检查、站点登录与后台任务验证之后。

## Windows 接入

创建会话后，在“客户执行命令”标题旁点击 **Windows** 按钮，再将更新后的命令发给客户。
客户机上以管理员身份打开 **64 位 Windows PowerShell
5.1**，执行页面的一次性命令，无需另输会话码。公司 CLI 同样支持：

```bash
tsuite-connect create zj-mes --platform windows --purpose "Windows Server 维护"
```

支持范围：Windows Server 2016、2019、2022、2025，以及 Windows 10 build 1809 或更新版本和 Windows 11。
更早的 Windows Server、较早的 Windows 10、域控制器和 32 位 PowerShell 不支持。客户机需要可用的
LocalAccounts、ScheduledTasks 模块及出站 HTTPS/堡垒机 SSH 访问。

- 支持的 64 位 Windows 先复用受信任位置中成套的现有 OpenSSH。缺少组件时，优先使用 Edge HTTPS
  下发的固定 Win64 ZIP。客户机校验 SHA-256，再将文件发布到受限运行时目录，保留现有系统服务和防火墙。
- 只有没有配置固定 ZIP 时，支持 Features on Demand 的系统才尝试 Windows Update/WSUS。配置不完整、
  下载失败或摘要不匹配时会直接报错。Server 2016 需要现有安装或固定 ZIP。
- 兼容运行时中的厂商二进制对本地用户仅授予读取和执行权限，以便 Server 2016 的受限预认证子进程加载；
  只有 SYSTEM 和 Administrators 可以修改。会话密钥、配置、状态和日志仍仅允许 SYSTEM 和 Administrators 访问。
- 当前固定 ZIP 使用 Win32-OpenSSH `9.8.3.0p2-Preview`。它只用于本项目隔离的回环
  `sshd`，上线前仍必须完成 Server 2016 真实端到端验证；更新版本也必须先验证并更新哈希。

脚本始终使用同一目录中的 `ssh.exe`、`sshd.exe`、`ssh-keygen.exe` 和 `sftp-server.exe`，不依赖 PATH，
也不会启动、修改或重配客户已有的系统 `sshd` 服务。系统安装 OpenSSH Server 时新建的 TCP/22 防火墙
规则会立即禁用；安装前已存在的规则保持不变。
接入前检查本机 SSH 登录与系统时钟。

Windows 会话的行为与边界：

- 从 v0.4.0 起，新 Windows 接入复用实际执行管理员 PowerShell 的账户；若以其他管理员身份运行，则使用提升后的身份。支持本地和 AD 管理员，不读取密码，不修改密码、组、启用状态或账户期限，不创建临时账户。SYSTEM、服务、Entra ID 和 `tsuite-ops-*` 临时身份明确拒绝。
- 本地登录使用本地用户名；AD 登录使用系统解析并验证 SID 的 UPN，服务器规则使用规范域账户名。登录名必须可由 Linux/Windows OpenSSH 安全传递；不支持的名字在创建会话资源前报错。账户更名或 SID 换绑会关闭本会话。复用账户的操作以该账户记录，需结合独立会话 ID、密钥和工单区分支持会话。
- 每会话目录为 `%ProgramData%\TSuiteSupport\<完整会话ID>`，仅 SYSTEM 和 Administrators 可访问。
  会话登记私钥只写入临时受限目录，结束引导时删除；登记私钥不进入命令参数，独立续期私钥仅保存在本机受限目录。
- SYSTEM 计划任务运行独立 `sshd -D`，只监听 `127.0.0.1` 上的临时端口，只允许绑定的现有账号及本会话独立公钥。
  反向隧道指向该端口。不会修改现有 `sshd_config`、管理员共享公钥文件或默认 Shell；本次自动安装
  OpenSSH 新建的 TCP/22 入站防火墙规则会被立即禁用，既有规则不会被改写。
  会话使用独立 Host Key，并通过原有登记协议固定到运维端。
- 建立反向隧道前，客户机在 `127.0.0.1` 上分别完成普通公钥和短期证书登录自检。自检密钥立即删除；
  失败时不会建立隧道，并保存 VERBOSE 级别启动诊断，避免把本机认证失败误判为 edge/FRP 故障。
- Sshd/Tunnel 任务在启动后和机器重启后运行，连接失败每 5 秒重试，过期后不重连。
  Cleanup 任务从初始期限起每分钟复查最新到期时间，并在重启时补做过期清理。新会话只设置本会话公钥的原生期限，不设置现有账户期限。
- 新会话的独立监听及 SSH 子进程进入 Windows Job。正常关闭、到期或任务被停止时，只终止本会话进程树、移除密钥/任务/目录；原账户、用户配置、桌面、业务程序和同一账户下其他会话保持运行。经 SCM 等方式专门安装的业务服务不属于 SSH 子进程清理范围。
- 普通关闭先请求 Windows SYSTEM 清理任务，收到确认后再撤销堡垒机。旧版已创建临时账户的会话继续原清理方式：禁用账号、停止任务、
  终止该账号的进程、删除临时用户及配置。进程归属通过原生进程信息检查，不再逐个 PID 调用 WMI。
  确认该账号无进程后，清理其残留用户注册表挂载，再删除精确 SID 对应的用户配置。
  配置清理受文件锁等因素阻碍时，将会话 ID、SID、次数和下次尝试时间原子保存到私有目录的
  `cleanup-retry.json`，按 5、10、20、40、60 分钟退避，之后最多每小时重试一次。
  每分钟任务仍检查登录撤销和停止会话通道；退避不延长租约、不恢复账号或 SSH 信任。
  账号、会话目录和 Cleanup 任务在用户配置删除成功后回收，失败时保留禁用账号及恢复状态。
  私有重试状态同时保留失败原因。若用户注册表仍由系统占用，不强制卸载；挂载释放后
  （例如 Windows 重启完成），下次任务检查会立即重试，无需等待原退避期限。
  强制关闭仍只代表堡垒机撤销；离线客户将在启动后清理。
- 不覆盖已有会话目录或计划任务，不把旧临时账户会话转成复用模式。安装失败会尝试回滚；已登记但安装失败的会话需关闭后重新创建。
  不同完整会话 ID 的资源独立；不要通过复制旧目录复用会话。

交互 SSH 沿用客户现有默认 Shell；CLI/broker 的 `run` 在 Windows 上通过 PowerShell 编码执行，
参数作为字面值传递（包含空格、引号、中文时同样有效）。需要管道等 Shell 语法时显式使用
`powershell.exe -Command '...'`，例如：

```bash
tsuite-connect run SESSION_ID -- powershell.exe -NoProfile -Command 'Get-Service sshd'
```

本机手工关闭（管理员 PowerShell，替换 SESSION_ID）：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:ProgramData\TSuiteSupport\SESSION_ID\client.ps1" -Mode Close -SessionId SESSION_ID
```

### 升级兼容与验证

v0.4.0 增加可选 `customer_ssh_user`：经客户 enrollment 固定到完整会话，CLI、broker、Linux/Windows 支持端据此选择登录账户。未带字段的旧会话继续原临时用户名。客户私有状态新增 `account_mode=existing` 和 SID；无模式字段按旧 `temporary` 清理，未知模式拒绝。先更新 Edge 管理器和全部支持端/broker，再启用新 Windows bootstrap。已下载到支持机的旧程序不远程覆盖；新会话需领取新客户端。现有 Windows 会话不转换身份，升级无需重启 Windows。

设计和验证边界见[规格契约](docs/windows/Windows账户复用-规格契约.md)、[BDD 场景](docs/windows/Windows账户复用-BDD场景.md)和[测试映射](docs/windows/Windows账户复用-测试映射.md)。

会话协议增加 `platform`（`linux` / `windows`），缺省为 Linux，旧会话无需迁移。原有 JSON 字段、
回环端口和 Linux 命令保持兼容。需一起更新堡垒机管理器/bridge、控制机 broker/页面及使用中的公司 CLI；
堡垒机安装器会将 `bootstrap.ps1` 和 `windows-client.ps1` 安装到 Linux bootstrap 的同目录。
更新程序不等于已部署，正在运行的支持页面只有更新服务端后才会出现 Windows 选项。

验证命令：

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
pwsh -NoProfile -File tests/test_windows_client.ps1
pwsh -NoProfile -File tests/test_windows_cleanup.ps1
pwsh -NoProfile -File tests/test_windows_identity.ps1
pwsh -NoProfile -File tests/test_windows_lease.ps1
```

生命周期单元测试使用隔离替身验证任务和清理行为，不创建真实账号或服务。Windows CI 的 `test_windows_existing_auth.ps1` 在可丢弃 runner 上复用现有管理员，用两套 OpenSSH 验证公钥/证书登录、续期、两个会话隔离、异常停止和账户属性保留；测试任务与进程均在 finally 回收。域身份只覆盖替身，真实 AD 接入仍需现场验证。正式使用前还需在可丢弃的
Windows Server 2016、2019、2022、2025 和 Windows 10/11 上分别验证真实会话：领取、SSH 公钥与证书登录、
带空格/中文参数执行、网络恢复、普通关闭、
离线跨过期后重启清理，以及已有 SAP1 登录仍正常。Linux 上的语法/单元测试不能代替 Windows 系统集成验证。

Windows API 依据：[计划任务](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset)、
[本地账号](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.localaccounts/new-localuser)、
[Win32 OpenSSH SYSTEM 运行要求](https://github.com/PowerShell/Win32-OpenSSH/wiki/Troubleshooting-Steps)。

### Windows 启动错误诊断

临时监听未启动时，接入脚本会在回滚前输出计划任务状态及原始启动错误，并把诊断保存在
`%ProgramData%\TSuiteSupport\diagnostics\<会话ID>-startup.log`。诊断目录仅允许 SYSTEM 和
Administrators 访问；只收集任务状态及 SSH/任务启动错误，不复制会话配置、会话码或私钥。
本会话密钥和任务正常回滚，现有账户与用户配置保留；旧临时账号继续原回滚，诊断文件保留供管理员排查，排查完成后可删除。

```powershell
Get-Content "$env:ProgramData\TSuiteSupport\diagnostics\*-startup.log"
```

主机私钥由管理员交互进程生成时可能保留个人 SID，SYSTEM 后台 `sshd` 会以
`bad permissions` / `UNPROTECTED PRIVATE KEY FILE` 拒绝它。客户端在启动任务前为主机私钥、
隧道私钥、公钥授权文件和独立 sshd 配置重建文件 ACL：所有者为 Administrators，关闭继承，
仅保留 SYSTEM 与 Administrators 的完全控制。不会修改 SAP1 或系统原有 SSH 服务的文件。
原生权限回归测试：`powershell.exe -NoProfile -File tests/test_windows_permissions.ps1`
（管理员 Windows 终端；Linux 会明确跳过此项）。
