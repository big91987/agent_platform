# 本机独立平台服务（macOS）

将平台二进制及启动器安装到新的私有目录，由当前用户的 launchd 运行；仅监听 loopback。已有服务、数据库和原生会话不复用。GitHub 自托管 Runner 必须在同一台机器运行，Issue 入口使用本机 URL；托管 Runner 不能直接访问此地址。

先构建指定开发分支版本，再执行：

```sh
python3 deploy/local/install.py --root /absolute/private/instance --binary /absolute/agent-platform --port 8797 --claude /opt/homebrew/bin/claude --claude-config-home /absolute/.claude --activate
```

`credentials.json` 为0600服务端环境变量映射，默认空；如需 GitHub 发布或审查模型凭据，由操作者写入该文件，不能进入图、Issue、仓库或日志。CC 的供应商连接从 `--claude-config-home` 中按执行器白名单读取；项目和角色权限由平台配置。

新装会拒绝占用端口、现存实例和同名 LaunchAgent。升级前在对应实例运行页确认没有在途任务，并暂停该入口的新投递。使用原实例目录和端口，指定已核对的新构建：

```sh
python3 deploy/local/install.py --upgrade --root /absolute/private/instance --binary /absolute/new/agent-platform --port 8797 --activate --confirm-idle
```

升级保留启动参数、LaunchAgent、数据和凭据。对于已加载的服务，安装器替换文件后通过 `launchctl kickstart -k` 重启已注册的任务。若已安装二进制与实例记录的摘要不符，升级会停止。旧二进制和旧版本记录保存在实例的 `previous-builds/<sha256>/` 中。二进制和策略都相同时，重复升级不重启实例。安装或升级后核对 `/api/health` 与二进制版本、实际原生会话及角色交接后才恢复产品任务投递。

若已有交付记录证实当前二进制属于该实例，而旧清单仍记载先前版本，核对当前源码版本及 SHA-256 后，显式传入 `--expect-installed-sha256 <已核验的 SHA-256>`。摘要不一致时停止。原二进制与清单仍走备份和回滚流程。

如需关闭实例上的 Agent 回合和节点持续推进时间限制，在新装或空闲升级时指定 `--agent-timeouts disabled`。服务按此策略执行新旧 Run，原节点配置与历史回执仍可查看。人工停止仍有效。省略参数时保持实例当前策略，`--agent-timeouts enabled` 恢复使用节点已配置的时间限制。策略变更的备份目录同时包含原配置摘要。

服务标识 `com.agent-platform.local.<port>`。停止使用 `launchctl bootout gui/<uid>/com.agent-platform.local.<port>`；保留实例目录即可保留历史。启动用 `launchctl bootstrap gui/<uid> ~/Library/LaunchAgents/com.agent-platform.local.<port>.plist`。不要把服务目录或凭据提交到 Git。

## Claude Code 模型调用诊断

在实例私有的服务错误日志中，按会话 ID 和用户消息 ID 查询 `claude_turn_diagnostics`、`claude_api_retry` 或 `claude_api_error`。回合摘要记录供应商配置的主机名、是否存在代理环境配置、模型、结果、从提交到首条有效模型消息的时间、回合墙钟、原生报告的 API 耗时及观测到的重试事件数。首条模型消息耗时以平台发送输入为起点，包含原生执行器内部调用和重试。它不表示 HTTP 首字节耗时。原生未提供时省略相应字段，API 耗时为 0 时仅代表原生报告值。

重试和错误记录使用原生事件可见的次数、退避、HTTP 状态、连接错误代码或请求 ID。代理字段只表示执行器进程收到了代理配置。诊断日志只记录这些字段，不采集请求、响应正文、代理地址或凭据。若只收到连接错误而无 HTTP 响应，需结合出口或供应商同期日志进一步归因。
