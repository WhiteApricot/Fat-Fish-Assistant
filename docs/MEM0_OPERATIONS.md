# Mem0 记忆启用与回滚

Mem0 由 AstrBot 插件进程托管。正式启用前核对 QQ 与飞书账号状态、模型配额、BGE 冷启动和持久 Qdrant 目录权限。在线数据目录由一个进程持有。部署从全新的 Principal、授权及记忆数据库开始，按现有身份绑定流程重新登记账号。

Linux 无界面实例应在 AstrBot 配置中设置 `dashboard.enable=false`。FFA 受管 Dashboard 的本地密码保存使用 Windows DPAPI。

1. 停止目标实例或建立隔离新实例。保存停机前的应用、插件、配置和实例目录关系。
2. 在目标实例的 Python 环境安装 [Mem0 依赖表](../manifests/mem0-requirements.txt)，运行 `python -m pip check`。预先准备 CPU BGE 缓存并确认服务用户可读。
3. 将 [示例配置](../examples/config/ffa-mem0.json) 放到实例 private 目录，使用单独的 `ffa-mem0-identities.sqlite3` 和 `ffa-mem0/`。通过实例私有 `deepseek-key.txt` 或受控的进程环境配置密钥。
4. 将 `enabled` 设为 `true` 并启动。建立新账号绑定和会话权限。只在授权的测试会话验证收发、确认送达后入库、跨会话召回、群隔离、撤权与重启对账。
5. 所有发布门槛通过后接管流量。记录从启动到 worker 就绪的时长、召回超时、后台积压和恢复情况。

如需回滚，先停止实例，关闭 `enabled` 并保留新目录供对账。重新启动可恢复无长期记忆的聊天。涉及宿主版本、适配器或登录状态的故障，恢复停机前的应用及配置，使用各自独立的数据目录。恢复前确认实例互斥，避免两个进程连接同一平台入口或向量目录。
