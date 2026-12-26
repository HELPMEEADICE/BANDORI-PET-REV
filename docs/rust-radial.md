# Rust + Slint 环形菜单

在仓库根目录按 [README](../README.md) 准备主程序的 Python 环境和 Rust 扩展。构建菜单后运行桌宠。

```sh
cargo build --release --locked --manifest-path native/chat/Cargo.toml -p bandori-radial
python main.py
```

源码启动时优先使用 `BANDORI_RUST_RADIAL_EXE` 指定的文件，否则从 `CARGO_TARGET_DIR` 或 `native/chat/target` 的 release、debug 目录依次查找。启动器不会调用 Cargo。发行包只查找程序目录内的 `bandori-radial[.exe]`。缺失时源码用户重新运行上面的命令，发行包用户重新安装同架构的完整程序。

## 调用链

1. 宠物后端在右键时捕获点击位置和显示器信息，向主程序发送 `context_menu`。主程序根据角色、服装、像素资源、当前语言和插件贡献构造按钮列表。
2. `bandori_core/native_radial.py` 延迟启动一个子进程。每个角色可以同时持有一个窗口。角色移除会释放对应窗口，意外退出后的下一次请求会启动新的菜单进程。
3. 子进程通过 `pet-ipc` 接收命令，使用私有管道唤醒和回传事件。主线程只处理已读出的命令。角色、请求序号和子进程实例共同确定回调归属。详见 [命令、回执和退出约定](rust-ipc.md#环形菜单独立通道)。
4. `NativePetServices` 调用原有聊天、换装、动作和模式切换入口。中心锁为全局配置，写盘成功后广播，失败时恢复已保存值。插件拦截和声明式贡献留在 Python 主进程。直接安装 QWidget 的旧原生插件需要改用 [菜单贡献接口](PLUGIN_SYSTEM.md)。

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
