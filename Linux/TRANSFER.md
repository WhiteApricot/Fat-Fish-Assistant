# Windows 到 Linux 合成冷备恢复演练

[合成夹具](../tests/test_cross_platform_fixture.py)专用于两端代码版本和外部组件清单兼容的受管环境。源端使用 Windows 发行目录新建一次性空实例，清除该临时实例自动生成的 Dashboard 令牌及 Windows DPAPI 文件，只写测试身份与设置。程序没有接收日常实例目录的入口。目标端在一次性私有路径恢复，不切换在用实例，也不启动真实平台。

在 Windows 受管 Python 环境中，于源码根目录执行。将发行目录和输出目录替换为真实的独立路径，输出文件须不存在。使用具备工作区读写权限的测试用户。

```powershell
$env:PYTHONPATH='src;tests;.'
python -B -X utf8 tests/test_cross_platform_fixture.py C:\Test\releases\current C:\Test\synthetic.tar.gz
Get-FileHash C:\Test\synthetic.tar.gz -Algorithm SHA256
```

只经受信任的加密通道发送生成的合成包，在 Linux 服务账户专有的临时目录核对源端 SHA256。禁止使用来历不明的归档。于 Linux 源码根目录执行下列命令，最后两个参数分别指向候选发行目录和刚才传输的合成包。

```sh
source Linux/common.sh
PYTHONPATH="$src:$src/src:$src/tests" "$python" -B tests/test_cross_platform_fixture.py \
    "$base/current" /var/cache/fat-fish-assistant/synthetic.tar.gz
```

两端检查主人身份、QQ 与飞书群授权、QQ 可信群、全局指令与群冷却策略、角色文本、SQLite 记忆发布与跨身份隔离。记忆使用测试向量后端，目标机检查受管 FFmpeg 按本机平台重建。成功或失败后临时实例都会由临时目录管理器清理。包本身需保存在受限目录。

此演练未验证真实账号绑定、生产向量索引、全量聊天历史、市场插件、跨版本升级或业务切换。正式迁移仍需停写、核对依赖和批准记录、重新配置目标机密钥与模型、比对数据和执行独立回退演练。不得直接复制 Windows 运行环境、DPAPI、登录会话或可执行文件作为 Linux 运行依赖。
