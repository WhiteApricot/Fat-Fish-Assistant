# 工程协作约定

- 以当前 `main` 为实现基线。阶段编号、目标和依赖以[路线图](docs/ROADMAP.md)为准。
- 修改程序行为时，同步更新对应开发者文档。用户操作或平台限制变化时同步更新使用指南。[文档与工程治理规范](docs/developer/DOCUMENTATION_GUIDELINES.md)
- 新增或调整二次确认时，遵循[二次确认规范](docs/developer/ARCHITECTURE.md#二次确认规范)。
- 双平台核心已完成验收。相关变更须定位通用缺陷或明确的需求，验证 QQ 与飞书的权限、作用域及失败隔离。
- 保持变更在本轮范围内。行为变更运行相关回归，文档变更核对链接、实现依据和命令。CI 范围见[开发流程](docs/developer/DEVELOPMENT.md)。
- 本地规则使用 `AGENTS.local.md` 或 `WORKFLOW.local.md`。真实凭据、私人路径、运行数据与一次性测试证据留在本地。仓库可提交公开测试与脱敏最小夹具。
