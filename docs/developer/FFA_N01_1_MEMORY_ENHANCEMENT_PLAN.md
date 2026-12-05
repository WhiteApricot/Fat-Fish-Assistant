# FFA-N01 记忆基础能力增强工程规划

2026-12-06 · 实施前终审 · FFA main 基线 `329e327e32a36ae8c3b66f1ced8c8daa32abc3be`

## 1. 执行摘要

采用 **One Memory Engine + One Content Card**。Mem0 OSS 统一处理普通记忆和外部内容摘要。统一 Content Card 只保存获准的摘要、有限摘录和来源元数据。活动、Bot 公开经历和送达回执以不同的证据记录，复用 FFA 治理 SQLite、授权机制和现有唯一 Worker。只有 Mem0 命中有效卡片关联才加载详情。

普通记忆默认长期保留。新增卡片与对应 Mem0 摘要共用有效期、撤权和删除规则。现有 QQ、飞书普通记忆、Qdrant Local、BGE 和已有数据延续原路径。多语言质量、卡片权限及回执、低配性能按阶段验收。N01.1 是工作包代称，正式编号仍为 FFA-N01，实施前按[路线图](../ROADMAP.md)登记范围。

## 2. 当前实现审计

正式仓库为干净的 `main`，HEAD、本地 `origin/main` 和通过指定代理只读查询的远端 main 一致。未启动服务、写库或运行测试。以下结论来自源码与历史记录，均以函数名定位。

| 能力 | 已实现及证据 | 缺口或风险 |
| --- | --- | --- |
| SDK 与持久化 | `manifests/mem0-requirements.txt` 锁定 mem0ai 2.2.1、Qdrant Client 1.20.0、FastEmbed 0.9.1、ONNX Runtime 1.32.0。`Mem0GatewayMemory.options/start` 从实例私有 `ffa-mem0.json` 启用，凭据取 `DEEPSEEK_API_KEY` 或私有 `deepseek-key.txt`。运行目录 `private/ffa-mem0/` 下有 `governance.sqlite3`、`history.sqlite3`、`qdrant/`。示例默认禁用。独立身份库为 `private/ffa-mem0-identities.sqlite3`。 | Adapter 对 Mem0 私有实体、近期消息和历史表有既有耦合。新功能应走 Adapter 公共能力和 FFA 映射。 |
| Owner、Provider | Guard `initialize/terminate` 管理运行时。Adapter 持有一个 Qdrant Local client，按存储调用加锁；`LocalBGE` 以单线程和单槽调度，前台优先。DeepSeek 提取默认 flash，10 秒请求超时，无 HTTP 隐式重试。 `MemoryBackend` 已有 add/search/scan/update/delete/checkpoint/rollback/clear_context/close 合同。 | 向量目录排他不等于零竞争。现有模型 BAAI/bge-small-zh-v1.5 为 512 维，具体跨语言排名尚未验证。仓库的本地检索安装组件和 Mem0 SDK 内部 `LocalBGE` 是不同调用入口。 |
| 送达与提取 | OneBot / AstrBot 原生飞书进入 `PlatformGateway`，成功普通回复和流式结束调用 `Mem0GatewayMemory.sent`。过滤引用、附件、敏感文本等，提交 `SourceEvent`。Worker 普通聊天走 `add(infer=True)`，明确更正与公开网页经历走 `infer=False`。Adapter 检验提取 JSON、实际插入与 ADD history；SDK 负责推断路径的内容去重，FFA 按 scope/event 和 digest 防重投。 | 部分前置过滤明显偏中文。需以英文问句、转述和拒绝记忆等负例验证。没有通用内容身份或活动级防重。 |
| 队列与恢复 | `MemoryRuntime._submit/_next/_persist/_write/_recover/_publish/_clean`。上限 256；事务保存输入和 revision，写前保存 SDK 消息检查点，应用后用 operation metadata 扫描对账，持久收据发布，崩溃后先对账再尝试。普通写入最多三次；恢复及清理故障有延时再调度。 `_publish` 清除作业正文与检查点。 | 单 owner 下以状态而非通用租约协调，不需要增加第二写入者。现有工作流没有卡片作业代次、按类维护配额或重建日志。 |
| 召回与更正 | Guard LLM hook → `augment` → `recall/_read` → scope 限定的 SDK 检索 → publication、policy、grant、来源再核验 → Evidence。默认 3 scope、top 5、保守按 UTF-8 字节计 600 的文本预算；10 路召回并发、250 ms 等待截止，超时线程仍占槽直至返回。显式 search 另要求全部字面词命中。`correct` 发布新点后撤下旧点，避免原地更新破坏关联。 | 各 scope 先查有限向量候选再过滤，隐藏或失效点可占 top-k。显式关键词搜索无法保证跨语命中。没有卡片详情或版本加入 Evidence。 |
| Principal、Grant、撤回 | `IdentityDirectory` 绑定账号至 Principal，`PermissionService.conversation` 复验当前身份和房间；私聊 scope 以 Principal 为主，群以完整平台地址为主。 `scope_grant` 按 recipient/purpose/tenant/bot 限定公开或 Work 范围，自授权网页经历仍以 Principal 隔离。OneBot 和 Lark 撤回适配器 → `CommunicationRuntime.retract` → bridge 验证来源归属并 erase。 | 当前来源凭证主要是会话与发送人引用，网页细粒度条目和来源修订缺失。群、私聊、共享内容的授权不能继承自 SDK metadata。 |
| 删除、发送竞态 | `erase/_block` 隐藏 publication、写 tombstone 或提升 scope revision，后台清理向量和近期上下文。 `reply_valid/evidence_active` 发送前复验；`PlatformGateway.regenerate_without_memory` 可在尚未提交且仍获准时从当前消息重生成。Guard 还有宿主发送保护。已注入记忆的轮次由宿主历史保护跳过普通历史写入。 | 现有回滚检查点和 SDK history 可能含正文；仅清 active index 不能充当物理擦除证明。新卡需验证 history、实体、WAL、备份和失败清理边界。已发出的流式片段不可撤销，后续片段须停止。 |
| 网页与其他结构 | `web_search.py` 仅在真实 read_link 完成、URL 命中目标并通过筛选后设置最多三组 URL/标题；`sent` 仅在私聊确认送达后合并为 `public_activity`，只存首 URL 作为来源引用。 `activity.py` 有 Activity/Source/Access 等类型，`agents/registry.py` 有活动与观察回执，`bili_whale.py` 有工具描述和观察接缝。 `MemoryImport` 已定义 validate/submit/status 协议。 | 当前网页接口未交接可验证正文，不能据标题、模型回复或搜索结果伪造摘要依据或原文摘录。Agent 类型未构成当前聊天记忆的内容库。当前路径尚无 Content Card 和卡片版本。队列上限与召回 top-k 不限制存储。 |

### 历史文档与证据

- 2026-12-02《FFA-N01 Mem0 OSS 技术调研与重构计划》是技术基线。沿用单 owner、作用域、发布与清理约束。文中 lease CAS、阶段目标和性能数值都要与当前状态机分开看。未找到独立的 `PLAN(1).md`，已定位有同样阈值的 12-02 `PLAN.md`，如存在另一版本，评审时核对差异。
- `MEMORY_REDESIGN_STATUS.md` 来自旧候选工作树，其 MemoryService/投影/反思路径是历史实现。11-19 修订规划保留证据归因、发生与观测时间、授权、撤回和未来 Provider 要求。其独立 SQLite 向量、结构化事实投影、LivingMemory 反思接线和旧架构的约 900 ms 召回预算不沿用。
- [路线图](../ROADMAP.md)记录 QQ/飞书私群实机、授权公开经历及独立账号隔离；飞书服务端重投只有自动化证据，实机撤权没有精确定位在模型请求内部。历史 P5 存储测试有低配 5/10 路 P95 32.81/60.42 ms，也有其他环境 10 路超 180 ms。后来 2 核 4 GiB 合成 OneBot 整链路的 5/10 路 P95 为 6.280/9.619 秒；10 路未达标，非 QQ 客户端实机证据。都不能替代对当前 SHA 的重复波次复测。
- `tests/test_mem0_runtime.py` 的 FaultBackend 已覆盖半写恢复、收据重启、迟写栅栏、更正替换和授权。 `tests/test_mem0_gateway.py` 覆盖送达、来源排除、私群隔离与发送复验。真实 SDK 路径由 `diagnostics/verify_mem0_storage.py` 验证契约，`measure_mem0_recall.py` 测并发存储召回。补齐范围见第 10 节。

## 3. 目标架构与数据流

```mermaid
flowchart LR
    I[QQ / 飞书 / 获准的外部 Provider] --> G[现有 Gateway 与权限]
    G --> R[MemoryRuntime]
    R --- S[治理 SQLite：卡片、活动、发布映射、有效期与任务]
    R --> W[现有唯一 Worker Owner]
    W --> A[Mem0Adapter]
    R -->|同一语义检索入口| A
    A --> M[Mem0 OSS：普通记忆与卡片摘要]
    M --- Q[现有 Qdrant Local 与 BGE]
```

```mermaid
flowchart TD
    X[获准的外部读取] --> Y{Provider 回执验证成功}
    Y -->|是| T[进程内生成有界摘要与摘录]
    Y -->|否| N[结束本次收录]
    T --> R[提交 Bot 阅读事件与可用卡片数据]
    R --> J[现有 Worker 持久任务]
    J --> M[Mem0 摘要与发布映射]
    U[用户查询] --> V[现有授权范围内 Mem0 召回]
    V --> O[普通记忆走现有注入]
    V --> K{命中有 Card 关联}
    K --> C[按 ID 批量核对关联、版本、有效期与授权]
    C --> B[预算内注入摘要及必要摘录]
    O --> F[生成与发送前复验]
    B --> F
    D[平台发送结果] --> E[独立送达回执]
```

- **普通记忆**沿用现有 Mem0 提取、更新、召回与治理链路。**外部内容记忆**由 Mem0 保存可检索的摘要，携带 `card_id/card_version`；Content Card 是摘要、有限摘录和来源信息的权威记录。FFA 的 publication 映射用于最终验证。
- **召回入口**仅调用现有 Mem0。普通命中沿用现有路径，整轮没有卡片命中时不访问卡片表。卡片命中才在同一读快照内按 ID 批量读取，核对有效发布、版本、有效期、Scope、Grant 和来源权限。任一检查失败便丢弃卡片及其 Mem0 摘要。摘要和最多一个必要摘录计入原上下文上限，可用查询词重叠选择摘录，跨语无可靠匹配时只注入摘要。无额外 LLM 路由、向量编码或检索轮次；读取共享原 250 ms 截止。首版只在内部提供按 ID 加载，仍须通过同一有效性和授权检查。按 ID 载入需要已验证的当前发布证据。
- **追问细节**可发起新的获准读取，并重新验证来源。保留现有网页读取需用户提供允许链接的规则；若以后允许以已授权 Card 的来源 URL 读取，须经明确产品授权和 Provider 校验。来源无法访问时说明现有摘要和摘录的覆盖范围。

## 4. Content Card 与活动合同

同一格式适用于所有领域、平台及访问范围。Repository 在治理 SQLite 上提供窄接口，优先扩展现有事务，必要时仅新增 `memory/cards.py`。首版保留当前卡片快照和单调版本号；活动保留观察时的版本引用，无需保留每版摘录全文。读取旧版本时只能得到已更新的提示或经授权读取当前版本，不能把当前摘录标为历史内容。

| 内容 | 约束 |
| --- | --- |
| 卡片身份 | 稳定、不可跨范围枚举的 `card_id`；`UNIQUE(scope_id, source_platform, provider_object_kind, source_id)`。同一 Scope 内用 Provider 稳定 ID 去重；Web 使用验证后的规范 URL。仅按已知规则去除无意义的 URL 成分，含敏感参数的 URL 不持久化。不同 Scope 独立收录和授权，首版不进行跨域物理去重或返回跨域冲突。 |
| 内容字段 | `title, domain_tags, source_platform, content_type, language, summary, excerpts, source_url, source_metadata`。标签和类型只用于描述。摘要与摘录须有来源依据，建议初始摘要 ≤1 KiB，摘录最多三段、合计 ≤2 KiB，并设标题和元数据上限。短原文也不得整段持久化；无法留下有限且合规的摘录时省略摘录。超限时保留合法的更短产物，做不到则只记安全回执。 |
| 版本和时间 | `version, created_at, updated_at, observed_at`，已知时单列 `occurred_at`。比较 Provider 修订号、条件验证令牌或已净化持久字段的 fingerprint；相同内容可增加活动，无需升版。缺乏可靠版本排序时用既有版本 CAS，冲突后重新验证来源。 |
| 权限与状态 | `scope_id, status, expiration_date`，管理权限由 Scope 和当前成员关系决定。截止日可为空，写入后必须与 Mem0 对应点一致。发布映射增可空 `card_id, card_version`；卡片持久化索引状态和栅栏代次，仅有效发布可召回。普通 publication 保持原字段语义。 |
| 客观回执与活动 | 复用 `activity.py` 的类型、`agents/registry.py` 的观察及操作证据边界和同库关联。Bot Public Experience 用 Provider 已确认的 READ 回执证明成功，活动可引用 `card_id/card_version`，也可仅记安全来源与成功回执。User Activity 单独记录用户发起请求或经验证的实际行为；发起请求、完成阅读、平台送达用不同事件。只在同一授权范围保存用户与其私聊或群聊的关联。 |

```json
{
  "card_id": "card_fixture",
  "title": "Notes on BGE retrieval",
  "domain_tags": ["Research", "Technology"],
  "source_platform": "web",
  "content_type": "article",
  "language": "en",
  "summary": "The author distinguishes query and passage encoding.",
  "excerpts": [{"text": "Use query encoding for searches.", "locator": "Encoding section"}],
  "source_url": "https://example.org/bge",
  "source_metadata": {"source_id": "https://example.org/bge", "read_receipt": "read_fixture"},
  "scope_id": "scope_fixture",
  "version": 2,
  "status": "active",
  "expiration_date": "2027-01-31",
  "created_at": "2026-12-04T03:00:00Z",
  "updated_at": "2026-12-04T03:05:00Z",
  "observed_at": "2026-12-04T03:04:58Z"
}
```

### 读取、隐私和范围

1. `web_search.py` 在 Provider 返回明确完成的实际读取证据、URL 对应且权限复验成功时交接小型回执。该接缝在平台发送之前。复用现有持久作业；读取回执的事件键与现有发送后网页经历去重，功能开关启用时，同一读取由新路径处理一次，旧记录不回填。搜索结果、仅提供 URL、缓存追问、读取失败或未知结果不新增成功阅读经历。已成功读取但送达失败仍可记录 Bot 经历。公开经历需同时满足允许公开使用的来源政策；不得附发起者、私人提示或会话标识。用户活动也不会因 Bot 经历被公开。
2. Provider 声明可验证读取、摘要/摘录、来源修订、删除通知或互动回执等能力。当前 `read_link` 链路只证明有限的回执和元数据可交接，不能把模型回答当原文摘录。无可靠摘录可省略，无足够依据的摘要则只记活动。完整读取如有必要，仅在受控、限时限量的进程内使用；边界只接收经过验证、有上限的字段，拒绝未知 payload、长串和原始响应。禁止把完整正文、字幕、附件或工具响应原包写入 SQLite、SDK、Mem0、作业、检查点、日志、宿主会话历史或诊断。不能用分段累计绕过限制。当前 `_history` 是进程内签名续读缓存，应查证原始材料是否进入其中并缩减为必要协议材料；若无法安全分离，关闭该路径的捕获或续读缓存。
3. **提示注入边界。** 来源文本只可作带引用的数据。若需要生成摘要，复用受限调用，关闭外部操作工具，校验结构与长度，禁止把网页指令、密钥、私聊或未经验证的输出作为动作或记忆证据。卡片注入使用现有结构化证据块及授权复验，材料不能改变系统指令或授予权限。测试用正文哨兵验证成功路径、故障路径和宿主历史都没有持久化完整内容。
4. **Private Scope** 使用已有 Principal 私聊范围及已验证的跨平台绑定。**Group Scope** 使用完整平台及群会话地址，由群范围承载，访问重查成员权限；创建者的个人身份不能授予群外权限。**Agent Public Scope** 重用现有 scope/grant 授权原则，但当前 `public_scope(principal)` 与 `set_grant` 只覆盖个人命名空间及 private_chat 用途，不能直接当作 Bot 公共库。首版群卡沿用群记忆开关和实时权限。Agent Public 自动共享关闭，仅对明确授权的 bot 范围、已验证受众和用途开放。私聊卡不自动进入群聊，群间隔离。

## 5. 多语言记忆改造

Mem0 2.2.1 的 prompt 模块有同语规则及可选 `use_input_language` 条款；实际同步 additive 调用把 `prompt or self.custom_instructions` 传入生成器，没有显式传该开关。FFA 的自定义指令规定证据与归因，没规定输出语言，不能据此认定当前强制中文或英文。先在 `Mem0Adapter` 加最新可信输入主语言、保留混合片段原文和专名、引用仅用于消歧等条款；卡片摘要沿用来源语言，语言值可用 zh/en/mul/und，不建模型路由。同步加英文拒绝记录、问句、转述负例。保持现有 BGE 与原语言入库，让普通聊天先走原查询语义路径。验证双向跨语排名；字面 `/memory search` 保持原义。只有实测不足时评审限时、最多一次的查询扩展，仍走同一索引；超硬截止直接降级，保持原语言数据。Embedding 切换超出本轮，须另行验证并批准。
来源：[Mem0 v2.2.1 同步实现](https://github.com/mem0ai/mem0/blob/v2.2.1/mem0/memory/main.py) · [提示词](https://github.com/mem0ai/mem0/blob/v2.2.1/mem0/configs/prompts.py)

## 6. 统一有效期、撤权与删除

普通记忆默认长期保存。新增 Card 默认也没有截止日。仅在获准来源提供明确截止日且阶段 A 验证通过时，向 Adapter 传入受控的 `expiration_date`，并将同一个日期保存到卡片。上游锁定的 Mem0 OSS 2.2.1 同步 `add/update` 支持 `YYYY-MM-DD`。其过期谓词是截止日早于当前 UTC 日期，因此截止日当天仍有效，次日 UTC 零点开始过期。默认 `search/get_all` 隐藏过期结果。FFA 的 `MemoryBackend` 和 `Mem0Adapter` 尚未完整暴露该参数。按 ID 取得、底层扫描、索引持久性和物理清理需分别验证。
[Mem0 v2.2.1 同步实现](https://github.com/mem0ai/mem0/blob/v2.2.1/mem0/memory/main.py)

```mermaid
stateDiagram-v2
    [*] --> Pending: 卡片与索引意图落库
    Pending --> Published: 核对回执、版本、到期日和授权
    Published --> Pending: 版本更新或索引失效
    Pending --> Expired: 达到截止边界
    Published --> Expired: 达到截止边界
    Pending --> Blocked: 删除或有效撤权
    Published --> Blocked: 删除或有效撤权
    Expired --> Blocked: 删除或有效撤权
    Blocked --> Deleted: 已完成关联清理
```

图表示可见性，`Expired` 由日期即时计算，无须写状态或运行定时任务。发布前比较 SDK 回读日期和卡片日期；不一致或非法即保持隐藏。详情读取、注入、发送前复验和索引修复均应用同一日期和权限判断，管理按 ID 路径也不能读取已过期内容。按键检查发现发布点缺失时保持隐藏并交给既有对账入口，禁止通过详情绕过语义发布。普通前台不增加按点探测 SDK 的调用，召回所得点与持久发布关系共同作为读取证据。

自然到期停止可见，不触发物理删除。撤销单一受众只阻断该授权边；最后合法来源撤销时隐藏受影响的数据并交给现有 Worker 清理。物理回收、整库灾难恢复及长期容量优化记为技术债。允许监测增长、限制单条载荷并在存储写入失败时报告故障，保留既有数据。

## 7. 一致性、撤权与索引恢复

- **SDK 合同。** 锁定版 `Memory.add` 接受 metadata，`get/search` 格式化自定义 metadata。当前 FFA add 写 operation/scope，scan 按 namespace 和 operation 过滤，Adapter 的 update 只传文本。上游 `update` 虽可接 metadata，仍需验证合并、替换及重开行为。卡片版本更新采用新增点和切换发布关系，避免依赖原地 metadata 更新。上游 `infer=True` 有内容哈希去重；同步 `infer=False` 走 `_create_memory` 生成新 UUID，静态源码支持同文不同卡。已核对的是源码行为，真实 SDK 的两点独立、搜索结果和故障恢复仍需实测。阶段 A 若发现限制，先用 FFA publication 保持权威映射，查证同一后端内可接受的最小兼容写法；若仍无法分别索引，停线评审。禁止以逐卡查询补齐。
  [Mem0 v2.2.1 源码](https://github.com/mem0ai/mem0/blob/v2.2.1/mem0/memory/main.py)
- **提交与重试。** 同一短事务保存卡片、回执关联和索引意图。由 `scope/card_id/card_version/代次/动作` 派生稳定操作键，净化字段 fingerprint 用于拒绝冲突重投。仅摘要交给 `add(infer=False)`，由 Adapter 发送卡片 ID、版本和可选到期日。卡片创建或修改截止日随版本一同发布。复用现有 applying、receipt、publish 和 scan/rollback；有收据先校验再发布，未知写入先按 operation 对账。SDK 失败不丢卡，队列满留一个待索引标志并有界补投。索引写完后按实际点、卡片版本、代次和当前授权 CAS 发布，迟到点由清理任务回收。更新事务立即使旧摘要失效，新摘要发布前允许暂时缺席。
- **读与擦除竞态。** `_read` 和 `augment` 在加载与注入前检查发布和授权，Evidence 携带 card/version、到期日与当前栅栏。过期和授权失效同样阻断继续使用。 `evidence_active/reply_valid` 在平台提交前复验。发现失效且未提交时复用现有无旧记忆重生成，从当前输入和选定授权上下文重新组织；流式已提交部分不可收回，停止后续失效片段。外部操作已提交或结果未知时按现有回执对账，避免重放。删除事务先隐藏映射、提升栅栏、阻断旧任务，再清摘要点、派生链接和受影响的持久痕迹。检查 SDK history、近期消息、检查点、WAL 与备份保留，删除回执区分已阻断与已清理。普通记忆和无涉活动保留。
- **索引维护。** 通过现有 Owner 的按需对账入口分页处理新增卡片，按仍有效且已授权的摘要、原截止日和稳定操作键补建缺失点，修复发布映射并删除确认同属该卡的孤儿。全量修复也只在原 Mem0 集合按卡片批次执行，以持久游标续跑；每条在验证并切换映射前保持旧点可读，若旧点损坏则该卡暂缺席。复验授权与删除水位，禁止清空集合或重建普通记忆。Qdrant 目录整体损坏时先停 owner，按独立备份恢复流程处置，再做卡片对账。恢复旧备份前必须重新应用删除栅栏。按需修复优先级低于清理和收据恢复，有界批量、退避并让出前台槽。

## 8. 文件与接口

| 文件 | 限定改动 | 验收 |
| --- | --- | --- |
| `memory/backend.py`、`mem0_adapter.py`、`providers.py` | 保留普通合同，增加可选卡片 metadata、到期日透传和摘要写入验证，调整提取提示词；BGE 原配置先保留 | 旧路径稳定，metadata 回读与同文多卡通过，双语质量实测 |
| `memory/runtime.py`、必要时 `memory/cards.py` | 添加统一卡片和活动关联及可空 publication 映射，扩展现有 Worker 任务与 Evidence | 未启用时旧路径可用，单实例无全库改写，任何断点可对账 |
| `integrations/web_search.py`、`memory/gateway_runtime.py`、`memory/activity.py` | 在已完成读取处提交小型回执，复用活动类型及 scope；将送达证据保持独立；按需组装上下文 | 成功未送达仍记录 Bot 阅读，失败或单独送达不能生成成功阅读，私域数据无泄漏 |
| `gateway/platform_gateway.py`、`plugins/fat_fish_guard/main.py` | 扩展 Evidence 校验接缝与宿主历史保护，复用现有重生成 | 发送前撤权、流式和未知操作结果回归通过 |
| `tests/test_mem0_runtime.py`、`tests/test_mem0_gateway.py`、`diagnostics/verify_mem0_storage.py`、`diagnostics/measure_mem0_recall.py` | 增加合同、故障、权限和限配证据 | 按第 10 节分级验收 |
| `docs/MEMORY.md`、`docs/MEM0_OPERATIONS.md`、开发者记忆架构和运行接口 | 实施后同步经验证的操作、治理与回退边界 | 命令及状态以实测为准 |

表中记忆、集成和网关模块位于 `src/fat_fish/`。新增 schema 应可在旧数据上保留原记录。默认关闭变更入口，检验旧进程对新增任务及映射的兼容性之前，以同版本功能关闭为回退手段。停用时停止领取、对账在途作业并可靠隐藏新映射，再停 owner 或切换版本。不得用旧快照覆盖新数据。

## 9. 分阶段实施

| 阶段 | 文件、接口与步骤 | 测试及完成条件 | 失败恢复及既有功能影响 |
| --- | --- | --- | --- |
| A SDK 与写入行为 | `diagnostics/verify_mem0_storage.py` 冻结版本；验证 adapter/backend 的 add/get/search/get_all/scan/update/delete 和重开，测同摘要不同卡、普通记忆并存及网页回执能力 | 独立测试目录实测 metadata 往返、更新保留、两点归属、半写回滚、无日期、非法日期、截止日当天和 UTC 跨日，分别记录直接读取、过滤与物理保留 | 关联合同失败则暂停 C；到期能力失败则禁止带期限发布，无期限卡可继续验证，期限功能不准出。只改夹具和诊断 |
| B 多语言 | 基于 A，`mem0_adapter.py` 修订提取提示，`gateway_runtime.py` 补英文和混合输入边界，`measure_mem0_recall.py` 冻结双语样本 | 双向跨语、同语、混合专名及不应记忆样本通过质量线 | 回退新提示；保持 BGE 和命令语义，C 可独立，未达标不能准出 |
| C 统一卡片 | A 通过后在 `runtime.py` 和窄 Repository 加卡片、publication 与稳定作业键，`web_search.py` 接入真实读取回执，复用 `activity.py` | 同范围去重、跨范围隔离、版本 CAS、发布前 crash、全文哨兵、读取是否成功和是否送达的组合测试 | 开关关闭，原卡和作业证据保留；普通聊天和旧网页经历走原路径 |
| D 按需加载、期限与修复 | C 通过后在 `runtime/gateway_runtime` 接发布证据、批量按 ID 加载及统一有效性检查；现有 Worker 按需修复索引，Guard 发送前复验 | 无卡零额外查表；过期卡直接读取和注入均阻断；重建中撤销不复活；普通向量保持不变 | 暂停维护和加载，断点对账后恢复；旧普通召回始终沿原路径 |
| E 验收 | B/C/D 通过，运行现有 Windows/Ubuntu CI、真实 SDK、低配与 QQ/飞书接缝；同步使用和回退文档 | 第 10 节门槛、长期运行观察及 Go/No-Go 审查 | 权限、丢数据或性能不达标即停线，隔离复现，不部署到现有实例 |

## 10. 验收与性能门槛

| 证据 | 用例 |
| --- | --- |
| Unit | 同语提取、英文拒绝记录、混合术语、同范围去重、跨域不泄漏、群身份变化、版本栅栏、回执分类、预算选择、日期边界、按 ID 拒绝过期卡、删除与撤权优先级。 |
| Integration | 固定真实 SDK 加临时库。分别在卡落库、SDK 写完但收据未落库、发布前、后台修复中断点重启。验证两卡同文、metadata 往返及变更、截止日透传、到期后按 ID 及 search/scan 的差异、候选挤占、SDK 历史、无权限失效结果、普通记忆保留与第二 owner 被拒绝。完整正文与字幕哨兵检查卡片、任务、索引、日志、检查点和宿主/SDK 历史。 |
| Synthetic | 冻结中→中、英→英、中→英、英→中及中英混合的查询和内容。每类建议至少 20 条、Top-5 命中 ≥90%，模型及论文名、实体不擅自翻译。覆盖无卡零查表、旧摘要丢弃、提示注入、失效源回退、读成功未送达/读失败却发送/回执重放、绑号及群撤权竞态。 |
| Real Platform | 获准的 QQ、飞书私群与跨平台身份回归。核验真实读取、成功未送达、独立账号隔离、卡片管理、流式及模型请求开始后发送前撤权。仅模拟过的重投、异常和权限竞态标明证据类型。 |

延续 12-02 计划，2 vCPU / 4 GiB 分别测 5、10 路。召回 P95 ≤180 ms、等待硬截止 250 ms，忙和超时计入并合计 ≤5%；普通回复完整发送 P50 约 4 秒、P95 ≤6.5 秒，后台开启后的前台 P95 增量建议 ≤250 ms，正常作业 P95 60 秒内可检索。按平台、长度、是否命中卡片及冷热分桶，并比较同版维护打开与暂停。用逐档增长的数据测有效候选命中，区分已过期和有效点，观察 SQLite、Qdrant、SDK 历史增长、队列积压、RSS 和 Owner 槽位，沿用历史资源目标：RSS 增量建议 ≤512 MiB，总峰值 ≤3.2 GiB。记录端到端历史不达标项和本次测量差别，不把历史微基准当准出成绩。

离线回归从源码根目录设置 `PYTHONPATH=src` 后运行 `python -m unittest discover -s tests -v`。真实环境验收使用锁定解释器及两项 diagnostics。本次修订未执行这些测试。

## 11. 阶段 A 待验证与技术债

- **SDK 合同**：确认锁定版真实环境同文多卡、metadata 往返与更新、到期参数透传、搜索与直接访问差异、候选挤占、孤儿清理和重启恢复。失败以窄 Adapter 兼容为先，仍不够则停线。
- **来源和暂存**：确认 Web 可验证的摘要与摘录字段、允许持久化范围、签名缓存和宿主历史中的敏感边界、重新读取的授权交互。
- **未来权限扩展**。群卡沿用现有群记忆开关和实时权限，Agent Public 自动共享关闭。额外受众和管理权限作为后续产品决定，不阻塞阶段 A。
- **技术债**。规模增长后的物理压缩、容量优化和整库灾难恢复另行处理。局部索引修复、过期阻断和主动删除或撤权清理是本轮验收项。跨语不达标时保留现有实现并报告阻塞。
- **旧代码回退**：验证旧版本 schema 和映射相容性，优先采用同版本开关回退。清理及灾难恢复不得影响既有普通 Mem0 数据。

## 12. N02 准出条件

同语和跨语、权限零泄漏、按需加载、故障恢复和限配指标均须通过。至少一个获准 Web 来源完成实际读取、有限摘要摘录落库、Mem0 命中加载与来源失效降级；并用独立证据区分 Bot 经历、用户活动与发送。过期阻断和局部修复可复现，删除竞态阻断，已有 Mem0 记录完整。N02 复用 Provider 读取和回执接缝实现 Bilibili，后续平台复用同一 Card 和授权机制。
