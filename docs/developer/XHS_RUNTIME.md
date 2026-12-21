# 小红书可选环境的安装边界

## 冷备隔离

[实例冷备](../../fat_fish_management/instance.py) 在 Windows 和 Linux 共用实现。[外部授权清理](../../fat_fish_management/external_restore.py) 跳过 private/xhs，包括虚拟环境、链接令牌、登录文件、自动探索策略、通知游标和互动权限。恢复旧快照时也跳过该目录。

共享账本 ffa-external-operations.db 仅在快照副本或待恢复的暂存目录内清理。移除小红书审批、图文资产、引用和各版本正文，不重写原实例。新快照收集 xhs_detached_history，只保留操作摘要、动作类型、合规的原生笔记与回执 ID、时间和状态，供人工核对。任务执行器不消费该表。恢复时仍执行既有的 B 站撤权流程。运行 [管理测试](../../tests/test_management.py) 中的冷备与权限恢复用例验证。

## 安装与恢复

- [维护入口](../../scripts/services/xhs_runtime.py) 按[固定清单](../../manifests/xhs-runtime.json)单独构建 CPython 3.12 环境。仅接收 Windows amd64 和 Linux x86-64 的指定 wheel。pip 按 SHA-256 校验并关闭依赖解析，不从源代码构建，不引入浏览器。上游 Python 文件及许可按 LF 规范化后核验摘要。保留 LICENSE 和 NOTICE。
- 实例内 `venv` 只供 Python 解释器启动请求，不依赖激活脚本或 pip 生成的控制台入口。独立进程以 `-I -B` 加载 [worker](../../src/fat_fish/external_platform/xhs_worker.py)。安装前后用无账号笔记 ID 做一次解析。正常安装、修复、升级或回滚都不应访问真实笔记。
- `.runtime-installing` 目录用于跨进程互斥。安装并验证完成后才切换版本，异常时尝试恢复。异常断电后先停服，检查残留的 `.xhs-stage-*`、`venv`、`venv.previous` 及各自的受管标记，核对没有维护进程后再清理空锁目录和恢复环境。
- 更新清单时同时检查新增导入、许可证、交互能力和工作进程的请求白名单。在两端运行 [离线回归](../../tests/test_xhs_runtime.py) 及[操作指南](../XHS_RUNTIME.md)中的安装、修复、回退、删除全流程。状态检查覆盖 SDK 摘要、关键导入和工作进程，不逐一重算安装后所有 wheel 文件的摘要。
