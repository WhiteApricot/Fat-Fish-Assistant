# 开发与测试流程

1. 读取[路线图](../ROADMAP.md)与[文档规范](DOCUMENTATION_GUIDELINES.md)。确认当前 main 与任务范围，检查既有工作区修改。
2. 按 `manifests/` 和 `patches/` 核对锁定依赖与宿主行为。更新补丁时同时审查上游版本、依赖完整性、升级和恢复。接入真实平台使用隔离实例和本地私有配置。
3. 修改运行行为时同步更新对应开发者文档，涉及使用方式时更新用户指南。审查数据范围、权限、重试、错误与兼容。
4. GitHub CI 在 Windows 与 Ubuntu 上使用 Python 3.12 检查语法、发行归档及离线回归。涉及原生适配器的变更还应使用固定 AstrBot 环境运行对应定向回归，需要实机时另行记录。
5. 仅文档变更检查相对链接、描述真实性、私有数据和变更范围。验收结果统一放仓库外的本地报告。

离线回归使用安装清单中锁定的基础库、HTTP 客户端、图像处理和预览文档依赖。依赖列表以 CI 工作流为准。按终端设置 `PYTHONPATH=src`，运行 `python -m unittest discover -s tests -v`。[CI 工作流](../../.github/workflows/core-tests.yml) · [外部依赖](../DEPENDENCIES.md)

## 在本地复现 CI

从仓库根目录执行。使用 Python 3.12、Node.js 22，按 [Core 工作流](../../.github/workflows/core-tests.yml)中的安装步骤从 `manifests/core.json` 取依赖版本。Windows Worker 另按 [Worker 工作流](../../.github/workflows/windows-worker.yml)安装。下面是 PowerShell 示例。

```powershell
$env:PYTHONPATH = "$PWD/src"
python -m unittest discover -s tests -v
node --test tests/dsh_recommend_settings.test.mjs tests/desktop_work.test.mjs
python -m unittest discover -s tests -p test_work_wire_schema.py -v
node --test worker/windows-worker/dsh-plugin/bridge.test.mjs
Push-Location worker/windows-worker
try { python -m unittest discover -s tests -v } finally { Pop-Location }
```

只改一处时可用 `python -m unittest discover -s tests -p test_work_session_router.py -v`。协议变更同时检查两端和共享样例。运行完整 Core 时已包含协议检查，单列命令方便单独复现。

### 哪些检查需要另外开启

测试输出中的 `skipped` 会写明前提。缺少固定版本的 AstrBot 时，切换到安装了对应宿主的环境再跑适配器用例。Windows 原生检查在独立终端中按需设置下列变量为 `1`，例如 `$env:FFA_WORK_NATIVE_TEST = '1'`。测试结束后关闭该终端。

| 范围 | 开关和条件 |
| --- | --- |
| 语音、视频和媒体隔离 | 飞书语音和原生媒体用例需将固定版本的 FFmpeg 所在目录加入测试进程的 `PATH`。Windows 隔离测试还需要 `FFA_BILI_MEDIA_WINDOWS_FFMPEG` 指向测试副本，以及 `FFA_BILI_MEDIA_WINDOWS_FFMPEG_SHA256` 提供预先核验的小写摘要 |
| 本机任务与重连 | `FFA_WORK_NATIVE_TEST`，在 Windows 上准备 Worker 的依赖。覆盖写入、Git 补丁、延迟采样另看 `test_work_native.py` 中的 `FFA_WORK_OVERWRITE_TEST`、`FFA_WORK_PATCH_TEST`、`FFA_WORK_LATENCY_TEST` |
| 可见桌面 | 集成流程的 `FFA_WORK_GUI_TEST` 需同时开启本机任务。Worker 独立检查用 `FFA_WORKER_INTERACTIVE_TEST` 或 `FFA_WORK_CUA_TEST`。这些检查可能显示窗口，请使用独立桌面 |
| Codex 应用编辑 | `FFA_WORK_CODEX_APP_EDIT_TEST`，可用 `FFA_WORK_CODEX_FIXTURE_EXE` 指定测试程序，否则查找 `codex.exe`。先核对所用账号、项目和模型服务 |

### 新测试放在哪里

Core 与管理端使用 `tests/test_功能.py`，Worker 使用 `worker/windows-worker/tests/test_功能.py`。用 `unittest` 编写，确保上面的发现命令能列出用例。Node 测试按 `功能.test.mjs` 命名，并把文件加入对应工作流的 `node --test` 命令。测试数据放在临时目录，模拟用户、平台和文件名。需要人工操作的过程和运行输出保存在仓库旁的本地报告目录。

## 实机验收协作准则

1. 需要用户配合时，由主 Agent 按顺序向用户提出操作请求。委派子 Agent 并行修复已发现的问题、准备后续验收及复验条件。
2. 用户操作当前项时，提前准备后续独立可执行的项目。收到用户反馈后，尽快发出已准备好的下一项，减少用户等待。
3. 每次只让用户操作一项，收到反馈再继续。共享逻辑可在一个平台验收。原生引用、附件、送达和权限差异按平台分别验证。

## 目录职责

- Windows 目录的 CMD 与 PowerShell 提供安装、日常启动、依赖配置和换机入口。管理后端在 `fat_fish_management/`。
- `src/` 和 `plugins/` 保存正式程序及随产品交付的插件。外部依赖及补丁分别由 `manifests/` 和 `patches/` 管理。
- `scripts/` 提供正式入口调用的通用辅助脚本。 `tests/` 保存 CI 回归。 `diagnostics/` 保存开发者通用诊断工具，排除于发行归档。
- 本机启动脚本、自用插件、配置、日志与验收记录保存在仓库旁的独立工作目录。提交前用 `git ls-files` 核对追踪范围。

## 维护事项

管理动作的实现见[管理运行时](MANAGEMENT_RUNTIME.md)。面向部署人员的步骤见[运维指南](../OPERATIONS.md)与[换机指南](../MIGRATION.md)。

通用诊断入口包括 [飞书耗时探针](../../diagnostics/latency_probe/README.md)（仅源码检出）、仓库中的 SQLite 和长期记忆回归。发行业务启动与诊断的依赖互相独立。
