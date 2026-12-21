# 小红书可选环境的安装边界

- [维护入口](../../scripts/services/xhs_runtime.py) 按[固定清单](../../manifests/xhs-runtime.json)单独构建 CPython 3.12 环境。仅接收 Windows amd64 和 Linux x86-64 的指定 wheel。pip 按 SHA-256 校验并关闭依赖解析，不从源代码构建，不引入浏览器。上游 Python 文件及许可按 LF 规范化后核验摘要。保留 LICENSE 和 NOTICE。
- 实例内 `venv` 只供 Python 解释器启动请求，不依赖激活脚本或 pip 生成的控制台入口。独立进程以 `-I -B` 加载 [worker](../../src/fat_fish/external_platform/xhs_worker.py)。安装前后用无账号笔记 ID 做一次解析。正常安装、修复、升级或回滚都不应访问真实笔记。
- `.runtime-installing` 目录用于跨进程互斥。安装并验证完成后才切换版本，异常时尝试恢复。异常断电后先停服，检查残留的 `.xhs-stage-*`、`venv`、`venv.previous` 及各自的受管标记，核对没有维护进程后再清理空锁目录和恢复环境。
- 更新清单时同时检查新增导入、许可证、交互能力和工作进程的请求白名单。在两端运行 [离线回归](../../tests/test_xhs_runtime.py) 及[操作指南](../XHS_RUNTIME.md)中的安装、修复、回退、删除全流程。状态检查覆盖 SDK 摘要、关键导入和工作进程，不逐一重算安装后所有 wheel 文件的摘要。
