# 环形菜单回归与性能实测

基线为 `33208ca7ce234b89d94c5333ecf4f2f558a01449`。使用旧版独立 Git 工作树与同一台 Windows 10 19045 x86-64 笔记本，32 个逻辑处理器，2560 × 1600 单屏，系统缩放 150%，刷新率 240 Hz。旧版运行 CPython 3.14 和 PySide6 6.11.1 源码，新版运行 Rust stable GNU 的锁定 Release 构建。两边使用同一套 Python IPC 扩展和相同四个菜单项，插件服务未连接。测试只统计菜单子进程，不包含主程序、聊天窗口或桌宠后端。

## 真实桌面与进程

三次独立运行，每轮按顺序启动旧版和新版，各自完成 20 次热开关和 10 个角色依次打开、关闭。表中取三轮中位数，原始读数保存在 [Windows 实测数据](radial-windows.json)。进程冷启动从创建进程前计至 READY，没有清空系统文件缓存。首次可见从测试驱动创建队列前计至 Windows 在菜单中心首次命中该子进程的非透明像素。热开从提交 SHOW 前计时。驱动约每 1 ms 查询一次，未包含硬件鼠标、桌宠到主程序的消息传递或屏幕扫描输出。STATE OPEN 表示请求已被接收，未用作可见时点。

| 度量 | PySide6 | Rust + Slint |
| --- | ---: | ---: |
| 冷启动至 READY | 213.92 ms | 7.04 ms |
| 首次请求至可命中 | 295.16 ms | 26.74 ms |
| 再次打开 | 30.10 ms | 7.53 ms |
| 连续开关 CPU | 2.91% | 2.54% |
| 可见静止 CPU | 0.00% | 0.00% |
| 隐藏 CPU | 0.00% | 0.00% |
| 首次收起，工作集 / 私有 (MiB) | 75.02 / 42.42 | 13.56 / 5.34 |
| 单角色再开关 20 次，工作集 / 私有 (MiB) | 76.59 / 43.69 | 13.69 / 5.45 |
| 5 角色，工作集 / 私有 (MiB) | 376.93 / 213.49 | 23.68 / 10.43 |
| 10 角色，工作集 / 私有 (MiB) | 751.61 / 425.16 | 36.18 / 16.67 |
| 1 / 5 / 10 角色的菜单进程数 | 1 / 5 / 10 | 1 / 1 / 1 |

CPU 以单个逻辑核为 100%，按进程用户时间与内核时间的增量计算。静止和隐藏分别采样 5 秒，0 表示未观察到超过计时分辨率的增量。循环 CPU 包含展开、等待、收起及 IPC。后台负载会影响结果，单次读数不能作为稳定上限。旧版循环 CPU 三次分别为 44.03%、2.90%、2.91%，新版为 2.54%、0.93%、3.49%。旧版首轮为明显离群值，无法据此声称稳定降低了 CPU。Windows GPU 计数器没有返回两种菜单的独立显存实例，显存未测量。桌面合成器开销未计入。

内存为关闭后保留的进程工作集和私有字节，工作集求和可能重复计算多个进程的共享页。旧版每个用过的角色保留一个进程，新版保留一个进程和可复用的角色窗口。另有 10 个角色同时打开、快速重开、拔除角色、子进程崩溃及父进程异常退出的集成测试。

## 视觉与动画

每个缩放比例运行 33 个场景，共 132 对图片。使用 Windows Qt 平台插件加载真实系统字体，调用原动画组的 `setCurrentTime`，再调用 `QWidget.grab()` 得到带透明通道的原始画面。Rust 读取相同的菜单内容、时间点和缩放，走和桌面程序相同的 Slint 场景与缓存。比较程序仅在断言位置、透明度、中心缩放和锁定值后保存新画面。两边均在深灰和浅灰背景下合成。生成的三联图依次为 Qt、Slint 和四倍放大的绝对误差。

- 展开、收起、锁切换分别采样 0%、10%、25%、50%、75%、90%、100%。共 84 对动画截图。其余覆盖四个按钮和中心悬停、已锁和未锁、三至五项、插件禁用项、不同角色标识、简中、繁中、英、日、韩、俄文。
- 132 组状态断言全部通过。对 Qt 观察到的规则是淡入阶段先把整块按钮贴图取整到物理像素，完全不透明后直接在分数坐标绘制。保留四分之一像素相位后，125% 展开轮廓 IoU 从 98.58% 提高到 99.81%。
- 下表的 IoU 在完全展开时对 alpha ≥ 128 的区域计算。误差为两幅图片非透明区域并集内的平均绝对误差，通道范围为 0 至 255。文字字重、字形栅格、Emoji 位图重采样、徽章与描边抗锯齿仍有差异。

| 缩放 | 轮廓 IoU | Alpha 误差 | 深背景 RGB 误差 | 浅背景 RGB 误差 |
| --- | ---: | ---: | ---: | ---: |
| 100% | 99.67% | 1.13 | 4.79 | 4.66 |
| 125% | 99.81% | 0.47 | 4.33 | 4.35 |
| 150% | 99.83% | 0.30 | 4.36 | 4.38 |
| 200% | 99.90% | 0.28 | 2.57 | 2.61 |

### 动画单帧离屏绘制时间

每个比例取 3 条时间轴各 5 个非端点状态，每个状态在首次绘制后再绘制 12 次，共 180 次。Qt 测量抓取控件及转换图像，Rust 测量绘制到复用的 RGBA 缓冲区。未包含 PNG 编码、窗口提交、垂直同步或系统合成。这是热缓存的绘制成本，不能据此推算实际显示帧率。

| 缩放 | Qt 中位数 / P95 (ms) | Slint 中位数 / P95 (ms) |
| --- | ---: | ---: |
| 100% | 0.858 / 1.195 | 0.121 / 0.148 |
| 125% | 1.885 / 2.419 | 0.182 / 0.226 |
| 150% | 1.984 / 2.515 | 0.256 / 0.320 |
| 200% | 2.669 / 3.176 | 0.583 / 1.119 |

### 渲染器选择

复用聊天窗口的 FemtoVG WGPU、DX12 和 DirectComposition 配置，在同尺寸的透明窗口内只绘制一个圆形。三次从进入 Rust main 到首次 AfterRendering 分别耗时 355.06、331.79、339.00 ms，进程工作集峰值约 137 MiB。这是最小初始化探针，未测量完整 GPU 菜单，也不能与 Windows 命中时点直接等同。考虑初始化成本和上述软件绘制结果，菜单使用 Slint 软件渲染和系统透明合成。

## 复现

在具有图形桌面的 Windows 机器上，从项目根目录运行。需要项目开发环境和 Pillow、NumPy、psutil。旧工作树需要同 ABI 的 IPC 扩展，使用已有扩展时复制到旧工作树的忽略目录。以下命令假定使用新建的基线工作树。

```powershell
git worktree add --detach ../bandori-radial-legacy 33208ca7ce234b89d94c5333ecf4f2f558a01449
Copy-Item bandori_core/_pet*.pyd ../bandori-radial-legacy/bandori_core/
cargo build --manifest-path native/chat/Cargo.toml -p bandori-radial --release --locked
cargo build --manifest-path native/chat/Cargo.toml -p bandori-radial --release --locked --example radial_capture
python tools/benchmarks/radial_visual.py --legacy ../bandori-radial-legacy --native native/chat/target/release/examples/radial_capture.exe
python tools/benchmarks/radial_benchmark.py --legacy ../bandori-radial-legacy --cycles 20 --idle 5
```

用 `--out` 为每轮性能测试指定独立的 JSON 文件名。视觉测试的默认输出目录为 `.cache/radial`。GPU 探针可将 `tools/benchmarks/radial_gpu.rs` 临时作为 `native/chat/crates/chat-ui/examples/radial_gpu.rs` 构建，运行 `cargo run --manifest-path native/chat/Cargo.toml --locked --release -p chat-ui --example radial_gpu`。

Windows 实机单屏验证了透明、窗口样式、四角位置、锁和动作回调。负坐标、不同显示器缩放、输出消失与重排由合成数据测试。没有实测物理多显示器热插拔、不同刷新率的逐帧扫描、Plasma、GNOME 或 Retina 显示效果。其他平台的设计与验证方法见[平台说明](../radial-platforms.md)。
