# 肥鱼助手的小红书可选运行环境

使用 Windows x64 或 Linux x86-64 的 CPython 3.12，需带 venv 和 ensurepip 模块，Ubuntu 可安装 python3.12-venv。无需系统 pip。在项目根目录执行。下面的 `INSTANCE/xhs` 代表实例聊天网关数据库所在目录下的 `xhs` 子目录。请换成当前实例的绝对路径并以该实例用户运行。两个系统各自安装和登录，不复制登录文件。

```text
python -I -B scripts/services/xhs_runtime.py install --root "INSTANCE/xhs"
python -I -B scripts/services/xhs_runtime.py status --root "INSTANCE/xhs"
```

Linux 可将 `python` 换为 `python3.12`。首次安装需要访问 GitHub 原始文件及 PyPI。成功时打印客户端固定提交号，再在主人私聊使用 `/xhs runtime status` 和 `/xhs account login`。检查只验证组件和本机解析能力，不代表平台授权已通过。

**离线安装**可在 install、repair 或 upgrade 后追加 `--source "SDK目录" --wheels "wheel目录"`。前者应包含锁定版本的 `xhs_cli`、`LICENSE` 和 `NOTICE`，后者放入[清单](../manifests/xhs-runtime.json)中适合本机的全部通用与平台 wheel。校验失败请重新取得对应文件，勿跳过校验。

维护前先发 `/xhs disable`，等待任务结束。将上面命令中的 install 换成以下操作，完成维护及状态检查后再发 `/xhs enable`。

| 操作 | 用途 |
|---|---|
| repair | 按当前版本清单重新安装缺失或损坏的依赖 |
| upgrade | 更新肥鱼助手后，按新版清单独立构建并切换，保留上一版 |
| rollback | 验证并交换现用版本与上一版，需要有可用的上一版 |
| remove | 仅删除当前及上一套受管环境。账号、账本和阅读资料保留，如需退出账号请在停用前执行 `/xhs account logout` |

若自行设置了 `FFA_XHS_VENV`，客户端将优先使用该外部环境。维护工具只管理上述目录中的 `venv` 和 `venv.previous`，不会接管已有的其他 Python 环境。

## 冷备份和换机

Windows 和 Linux 的实例冷备份均排除整个小红书专用目录。小红书草稿、图片、账号凭据、旧审批、自动互动和探索授权不会随冷备份恢复。需要保留的原图和未发布文案请自行另存。恢复后请重新安装客户端并登录，核对历史平台回执后再开启自动任务。旧的未决写入不得在新机器上直接补发。

原地修复和运行环境回退会保留实例账号和账本。旧版产生的快照本身仍可能携带隐私资料，请继续妥善保护。
