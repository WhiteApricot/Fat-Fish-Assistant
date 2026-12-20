# Ubuntu 单机前置准备

面向 Ubuntu 24.04 x86-64、systemd 用户服务和统一 cgroup v2。先核验源码来源及脚本内容，再从已验证且非服务用户可写的副本执行 [bootstrap.sh](bootstrap.sh)。使用可信管理员环境，避免从服务用户可修改的安装目录以 root 运行脚本。

```bash
sudo bash Linux/bootstrap.sh
```

此步骤仅准备系统前置项。不会拉取业务仓库、绑定账号、启动核心、开放端口、调整 AppArmor 或重启运行中的服务。已有主机再次执行时会检查安装状态。按需安装缺少的 Debian 软件包，已有应用版本不主动升级或降级。创建普通用户 fatfish，使用专用主目录 `/var/lib/fat-fish-assistant`、源码与运行目录 `/opt/fat-fish-assistant` 和缓存目录 `/var/cache/fat-fish-assistant`。权限或路径与预期不符时退出，避免接管已有目录。

## 运行库

- SQLite 采用[官方 3.54.1 amalgamation](https://www.sqlite.org/releaselog/3_54_1.html) 中的 sqlite3.c，按源码文件的 SHA3-256 验证。普通服务用户在独立路径编译，服务通过 LD_LIBRARY_PATH 加载，不更换系统 SQLite。已有专用共享库只检查实际加载版本和 FTS5 功能，低于 3.51.3 时退出。升级应另行安排维护窗口。
- 缺少 Node 环境时，从[Node 22.24.0 官方发行目录](https://nodejs.org/dist/v22.24.0/SHASUMS256.txt)下载固定 Linux x64 压缩包，核验 SHA-256 后安装到 `/opt/node-v22.24.0-linux-x64`，在 `/usr/local/bin` 建立 node 和 npm 链接。现有 Node 22 或 24 和 npm 可直接检查复用。若只有系统路径下的 Node，先由管理员核对版本与所有权并明确配置 `/usr/local/bin/node` 和 `/usr/local/bin/npm`，避免遮蔽原版或引发降级。生产环境应由管理员控制二进制和 npm 程序目录的写权限。
- 为 fatfish 开启 linger，按 UID 检查用户管理器的 CPU、内存和进程数控制器委托。已有同名配置文件保持不变。正在运行的管理器缺少委托时，脚本报告失败。先保存任务并在维护窗口由管理员检查用户服务配置，不会自动中断现有服务。

## 继续构建

按[部署说明](README.md)将固定版本的源码交给服务用户。首次执行安装脚本时会调用 [build-release.sh](build-release.sh) 准备核心依赖和实例。已存在实例时，如需制作另一份候选版本，以 fatfish 身份在源码根目录单独执行以下命令。新版本使用独立发行目录，脚本不会切换现有实例指针。

```bash
FFA_REUSE_RELEASE=/opt/fat-fish-assistant/current \
  bash Linux/build-release.sh /opt/fat-fish-assistant/releases/candidate --offline
```

仅复用可信来源且清单验证通过的发行物。离线构建要求本机缓存包含未复用的固定源码、原生依赖和构建工具。若暂未准备缓存，去掉 `--offline` 后按清单下载。实例数据迁移和离线媒体采样另见[合成迁移](TRANSFER.md)及[媒体检查](MEDIA.md)。
