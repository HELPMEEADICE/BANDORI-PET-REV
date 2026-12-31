# 音乐弹性服务

`BandoriPet` 在 Windows 上按需启动一个原生采样进程。同一宿主的多个桌宠共享峰值，各自在渲染帧内更新弹簧。`music_bounce_enabled` 默认关闭。Linux 和 macOS 暂无系统输出电平采样支持，宿主不会在这些平台启动服务。

## 生产数据流和生命周期

```text
bandori-host ──继承的 stdin──→ bandori-pet-native --music-service PATH
     ↑                                  │ Windows Core Audio，目标 60 Hz
     ├── READY ─────────────────────────┤
     ├── music_active ←────────── Pet    ↓
     └── NATIVE_MUSIC_SOURCE ──→ Pet ←── BDLEVEL! 映射
                                ↓
                         每个实例的 MusicSpring
                                ↓
                     渲染与逆向命中检测共用矩阵
```

- `bandori-host/src/windows/music.rs` 只在启用、未全局隐藏并有就绪的活动角色需要采样时启动服务。角色通过 `music_active` 上报活动状态。最后一只宠物退出、隐藏或暂停弹性后停止采样。新宠物加入时复用当前服务。
- 每次启动使用独立的 `music-<随机值>.shm`。宿主收到当前子进程的 `READY` 才经控制环发布 `NATIVE_MUSIC_SOURCE` 和路径。桌宠就绪时可重发来源。稳态电平通过二进制映射传递，缩放在桌宠内部计算。
- 停用时宿主关闭子进程 stdin，在控制环将来源置空。服务的管道线程收到 EOF 后唤醒采样线程。宿主异常退出时系统也会关闭管道。通常停用给服务 1.5 秒退出，整个应用关闭时统一给子进程 1.4 秒。超时由进程管理器终止并回收。
- 服务意外退出后，若仍需采样，按 500、1000、2000 毫秒的间隔安排最多三次重试，到期由宿主维护循环执行。已连续运行超过 60 秒的服务发生故障时先重置计数，应用音乐开关或全局隐藏配置变更也会重置计数。旧进程的迟到退出事件不能清除新服务。
- COM apartment、枚举器和 meter 都在服务采样线程创建、调用和释放。
  `PhantomData<Rc<()>>` 禁止把 apartment 移至其他线程；字段顺序保证先释放
  COM 接口再 `CoUninitialize`。创建失败同样通过 RAII 清理。
- 使用 `GetDefaultAudioEndpoint(eRender, eMultimedia)` 和
  `IAudioMeterInformation::GetPeakValue`，不打开录音流或麦克风。
  沿用原实现的 2 秒默认设备重绑定和失败后 1 秒重试策略。
  参见微软 [默认端点接口](https://learn.microsoft.com/en-us/windows/win32/api/mmdeviceapi/nf-mmdeviceapi-immdeviceenumerator-getdefaultaudioendpoint)
  和 [峰值接口](https://learn.microsoft.com/en-us/windows/win32/api/endpointvolume/nn-endpointvolume-iaudiometerinformation)。
- 物理 dt 使用实际帧间隔的 f64，不经 f32 中转；弹簧仍将 dt 限制到 0.1 秒，
  按 `ceil(dt*240)` 子步积分。采样使用绝对期限等待，跳过错过的期限，避免
  Windows 等待时间舍入逐次累积，也不执行追赶式忙采样。
- 禁用、隐藏、拖动和窗口位移动画立即清空弹簧与包络并恢复比例 1。
  没有声音源时以零电平自然回弹。缩放只更新矩阵，不修改窗口位置或尺寸。
  MOC、MOC3、VRM 和像素模型继续经过同一个既有矩阵入口。

`bandori_audio/music_bounce.py` 仅供设置页读取键名和判断平台支持。Python 的 `MusicSpring`、`OutputLevelMonitor`、`MusicBounceController` 和管理服务的 `QProcess` 均已移除。旧 `music_scale` 消息保留普通通道分类，原生桌宠只由本地弹簧控制缩放。

## 共享数据契约

版本 1，固定 40 字节，全部小端编码，不依赖 Rust 原生结构体布局：

| 偏移 | 长度 | 内容 |
|---|---|---|
| 0 | 8 | `BDLEVEL!` |
| 8 | 4 | version = 1 |
| 12 | 4 | committed，0 表示无效 / 写入未完成 |
| 16 | 8 | 单调递增的 sequence，0 表示没有样本 |
| 24 | 8 | Unix 毫秒采样时间戳 |
| 32 | 4 | 有限且限制在 0..1 的 f32 peak |
| 36 | 4 | 保留，0 |

生产者使用非阻塞 OS 排他数据锁，读者使用非阻塞 OS 共享数据锁，允许并发读。
Acquire/Release fence 配合锁保证内存可见性。写入先使 committed 无效，最后提交；
锁竞争允许丢弃样本，读竞争、坏版本、未提交、NaN、未来时间或超过 250 ms 的
样本均视为静音。读者还按 sequence 使用本地单调时钟超时，防止系统时间回调
重新激活已经冻结的数据。每帧读取不创建 Vec、不解析 JSON、不复制整个映射。

`pet-ipc::Storage` 复用 `.owner` 和 `.lease` 锁。在已有生产者时拒绝第二个生产者，有读者时禁止截断或复用文件。最后一个参与者退出后回收映射。若生产者在第一个消费者连接前崩溃，宿主调用 `pet_ipc::level::cleanup` 清理残留。映射位于当前会话的 IPC 目录。详见[数据锁与回收](rust-ipc.md)。

与现有 IPC 一样，锁 sidecar 必须保留，不能 unlink 后产生两个锁命名空间。
同时强杀全部参与者或系统掉电仍可能留下临时文件；新一代不会读取或复用它，
它不含音频数据，仅有峰值和时间戳。这些残留不参与下一次运行。
现有有限可靠控制环仍没有 ACK，未改变其已有协议保证。

## 代码与验证

下表列出的首个路径相对于 `native/pet_backend/`。同一行内的后续文件位于同一个 crate 中。

| 文件 | 职责 |
|---|---|
| `crates/bandori-host/src/windows/music.rs`、`src/windows.rs`、`src/children.rs` | 就绪、源变更、进程退出、退避与回收 |
| `crates/pet-behavior/src/music.rs`、`examples/music_trace.rs` | f64 弹簧、包络、安全缩放、复位和轨迹对照 |
| `crates/pet-ipc/src/level.rs`、`src/storage.rs` | 版本化最新电平、非阻塞锁、租约与回收 |
| `crates/pet-ipc/tests/level.rs`、`examples/level_peer.rs` | 并发、过期、半写入、异常退出和多进程验证 |
| `crates/pet-config/src/config.rs` | `music_bounce_enabled` 默认值 |
| `src/music_service.rs` | 服务入口、COM 资源、设备恢复、管道寿命和性能计数 |
| `src/music_source.rs`、`src/main.rs`、`src/role.rs` | 连接、读取、禁用释放、每帧弹簧和共用矩阵 |
| `examples/music_benchmark.rs` | 物理和无 GPU 多角色测量 |

`setup.py` 分发同一个 `bandori-pet-native`。宿主在安装目录或开发构建目录解析该程序，无需另装服务。开发测试可从仓库根目录运行以下命令。

```text
cargo build --manifest-path native/pet_backend/Cargo.toml --locked -p bandori-host -p bandori-pet-native
cargo build --manifest-path native/pet_backend/Cargo.toml --locked -p bandori-host --example runtime_peer
cargo build --manifest-path native/pet_backend/Cargo.toml --locked -p pet-ipc --example level_peer
cargo build --manifest-path native/pet_backend/Cargo.toml --locked -p pet-behavior --example music_trace
cargo test --manifest-path native/pet_backend/Cargo.toml --locked -p pet-ipc --all-targets
python tools/build_ipc.py --debug
python -m pytest -q tests/test_music_bounce.py
python -m pytest -q tests/test_native_pet_services.py -k "music or all_paused_roles"
```

2026-12-31 在 Windows 本地复测，使用 Release 宿主副本、Debug `runtime_peer` 和 Debug 原生探针。`tests/test_music_bounce.py` 的 10 项与 `tests/test_native_pet_services.py` 中 3 项音乐用例通过，覆盖冻结轨迹、多读者、父进程异常退出、崩溃重启、重试上限、多角色暂停和恢复、可靠源通知。`tests/test_native_router.py` 另有 7 项通过。此处没有重新测量整机性能、设备拔插或其他平台实机。

## 2026-11-14 的验证记录

下文保留采样与物理迁到 Rust 时的历史测试结果。当时 Python 仍负责管理服务进程。

本机 Windows x86_64 GNU、Rust 1.98.1、CPython 3.14.6：

- `cargo fmt --manifest-path native/pet_backend/Cargo.toml --all -- --check`：通过。
- `cargo clippy ... --workspace --all-targets --locked -- -D warnings`：通过。
  本机 `cargo clippy` 的自动插件发现曾选中另一套缺少 link.exe 的 MSVC 工具链；
  最终直接调用 `C:/msys64/ucrt64/bin/cargo-clippy.exe clippy` 完成同等严格检查。
- `cargo test ... --workspace --all-targets --locked`：481 passed，5 ignored。
- `python -m pytest tests -q`：840 passed，3 skipped，200 subtests passed。
  全仓库运行仍打印既有插件 Lua 用例的 Windows 原生异常诊断，pytest 退出码为 0；
  本次未修改该插件路径或屏蔽诊断。
- 对照音频：30/60/144 FPS，各 20 秒的重拍、音量突变、弱音乐和静音，加极端 dt、
  NaN/Inf 和 reset，Rust 与冻结 Python 逐点误差满足绝对 / 相对 `1e-11`。
- 四个独立消费者进程并发读取；生产者退出码 13、服务 kill/restart、新 generation、
  数据过期、父 Python `os._exit`、禁用释放、半写入无效槽和锁竞争均有测试。
- 真实 GPU 音乐冒烟：MOC (`kasumi/2018_dog`)、MOC3 (`Wanko`)、最小 VRM1
  和像素 `arisa.webp` 均通过。观察到 scale 约 0.778..1.102，所有采集到的窗口
  坐标和尺寸不变，禁用 / 隐藏复位为 1，GPU 截图成功，最后参与者删除共享映射。

### 当前可用的图形探针和独立计时

图形探针要求可用的图形设备和本地模型。Windows 计时脚本从本地 Git 的 `a20bf47` 提取旧版 Qt 定时器、Python Core Audio 和弹簧。当前路径直接启动 Rust 采样进程与每角色独立的无图形帧探针，排除了宿主管理与 GPU 开销。脚本已随本次迁移调整，下面命令用于生成单独的新记录。

```text
python tools/smoke_music_bounce.py --model native/pet_backend/vendor/neocari/assets/models/Wanko/Wanko.model3.json
python tools/smoke_music_bounce.py --model pixels/arisa.webp --pixel
python tools/smoke_music_bounce.py --model native/pet_backend/crates/pet-vrm/tests/fixtures/minimal-vrm1.vrm
cargo build --manifest-path native/pet_backend/Cargo.toml --example music_benchmark --locked
python tools/benchmarks/music_bounce_benchmark.py --seconds 5 --roles 1 8 --output .runtime/benchmarks/music-current.json
```

Linux 和 macOS 的非图形测试可显式启动零电平服务以验证管道与回收。生产宿主在这两个平台不会启动采样进程。真实设备拔插、默认输出切换、独占音频模式和人工拖动观感均不在下列测量范围内。

## 2026-11-14 的历史性能对照

本节中的“旧”指 Python 定时器直接分发缩放值，“新”指 Python 管理 Rust 采样服务的中间版本。它们都早于 `bandori-host` 全面接管。当前 Rust 主机测量见[运行时性能记录](rust-native-migration/PERFORMANCE.md)。

原始数据：`docs/benchmarks/native-music-windows-debug.json`。Windows 10 x86_64，
debug profile（本项目 dev opt-level=1），每组稳态计时 5 秒，测量前预热，编译和
测试不与最终测量并行。旧模块从审计基线 Git commit 加载；新版运行实际
`NativePetServices` / `NativeMusicService`，两者向隔离的真实映射队列发布消息。
新版另启动 N 个独立原生无 GPU 帧循环探针，模拟现有角色里的读取和物理工作。

| 场景 | 旧音乐缩放 IPC/s | 新音乐缩放 IPC/s | 旧 Python 百万 CPU 周期/s | 新 Python 百万 CPU 周期/s |
|---|---:|---:|---:|---:|
| 启用，1 角色 | 31.74 | 0 | 23.89 | 0.176 |
| 启用，8 角色 | 246.76 | 0 | 30.12 | 0.220 |
| 关闭，1 角色 | 0 | 0 | 8.15 | 0.258 |
| 关闭，8 角色 | 0 | 0 | 8.52 | 0.255 |

此表 CPU 周期来自实际 `QueryProcessCycleTime`，包括旧 Python 音频线程。
没有用假定 CPU 主频把周期换算成秒或利用率。最终这轮 Windows 进程 CPU 秒计时
在所有组都舍入为 0，因此**不能定量声称整机 CPU 百分比下降多少**。周期和消息
计数能够反映该隔离路径中主 Python 工作量的减少；不同硬件、负载、编译 profile
或 CPU 频率下不应直接复用这些数字。新版稳态源变化通知实测也为 0。

- 同一 100 万步热循环：Python 平均 1.035 µs/步，Rust 0.0229 µs/步。
  这是热循环微基准，不能当作端到端帧耗时；实际有等待间隔的探针物理更新平均
  为 1.25–1.96 µs/帧，映射读取平均 15.36–20.57 µs/帧。
- 真实默认输出端点可用：服务分别成功读取 365/365、366/366 次，平均采样 API
  路径 136.7/141.2 µs（包含初始化 / 周期重绑定），发布 9.34/9.26 µs。
  实际服务采样率约 60 Hz，与探针的 60 FPS 独立。
- 1/8 角色均只有一个服务，工作集约 9.9 MiB；各独立无 GPU 探针工作集约
  6.4 MiB。原始 JSON 同时记录主 Python 工作集、每个探针和服务的 CPU 秒、
  CPU 周期、工作集及逐进程计时。主 Python 工作集包含已加载 Qt、预热和先前组
  的分配，不能把其小幅变化归因为本次迁移的净内存变化。
- 关闭后服务数量为 0，无音乐后台线程、重试定时器或映射读取。没有菜单时
  Python 原先一直运行的 30 ms 服务轮询也停止。无 GPU 探针仍有自身 60 FPS
  等待循环，代表已有角色循环，不代表关闭功能后新增了后台进程。
- 独立服务相对旧 Python 线程增加约 10 MiB 的服务进程工作集，这是本方案的
  实测资源代价。**本次没有测量完整应用在多宠 GPU 渲染下的总 CPU / 总内存净变化**，
  不将探针结果冒充整机或完整应用性能。

## 分阶段提交

- `0f687c3`：审计设计与冻结 Python 基线。
- `aac0243`：原生弹簧和确定性轨迹工具。
- `6e34094`：跨进程最新电平映射。
- `6530637`：Windows 原生采样服务。
- `c09da4c`：角色渲染循环集成。
- `7734521`：Python 生产路径清理及服务生命周期。
- `303aee3`：回归、故障恢复、GPU 冒烟、基准和构建检查。
- `e286364` 记录上述历史测量和验证限制。
- `fcf3db4` 在 Rust 宿主中实现音乐服务有界恢复。
