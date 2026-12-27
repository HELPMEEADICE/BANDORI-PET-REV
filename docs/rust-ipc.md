# Rust 原生 IPC 路由与进程边界

主程序创建一个 `pet_ipc::router::Router`。它在主进程的 Rust 线程上独立运行，直接持有四个 v1 映射，不需要 Python 回调或 Qt 定时器。Rust 测试程序也能直接构造同一个 Router。没有新增守护进程、端口、运行时或安装服务。主进程消失时会话结束。

## 迁移前后

基线为 `888f7592b5d4ebf5f1f168db93121979ce3266bf`。当时队列的映射和锁已迁入 Rust，进程之间仍由 Qt 主线程转发。

```text
旧
Chat / Pet ──→ main-in 或 main-reliable-in
                    ↓ PyO3 读队列
        main.py Qt 定时器 → Envelope 解码、合并、登记、过滤、广播
                    ↓ PyO3 逐条写入
              main-out 或 main-control ──→ 各原生消费者
提醒播放 ──→ Python 电平回调 ──→ LIP

现
Chat / Compact / Pet / 提醒音频工作线程
         ↓ BDIPC01! + 提交后唤醒
     pet-ipc Router ──→ main-out / main-control ──→ Pet / Compact / Chat
         │       ↑                                  设置窗口只读控制
         │       └── PyO3 主动命令、已提交设置、实例所有权
         ↓ 有订阅才投递
     Rust 业务队列 → wait_ready → Qt 排队信号 → drain → Python UI / 服务

音乐源 ──→ BDLEVEL! ──→ Pet             Radial ──→ 启动或聚焦 Chat
```

映射环允许多个进程从独立游标消费同一条广播。Router 只写一次，接收端过滤 `exclude`、命令目标和角色。单独的音频电平映射、窗口私有管道和菜单回执各有既存的权限或生命周期语义，保留这些边界可避免把设备音频、插件参数或用户历史放入全局广播。

## 源码职责与审计分类

| 分类 | 路径 | 当前职责 |
| --- | --- | --- |
| A 原生数据 | `native/pet_backend/crates/pet-ipc/src/{lib,storage,wake,message,lip}.rs`、`router/` | 内存布局、通知、Envelope、投递策略、注册表、批处理、快照、订阅和统计。两个 Cargo 工作区复用同一源码 |
| A 原生消费者 | `native/pet_backend/src/{ipc,main}.rs` | Pet 绑定实例，处理控制、模型动作、视线、拖动、位置与口型。Live2D、VRM、Pixel 共用入口 |
| A 聊天及音频 | `native/chat/crates/{chat-host,chat-services,bandori-chat}`、`pet-audio`、`pet-audio-python/src/lip.rs` | Chat 和 Compact 独立注册。语音线程直接写帧，Compact 自行定位，提醒播放按音频进度发送口型 |
| B 业务订阅 | `bandori_core/main_ipc.py`、`main.py`、`bandori_ui/native_pet_services.py` | 以当前 QProcess 和配置验证 UI 事件，保存位置、菜单、服装、屏幕条件、外部 AI 和气泡业务 |
| C 主动命令 | `bandori_core/{ipc_bus,native_pet,native_chat,native_chat_gateway,native_radial}.py`、`bandori_audio/`、`bandori_core/alarm_manager.py` | 构造启动参数、请求设备和配置、决定展示与授权、发送指令。Python 不采样原生语音口型 |
| D 兼容 | `settings_process.py`、`settings_bus.py`、`shared_memory_ipc.py`、`mapped_memory.py`、`plugin_worker.py`、`plugin_system/` | 设置子进程收据及管道后备、旧 API、插件权限和独立工作进程 RPC |
| E 已接管 | `pet-ipc-python/src/router.rs` 绑定上述 Rust 服务 | 取消原主线程定时读包、通用转发分支和 Python peer 字典。原消息分类、Envelope 辅助、位置合并与一次性发送缓存使用 Rust |
| 独立服务 | `pet-process`、`pet-screen`、`pet-scheduler`、`bandori_services/`、`bandori_chat/` | 子进程回收、屏幕采集、调度和外部业务。屏幕请求、数据库提交、MCP、Android TLS、插件授权等保留服务自身边界 |

`pet_process.py` 等旧入口不能作为第二个会话所有者。原生启动器传递四条相同会话的路径，原生端在自身渲染或 Slint 循环中读映射。主聊天窗口跳过普通广播读取，Compact 读取位置，设置窗口不取普通环。进程内部仍存在原生窗口事件循环、设备时钟以及低频的设置 UI 心跳。

## 消息和路由表

出站“控制”表示独立可靠环，“普通”表示可覆盖环。入站生产者可以选更强的通道，例如 Chat 的非口型命令使用可靠入站。出站由 `message::is_reliable` 对消息正文重新分类，不信任生产者提供的可靠标志和排除目标。

| 消息 | 来源、路由和接收者 | Python 参与 |
| --- | --- | --- |
| `REGISTER`、`UNREGISTER` | 可靠入站。PET、CHAT、COMPACT、SETTINGS 建立或续期，按 sender 删除。仅新注册触发重放 | 默认无 |
| `LIP` | Chat、Compact、提醒音频或兼容发送者 → 普通 → 指定角色。有限数值，原 v1 按角色寻址，同角色各实例共用口型 | 无逐帧路径 |
| `PEER_POS` | 已登记 PET → 普通，排除本人 → 其他 Pet、Compact。保存每实例最新 JSON | 仅初次可用性及变化通知，或显式快照查询 |
| `PEER_DRAG`、`PEER_DRAG_END` | PET → 普通累计位移、控制终值，均排除本人。按实例与拖动编号隔离，终值之后丢弃同次迟到采样 | 无 |
| `PEER_OFFLINE` | 注销、超时、进程结束 → 控制。仍有同角色时携带离线实例，最后一个离线时按角色清理 | 仅最后一个实例的 UI 清理 |
| `ACTION`、`EMOTION`、`PREVIEW_MOTION` | Chat 或兼容命令 → 普通 → 对应 Pet | 无转发 |
| `NATIVE_CONTROL` | 控制，按角色及可选实例执行。保留旧 `music_scale` 的普通分类 | 可主动发指令 |
| `NATIVE_EVENT` | 已登记 PET → 校验角色及实例。双击检查 owner 和服装后原生生成 `POKE_USER`。受管实例的 presentation 心跳仅在变化、ready 或订阅恢复时交给 UI。其余如 placement、右键等按事件交付 | QProcess 校验、持久化、菜单和业务监听 |
| `POKE_USER` | 控制。Chat 已在本地显示的 `llm_tool/to_user` 排除来源。兼容发送及双击走相同广播 | 仅开启气泡时订阅 |
| `AI_EVENT`、`CHAT_EVENT`、`REMINDER_EVENT` | 普通、控制、控制。入站由 Rust 原生广播。主程序产生的事件直接发布 | 按配置订阅展示、冷却、朗读及插件业务 |
| `CHAT_INTERACTION` | CHAT 可靠上报四元组。Rust 去重并缓存忙碌状态，会话切换派生 `CONVERSATION_LEFT` | 屏幕感知条件和旧会话取消 |
| `SCREEN_HISTORY` | CHAT 或 COMPACT → 控制，排除发送者。仅允许 user_key、character 字符串与整数 conv_id。接收端读 SQLite | 原生同步无需 Python。需确认显示的气泡由 Python 核对请求和当前实例后主动通知 |
| `SETTINGS`、`MODEL`、`LAUNCH`、`EXIT` | 入站为业务请求。仅已接受的配置或导入字段名列表可向控制环重放 | 设置检查、保存、模型切换、首启或退出 |
| `SCREEN_SETTINGS_QUERY`、`SCREEN_STATUS`、`SCREEN_SETTINGS_ACK` | 请求进入业务层。状态和回执由主程序写控制环及设置专管道。只缓存已提交状态，不重放操作 | 设置操作编号、幂等回执和测试任务 |
| `OPEN_CHAT`、`FOCUS_CHAT` | 主程序主动打开或已有 Chat 直接收控制环聚焦命令 | 创建窗口或已有插件决策 |
| `OPEN_SETTINGS`、`FOCUS_SETTINGS`、`SHOW_COSTUMES`、`OUTFIT_DESCRIPTION` | 打开窗口、切页、保存描述。聚焦直接走控制并排除发送者 | 窗口及配置业务 |
| `NATIVE_MUSIC_SOURCE` | 控制通知切换来源，Rust Pet 直接读 [共享电平](native-music-bounce.md) | 仅来源生命周期 |
| `SHUTDOWN` | 主程序 → 控制。退出期间仅向初次注册的 peer 补发一次，不再重放设置 | 主动退出，等待和回收子进程 |

`POSITION_READY` 是内部订阅标志，以 `PEER_POS` 兼容行返回最新位置。`SETTINGS_DRAINED` 是子进程结束后下一次可靠入站读取完成的内部通知。它和 `CONVERSATION_LEFT` 均不能从外部入站伪造。

## 运行、订阅与故障恢复

1. 主程序为会话选择独立 key，在子进程前创建四个映射和两条入站唤醒通道。创建失败时尝试较小槽数，遇到在用的会话不重置其内容。Python 只持有服务句柄、受管 QProcess 和它们的业务权限。
2. 各端附加输出环后发送注册并周期续期。Router 限制 512 个活动 peer、身份和角色字段各 1024 字节。已登记身份不能中途更改种类或冒用其他 Pet 实例。定期检查超过 8 秒无活动的 peer，检查间隔约 500 ms。超时清除快照、拖动及该发送者仍拥有的口型，后续心跳可重新登记。
3. `own_pet` 绑定进程实例、角色和服装。替换派发按实例的 shutdown 后调用 `retire_pet`，短期记录退役 ID，忽略延迟到达的旧帧。新进程重新绑定。相同角色只在最后一只离线后清除整角色状态。身份检查沿用同一用户、私有会话路径的信任模型。能任意写映射的同用户进程不在隔离边界内。
4. `settings_process.py` 使用主程序分配的 `owned-settings-…` 代号。stdout UTF-8 分帧和共享队列共用身份，发送失败才走命令管道。首启进程退出后，`settings_exited` 请求 Rust 完成一次可靠入站快照，再判定是否收到 LAUNCH。即使队列锁长时间被占用，UI 也不必等锁，已替换代的通知自动失效。
5. 主程序主动发送 SHUTDOWN，`OwnedProcesses` 等待、超时终止与回收。菜单走独立 EXIT。Qt 结束时调用 `MainIpc.close`，唤醒订阅者、停止并 join 路由线程、断开 Qt 连接、关闭插件和一次性发送句柄。退出钩子兜底。进程被强制结束后操作系统释放文件锁，下一次创建可恢复。

### 数据与 UI 边界

- `NativeRouter(paths, owner, topics, slots=None)` 启动服务。`subscribe` 替换所需主题。空订阅无需为原生流构造 Python 对象。主程序常驻订阅由 `BUSINESS_TOPICS` 声明，气泡类订阅随已应用配置更新。
- `wait_ready` 在释放 GIL 后阻塞。后台监听线程只发一个待处理的 Qt 排队信号，由 GUI 线程 `drain` 批量接收 `(sender, line)`。慢 UI 不推进原生路由。单条业务处理失败记录主题并继续分发。重新启动的会话不处理上一代 Qt 通知。
- `position(instance)` 按需读快照，`has_pet`、`chat_busy`、`peers`、`stats` 用于状态判断、插件兼容和诊断。`sync` 用于测试、`sync_settings` 用于可靠尾部快照，等待上限 500 ms。两者都不读取队列。插件映射按需另附独立游标，托管原始广播仍需 `ipc.raw` 权限。
- `publish` 写出主程序命令，不回灌入站队列。`replay=True` 只允许缓存已接受的 SETTINGS 和 SCREEN_STATUS。Python 的 SettingsRelay 保留业务回执、测试操作和导入去重，重新注册时的重放由 Rust 完成。`NativeSender.send` 批量处理 Python 主动发送的兼容命令。旧 `SharedMemoryLineQueue`、`MappedMemory`、宽容 Envelope 解码与合并 API 保留给调用者。
- 聊天、Compact 的私有管道携带请求代次、配对和插件权限、确认或取消、显示器拓扑变更及初次几何绑定。连续位移无需管道。详见[聊天进程边界](rust-chat-host.md#进程边界)。

### 实时数据与背压

- 播放线程在实时音频回调之外采样，`LipFrame` 复用行和编码缓冲。提醒播放每 33 ms 采样一次。播放任务切换、取消及完成时发送复位。较早来源的复位不能覆盖另一来源的活跃口型。Pet 在 750 ms 没有新口型时复位。批内按来源和角色合并，受阻的出口仅保留每个目标的最新帧并丢弃超时帧。
- 位置保留原坐标、尺寸、DPI、Wayland 逻辑坐标和输出信息，旧发送者缺少 instance 时补上。按来源及角色合并位置，按来源及拖动编号合并累计拖动。先校验再合并，保留项之间的顺序不变。首帧或尺寸可用性改变时单独标记受影响实例，取出时提供该实例最新位置。
- Router 先读可靠再读普通，通道内有序，跨环没有总顺序。结束、离线可越过暂时写不出的拖动或位置，路由同时丢弃失效缓存。原生端还会识别已经结束的拖动。
- 遇到文件锁，原生线程单独跳过被占用的环，1 至 50 ms 退避重试。输出延迟队列长度不超过该环的槽数。满时淘汰最旧项并计数告警。普通 owner 发布最多等 300 ms，期间不持有会话互斥锁。已提交状态允许延迟写入，超限值清除旧的重放缓存。
- 业务队列限 512 条，优先淘汰可覆盖项目。全是可靠事件时继续写会淘汰最旧事件并报告溢出。另为每个活动实例保留一位位置通知，为当前设置子进程保留退出完成通知。检查 `dropped_reliable`、`dropped_transient`、`publish_errors`、`read_errors`、`event_overflow`、`rejected` 和 `coalesced` 区分覆盖、错误和主动合并。
- v1 的可靠通道保留独立容量、顺序、设置重试及专用业务回执。发布成功表示写入环或已提交快照被接受，并不保证离线或无限停读后可恢复所有命令。v1 没有每个读者的共享 ACK、持久日志或全局恰好一次交付。

## 链路兼容和平台实现

| 环 | Windows 和 Linux 默认槽数 | macOS 默认槽数 | 用途 |
| --- | ---: | ---: | --- |
| main-in | 64 | 8 | 实时入站 |
| main-reliable-in | 128 | 32 | 控制和用户事件入站 |
| main-out | 64 | 8 | 实时广播 |
| main-control | 128 | 8 | 控制广播 |

每槽 65536 字节，包括 UTF-8 Envelope。四环有效载荷上限合计分别为 24 MiB 和 3.5 MiB。创建出现 I/O 错误时逐次减半至 2 槽。旧 API 显式指定的容量不变。

- Windows 用当前会话命名的两个自动复位事件和 `WaitForMultipleObjects`。Unix 使用私有目录中权限 0600 的非阻塞 FIFO 与 `poll`，检查文件种类和用户，拒绝跟随符号链接。Wayland 与 X11 共用传输层。
- 通知只提示有新数据。发送者先提交再发信号。无事件时约每 250 ms 检查一次游标，覆盖旧二进制未发信号及写后崩溃等情况。升级应一起重启进程以启用新路径，尤其不能混用旧的 Qt 映射生命周期。
- 各消费者持有独立的本地游标。尾附加从下一序列开始，非尾附加从最早保留条目开始。过期和损坏槽跳过并计数。Envelope 字段仍是 `sender`、`exclude`、`line`、`message_id`、`reliable`。入站强制要求对象、非空 sender 和有效消息，Python 兼容读取器仍可处理裸行。

## 二进制协议保持不变

| 队列头偏移 | 类型 | 内容 |
| --- | --- | --- |
| 0 | 8 bytes | `BDIPC01!` |
| 8 | u32 LE | 版本 `1` |
| 12 | u32 LE | 槽数 |
| 16 | u32 LE | 每槽最大 payload 字节数 |
| 20 | u64 LE | 下一条序列号 |

队列大小严格等于 `28 + count * (12 + size)`。序列 `s` 的槽起点为
`28 + (s % count) * (12 + size)`，其头部依次为 u64 LE 序列号和 u32 LE
消息字节长度。后面是 UTF-8 payload。首条序列号为 0，末尾 CR/LF 移除，
空 payload／超过槽大小的发布失败。无效 UTF-8 与旧 Python 一样以替代字符解码。
不会将字节数组强转为未对齐的 Rust 结构体。

### 锁顺序和文件生命周期

创建／回收使用 `.owner` 独占锁 → `.lease` 独占锁 → `.shm` 数据锁。
附加者持 `.lease` 共享锁直到解除映射。数据读写只取 `.shm` 锁。
关闭不在持有数据锁时等待 owner，且清理锁都使用 try-lock。最后一个参与者在
owner 已退出后删除 `.shm`。活跃队列的重复 create 不会清空数据。

`.owner` 与 `.lease` 是稳定锁名，故意保留空文件，不在运行中删除以避免 Unix
锁命名空间分裂。每个进程的映射和句柄均会释放，正常最后关闭删除数据文件。
全部进程被强制终止时，操作系统释放锁。下一次 create 可回收遗留数据文件。

锁由 fs2 提供：Windows 使用 LockFileEx，Unix 使用 flock。数据锁仍锁定原
`.shm` 文件，能与旧 Python 的 Windows 首字节锁／Unix flock 冲突并正确串行化。
旧实现不认识新 lease，故新旧版本只承诺数据格式／读写互通。滚动升级时必须先退出
旧进程再重建队列，不能让旧创建者继续执行其不安全的截断／unlink 生命周期操作。

### 环形菜单独立通道

首次右键请求时，主程序创建私有映射文件，并通过 `--commands PATH --parent-pid PID`
启动 `bandori-radial`。Rust 从最早保留的命令开始读取。父进程等到 stdout 的
`READY` 后再按序发布已暂存的请求。每批最多七条，留一个槽给退出请求。
发布完成后，父进程为每条命令向 stdin 写入一行 `WAKE`。子进程消费命令后从 stdout
返回 `ACK`，父进程收到整批回执后才发布下一批。ACK 用于释放槽位，窗口打开和关闭
另有状态事件。空闲期间无需定时轮询。父进程以原有的 OwnedProcesses 等待退出和回收映射。

除 `EXIT`、`WAKE`、`READY`、`ACK` 外，消息使用命令名、制表符和 UTF-8 JSON 对象。
窗口协议使用 `version: 1`。单个窗口的消息同时携带 `character_id` 和 `request_id`。

| 方向 | 消息 | 语义 |
| --- | --- | --- |
| 父 → 子 | SHOW | 新请求取代同角色的上次请求。传递菜单项、锁定值、原始点击坐标与坐标空间、输出标识和工作区 |
| 父 → 子 | CHAT | 插件批准或改写为聊天的动作。只接受有待处理 ACT 的当前请求一次 |
| 父 → 子 | CLOSE / DROP | 关闭对应请求 / 移除已离线角色的窗口 |
| 父 → 子 | SYNC / SCREENS | 同步全局拖动锁 / 输出列表、缩放、工作区和备用鼠标位置。仅在有活动菜单时发送 |
| 子 → 父 | STATE | `state` 为 `OPEN` 或 `CLOSED` |
| 子 → 父 | ACT / LOCK | `action` 为当前可用动作标识，`locked` 为布尔值 |

动作只在当前窗口已打开且请求编号匹配时执行一次。插件可以取消或改写动作，
无法通过事件补丁把点击转给别的角色。设置保存失败时，父进程向菜单回传已保存的锁定值。
角色移除、桌宠重启或菜单子进程退出后，旧请求失效。菜单进程崩溃后再次右键会启动新进程。

聊天按钮的 `SHOW.chat` 仅含 `pet`、`group_characters` 和 `hook`。默认由菜单直接启动或聚焦聊天主窗，只有插件拦截需要返回 `ACT`。已运行的独立 Chat 在控制队列直接读取 `FOCUS_CHAT`，无需主程序从入站队列再次广播。

私有管道上的聊天服务消息不占菜单队列槽位，也不产生 ACK。父进程在 READY 和首次 WAKE 之间写入一次 `CHAT_CONFIG`，仅此通道可指定可执行路径和固定参数。菜单启动的 Chat 通过 `CHAT_FRAME` 与父进程交换最多 2 MiB 的服务帧，`generation` 区分同一菜单进程内的聊天实例。`CHAT_EXIT` 只释放对应实例的网关，`CHAT_ERROR` 用于显示错误。详见[聊天进程边界](rust-chat-host.md#进程边界)。

## 构建和验收

先按 [项目安装说明](../README.md) 准备 Rust、Python、Qt 和各系统图形依赖。两个 Cargo 工作区分别锁定依赖。以下命令在仓库根目录运行。

```sh
cargo fmt --manifest-path native/pet_backend/Cargo.toml --all -- --check
cargo check --locked --manifest-path native/pet_backend/Cargo.toml --workspace --all-targets
cargo clippy --locked --manifest-path native/pet_backend/Cargo.toml --workspace --all-targets -- -D warnings
cargo test --locked --manifest-path native/pet_backend/Cargo.toml --workspace --all-targets
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p pet-ipc --examples
cargo build --locked --release --manifest-path native/pet_backend/Cargo.toml -p bandori-pet-native
cargo fmt --manifest-path native/chat/Cargo.toml --all -- --check
cargo check --locked --manifest-path native/chat/Cargo.toml --workspace --all-targets
cargo clippy --locked --manifest-path native/chat/Cargo.toml --workspace --all-targets --no-deps -- -D warnings
cargo test --locked --manifest-path native/chat/Cargo.toml --workspace --all-targets
cargo build --locked --release --manifest-path native/chat/Cargo.toml -p bandori-chat -p bandori-radial
python tools/build_ipc.py
python tools/build_audio.py
python -m pytest tests -q -rs
```

- `tools/build_ipc.py` 探测生成路径中的扩展并实测收发。打包后用 `tools/smoke_frozen_ipc.py` 验证包内扩展和真实事件助手，缺文件时不借用源码目录。
- `pet-ipc/tests/router_process.rs` 用独立 Rust 进程检查多实例过滤、并发命令顺序、异常结束、超时、重连和锁回收。`tests/test_native_router.py` 使用保持 GIL 的系统睡眠和真实锁，验证订阅暂停、退出、重启及向导命令。
- 可用桌面时将 `BANDORI_CHAT_TEST_EXE`、`BANDORI_RUST_RADIAL_EXE` 指向 Chat 和菜单可执行文件。将 `BANDORI_CHAT_AUDIO_PET_EXE`、Windows 的 `BANDORI_CHAT_GPU_PET_EXE` 指向编译好的 Pet。前者需要本地输出设备。用 `python tools/smoke_main_router.py` 做隔离的真实主程序启动与切换测试，用 `python tools/smoke_reminder_lip.py` 做本地提醒音频复位测试。
- 运行 `python tools/smoke_main_router.py --steady-seconds 300` 可让 Pixel 和 Live2D 同时驻留五分钟。每 10 秒记录真实进程的线程、句柄、驻留内存及会话计数，并检查两实例仍有效。结束后继续测试切换、异常退出、重启和回收。

### Windows x86_64 测量

详见[方法、机器、全部场景与原始数据](rust-ipc-benchmarks.md)。固定同一负载二进制和 8/32/8/8 槽，三路位置加一路口型分别为 60 Hz，三轮各 10 秒。延迟为发送到独立 Rust 观察者收取，不含渲染。PyO3 计数仅含数据中继。

| 指标 | 旧 Qt 中继 | Rust 等容量 |
| --- | ---: | ---: |
| P50 / P95 / P99 毫秒 | 8.517 / 15.255 / 16.139 | 1.026 / 2.020 / 2.115 |
| Python 每轮实时收包 | 2400 | 0 |
| PyO3 数据调用每秒 | 368 | 0 |
| 60 Hz 单核 CPU | 0.405% | 0.000%（计时精度内） |
| 240 Hz 单核 CPU | 1.217% | 0.101% |
| 240 Hz 输出条数每秒 | 334.49 | 960.95 |

[后续版本 65 秒压力检查](benchmarks/router-soak-windows-x86_64.json) 使用 `62355ab` 的路由实现、Windows 默认容量、相同发送端、三路位置和一路口型各 240 Hz。62,465 条中匹配 62,463 条，主动合并 2 条，65 条可靠命令全部到达，无重复、拒收、环覆盖或 Python 投递。P50 / P95 / P99 分别为 1.043 / 2.037 / 2.157 毫秒。注册和心跳另计。这是一轮额外的压力检查，未并入原先三轮基准。
