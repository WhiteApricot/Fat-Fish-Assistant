# Linux Core 安装与服务

需要独立管理面板时，请使用 [Linux 用户服务部署指南](../../Linux/README.md)。下文为仅部署核心的底层命令与系统服务示例。不要让两个单元同时管理同一个实例。

## 检查运行环境

以 Ubuntu 24.04 为例，安装器检查 x86_64 Linux、CPython 3.12、glibc 2.39 及以上版本，以及 Python 实际加载的 SQLite 3.51.3 及以上版本。准备 venv 组件。使用服务账户在安装和启动环境中分别核对版本。

```sh
python3.12 -c 'import sqlite3; print(sqlite3.sqlite_version)'
```

系统 Python 链接的 SQLite 可能较旧。可准备独立解释器或只为该服务配置共享库。参见 [SQLite WAL 修复说明](https://www.sqlite.org/wal.html#the_wal_reset_bug)和[持久性策略](SQLITE_CLAIM_PERFORMANCE.md)。[Linux 原生包清单](../../manifests/linux-core-x86_64.json)列出平台差异。

## 创建实例

假设固定版本的源码根目录是 `/opt/ffa/source`，在该目录中运行。先为服务账户准备可写的父目录。实例目录必须尚未创建，四个目标路径均放在源码目录外，彼此不能相同或嵌套。

```sh
python3.12 -m fat_fish_management.linux_install \
  --instance /var/lib/ffa/instance \
  --release /var/lib/ffa/releases/initial \
  --venv /opt/ffa/venv \
  --cache /var/cache/ffa
```

离线安装增加 `--offline`，缓存须包含清单中对应的固定产物。可通过 `--reuse-release` 指定已封存发行物以复用经校验的上游文件。升级时先在独立路径准备候选版本，保留原有发行物作为回退入口。安装命令在已有实例目录处退出，以保护现有配置和数据。

## 配置 systemd

示例需要 systemd 254+ 和统一 cgroup v2。按 [systemd 示例](../../examples/config/ffa.service)配置服务，确保 `PYTHONPATH` 指向包含 `fat_fish_management` 的源码目录。虚拟环境沿用示例中的 `/opt/ffa/venv`，与源码目录平级。

示例中 Core 与 AstrBot 驻留，DeepSeek Harness、Node 及媒体工具按任务启动，使用委托子组限制工具资源。Node、DeepSeek Harness 以及 LivingMemory 使用的模型提供商及凭据仍需按对应配置启用。服务启动会在实例锁内检查迁出、升级和发布状态。上一次异常退出留下标记时，只有确认旧进程已退出且本地数据完整，才会归档标记并恢复启动。

部署 OneBot 适配器或飞书前，应核对本机监听和凭据的权限。Linux 使用受管 FFmpeg 可执行文件 `bin/ffmpeg`。管理页初始密码在 Linux 实例私有目录以服务账户专用的 0600 文件保存，日志只显示脱敏提示。管理页默认仅监听本机。

[开发与验证流程](DEVELOPMENT.md)。
