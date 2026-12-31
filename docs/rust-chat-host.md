# Rust + Slint 聊天进程

新版使用同一份 Rust + Slint 程序。主窗口以 `--chat` 运行，所有角色的迷你气泡共用一个独立的 `--compact` 进程。桌面主程序负责创建子进程、提供初始实例绑定与显示器信息、处理已认证的外部服务请求并在退出时回收子进程。迷你气泡直接读取原生位置广播。语音工作线程按播放进度向 Rust 路由器发布口型。两个聊天进程都不加载 PySide6 或 Python 聊天插件。

## 从源码启动

`BandoriPet` 和聊天进程都是 Rust 程序。首次向导、设置窗口及 Python 插件按需使用独立的 Python 环境，开发依赖和原生绑定安装方法见[快速开始](../README.md)。Linux 源码构建需要 pkg-config 和 Fontconfig 开发文件。下面的 Windows PowerShell 示例从仓库根目录构建两个工作区，并通过主机的 `--chat` 选项请求打开聊天窗口。

```powershell
cargo build --locked --release --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-pet-native -p pet-assets -p bandori-wasm-worker -p bandori-lua-worker
cargo build --locked --release --manifest-path native/chat/Cargo.toml -p bandori-chat -p bandori-radial -p pet-agent-cli
.\native\pet_backend\target\release\BandoriPet.exe --chat
```

源码模式下，主机默认在 `native/chat/target` 下优先选择与自身构建模式一致的程序。设置 `CARGO_TARGET_DIR` 后，主机及聊天程序都从指定目录运行，主机需加上 `--root` 指向仓库根目录。上例采用 Cargo 默认路径。调试时可单独替换聊天程序。

```powershell
cargo build --locked --manifest-path native/chat/Cargo.toml -p bandori-chat
$env:BANDORI_RUST_CHAT_EXE = (Resolve-Path native/chat/target/debug/bandori-chat.exe).Path
.\native\pet_backend\target\release\BandoriPet.exe --chat
```

聊天只使用 Rust 入口。程序缺失时，启动器会提示如何构建或重新安装。打包流程自动从聊天工作区构建发布程序，Windows 发布包使用 `chat_process.exe`，其他平台使用 `chat_process`。发布包只使用随包提供的程序。主窗、附属弹窗和迷你气泡均已移除旧的 Python 实现。

## 进程边界

- 主窗可用 `--headless` 启动，收到焦点请求后显示。主窗和气泡各持有单独的锁。设置页导入聊天库前会检查两把锁。
- [环形菜单](rust-radial.md#从菜单打开聊天)把有效点击作为 `ACT` 返回 Rust 主机。主机统一管理菜单和托盘发起的聊天请求，在已有聊天进程上发送 `focus`，否则以 `--start-private-chat` 启动独立主窗。主窗与菜单为同级进程，菜单崩溃不会关闭现有聊天窗口。
- 主窗在 `ready` 中声明 `focus_ack`。Rust 主机为每次 `focus` 分配序号，窗口实际呈现后返回同序号的 `focused`。窗口隐藏前会发送 `closing`，主机只重发尚未确认的最新聚焦请求。若旧进程正在退出，主机等待旧进程释放锁后再创建新窗口。插件调用和外部消息等具有副作用的操作不会自动重发。
- 主机传递资源目录、数据目录、父进程 PID 与四条共享队列路径。角色动作、设置变化、聊天交互状态和历史更新沿用[现有共享队列](rust-ipc.md)。历史通知只包含角色、用户标识和会话编号，接收端从 SQLite 读取。
- `--stdio` 启用私有管道，收发以换行分隔的 UTF-8 JSON，每帧最多 2 MiB。气泡展示结果按请求编号确认，只有成功显示后才计入冷却和朗读。已显示但未保存的回复会在发送下一条消息前检查会话和历史尾部，再尝试补写。
- 桌面主程序保留 Android 的 TLS、配对、设备撤销和权限检查。聊天进程核对当前用户，拒绝读取其他用户的历史。仅有已连接的设备时才轮询状态。支持 `state.get`、`history.list`、`history.messages`、`history.delete_conversation`、`chat.select`、`chat.new`、`chat.send`、`chat.stop`、`chat.retry` 和 `tts.replay`。
- 手机消息与桌面消息共用角色记忆和关系更新。手机端不能执行桌面插件命令、上传附件或启用模型工具。保存回复后，仅处理回复中的角色动作标签。手机语音使用一次性流标识绑定到已认证设备，先在 Rust 进程合成完整 WAV，再由伴侣服务器分段发送 PCM。单次 WAV 限 16 MiB。手机发起对话时，`companion_tts_routing=both` 也会在桌面排队朗读，两个播放端各自缓冲。
- 托管插件通过原有权限系统访问 `chat.info`、`chat.send`、`chat.message.local` 和 `chat.interrupt`。支持 `chat_action` 按钮、命令、消息事件和已授权的托管模型工具。命令在消息前置钩子之后匹配。工具清单通过主程序的私有管道传递，执行前再次核对用户和插件授权。取消会中止聊天进程等待，已交付给第三方插件的操作可能继续完成。旧的 Python 原生聊天入口不再加载。插件应迁移到 [托管插件接口](PLUGIN_SYSTEM.md)。
- 主程序退出、私有管道断开或父进程消失时，聊天进程退出。启用迷你气泡时，主窗关闭后气泡仍可独立工作。

## 原生模块

`native/chat` 有独立的 Cargo 工作区和锁文件。它通过路径依赖复用 `native/pet_backend` 的配置、数据库、资产、音频、记忆、调度、进程和 IPC 库。聊天构建不需要编译宠物渲染器，宠物后端的默认构建也不包含聊天程序。

| 路径（相对 `native/chat/crates`） | 职责 |
| --- | --- |
| `bandori-chat` | 双模式入口、窗口生命周期、输入操作、消息渲染和异步结果分发 |
| `chat-ui` | Slint 组件、图标、头像和离线截图示例 |
| `chat-core` | 按身份和对话管理草稿、气泡位置和显示计时 |
| `chat-host` | 进程锁、父进程监测、共享队列和私有管道 |
| `chat-services` | SQLite 历史、附件、消息生成、对话上下文、工具权限和会话状态 |
| `pet-agent` | 角色提示、情绪、记忆、视觉、用量、模型测试和外部消息 |
| `pet-agent-cli` | AI 事件、Codex 交接和两个内置 MCP 服务 |
| `pet-speech` | 语音请求、解码、播放及口型更新 |

聊天程序直接链接固定版本的 [SenseVKoice](https://github.com/HELPMEEADICE/SenseVKoice)。普通聊天和迷你气泡从 PortAudio 采集语音，转换为 16 kHz 单声道 PCM 后交给进程内的推理线程。流式预览按语段更新，只有最终结果能写入输入框。自动发送的语音消息没有电脑操作权限。模型按需加载，空闲两分钟后释放。

设置页在线时通过主机的 `audio.list_devices` 查询录音设备，离线时可用独立的 `--asr-microphones --stdio` 进程直接查询 PortAudio。两种方式都无需打开录音流。另有两种启动模式通过私有管道提供测试功能。`--asr-devices --stdio` 返回 SenseVKoice 枚举的 Vulkan 显卡，无需加载模型或打开麦克风。`--asr-test --stdio` 收发试录参数、停止和取消指令、设备名及识别事件。这些模式均不打开聊天窗口和数据库。

`asr_microphone` 默认为 `default`，也可以保存设备列表返回的 `mic:…` 标识。Windows 优先列出 WASAPI 录音端点，使用端点 ID 匹配。缺少端点 ID 的后端按音频接口、设备名和同名设备顺序区分。每次录音时解析输入，切换麦克风无需重新加载识别模型。试录读取界面当前选择，两种聊天窗口读取已保存的配置。指定设备打开失败时，采样率和声道重试仍限定在同一设备上。

`asr_device` 默认为 `auto`，也可设为 `cpu` 或设备列表返回的 `vulkan:…` 标识。标识包含厂商、型号和驱动提供的 PCI 地址。若无法区分同型号显卡，则按它们在同型号设备中的顺序编号。聊天进程在加载时重新匹配显卡索引，设备选择改变时会重建识别器。只有自动模式允许回退到 CPU。

语音识别无需监听端口，模型由用户在设置页单独下载。见 [语音输入指南](../ASR_VOICE_INPUT_GUIDE.md)。

实际播放和录音需要音频动态库和设备。Windows 源码模式下，Rust 主机检查仓库内 `venv` 或 `.venv` 的 `soundfile` 和 `sounddevice` 所带的 libsndfile 与 PortAudio，核对路径和 PE 架构后将 DLL 路径传给原生子进程。此过程无需启动解释器。也可以按 `pet-speech/src/voice/windows_audio.rs` 列出的布局放置独立 DLL。正式安装包直接使用自身 `lib` 目录内的动态库。更新动态库后需重启桌宠。

## 附件

主窗支持选择或拖入本地文件。Windows 上还可以从浏览器把网页图片直接拖进主窗。松开鼠标后，输入区显示下载进度，校验成功的图片会出现在当前草稿的附件栏。下载时可以继续编辑，完成后再点击发送。切换会话、切换用户或关闭窗口会取消尚未完成的导入。

Windows 使用 OLE 获取本次拖放提供的 HTML、网址和文件列表。带链接的图片优先使用图片本身的地址，重复地址只导入一次，每次最多处理 10 张。纯文本仅接受带图片扩展名的 HTTP(S) 地址。浏览器明确提供的图片地址可以没有扩展名。

Rust 进程只从公网下载，不携带浏览器的登录信息。每次重定向都重新校验目标，最多跟随 5 次。单张限时 12 秒，最多 16 MiB、2500 万像素，单边不超过 16384 像素。支持 PNG、JPEG、WebP 和 GIF，按实际解码格式保存到 `chat_attachments`。需要登录或禁止外部下载的图片可以先保存到本地，再添加附件。

## 电脑操作

主窗 Rust 进程读取现有的电脑操作设置。总开关 `computer_use_enabled` 默认关闭。开启后，只有用户从主窗口编辑器直接提交且正文和附件未被插件改写的请求可以提供这些工具。自动聊天、重试、迷你气泡、手机和插件发送的消息没有这个入口。为了隔离屏幕内容，具备电脑操作权限的请求不同时向模型提供 MCP 和托管插件工具。网页搜索和电脑操作按本轮第一次调用互斥。再次发出包含屏幕观察结果的模型请求前，会重新核对授权。

| 权限 | 允许的操作 |
| --- | --- |
| `computer_use_allow_screenshot` | 获取当前桌面截图 |
| `computer_use_allow_mouse` | 移动、单击、双击、滚动 |
| `computer_use_allow_keyboard` | 输入文字、按键组合 |
| `computer_use_allow_clipboard` | 写入剪贴板 |
| `computer_use_allow_wait` | 等待 |

授权截图时，画面可能包含整个桌面的敏感信息。截图会交给已配置的模型处理。开启辅助视觉回退时，由辅助模型生成观察结果。`computer_use_send_screenshots` 控制其他动作完成后是否附上新截图，关闭它仍允许调用已授权的独立截图工具。要禁止截图，请关闭截图权限。`computer_use_auto_detect` 调整模型收到的意图提示。权限开关独立生效。

每次动作前都会检查当前配置和取消状态。停止生成或关闭主窗口会取消正在进行的本机电脑操作请求，已经执行的输入无法自动撤回。切换会话、用户或关闭窗口后，旧编辑器中尚未处理的输入会失效。伴侣服务保持运行时，关闭主窗口不打断手机发起的请求。

截图和输入、剪贴板工具的原始参数不写入工具历史。模型在回复中复述的屏幕内容会作为普通聊天文字处理，可能保存在聊天记录中，也可能按当前设置供已配对设备、授权插件、记忆和语音服务使用。

截图、PNG 编码与坐标映射由 [pet-screen](rust-screen.md) 提供。Windows 使用虚拟桌面物理像素，Linux 聊天后端限本地 X11，macOS 后端限主显示器。布局变化后需要重新截图。等待模型收到本批工具的截图后，才能用该图的坐标操作鼠标。

## 隔离验证

```powershell
python tools/build_test_artifacts.py
cargo build --locked --manifest-path native/chat/Cargo.toml -p bandori-chat
cargo test --locked --manifest-path native/chat/Cargo.toml --workspace --all-targets
# Windows 要求每个 Slint 事件循环运行在独立进程内
foreach ($case in "interactions", "dictation", "direct_composition", "resize_grip", "interrupted_resize") {
    cargo test --locked --manifest-path native/chat/Cargo.toml -p bandori-chat "desktop::windows_tests::chat_window_$case" -- --ignored --exact
    if ($LASTEXITCODE) { throw $case }
}
python -m pytest -q tests/test_native_chat.py tests/test_chat_runtime.py tests/test_screen_round.py tests/test_chat_reopen.py
$env:BANDORI_CHAT_TEST_EXE = (Resolve-Path native/chat/target/debug/bandori-chat.exe).Path
python -m pytest -q tests/test_native_chat_processes.py
```

`chat_window_interactions` 和双进程测试需要可创建窗口的 Windows 桌面，会短暂显示测试窗口。测试使用临时目录中的配置、数据库、共享队列及仅监听回环地址的模拟流式与语音服务，不读取实际用户的聊天记录，不访问外部模型。未设置测试程序路径时，该测试会被跳过。这些测试覆盖启动、通信、回执、取消、权限和关停。另请按[视觉回归说明](../tools/chat_visual/README.md)执行 18 个场景、三档缩放、两种主题的独立截图比较。窗口和已测控件的物理位置匹配后，还需检查字体、阴影、边缘和透明合成的像素差异。
