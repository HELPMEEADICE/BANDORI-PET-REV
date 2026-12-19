# Windows 原生聊天进程

新版使用同一份 Rust + Slint 程序。主窗口以 `--chat` 运行，所有角色的迷你气泡共用一个独立的 `--compact` 进程。桌面主程序负责创建子进程、提供桌宠坐标、转发已认证的外部服务请求并在退出时回收子进程。两个聊天进程都不加载 PySide6 或 Python 聊天插件。

## 从源码启动

在仓库根目录使用 PowerShell。主程序原有的 Python 环境和原生扩展仍需可用。

```powershell
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-chat
$env:BANDORI_RUST_CHAT = "1"
$env:BANDORI_RUST_CHAT_EXE = (Resolve-Path native/pet_backend/target/debug/bandori-chat.exe).Path
python main.py
```

源码默认沿用原有入口。移除两个环境变量并重启即可切回。未指定可执行文件时，启动器依次检查 `target/release` 和 `target/debug`。显式启用后找不到程序会报错，不会自动改用 Python 窗口。

使用现有 Windows 打包流程时，先设置 `BANDORI_RUST_CHAT=1`。构建脚本会把 Rust 发布程序放到 `chat_process.exe`，并写入 `rust-chat-v1.marker`。这种构建产物直接使用原生入口。旧版发布包不含标记，不能通过环境变量把旧版程序当作新版使用。

## 进程边界

- 主窗可用 `--headless` 启动，收到 `FOCUS_CHAT` 后显示。主窗和气泡各持有单独的锁。设置页导入聊天库前会检查两把锁。
- 启动器传递资源目录、数据目录、父进程 PID 与四条共享队列路径。角色动作、焦点、设置变化、聊天交互状态和历史更新沿用 [现有共享队列](rust-ipc.md)。历史通知只包含角色、用户标识和会话编号，接收端从 SQLite 读取。
- `--stdio` 启用私有管道，收发以换行分隔的 UTF-8 JSON，每帧最多 2 MiB。气泡展示结果按请求编号确认，只有成功显示后才计入冷却和朗读。已显示但未保存的回复会在发送下一条消息前检查会话和历史尾部，再尝试补写。
- 桌面主程序保留 Android 的 TLS、配对、设备撤销和权限检查。聊天进程核对当前用户，拒绝读取其他用户的历史。仅有已连接的设备时才轮询状态。支持 `state.get`、`history.list`、`history.messages`、`history.delete_conversation`、`chat.select`、`chat.new`、`chat.send`、`chat.stop`、`chat.retry` 和 `tts.replay`。
- 手机消息与桌面消息共用角色记忆和关系更新。手机端不能执行桌面插件命令、上传附件或启用模型工具。保存回复后，仅处理回复中的角色动作标签。手机语音使用一次性流标识绑定到已认证设备，先在 Rust 进程合成完整 WAV，再由伴侣服务器分段发送 PCM。单次 WAV 限 16 MiB。暂未实现手机与桌面同时播放。
- 托管插件通过原有权限系统访问 `chat.info`、`chat.send`、`chat.message.local` 和 `chat.interrupt`。支持 `chat_action` 按钮与消息事件。旧的 Python 原生聊天入口不再加载。插件应迁移到 [托管插件接口](PLUGIN_SYSTEM.md)。
- 主程序退出、私有管道断开或父进程消失时，聊天进程退出。启用迷你气泡时，主窗关闭后气泡仍可独立工作。

## 隔离验证

```powershell
cargo test --locked --manifest-path native/pet_backend/Cargo.toml -p chat-host -p bandori-chat
python -m pytest -q tests/test_native_chat.py tests/test_chat_runtime.py tests/test_screen_round.py
$env:BANDORI_CHAT_TEST_EXE = (Resolve-Path native/pet_backend/target/debug/bandori-chat.exe).Path
python -m pytest -q tests/test_native_chat_processes.py
```

最后一项需要可创建窗口的 Windows 桌面，会短暂显示测试气泡。测试使用临时目录中的配置、数据库、共享队列及仅监听回环地址的模拟流式与语音服务，不读取实际用户的聊天记录，不访问外部模型。未设置测试程序路径时，该测试会被跳过。这些测试覆盖启动、通信、回执、取消、权限和关停，不验证像素级还原。
