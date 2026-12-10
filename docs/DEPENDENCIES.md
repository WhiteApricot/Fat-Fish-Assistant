# 外部依赖

| 组件 | 用途 | 版本和许可依据 |
| --- | --- | --- |
| Python | 独立管理及聊天环境 | 3.12.3，[解释器清单](../manifests/python-runtime.json) |
| AstrBot 与 Dashboard | 消息管线、模型和插件生命周期、本机管理页 | Dashboard 4.29.3，源码按提交固定，[源码清单](../manifests/sources.json)与[管理页清单](../manifests/dashboard.json) |
| 飞书 | AstrBot 内置原生适配器与固定 SDK 提供长连接 | [飞书接入](LARK.md) |
| SnowLuma / QQ | Windows QQ 兼容组件，使用官方发行包独立安装 | 官方 v2.4.2 Full，[Windows x64 发行锁](../manifests/snowluma/windows-x64.json) · [离线接入条件](SNOWLUMA_WINDOWS.md) |
| Continuous Message、Meme Manager、SelfReply 决策子集 | 连续消息插件、表情和主动参与判断。受管聊天的回复轮次由肥鱼助手调度 | [固定提交及许可证](../manifests/sources.json) |
| Mem0、Qdrant Local、FastEmbed、ONNX Runtime | 持久记忆、向量索引和 CPU BGE | [版本清单](../manifests/mem0-requirements.txt) · [启用与回滚](MEM0_OPERATIONS.md) |
| 语音组件 | DeepSeek ASR | [模型清单](../manifests/model-runtime-lock.json) |

模型服务需按实际配置提供凭据。分发条件、模型与素材声明见 [第三方声明](../THIRD_PARTY_NOTICES.md)。

肥鱼助手受管依赖使用 [固定清单](../manifests/index.json)。Windows 的 Microsoft VC++ 运行库用于 Python 原生依赖检查；Python、AstrBot、Dashboard、插件、FFmpeg 和可选本地模型按自身清单管理。

SnowLuma 仅从官方 GitHub 仓库或官方 Release 获取。任何获准的传输加速都必须保留官方原始资产并核对 SHA256。Windows Full 包自带 Node，QQ 客户端按官方指引准备。肥鱼助手发布物与缓存清理清单均不纳入 SnowLuma 原生组件。组件启停、设置、QQ 登录和数据管理通过官方 Launcher、WebUI 或已公开且明确支持的接口操作。禁止重打包、制作衍生发行包、修改原生组件、直接写入内部配置或数据库、注入进程和绕过官方流程。需要 GUI 时，由用户在官方界面完成。

## Windows 安装依赖范围

默认使用 Core 锁，144 个发行项，其中预览复用固定版本的 ReportLab、python-docx 与 lxml。完整 Chat 锁 160 项，保留给显式选择。双击安装默认跳过本地模型组件。Embedding 使用独立模型和引擎。构建期的 2 个工具只用于固定源码构建；应用只在确实缺少共享 VC++ 运行库时引导补齐。SnowLuma Full 自带 Node，QQ 客户端由腾讯官方提供。旧通信运行包、独立 Node 安装和额外 QQ 运行资产均不在肥鱼助手安装计划中。

PyPI 优先使用国内镜像匹配固定文件名，失败后回退官方 PyPI。同意使用的 GitHub 加速服务可设置 FFA_GITHUB_TRANSFER_BASE，地址需为 HTTPS。加速服务失败后回退固定官方 URL。SnowLuma 接入使用用户保存的原始官方 ZIP 或有效安装目录。本地 ZIP 校验大小与 SHA256。[Windows QQ 接入](SNOWLUMA_WINDOWS.md)

## Linux Core 安装与服务

支持 Ubuntu 24.04 x86_64、CPython 3.12、glibc 2.39 及以上版本。 安装和启动前均检查 CPython 实际加载的 SQLite，要求 3.51.3 或更新版本。Ubuntu 系统 Python 可能链接旧版 SQLite，应准备独立 CPython 或仅对此服务提供合规的共享库。使用 `python3.12 -c 'import sqlite3; print(sqlite3.sqlite_version)'` 核对，安装和服务需使用同一解释器及 SQLite 加载环境。[SQLite WAL 修复说明](https://www.sqlite.org/wal.html#the_wal_reset_bug)系统 Python 需要 venv 组件，服务示例需要 systemd 254+ 和统一 cgroup v2。Linux Core 使用与 Windows Core 一致的包版本，按 [Linux 原生包覆盖清单](../manifests/linux-core-x86_64.json)替换 wheel，省略 Windows 专用依赖。锁定的源包在虚拟环境外的独立构建环境中构建，安装与校验不读取系统的第三方 Python 包。

从固定肥鱼助手版本的源码目录，以服务账户运行以下命令。预先准备并授权各目标路径。发行物、实例、venv 和下载缓存须独立存放。

```sh
python3.12 -m fat_fish_management.linux_install \
  --instance /var/lib/ffa/instance \
  --release /var/lib/ffa/releases/n02 \
  --venv /opt/ffa/venv \
  --cache /var/cache/ffa
```

离线安装增加 `--offline`，缓存须包含清单中对应的固定产物。可通过 `--reuse-release` 指定已封存发行物以复用经校验的上游文件。升级时先在独立路径准备候选版本，保留原有发行物作为回退入口。安装命令在已有实例目录处退出，以保护现有配置和数据。

按 [systemd 示例](../examples/config/ffa-n02.service)配置服务。示例中 Core 与 AstrBot 驻留，DeepSeek Harness、Node 及媒体工具按任务启动，使用委托子组限制工具资源。Node、DeepSeek Harness 以及 Mem0/BGE 的独立部署和凭据仍需按对应配置启用。服务启动会在实例锁内检查迁出、升级和发布状态。上一次异常退出留下标记时，只有确认旧进程已退出且本地数据完整，才会归档标记并恢复启动。部署 OneBot 适配器或飞书前，应核对本机监听和凭据的权限。Linux 使用受管 FFmpeg 可执行文件 `bin/ffmpeg`。 管理页初始密码在 Linux 实例私有目录以服务账户专用的 0600 文件保存，日志只显示脱敏提示。管理页默认仅监听本机。

[开发与验证流程](developer/DEVELOPMENT.md)。
