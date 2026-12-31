# 原生轮盘迁移与回归

## 迁移边界

|源模块与调用者|原所有权与依赖|现在的所有者|验收|
|---|---|---|---|
|`NativePetServices` → `bandori_core/native_radial.py`|常驻 Python 与 Qt 管理 QProcess、请求、锁、屏幕及共享映射|Rust `bandori-host/src/windows/radial.rs` 按角色分配请求，按需复用一个子进程|[x] 宿主、控制通道和桌面回归通过后在 `8c20c9e` 删除|
|`bandori-radial/src/chat.rs`|菜单拥有独立的 Chat 启动器、转发服务与进程代号|Rust 主机直接持有菜单和聊天，两个子进程各用自己的私有管道|[x] `b5f5262` 删除启动器和 `chat-host` 依赖，冷启动和复用既有进程均通过|
|Python 主控插件钩子与设置入口|主进程持有 Python 注册、配置、QWidget|Rust 主机和 `pet-plugin-host` 校验身份、授权与结果，换装时打开原设置页|[x] Lua 取消与改写、禁用按钮、授权失败、同名按钮和受信任原生扩展|
|原生渲染器与 `pet-ipc`|Slint 软件渲染、管道线程、映射队列|保留平台窗口，输入和输出改成有界队列，临时映射在 Windows 最后一个句柄关闭时回收|[x] Windows 实机，Linux 与 macOS 交叉检查|
|`tools/benchmarks/radial_*.py`|开发工具原来导入 Qt 运行时控制器|仅从 Qt 读取测试用显示器快照和位置，传给原生测试进程|[x] 基准和跨版本回放|

## 生命周期

```text
BandoriPet → pet-ipc 临时映射 → bandori-radial
           ← READY / ACK / STATE / LOCK / ACT
           → pet-plugin-host → 已授权插件
           → chat_process 或 settings_process
```

主机最多挂起 256 条请求。8 个槽位中 7 个可供业务消息使用，为退出保留 1 个。单条 32 KiB。只有相邻的屏幕快照可以覆盖。单个插件贡献超出剩余字节预算时跳过该项并记录告警，保留其他按钮。过期进程、错误角色、错误版本、旧请求及重复点击全部失效。配置写入失败时只同步已保存的锁定值。10 秒未取得进展的子进程被回收，下一次请求重新创建。

初测发现菜单消费者恰好占用文件锁时，主机在未收到整批回执前没有继续填充剩余槽位。修复后在每次回执或维护时重试原队首，故意不回执的隔离场景连续 25 次均收到 7 条 SHOW 和 1 条 EXIT。另一次 Windows 强制退出遗留映射已经通过 `a1ed146` 的私有临时队列修复。默认共享队列仍保持原创建规则。

## 验证

- `77101b5` 将 Qt 模拟控制器测试换为真实 Rust 主机和隔离端点。源代码和发行布局、200 次 READY 前打开、拥塞退出、无响应回收、角色切换、旧事件、锁与回滚、插件拦截、真实进程崩溃恢复均覆盖。另有对启动参数注入和过期私有聊天消息的拒绝测试。
- Windows `tests/test_native_radial.py` 25 项全部通过，单独一轮 34.60 秒。发给自己 HWND 的 Win32 消息验证透明分层窗口、按键命中、聊天启动和已有聊天聚焦，未移动用户鼠标。聊天打开后用 Lua 查询实际角色，核实由主机直接持有进程，菜单崩溃不会影响聊天。菜单与 Chat 使用 Release 二进制，桌宠和设置端点由测试夹具提供。
- 删除旧控制器并重建主机后，将轮盘、桌宠服务、插件与聊天插件测试合并，190 项全部通过，104.43 秒。日志 `.runtime/migration/plugin-radial-authority-final.log`。
- `bandori-radial` 在 Windows 的 Debug 和 Release 全目标测试各 13 项通过。含 50 次开关、动画采样、边界坐标、跨 DPI、帧长、过载、空闲不重绘。主机另有 3 项轮盘单元测试。格式与 `clippy --all-targets --no-deps -- -D warnings` 通过。
- Linux `x86_64-unknown-linux-gnu` 与 macOS `aarch64-apple-darwin` 已从 Windows 执行 `cargo check --locked --all-targets -p bandori-radial`。Linux 使用经发行签名及包散列校验的 Debian 12 Fontconfig 开发文件。未做 Linux、Wayland、macOS 实机和物理多屏热插拔验证。构建、运行和协议见[轮盘说明](../rust-radial.md)及[平台说明](../radial-platforms.md)。

## 画面回放

以 `33208ca7` 的 Qt 菜单生成测试输入，由 `tools/benchmarks/radial_visual.py` 生成开合、翻转、悬停、插件和多语言共 33 个样例。使用 `radial_capture` 在 1、1.25、1.5、2 倍缩放下重放，核对位置、透明度、中心状态和锁。初始提交 `1dbf09b` 与本次修改后的 Rust Release 逐字节比较生成的 PNG，132/132 相同。该结果表示两版 Rust 输出相同，Qt 与 Rust 绘制细节仍有差异。日志 `.runtime/migration/radial-render-comparison-final.log`。

## Windows 性能

重建 `1dbf09b` 和新版本 Release。Windows GNU x86_64，CPython 3.11.3，Qt 6.11.1，主屏工作区 1920 × 1040，DPR 1。每对交替运行两个版本自身的 `tools/benchmarks/radial_benchmark.py` 的 `bench(None, exe, 20, 5)`，各测 6 轮。每轮 20 次热开关，依次显示并关闭 10 个角色，在可见和隐藏时各采集 5 秒。表中为六轮中位数。首个可见时点取菜单中心非透明像素命中测试进程 PID，不把 STATE OPEN 当成实际可见。只测菜单进程，未包含驱动、主程序、桌宠和聊天。

第一组热重开由 7.530 毫秒变为 8.215 毫秒。初始帧可能完全透明，下一次绘制要等 6 毫秒。`e789e64` 对每次展开增加一个 1 毫秒采样点，随后仍按原来的 6 毫秒间隔和完整动画时间轴绘制。修复后重新测量整组对照如下。

|指标|初始版本|新版本|
|---|---:|---:|
|READY，毫秒|9.775|10.145|
|首次可见，毫秒|31.600|25.835|
|热重开，毫秒|7.710|3.500|
|热重开每轮中位数范围，毫秒|6.49–9.16|3.36–3.85|
|1 角色 RSS / Private，MiB|11.530 / 3.320|11.505 / 3.310|
|5 角色 RSS / Private，MiB|16.015 / 5.545|15.985 / 5.540|
|10 角色 RSS / Private，MiB|21.600 / 8.330|21.580 / 8.320|
|菜单进程数，10 角色|1|1|
|Release 文件，字节|7,127,320|6,989,061|

新版本 READY 中位数高 0.370 毫秒。进行测量时还有编译和稳定性测试，未清理系统文件缓存。新版本首次启动 READY 为 60.91 毫秒，另五次为 8.62–10.67 毫秒。初始版本同一组的范围为 8.44–17.93 毫秒。可见和隐藏时两组 CPU 时间差的中位数都为零，不能据此断言精确零开销。GPU 性能计数器没有返回实例。原始记录为隔离目录内的 `radial-{old,new}-{1..6}.json` 和 `radial-after-{old,new}-{1..6}.json`。
