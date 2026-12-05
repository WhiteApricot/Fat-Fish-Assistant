# FFA Mem0 OSS 运行接口

FFA 通过进程内的 Mem0 适配器调用 DeepSeek、CPU BGE 与持久化 Qdrant Local。记忆运行实例启动前安装 `manifests/mem0-requirements.txt` 中的依赖。模型使用 BAAI/bge-small-zh-v1.5 的 FastEmbed 版本，向量维度为 512。模型缓存可以用 `FASTEMBED_CACHE_PATH` 指向实例可读的目录。

## 资源及失败隔离

每个向量目录由一个进程及一个客户端持有。适配器分段协调 Qdrant 调用，DeepSeek 等待不持有 Qdrant 锁。CPU 向量化限制为单推理槽和单执行线程，召回在后台向量批次之间优先取得槽位。单次 DeepSeek 请求设超时、无客户端隐式重试。模型响应必须包含有效的 JSON 记忆列表。

## 作业可见性

异步作业在宿主确认送达后进入治理库。写入前保存稳定 operation ID、输入及 Mem0 会话检查点。向量携带 operation ID，治理库发布后的向量才能作为召回证据。发布收据丢失时通过操作标识扫描，回退该次写入和近期消息。进程重启后由唯一 owner 执行对账。底层正在执行的动作不能仅靠取消等待视作结束。

## 版本耦合

Adapter 对 Mem0 2.2.1 的实体及消息存储行为有契约依赖。升级使用 `diagnostics/verify_mem0_storage.py` 覆盖 scope 隔离、模型等待时的检索、局部向量故障、近期消息恢复和 Qdrant 重开。该诊断使用真实 SDK、嵌入和向量库，本地注入模型结果以避免额外 API 调用。

需要观察并发召回时，在源码根目录用安装了 [Mem0 依赖](../../manifests/mem0-requirements.txt)并准备好 BGE 缓存的测试解释器运行：

```powershell
$env:PYTHONPATH = 'src'
python diagnostics/measure_mem0_recall.py
```

脚本使用临时目录和合成数据，在后台写入等待模型期间分别测量 5 和 10 个并发召回，输出样本数、p95 毫秒数、命中数和超过 250 毫秒的次数。比较结果时记录解释器、模型缓存状态和硬件。

## 内容卡试验入口

`content_cards` 默认关闭。显式链接阅读的可信完成回执在送达前提交，搜索结果和模型回答不作为收录来源。卡片优先使用 Provider 的独立摘要。上游只返回标题时，针对链接内容的明确请求可以让 Provider 在同一次读取中单独生成短摘要。仅单一目标、精确匹配且有签名的完成回执可采纳该摘要，普通回答字段不作为摘要写入。摘录只有在可对照暂存正文且满足大小限制时才保留。试验模式关闭签名续读缓存。网页问答继续使用既有净化结果，结果不作为卡片摘要写入。缺少独立摘要或入库失败时，当前网页问答仍可正常返回。

治理库以 scope 与来源标识确定卡片 ID，以当前 operation 关联 publication。同步 `infer=False` 写入摘要及元数据，复用 applying、receipt、对账和发布。未发布即不可召回。UTC 截止日与 SDK 一致，过期过滤也应用于发送前和修复。现有 Web 入口不会自行推断截止日。已有普通记录保持原语义。

`verify_mem0_storage.py` 还检查相同摘要的独立卡片点、元数据、过期过滤及重开。此项通过仍需单独验证服务端实际提供摘要以及低配和平台验收。
