# 离线媒体解码与检查

本实现适用于 Linux x86-64、Landlock ABI 3 及以上、libseccomp.so.2、系统 Python 3 和受管的静态 FFmpeg。沿用系统默认 AppArmor 策略，以普通服务用户运行。它只为本地 FFmpeg 采样提供隔离，下载器、DeepSeek Harness 和其他工具另行验收。

[启动器](media-offline.py)在执行静态解码器之前关闭额外描述符，断开标准输入，清空执行环境并开启 no_new_privs。Landlock 仅允许读取与执行指定程序、在私有采样目录中读取、创建和写入常规文件。seccomp 采用允许清单，阻止 socket、跨进程调试及非线程型进程创建。CPU 时间、地址空间和单文件上限分别为 6 秒、512 MiB 和 16 MiB。工具仍受原有委托子组和业务超时控制。缺少隔离能力时停止执行，不自动尝试未隔离模式。

## 服务用户验收

在系统 Python 和运行库就绪后，从源码根目录使用服务账户执行。检查前先比对发行版本中的启动器及 FFmpeg 与锁定 wheel 的摘要，确保服务目录和工作区只允许服务用户写入。检查脚本对当前文件取摘要，仅用于本次离线验证。

```sh
chmod 0700 Linux/media-offline.py
bash Linux/media-check.sh
sha256sum Linux/media-offline.py /var/lib/fat-fish-assistant/instance/bin/ffmpeg
```

[合成样本测试](media-check.py)在一次性 systemd 用户服务内生成两秒彩色视频和 440 Hz 正弦音。真实采样链路抽取四帧、生成拼图并解码 16 kHz 单声道 PCM。另在一次性子进程中验证越界文件读写和创建网络套接字均被内核拒绝。不会访问外部站点或加载平台凭据。

检查通过后，在服务用户专有的 `/var/lib/fat-fish-assistant/runtime.env` 合并以下四项。保留文件原有的其他配置，权限设为 0600。尖括号须替换为事先核实的 64 位小写 SHA-256 值。更换软件时重新验证摘要并重启核心。

```ini
FFA_BILI_MEDIA_LAUNCHER=/opt/fat-fish-assistant/source/Linux/media-offline.py
FFA_BILI_MEDIA_LAUNCHER_SHA256=<启动器摘要>
FFA_BILI_MEDIA_FFMPEG=/var/lib/fat-fish-assistant/instance/bin/ffmpeg
FFA_BILI_MEDIA_FFMPEG_SHA256=<FFmpeg 摘要>
```

若系统不能执行 Landlock、seccomp 或委托子组检查，则保留未配置状态。不要放宽主机安全策略。已有 bubblewrap 方案仍可用于满足其运行条件的其他主机。
