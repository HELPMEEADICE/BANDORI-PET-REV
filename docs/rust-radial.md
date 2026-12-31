# Rust + Slint 环形菜单

菜单与桌宠、聊天同受 Rust 主机管理。按 [README](../README.md) 准备模型、平台依赖以及按需打开的设置和插件组件。下面从仓库根目录构建原生程序，示例使用默认的 Cargo 目标目录。Windows 使用同名的 `.exe` 文件。

```sh
cargo build --release --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-pet-native -p bandori-lua-worker -p bandori-wasm-worker
cargo build --release --locked --manifest-path native/chat/Cargo.toml -p bandori-radial -p bandori-chat
native/pet_backend/target/release/BandoriPet --root .
```

发行包使用程序目录内的 `bandori-radial[.exe]`。开发模式在程序目录没有此文件时读取 `BANDORI_RUST_RADIAL_EXE`，未指定时搜索 `CARGO_TARGET_DIR` 或 `native/chat/target` 下的构建产物。优先查找主程序所用的构建配置，然后再检查另一种配置。运行时不会调用 Cargo。

## 调用链

1. 桌宠在右键时捕获点击位置和显示器信息，向主程序发送 `context_menu`。主程序根据角色、像素资源、语言和插件贡献构造按钮列表。
2. `bandori-host/src/windows/radial.rs` 按需启动一个菜单进程，每个角色可持有一个窗口。移除角色时释放对应窗口。菜单进程崩溃后的下一次请求会创建新的菜单进程。
3. 子进程通过 `pet-ipc` 接收命令，使用私有管道唤醒和回传事件。UI 线程只处理已读出的命令。进程代号、角色和单调递增的请求序号共同确定回调归属。详见 [命令、回执和退出约定](rust-ipc.md#环形菜单独立通道)。
4. 主机分发动作、像素模式和换装请求。换装时按需打开原有的 Python + Qt 设置窗口。中心锁为全局配置，写盘成功后广播，失败时恢复已保存值。插件沿用 [菜单贡献接口](PLUGIN_SYSTEM.md)。

## 从菜单打开聊天

- 点击聊天按钮后，菜单发送 `ACT`。主机只接受当前角色、请求和已打开窗口的有效点击。每次请求至多执行一次动作。插件可通过 `radial.action.before` 取消或改写为已启用动作，无法改变角色或启动参数。
- 主机使用当前角色、该角色的最后一条桌宠位置以及活跃群聊角色列表启动 `bandori-chat`，发行版使用同目录的 `chat_process`。首次启动传入 `--start-private-chat`。主窗已存在时，主机向其私有管道发送 `focus`。主聊天窗口和 Compact 保留单独的实例锁。
- 聊天与菜单是同级子进程。菜单收起或崩溃后，聊天仍归 Rust 主机独立管理。菜单没有启动聊天进程或转发聊天服务请求的权限。旧客户端的 `SHOW.chat` 字段被忽略，独立协议客户端在当前点击后发送 `CHAT` 只会得到一次 `CHAT_ERROR`。
- 主机收到聊天请求后按原权限模型访问服务和插件。对话数据和插件凭证不经过菜单。

## 组件和几何

`native/chat/crates/bandori-radial` 与聊天共享工作区、Rust 最低版本和 Slint 版本。菜单独立构建不需要 WGPU。Windows 使用单个 UI 线程的消息循环，Linux 和 macOS 使用 winit。平台适配层将原生输入转为相对菜单的逻辑坐标。

| 模块 | 职责 |
| --- | --- |
| `geometry.rs` | 从点击输出的原点换算偏移，只限制按钮和中心的可见范围。以顶部为首项，顺时针均匀分布，半径 110，坐标向零截断 |
| `animation.rs` | 根据单调时钟生成按钮位置和透明度、中心缩放及锁切换时点 |
| `host.rs` | 每个角色的视图、请求、指针、按下目标、锁定、重开和关闭状态 |
| `radial.slint`、`render.rs` | 80 × 80 按钮组件，380 × 380 菜单场景，按按钮内容、悬停和缩放缓存图层，复用 Slint 软件渲染器 |
| `paint.rs`、`emoji.rs` | 阴影、径向渐变、描边、高光和系统彩色字形。Windows 标签使用 Microsoft YaHei UI，Emoji 优先使用 Segoe UI Emoji |
| `ipc.rs`、`platform/` | 映射和管道、父进程监控、窗口呈现、外部点击和平台事件 |

按钮按 80 × 80 子控件矩形命中，重叠时选择最上层。中心要求距离严格小于 40。禁用项保留区域和禁止光标。圆形按钮左键释放时提交动作，中心在按下时启动锁动画。悬停直接换色。打开时已按下的鼠标按钮松开后，才开始检测外部点击。

| 时间轴 | 按钮移动 | 按钮透明度 | 中心 |
| --- | --- | --- | --- |
| 展开 | 180 ms，OutBack | 130 ms，线性 0 → 1 | 150 ms，OutBack，缩放为 0.72 + 0.28 × 进度 |
| 收起 | 120 ms，InBack | 80 ms，线性 1 → 0 | 100 ms，InBack，从当前展开进度收起 |
| 锁切换 | 不移动 | 不变化 | 180 ms，InOutCubic，中点切换锁，透明度 1 → 0 → 1，缩放 1 → 0.84 → 1 |

Back 系数为 1.70158。收起从当前位置减去完整目标偏移，重开会废弃原请求的动画。没有变化时不提交新画面。窗口全部隐藏后事件循环无限期等待唤醒。

## 透明窗口和验证

Windows 在创建窗口前启用 Per-Monitor V2。使用 WS_EX_LAYERED、WS_EX_NOACTIVATE、WS_EX_TOOLWINDOW 和置顶样式。首次显示前把预乘 BGRA、物理大小和位置一起交给 UpdateLayeredWindow。透明像素由系统穿透，缓冲和 HWND 可跨开关复用。可见时每 25 ms 采样外部点击及 Escape。原生菜单无需全局鼠标钩子。

[Linux 和 macOS](radial-platforms.md) 说明了 X11 的 ARGB 与 SHAPE、Wayland 工作区覆盖层与合成器伴侣，以及 AppKit 点坐标与 Retina。单机测试区分几何模拟、离屏截帧与桌面实测。复现命令和环境限制见 [视觉回归与性能基准](benchmarks/radial-menu.md)。
