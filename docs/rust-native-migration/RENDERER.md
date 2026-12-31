# 桌宠渲染器、预览与输入验收

记录日期为 2026-12-31。基准分支初始提交为 `1dbf09b`，Windows 上的隔离工作目录为 `.runtime/migration/renderer-smoke`。所有探针使用独立的临时配置、解包缓存、IPC 队列和进程，未向用户窗口投递输入，未移动系统鼠标，未改音量和系统设置。

## 迁移与生命周期

|原功能|当前调用和资源所有者|验证与清理|
|---|---|---|
|`bandori_core/pet_processes.py` 的 Qt 进程监督，`pet_process.py` 旧单模型管理|Rust 主机按模型身份管理渲染器，控制首次创建、配置切换、子进程回收与恢复|已删除 Python 调度器和未使用的单模型类。原测试的活动模型切换与重启场景迁至 `tests/test_native_pet_lifecycle.py`。旧脚本保留兼容启动参数并调用原生程序|
|父进程失效检查与可选 `--restart-command`|渲染器持有 Windows 进程句柄，每次零超时等待。Unix 区分直接父子关系与单独指定 PID。显式指定旧重启命令时仅主角色允许重启，60 秒内抑制连续尝试|旧 Release 在父进程退出码 259 的回归用例中超出 5 秒。新程序覆盖主角色、跟随者、冷却和正常退出，正常启动不再由 Python 传入重启命令。Rust 主机自身的恢复由主机负责|
|首次注册、首个位置及周期更新|渲染器在 `REGISTER` 后于同一可靠队列发送首条有效 `PEER_POS`。随后仍走高频状态通道，重新注册后重新保证首次投递|10 个桌宠、8 轮心跳的队列测试每轮 30 条可靠消息，低于 macOS 32 槽限制。检查首次位置的顺序和去重、写失败后待重试状态|
|设置模型预览|Python Qt 控件只负责选择与显示。原生渲染器输出临时文件，独立 QProcess 持有退出和回收责任|移除无调用的旧 Live2D 模块注入、阻塞等待。快速切换、关闭、异常重载、真实 Live2D/Pixel/VRM 预览均覆盖，预览测试 6 项通过|

## 平台与输入审计

- Windows/X11 以物理屏幕原点为锚点转换局部坐标和 DPI，保留虚拟桌面负坐标。X11 读取 RandR、XSettings 和资源数据库，支持 `WINIT_X11_SCALE_FACTOR`。macOS 在主线程获取 NSScreen 和坐标，跨线程请求有超时。Wayland 读取 wl_output 与 xdg-output，全局光标和可用工作区缺失时显式表示未知。
- Windows `pet-platform` 与 `pet-window` 单元测试分别通过 8、35 项。已使用隔离 Linux sysroot 和 Apple 目标检查 Rust 编译。未在真实 X11、Wayland、macOS 设备上验收，未模拟真实操作系统多显示器切换。
- Windows 软件适配器在部分旧版 DXC 环境中创建 wgpu 内部验证管线会触发访问冲突。使用本机调试器定位至 WARP 路径后，在软件适配器上选用系统 FXC，保留 wgpu 验证。原 DirectComposition 测试连续执行 5 次通过。首次全套渲染测试在 Debug 和 Release 各通过 153 项，显式执行了原有默认忽略的 GPU 测试。后续单独检查真实模型的首帧透明度。

## 复验记录

- `tests/test_native_chat_plugins.py`、`tests/test_plugin_lifecycle.py`、`tests/test_native_backend.py` 和 `tests/test_parent_death_watch.py` 使用当前构建隔离复验，46 项通过。不能混用旧 Qt 版测试、旧渲染二进制和新 Rust 主机。
- 初轮交互试验在 Live2D、Pixel、最小 VRM0/1 上硬件渲染均通过，软件适配器上的 Live2D 真实模型读取到全透明像素。旧、新 Release 各轮均可复现。仅收到首帧呈现通知无法代表模型非空，探针还应检查渲染器自身快照的 Alpha 通道。
