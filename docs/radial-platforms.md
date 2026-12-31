# Linux 和 macOS 的原生环形菜单

`bandori-radial` 使用同一套 Slint 软件渲染组件。每个打开的菜单有独立的输入状态和原生窗口。窗口按角色分配，字体、按钮缓存和事件循环在进程内共享。菜单不创建 GPU 设备，也不依赖桌宠的渲染帧率。

桌面服务在 `SHOW` 时传入各输出的名称、逻辑边界、可用工作区、缩放比例和当前指针位置。显示器或工作区变化时，`SCREENS` 更新这些数据。菜单只约束实际按钮的范围，允许动画留白超出工作区。坐标和协议细节见 [Rust IPC](rust-ipc.md)。

## 窗口和输入

| 平台 | 如何呈现 | 如何定位及关闭 |
| --- | --- | --- |
| X11 | 无边框的 override-redirect 弹窗使用 32 位 ARGB 像素格式和可复用的服务器端 pixmap。SHAPE 输入区包含每个 80 × 80 的按钮和半径 40 的中心。 | 通过 RandR 找到显示器原点，只缩放相对于该原点的偏移。透明的空隙允许下层应用接收点击。 |
| Wayland | 每个可见菜单占用对应工作区的透明顶层窗口。最多两张预乘 ARGB 的 `wl_shm` 缓冲交替使用，只写入菜单及其旧位置。 | 合成器伴侣负责工作区定位。窗口内的空白处接收点击并关闭菜单。关闭后销毁顶层窗口和对应输入区。 |
| macOS | 应用采用 Accessory 激活策略。无阴影的 NSWindow 通过 `orderFrontRegardless` 显示，CALayer 禁用隐式过渡。CoreGraphics 释放图像后才复用底层内存。 | 使用 AppKit 桌面点和主屏幕高度转换纵坐标。Retina 比例只用于渲染和局部命中。 |

X11 和 macOS 不抓取全局输入。仅在菜单可见时，每 25 毫秒检查一次前三个鼠标按钮，忽略打开时仍按下的按钮，松开后才能触发外部关闭。无动画、内容更新或窗口损坏时不重绘。所有菜单关闭后，事件循环等待下一条平台事件或 IPC 唤醒。

X11 的逐像素透明需要合成器。Xvfb 等没有合成器的环境使用 SHAPE 外形掩码避开不透明的矩形背景，半透明边缘和阴影会有差异。

## Wayland 伴侣

按 [原生 Wayland](WAYLAND_NATIVE.md) 安装 KWin 脚本或 GNOME Shell 扩展。环形菜单以 `io.github.bandoripet.BandoriPet` 为应用 ID，标题包含进程号、随机令牌、独立的窗口标识和 `radial_overlay` 角色。菜单复用支持多个窗口的 `io.github.bandoripet.PetWayland1` 接口。KWin 通过 `Exchange` 获取本次放置位置，GNOME 在 `CompanionReady` 后接收 `SurfaceUpsert` 并将窗口置于游戏覆盖层。

鼠标的桌面逻辑坐标可用时，菜单以点击点为中心。否则 `output_center` 根据 `screen_name` 选择工作区，名称失效时使用主屏幕。Wayland 客户端无法自行指定普通顶层窗口的全局原点。缺少伴侣或会话总线时，实际显示器、窗口层级和焦点仍由合成器决定。菜单不切换到 XWayland。

## 从源码验证

在仓库根目录按 [快速开始](../README.md) 准备开发环境。Linux 编译需要 pkg-config 和 Fontconfig 开发文件。要检查彩色表情和中文标签，在 Linux 上安装 Noto Color Emoji 和 Noto Sans CJK。

```sh
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-lua-worker
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-host --example runtime_peer
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p pet-plugin-host --example plugin_test_host
cargo build --release --locked --manifest-path native/chat/Cargo.toml -p bandori-radial
cargo test --locked --manifest-path native/chat/Cargo.toml -p bandori-radial
export BANDORI_RUST_RADIAL_EXE="${CARGO_TARGET_DIR:-$PWD/native/chat/target}/release/bandori-radial"
python -m pytest -q tests/test_native_radial.py
```

桌面测试需要图形会话。在 Linux 无显示器环境，可用 `xvfb-run -a` 启动测试。它覆盖 X11 路径，无法验证合成透明、Wayland 伴侣或 AppKit。需要单独验证原生 Wayland 时，先按[原生主机构建步骤](rust-radial.md)构建 Release 版本。在已登录的 Wayland 会话中使用以下命令。

```sh
env -u DISPLAY native/pet_backend/target/release/BandoriPet --root .
```

1. 在主屏及副屏靠近四角的位置右键，检查按钮是否完整、空隙是否透明。移动到缩放比例不同的屏幕，重复打开并核对命中位置。
2. 点击中心切换拖动锁定，检查角色之间的状态同步。菜单展开过程中重开，确认上一次关闭不会影响新菜单。
3. 在空白区域点击，确认窗口和输入区消失。关闭角色或退出主程序后，确认没有残留的菜单和子进程。
4. 在 Plasma 检查任务栏和焦点。在 GNOME 检查覆盖层行为。在 macOS 检查 Dock、跨屏位置、Retina 锐度和首次点击。
