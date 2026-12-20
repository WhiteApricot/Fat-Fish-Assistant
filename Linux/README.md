# Linux 单机部署

用于 Ubuntu 24.04 x86_64 的独立服务账户部署。主机须支持 systemd 254 以上、统一 cgroup v2 和用户级服务。使用 CPython 3.12、venv 组件和 SQLite 3.51.3 以上，SQLite 只作用于本项目。在管理端使用 Node.js 22 或 24。服务默认仅供本机及 SSH 隧道使用。

可参考[系统前置准备](BOOTSTRAP.md)、[离线媒体检查](MEDIA.md)和[合成冷备迁移](TRANSFER.md)。

## 主机准备

由主机管理员建立普通服务账户 `fatfish`，账户主目录为 `/var/lib/fat-fish-assistant`，服务账户需要可写的主目录、`/opt/fat-fish-assistant` 和 `/var/cache/fat-fish-assistant`。实例和缓存只允许服务账户访问。启用用户总线及 `loginctl enable-linger fatfish`，并确保用户管理器获得 CPU、内存和进程数委托。可给 `user@<服务用户的数字 UID>.service` 设置以下 drop-in。

```ini
[Service]
Delegate=cpu memory pids
```

首次配置后重载 systemd 并在无运行任务时启动或重启对应用户管理器。把固定版本源码放到 `/opt/fat-fish-assistant/source`，不要把用户数据放到源码内。确保 `/usr/local/bin/node` 指向受信任的 Node 程序。若系统 SQLite 不满足版本要求，将专用库 `libsqlite3.so.0` 放入 `/opt/fat-fish-assistant/runtime/sqlite/lib`。勿替换系统库。

以下命令均以 `fatfish` 账户运行。使用 sudo 切换用户时请保留该服务账户自己的 HOME，例如 `sudo -u fatfish -H bash`。脚本自动设置该账户的用户总线地址。

```bash
cd /opt/fat-fish-assistant/source
npm ci --prefix panel --ignore-scripts --no-audit --no-fund
bash Linux/install.sh first
bash Linux/ffa.sh diagnose
bash Linux/ffa.sh panel-start
bash Linux/ffa.sh start
bash Linux/ffa.sh status
```

安装脚本在 `runtime/venv` 创建受管 Python，在 `releases/first` 构建发行物，以 `current` 符号链接标记选中版本。`/var/lib/fat-fish-assistant/instance/instance.json` 是实际发行指针。已有实例只能用相同版本名重新登记，重装服务前请先停机。离线部署需预先准备锁定的 npm 缓存和项目缓存，分别为 npm 增加 `--offline`、给安装脚本的版本名后追加 `--offline`。缓存缺失时会中止。额外的核心环境变量可放在 `/var/lib/fat-fish-assistant/runtime.env`（服务账户主目录下），文件模式设为 0600。

## 管理与日常使用

- 本机面板默认地址为 http://127.0.0.1:6210/ ，实际端口读取实例配置。使用 SSH 访问控制台时请按[SSH 转发指南](../docs/PANEL_ACCESS.md)同时转发三个回环地址。可在本机面板「连接与安全」配置并启用 HTTPS 公网入口。使用自动签发前，先单独[安装证书服务并验证续期](../docs/PANEL_ACCESS.md#linux-自动签发与续期)。
- 以授权账户私下读取 `/var/lib/fat-fish-assistant/panel.env` 中 `FFA_PANEL_PASSWORD` 的值。请勿在日志、工单或仓库中保存口令。换密后执行 `bash Linux/ffa.sh panel-restart`。面板的宿主配置保存在实例的 `private/panel.json`。
- 核心、面板独立运行。`bash Linux/ffa.sh stop` 停止核心及已登记的 LLBot，`restart` 重启两者。`panel-stop`、`panel-start` 和 `panel-restart` 只操作面板。`enable` 或 `disable` 分别启用或取消受管服务的开机自启，不改变当前运行状态。首装不自动启动。
- `status` 显示 systemd 状态、当前用量和运行标记。服务进程启动与聊天平台就绪分开核对。`diagnose` 进一步核对发行校验、SQLite、运行路径和磁盘空间。必要时用 `journalctl --user -u fat-fish-core.service -n 80` 检查本地日志，避免外传私人内容。
- 无账号启动时可管理服务、查看资源、审核插件和执行维护。按[平台指南](../docs/DUAL_PLATFORM.md)配置并核验主人身份后才开放个人设置。更换运行中平台须点击「重启所选」。Linux 不调用 Windows 桌面控制台。需要额外登录或运行环境的第三方平台、模型、插件和外部工具须分别验证。

## 停机维护

先执行 `bash Linux/ffa.sh panel-stop` 与 `bash Linux/ffa.sh stop`，用 `status` 确认均为 inactive，核心没有异常停机或升级日志。以下命令按需执行。

```bash
bash Linux/ffa.sh backup
bash Linux/ffa.sh restore 快照名
bash Linux/build-release.sh /opt/fat-fish-assistant/releases/next --offline
bash Linux/ffa.sh upgrade next
bash Linux/ffa.sh rollback
bash Linux/ffa.sh recover-upgrade
```

- `backup` 在 `/var/lib/fat-fish-assistant/backups` 保存私有冷备份，自动在临时目录试恢复。`restore` 使用对应版本恢复至 `restored/<快照名>` 供检查，不激活、不覆盖。保留原发行物、运行环境、面板口令、服务配置与恢复点。恢复目录包含敏感数据，请按原实例保护，不可与原实例同时上线。
- `upgrade` 与 `rollback` 仅切换同一运行环境内的已封存发行物，切换前自动备份并试恢复。不会切换源码、依赖环境或还原聊天数据库。若变更涉及数据库、依赖或市场授权兼容性，先在隔离路径完成专项验证。`recover-upgrade` 处理未完成的升级日志并对齐 `current`。完成后再次运行 `diagnose` 并按需启动。
- 面板的「运维与恢复」使用独立的私有恢复点，支持核心停机后验证备份与切换预登记版本，参见[运维说明](../docs/OPERATIONS.md)。面板备份与命令行备份使用不同的编号和存储路径。

## 部署顺序和单实例约束

先阅读[系统前置](BOOTSTRAP.md)，再按本页安装。可选的[本地向量模型、DeepSeek Harness、QQ 独立协议和 HTTPS](OPTIONAL.md)、[媒体处理](MEDIA.md)、[跨平台迁移演练](TRANSFER.md)分别验收。日常仅支持一个活动实例。切换主机前先停止旧核心及其自启动，核对无活跃平台连接与待发任务，再在新端启用平台。实例锁只覆盖本机，不能防止另一主机同时上线。

服务运行中可用以下命令核对资源及恢复证据。无主人身份时，个人设置不可写。平台连接、核心运行、记忆就绪和服务托管须逐项核实。

```bash
source Linux/common.sh
system show "$core" "$panel" -p ActiveState -p MemoryCurrent -p MemoryPeak -p NRestarts
journalctl --user -u "$core" -n 30 --no-pager
```
