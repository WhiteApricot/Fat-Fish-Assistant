# 技术债

| 优先级 | 文件与现状 | 暂缓原因与重新处理时机 |
| --- | --- | --- |
| P1 | 根目录的 Install、Start、Migrate CMD，`scripts/desktop/Invoke-Desktop.ps1`、`Fat-Fish-Assistant.ps1`、`ffa.py`。双击入口仍用于正式操作。普通请求经两层 PowerShell，凭据请求直达 Python。两处各自引用参数、等待子进程和解释异常。 | 涉及引导、取消与换机兼容。Windows 管理专项中，先建立回归，再统一子进程调用与失败返回，保留双击入口和 stdin 凭据传递。 |
| P1 | `scripts/desktop/Invoke-Desktop.ps1` 从 stderr 文案识别阶段，仅前缀匹配的行进入进度处理。下载已有结构化传输事件。 | 需要协调管理端输出与桌面消费者。Windows 管理专项中扩展为有版本的进度事件，并验证非结构化异常有可定位、可脱敏的日志。 |
| P2 | `Fat-Fish-Assistant.ps1`、`scripts/build/Bootstrap-Python.ps1` 对 PATH 解释器、显式解释器和已引导解释器采用不同预检。SQLite 能力的发现时点随路径和动作变化。 | 固定版本、持久性模式和失败退出需联合验证。在下次 Windows 运行时维护中，集中维护动作所需的能力检查。 |
| P1 | `.github/workflows/core-tests.yml` 跑离线 Python 回归，缺少完整 Windows 桌面入口验收。 | 真实引导、提权和换机需要隔离环境。Windows 管理专项启动时先覆盖含空格、Unicode、引号的路径和参数，再覆盖取消、异常退出、安装续跑、迁移失败及源端恢复。 |
| P2 | `docs/LARK.md`、`docs/OPERATIONS.md`、`docs/MEMORY.md`。配置示例、回滚命令和记忆状态入口已补充。飞书控制台取值画面、回滚失败分支和新实例启用记忆的实测结果仍待补齐。 | 需要独立飞书应用、具有旧发布的 Windows 实例和可用的记忆依赖。下一轮对应平台或运维验收时，用真实操作结果补充文档。 |
| P2 | `fat_fish_management/audit_release.py`、`fat_fish_management/rollback_optional_dependencies.py`、`diagnostics/measure_mem0_recall.py`。工具均有手动用途，仓库 CI 未调度。独立回退还会停服并修改依赖和安装记录。 | 外部调用和维护责任尚待确认。下一次发布治理或 Mem0 升级时核对使用者、输入范围和验收门槛，决定登记支持、接入检查或另行退役。 |
