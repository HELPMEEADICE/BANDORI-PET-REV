# Neocari 宠物后端

[BandoriPet](../native/pet_backend/crates/bandori-host/src/main.rs) 是 Rust 主程序。每个活跃角色由独立的 `bandori-pet-native` 进程绘制。Live2D、VRM 和 Pixel 使用本地模型、wgpu 和 winit，透明区域参与命中检测。渲染进程不加载 Python 或 Qt。Qt 设置使用独立的 PNG 预览。历史基准和测试计数对应当时的后端，当前架构、实测及尚未验证的设备见[渲染验收记录](rust-native-migration/RENDERER.md)。

## 构建和运行

安装 Rust stable 和对应平台的 C/C++ 构建工具。完整环境与资源准备见 [README](../README.md)。以下命令从仓库根目录执行。

```sh
git submodule update --init --recursive
cargo build --locked --release --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-pet-native -p pet-assets -p bandori-wasm-worker -p bandori-lua-worker
cargo build --locked --release --manifest-path native/chat/Cargo.toml -p bandori-chat -p bandori-radial -p pet-agent-cli
```

若需使用首次启动向导、Qt 设置或 Python 插件，开发环境中先执行 `python -m pip install -r requirements.txt` 和 `python tools/build_extensions.py --runtime-only --side-by-side`。发行版随包提供这些组件。

Windows 入口为 `native\pet_backend\target\release\BandoriPet.exe`，Linux 与 macOS 使用 `./native/pet_backend/target/release/BandoriPet`。开发构建按当前构建类型探测 Cargo 目标目录，允许通过 `BANDORI_PET_NATIVE` 指定渲染程序。安装后由宿主定位同目录组件。旧命令 `python main.py` 和 `python pet_process.py` 分别委托 Rust 主机和渲染器。

设置窗口通过 `pet-assets` 导入 Live2D 文件夹、ZIP 和 VRM。ZIP 最多包含 10,000 个条目，解压总量上限为 2 GiB。资源校验和复制完成后，才将整个角色目录发布到 `models/`。修改导入代码后，使用上面的 Cargo 命令重新构建 `pet-assets`。

模型缩放默认 `100%`，与系统显示缩放独立。MOC、VRM 测量头顶到上半身区域的投影包围框，并按包围面积统一缩放；MOC 的脸部轮廓、VRM 的表情变形网格用于确定该区域，缺少脸部数据时按模型高度估算。MOC3 使用统一的模型坐标比例，不依赖 `cdi3.json`，舞台道具不会改变角色大小。其上半身比例尺为 `0.60` 模型单位，与灯、爱音相同服装的 MOC 半身模型校准；此前的 `0.82` 会使 MOC3 人物明显偏小，此次人物线性尺寸增加约 36.7%。全身 MOC3 应比半身 MOC 显示得更高，头部和身体粗细保持接近，而不是把两者的整个人物高度缩放成一样。MOC3 窗口在 `100%` 时至少为 903 逻辑像素高，宽幅模型增加高度和下移留白；较高模型会继续扩展窗口，保留完整内容及动画边距。缩放始终保留角色比例。旧配置的 `live2d_scale: 0` 也按 `100%` 处理；系统 DPI 只在窗口尺寸转换为物理像素时应用一次，避免在 200% 显示缩放下重复放大。手动设置的模型缩放比例继续保留。

Windows 宠物窗口使用 DirectX 12 + DirectComposition，显式使用预乘 alpha 合成；关闭 GPU 加速时使用 DX12 软件适配器。窗口创建时设置 `WS_EX_NOREDIRECTIONBITMAP`，避免透明部分露出黑色窗口底图，并在鼠标穿透、显示和 OBS 样式切换时保留该标志。Vulkan 和普通 DX12 HWND 交换链不能保证 Windows 11 上的透明合成，因此不再用作 Windows 宠物窗口的呈现路径；离屏预览仍可使用 Vulkan。

macOS 使用 Metal。Linux 采用 Vulkan，随桌面会话选择 Wayland 或 X11。Plasma 6 和 GNOME Shell 的桌面伴侣向 Rust 桌宠提供全局鼠标和窗口几何。安装与验证步骤见 [Wayland 运行指南](WAYLAND_NATIVE.md)。

macOS 在请求首帧之前先以不抢焦点的方式显示透明窗口。当前锁定的 wgpu Metal 后端会拒绝为尚未显示的窗口获取 drawable，因此不能套用 Windows 的“首帧成功后才显示”顺序。窗口暂时被遮挡、AppKit 可见状态尚未更新或获取帧超时时，跳过该帧并继续重试，不计入渲染失败熔断；主动隐藏的角色停止绘制，恢复显示后继续渲染。

`setup.py build` 会先构建 release 后端并将其和许可文件复制到发行目录。安装包校验包含该可执行文件；macOS / Linux / Windows 构建工作流会拉取固定的 Neocari 子模块。

## MOC3 大小校准复核

`framing_probe` 按桌宠实际的 `100%`、DPR=1 渲染中立姿态，保留窗口比例尺，
不把生成图片统一缩放到同一高度。它使用独立的解压缓存，不干扰正在运行的角色。

```sh
cargo run --release --manifest-path native/pet_backend/Cargo.toml --example framing_probe --locked -- .runtime/framing-check models/tomorin.zst::casual/model.json models/tomorin.zst::casual_spring_01/adv_live2d_tomori_001_casual_spring_01.model3.json
```

本机 Windows 实测的可见像素包围框宽度：

| 同角色、同服装 | MOC 参考 | MOC3 修复前 | MOC3 修复后 |
| --- | ---: | ---: | ---: |
| 灯，casual / casual_spring_01 | 294 px | 210 px | 289 px |
| 爱音，casual / casual_spring_01 | 297 px | 220 px | 301 px |

灯的 MOC 可见高度为 655 px，修复后的全身 MOC3 为 1019 px；爱音分别为 652 px 和
1061 px。MOC 的三组参考渲染在修复前后逐像素一致。新增回归使用实测中立姿态的几何
包围框，检查 100%／130%／200% 和不同 DPR 下的宽度相差不超过 3%，且 MOC3 全身
高度超过 MOC 半身的 1.5 倍；原有舞台道具、动画留白、纹理上限和比例测试继续通过。

早期 MOC3 调整时的 `cargo fmt`、workspace Clippy 和完整 Rust 测试通过（470 passed、5 ignored）；
Python 为 802 passed、2 skipped，跳过项为当前解释器缺少 py7zr 和 Windows 无 Unix
resource 模块。重建 release 后端后，tomorin casual_spring_01 和 houka live_01
均实际通过 GPU／窗口／IPC 冒烟测试。

## 归档资源服务

`pet-assets` 同时构建 Rust 库和本地动态库（Windows 的 `pet_assets.dll`、Linux 的 `libpet_assets.so`、macOS 的 `libpet_assets.dylib`）。`ModelManager` 通过 ctypes 一次传入模型根目录和扫描模式。Rust 按来源顺序合并角色、服装和头像，同一目录内的归档优先于同名松散服装，用户模型优先于内置模型。Python 继续提供乐队分组和显示名称。`zst_model_archive.py` 通过同一接口枚举归档、校验虚拟路径和批量读取资源。`BANDORI_PET_ASSETS` 可指定动态库路径。源码从 Cargo 的 release/debug 目录加载，也支持仅构建渲染器时生成在对应 `deps/` 目录中的动态库。发行包携带动态库。

设置页和后台模型详情加载器也使用该动态库。应用内置点击预设时，一次传入预设名、角色名、动作列表和表情列表，由 `pet-input` 解析七个区域，结果按原有配置格式保存。自定义预设仍可直接读取保存的动作和表情名称。

资源缓存按归档绝对路径、大小与纳秒修改时间失效，最多保留 512 项、64 MiB。单资源上限为 64 MiB，首个 tar 成员中的 `.bandori_zst_index.json` 上限为 4 MiB，非法索引回退到顺序枚举。内存中的枚举结果另有 32 个归档、16 MiB 路径文本限制。模型 JSON 的 Python 解析结果也检查归档版本，角色目录的持久化扫描结果继续保持现有格式。

`load_archive_resources(archive, members)` 将同一归档中所有缺失资源合并为一次顺序扫描，返回批次总大小上限为 64 MiB；预取接口不返回资源副本，只保留受 LRU 限制的缓存。角色头像与默认服装 JSON 会一起预取。路径穿越、绝对成员路径、Windows 盘符、链接及替代数据流路径不会作为资源读取。普通 zstd tar 没有成员随机访问能力，缓存未命中的批次仍需从头顺序解压，内嵌文件名索引只加速枚举。

## 进程边界

- Rust 渲染器负责模型、纹理、动作、表情、物理、口型、头部追踪、区域点击、拖动、DPI、音乐形变、透明穿透和窗口样式。
- Rust 主机持有进程句柄、托盘、配置、热键、IPC、服务与插件宿主，分发位置并验证角色与进程代号。
- 原生聊天、迷你气泡和[环形菜单](rust-radial.md)由 Rust 主机按需启动。各角色共享轮盘进程。
- 设置进程按需启动 Qt，异步调用原生离屏预览并显示 PNG。

Rust 在启动时读取配置，收到 `SETTINGS` 对象后合并增量。数据包导入则发送已提交的字段名列表，各进程从同一配置文件读取对应值；大提示词和预设不占用共享内存消息槽。两个入口都通过 `pet-config` 读取当前角色的显示、服装动作和窗口位置，支持旧版坐标。连续位置由 Rust 直接分发给其他桌宠和气泡。需要保存的 placement 事件才交给主程序加载最新配置并只修改对应角色的几何字段。保留已有模型路径、服装动作方案以及 `.zst::member` 路径，归档按服装解压到 `.cache/neocari/`。


## 共享内存协议

[Rust 会话路由器](rust-ipc.md) 直接管理四条共享队列和 peer，原生进程通过 pet-ipc 读写。Python 的 SharedMemoryLineQueue 仅保留兼容调用。传输沿用 BDIPC01! 二进制布局、UTF-8 行与 JSON Envelope。

| 数据 | 小端布局 |
| --- | --- |
| 28 字节队列头 | `8s magic, u32 version, u32 slots, u32 slot_size, u64 next_seq` |
| 每个槽 | `u64 seq, u32 length, payload[slot_size]` |

底层由 Qt `QSharedMemory` 改为操作系统文件内存映射。映射位于当前用户的私有临时目录，名称来自现有队列 key 的 SHA-256。Windows 使用兼容的字节范围锁，Unix 使用 `flock`，Rust 侧对应 `fs2`。独立 owner 锁避免重置存活队列，进程异常退出后可重新创建。正常分离时尝试删除映射，锁文件保留以避免并发创建时分裂锁。

保留 `main-in`、`main-reliable-in`、`main-out` 和 `main-control` 四个通道。注册后首条有效位置和每条拖动结束消息走可靠通道，连续位置与拖动采样走有界实时通道。接收端按手势保留最近 32 个累计值，迟到的结束消息只补最后一段位移。控制和生命周期消息独立传输。消费者各自持有游标。

新增 `NATIVE_EVENT\t<json>` 用于就绪、位置保存、菜单、点击及帧捕获回报；`NATIVE_CONTROL\t<json>` 用于主程序到原生角色的控制。现有 `ACTION`、`LIP`、`EMOTION`、`PREVIEW_MOTION`、`PEER_*`、`SETTINGS`、`SHUTDOWN` 继续使用。

## 验证

```sh
cargo fmt --manifest-path native/pet_backend/Cargo.toml --all -- --check
cargo clippy --manifest-path native/pet_backend/Cargo.toml --workspace --all-targets --locked -- -D warnings
cargo test --manifest-path native/pet_backend/Cargo.toml --workspace --all-targets --locked
python -m pytest tests -q
python tools/smoke_native_backend.py --character kasumi --model models/kasumi.zst::live_default/model.json
```

`test_native_backend.py` 启动真实 Rust 进程，检查双向共享内存、控制通道、Unicode、设置兼容、口型命令、关闭及配置只读约束；无需模型。Linux 使用 `xvfb-run` 提供测试显示服务。GPU 冒烟工具需要本地模型和图形桌面，会输出启动帧及运行中的 GPU 帧，并在安装了 psutil 时确认原生进程没有加载 Qt/Python/LuaJIT。

Windows 图形桌面可额外运行真实 DX12 透明交换链回归测试，覆盖首次呈现、调整大小、垂直同步切换、交换链重建、透明度和鼠标穿透切换：

```sh
cargo test --manifest-path native/pet_backend/Cargo.toml -p pet-render --locked windows_surface_uses_direct_composition_across_reconfiguration -- --ignored
```

该测试验证 GPU 呈现路径，不能替代 Windows 11 上的桌面合成目视检查；还应分别检查 Live2D / 像素模式的透明背景、半透明边缘、拖动、隐藏后重新显示和 OBS 捕获兼容开关。

图形桌面还可运行无需下载模型的窗口生命周期回归：生成临时像素角色，验证启动首帧、隐藏后恢复、以隐藏状态启动再开启显示。macOS 额外验证真实 Metal 遮挡状态连续超过熔断阈值后仍能恢复呈现；原生后端 CI 的 macOS 任务会自动运行该检查。

```sh
cargo run --manifest-path native/pet_backend/Cargo.toml --example window_smoke --locked
```

## 渲染性能基准

更新 Neocari 至 `e581889`。上游优化了 Cubism 动画计算和渲染性能，并改进了图集逐行上传和裁剪变化检测。

2026-12-01 更新 Neocari 至 `794fbc3`。MOC 和 MOC3 在计算动画姿态时复用临时缓冲，减少逐帧内存分配。上游还提供了将 PNG 图集按行上传到 GPU 的接口。桌宠仍从解码后的纹理提取透明度，用于鼠标命中检测。

2026-11-26 更新 Neocari 至 `38d2dce`，包含打包绘制批处理、离屏表面复用、姿态数据复用、纹理流式上传和离屏遮罩共享等上游优化。

2026-11-17 更新 Neocari 至 `0bc5c78094fac02b186d2617e075f1b0007cd35a`。GPU 网格缓冲将每顶点 16 字节的位置/UV 与每网格 28 字节的透明度及颜色数据分开存储；几何和材质变化独立上传，连续变化区间合并写入，未变化帧不上传网格数据。现有遮罩、模型、预览与 FPS 绘制接口自动选择对应管线，保留透明网格的绘制顺序。上游同时复用合成 uniform 缓冲与绑定组，并按需分配离屏组遮罩纹理；这些合成优化仅在调用上游模型合成接口时生效，不代表本项目已新增完整 Cubism 5.3 离屏组合成支持。

早期渲染更新在 Windows 上通过格式检查、workspace Clippy 和完整 Rust 测试（497 passed、5 ignored）。额外启用的 GPU 动画缓冲像素对比、嵌套遮罩合成像素对比、47 项上游渲染器集成测试及 DirectComposition 交换链重配置回归均通过。重建 release 后端后，Kasumi MOC（含 FPS）、Tomori MOC3 和 Arisa 像素角色均通过真实 GPU／窗口／IPC 冒烟测试，Python 后端通信测试 5 项通过。

动画顶点按连续变化的网格合并上传，未变化的网格仍跳过；遮罩计划在边界变化时复用分组，只在显隐或拓扑变化时重建。`.moc` 的口型覆盖在物理和姿态之后、网格求值之前应用，避免同一帧重复求值。

使用已解压的模型运行基准，输出 JSON 中的动画求值和网格上传准备耗时（微秒）：

```sh
cargo run --release --manifest-path native/pet_backend/Cargo.toml --example render_benchmark --locked -- path/to/model.json 600
cargo run --release --manifest-path native/pet_backend/Cargo.toml --example render_benchmark --locked -- path/to/model.model3.json 600 .runtime/render-benchmark
```

基准预热 120 帧，再采样指定帧数，包含默认动作、追踪、物理及周期口型，关闭随机眨眼。GPU 提交和等待、几何校验、可选截图均不计时。指定截图目录后，在第 120、300、600 帧比较持续更新的 GPU 缓冲区与全新上传的 RGBA 像素，必须逐字节一致。该指标衡量 CPU 帧准备开销，不代表最终呈现 FPS。

2026-10-29 在 NVIDIA GeForce RTX 5080 Laptop GPU 上，将同一基准分别编译到原始代码（主仓库 `2ecef8c`、Neocari `bae7610`）和优化代码，交替运行三轮，每轮采样 600 帧。以下是三轮中位耗时的中位数：

| 模型 | 网格 / 顶点 | 动画求值：优化前 → 后 | 上传准备：优化前 → 后 | 上传准备降幅 |
| --- | --- | --- | --- | --- |
| Kasumi `live_default`（moc） | 124 / 5,085 | 260.6 → 159.8 µs | 179.6 → 63.2 µs | 64.8% |
| Anon `casual_spring_01`（moc3） | 352 / 9,190 | 1,418.7 → 1,438.1 µs | 669.1 → 345.6 µs | 48.3% |

两种模型的全程几何校验值及三个抽样帧的 RGBA 像素在优化前后均一致。moc3 动画求值路径没有改动，表中的小幅波动保留原始测量结果；实际收益随模型、驱动及硬件而变化。

## 像素模式

在有咲或乐奈的右键轮盘选择像素模式即可切换。主进程保存 `models[].pet_mode` 并发送 `SETTINGS`，原生角色复用当前窗口和 wgpu 设备。像素位置单独存入 `pixel_window_placement`、`pixel_window_x` 和 `pixel_window_y`。锁定时停止漫游，悬停时播放 `waiting`。点击、拖动、双击、右键、隐藏与退出沿用原生窗口事件。启动时若读取像素资源失败，进程报告错误并尝试加载原服装。

`pet-pixel` 读取应用资源目录的 `pixels/<character>.webp` 和 `pixels/frames.json`。请确保图集能被 `totalCols` 和 `totalRows` 整除。两张内置图集均为 1536×1872，按 8 列 9 行得到 192×208 单帧。动画沿用每帧三拍，显式触发的动作优先播放一轮。图集只上传一次，CPU 仅保留命中所需的透明度。像素模式直接取样源像素，跳过降分辨率与 SMAA，仍支持窗口缩放、DPI、透明度、FPS 和音乐弹跳。

图形桌面可运行以下回归。第一条生成临时图集，逐像素检查颜色、透明度、命中与音乐缩放。第二条需已安装相应服装，验证真实启动、锁定、两种模式的独立位置、解锁漫游和退出。附加 `--assets-root` 可以指定冻结目录。测试使用临时配置。

```sh
cargo run --manifest-path native/pet_backend/Cargo.toml --example window_smoke --locked
python tools/smoke_native_backend.py --pixel-roundtrip --character arisa --costume live_default --model models/arisa.zst::live_default/model.json
python tools/smoke_native_interaction.py --pixel --character arisa --model models/arisa.zst::live_default/model.json
```

Windows 上可用 `python tools/smoke_native_host_interaction.py --right-clicks 45` 在私有临时目录检查托盘、热键注册、右键释放点和轮盘，随后点击聊天、关闭并重开，再切换角色和退出。请先按上方命令构建 Release，并准备有咲、爱音两份本地资源。真实窗口测试只向受测进程自己的 HWND 投递消息。

## 鼠标检测与像素动画开销

鼠标悬停、点击和透明区域穿透在模型所属线程上直接读取当前网格，不再为每次检测分配和复制完整的顶点、UV 与索引快照。区域分类只做坐标转换。需要独立持有几何数据的调用方仍可使用 `FrameSnapshot`；两条检测路径共用三角形插值和 alpha 采样逻辑。像素动画继续推进时间和动作状态，只在实际显示的行列发生变化时重建四边形。

以下 CPU 基准可读取普通模型文件、像素 WebP、VRM 或归档虚拟路径。运行前会比较两条路径在 441 个光标位置的完整命中结果，输出每次检测耗时、累计分配次数和字节数，并断言直接读取路径没有堆分配：

```sh
cargo run --release --manifest-path native/pet_backend/Cargo.toml --example hit_test_benchmark --locked -- models/kasumi.zst::live_default/model.json 20000
cargo run --release --manifest-path native/pet_backend/Cargo.toml --example hit_test_benchmark --locked -- pixels/arisa.webp 20000
```

2026-11-16，本机 release 构建各测量 20,000 次，光标按 21×21 网格采样，单轮结果如下。模型加载、纹理解码及 alpha 提取不计入耗时；分配计数器本身有少量计时开销。

| 模型 | 检测耗时：快照 → 直接读取 | 每次检测分配次数 | 每次检测累计分配字节 |
| --- | --- | --- | --- |
| Arisa `school_summer-2023`（moc，108 网格） | 22.42 → 8.18 µs | 197 → 0 | 103,110 → 0 |
| Miku `arbeit_livehouse_01`（moc3，301 网格） | 93.75 → 16.48 µs | 482 → 0 | 257,208 → 0 |
| Arisa 像素角色 | 0.144 → 0.021 µs | 3 → 0 | 156 → 0 |

这里的字节数是单次检测累计申请的临时内存，不代表进程常驻内存或整体内存占用的降幅。耗时也不代表最终呈现 FPS；实际收益取决于模型复杂度与鼠标位置。

## 来源与许可

原生组件参考 [BANDORI-PET-LITE](https://github.com/HELPMEEADICE/BANDORI-PET-LITE) 的 `b102c3123f1e74262b4155237d2b2ad31d5c7c6a`：模型适配、渲染、窗口、输入、行为和配置公共类型在此基础上调整，采用 GPL-3.0-only。Neocari 使用子模块固定在 `e581889`，参见其 `LICENSE` 和 `LICENSES/`。发布包携带这些许可；本项目不在安装包中附带角色模型。

Lua 插件由 [bandori-lua-worker](../native/pet_backend/crates/bandori-lua-worker/Cargo.toml) 通过 mlua 运行 LuaJIT，具体依赖版本见 [Cargo.lock](../native/pet_backend/Cargo.lock)。旧 Live2D Lua 适配器、命中区域脚本、字节码编译和渲染源码打包已移除。
