# Rust 原生 IPC 路由与进程边界

`BandoriPet` 在 `bandori-host` 内管理本次会话。它直接创建 `pet_ipc::router::Router`，路由线程持有四个 v1 映射。原生桌宠、聊天、轮盘、语音、服务和退出流程都可在未加载 Python 与 Qt 时运行。按需打开设置后，Qt 通过继承的专用管道与 Rust 交换配置和控制请求。

## 迁移前后

`888f7592b5d4ebf5f1f168db93121979ce3266bf` 中队列的映射和锁已迁入 Rust，Qt 主线程仍负责转发。`1dbf09b` 已经由 Rust 路由实时数据，Python 主程序继续持有进程、业务订阅和配置。当前主机同时拥有上述职责。

```text
Chat / Compact / Pet / 提醒语音
             ↓ main-in 或 main-reliable-in
        pet-ipc Router ──→ main-out / main-control ──→ Pet / Compact / Chat
             ↕ ready、drain、publish                           │
       bandori-host Runtime ←──→ Python Qt 设置进程 ←── 只取控制环
         │       │        └── 私有 RUNTIME 请求、响应和订阅
         │       └──→ pet-services / 插件宿主
         ├── 私管道 ←→ Chat / Compact
         ├── 私有命令环和管道 ←→ Radial
         └── 管道 ←→ 音乐服务 ── BDLEVEL! ──→ Pet
```

映射环允许多个进程从独立游标读取同一条广播。路由线程写一次，接收端按 `exclude`、命令目标和角色过滤。音频电平、设置权限、配对链接、插件参数和对话历史各有独立的数据路径。共享映射中的发送者标识仅用于寻址。需要设置所有者身份的操作只从当前受管设置子进程的私有管道受理。

## 源码职责

下表中的后端 crate 位于 `native/pet_backend/crates/`，聊天 crate 位于 `native/chat/crates/`。

| 模块 | 路径 | 职责 |
| --- | --- | --- |
| 协议与路由 | `pet-ipc/src/{lib,storage,wake,paths,message,lip}.rs`、`router/` | 映射、通知、Envelope、注册、批处理、快照、订阅和统计。两个 Cargo 工作区复用同一源码 |
| 会话所有者 | `bandori-host/src/{main,paths,runtime,children}.rs` | 获取实例锁，创建会话，启动与回收进程，绑定角色，处理路由事件与退出 |
| 宿主业务 | `bandori-host/src/{settings,services,windows,api}.rs`、`runtime/` 和 `windows/` | 校验身份和代次，持久化配置与位置，管理窗口、菜单、私管道请求和回执 |
| 桌宠 | `native/pet_backend/src/{ipc,main}.rs` | 注册实例，处理控制、动作、拖动、位置与口型，支持 Live2D、VRM 与 Pixel |
| 聊天与声音 | `chat-host`、`chat-services`、`bandori-chat`、`pet-speech`、`pet-audio` | Chat、Compact 分别注册，播放线程发送口型，Compact 直接跟随位置 |
| 后台服务 | `pet-services`、`pet-screen`、`pet-scheduler`、`pet-db` | 通过有界回调申请展示、广播或提交配置，宿主校验授权并回执。移动端 TLS 会话、数据库及模型请求均保留各自的生命周期 |
| 设置与兼容 | `settings_process.py`、`bandori_core/{runtime_client,settings_bus,shared_memory_ipc,mapped_memory}.py`、`pet-ipc-python` | 请求、展示、退出和旧发送接口。开发测试可以通过 PyO3 单独构造路由器 |
| 插件 | `pet-plugin-host`、`pet-plugin-rpc`、`plugin_worker.py` | 独立 RPC、能力检查和工作进程。`ipc.broadcast` 仍要求 `ipc.raw` 授权 |

## 消息和路由表

“控制”指独立可靠环，“普通”指可覆盖的实时环。入站可以选更强的通道。出站由 `message::is_reliable` 按消息正文重新分类，路由器自行计算排除目标。表中的“宿主”均指 Rust 主程序。

| 消息 | 来源与通道 | 消费和授权 |
| --- | --- | --- |
| `REGISTER`、`UNREGISTER` | 可靠入站 | PET、CHAT、COMPACT、SETTINGS 建立、续期或注销。新注册才触发缓存重放 |
| `LIP` | Chat、Compact、提醒音频或兼容发送者 → 普通 | 按角色寻址，同角色各实例共用口型，拒绝非有限值 |
| `PEER_POS` | 登记过的 PET → 普通，排除本人 | 其他 Pet 和 Compact 直接读取。宿主取每实例最新快照，只订阅首次可用与就绪改变 |
| `PEER_DRAG`、`PEER_DRAG_END` | PET → 普通累计位移、控制终值，排除本人 | 按实例与拖动编号隔离，终值后丢弃同次迟到采样 |
| `PEER_OFFLINE` | 注销、超时、进程结束 → 控制 | 同角色还有实例时带离线实例，最后一个离线时清理整角色 |
| `ACTION`、`EMOTION`、`PREVIEW_MOTION` | Chat 或兼容指令 → 普通 | Pet 处理目标角色指令 |
| `NATIVE_CONTROL` | 控制，旧 `music_scale` 仍按普通分类 | 共享入站仅允许 motion、action、expression、position、visibility、reset、status、music_scale。关闭实例、写文件等命令由宿主直接发布 |
| `NATIVE_EVENT` | 已登记 PET → 角色和实例校验 | 双击检查所有者和服装后生成 `POKE_USER`。宿主再次检查发送者、角色和服装，处理位置保存、右键、就绪及服装快照 |
| `POKE_USER` | 控制，排除已展示 `llm_tool/to_user` 的 Chat 发送者 | 兼容发送和双击复用路由，开启 Compact 时宿主订阅 |
| `AI_EVENT`、`CHAT_EVENT`、`REMINDER_EVENT` | 普通、控制、控制 | 路由器广播入站事件。宿主直接发布本地服务事件，按当前配置决定展示 |
| `CHAT_INTERACTION` | CHAT 可靠上报四元组 | 路由器去重、缓存忙碌状态。切换会话产生内部 `CONVERSATION_LEFT`，宿主撤销相应屏幕气泡和待定请求 |
| `SCREEN_HISTORY` | CHAT 或 COMPACT → 控制，排除发送者 | 仅允许 user_key、character 和整数 conv_id。接收者读取 SQLite。屏幕气泡由宿主核实当前窗口代次和展示回执后通知 |
| `SETTINGS`、`MODEL`、`LAUNCH`、`EXIT` | 托管设置经 `settings.command` 私管道提交 | 共享入站的设置事件限兼容字段或已落盘状态的刷新。共享身份不能授权首启、退出或私有配置操作。控制环只重放已提交的设置摘要 |
| `SCREEN_SETTINGS_QUERY`、`SCREEN_STATUS`、`SCREEN_SETTINGS_ACK` | 受管设置请求，宿主以控制环和设置管道回复状态和回执 | 按操作编号去重，最多缓存 128 条业务回执。ACK 确认持久化，测试进行和结果另发状态 |
| `OPEN_CHAT`、`FOCUS_CHAT` | 保留控制通道分类 | 宿主通过私管道打开或聚焦 Chat，跟踪就绪、聚焦确认与窗口代次 |
| `OPEN_SETTINGS`、`FOCUS_SETTINGS`、`CLOSE_SETTINGS`、`SHOW_COSTUMES` | 打开请求交宿主，控制环通知设置窗口 | 重用现有设置窗口或按需创建 Qt 进程 |
| `OUTFIT_DESCRIPTION` | 旧 PET 请求 → 宿主 | 核对活动实例、角色与服装。新版按实例收取渲染快照，服务返回有前置条件的配置修改 |
| `NATIVE_MUSIC_SOURCE` | 宿主 → 控制 | Pet 直接读[共享电平](native-music-bounce.md)，状态变化才更新来源 |
| `SHUTDOWN` | 宿主 → 控制 | 退出时向晚到的新注册方补发，不再重放设置。由设置请求退出或重启时，该窗口先走私管道响应和 EOF |

`POSITION_READY` 是内部订阅标志，读出时以 `PEER_POS` 返回最新位置。`SETTINGS_DRAINED` 是对应设置进程结束后下一次可靠入站读取完成的内部通知。它与 `CONVERSATION_LEFT` 都不能从外部入站伪造。

## 运行、订阅与故障恢复

1. 主机先取得数据目录的独占 `.runtime/host.lock`，按会话名调用 `Router::start_temporary`，创建四个映射和两个入站唤醒通道。创建失败会尝试新会话名，已有活动会话不会被重置。`SessionRecord` 在用户私有目录发布发现记录，按规范化的数据目录区分实例。
2. 端点附加输出环后注册并定期续期。路由器最多跟踪 512 个活动端点，身份和角色字段各限 1024 字节。已登记身份不能中途改类型或冒充其他桌宠实例。约每 500 毫秒检查一次，超过 8 秒无活动则清除快照、拖动和该发送者仍拥有的口型。后续心跳可以重新登记。
3. `own_pet` 绑定实例、角色和服装。替换时发送按实例定向的关闭指令并 `retire_pet`，暂存退役标识以拒绝迟到的旧帧。最后一只同角色实例离线后清理角色状态。共享环延续本机同一用户的信任模型。能任意写入映射的同用户进程不在这个隔离边界内。
4. `settings_process.py` 使用 `owned-settings-…` 代号。主机仅接收仍活动的子进程管道消息。设置退出后撤销该连接的请求和订阅，再经 `settings_exited` 核对首启是否收到 `LAUNCH`。新一代窗口不会沿用旧回执的操作所有权。
5. 退出时宿主停止接收新业务，取消异步请求，广播 `SHUTDOWN`，菜单另收 `EXIT`。进程管理器先等待，超时再终止并回收子进程。桌宠退出时先同步可靠入站尾部，保留待写入的最后位置。后台服务和插件结束后，`Router::close` 唤醒等待者并回收路由线程。

### 数据与 UI 边界

- `runtime::topics` 选择主机业务订阅，已提交的 Compact 配置决定气泡主题。路由器在原生线程推进入站、合并、转发和过期回收。Tokio 主循环在 `select!` 内等待 `Router::ready`，再用 `drain` 批量取出业务事件。取消一次等待不会消费事件。`wait_ready` 保留给同步调用者和绑定测试。
- `position(instance)`、`has_pet`、`chat_busy`、`peers` 和 `stats` 用于判断状态与诊断。`sync` 和 `sync_settings` 作为入站读取屏障，等待上限 500 毫秒。
- `publish` 不回灌入站。仅已接受的 `SETTINGS` 和 `SCREEN_STATUS` 可请求缓存重放。敏感修改、导入或过大的配置广播只带字段名，不能通过该环抄送凭据。状态回执和配置提交详情见[运行时 API](rust-native-migration/RUNTIME_API.md)。
- 托管 Qt 使用 `RuntimeClient` 在独立读写线程处理 `RUNTIME` 制表符前缀与 UTF-8 JSON 行。客户端单帧最多 2 MiB，最多 64 个未完成请求。宿主最多运行 16 个异步作业。超时、取消和断开按请求所有者处理。`companion.issue_pairing` 和 `companion.revoke` 只接受当前受管设置管道。诊断 `--stdio` 不能调用这两个方法。
- 设置进程只读控制环。托管模式下的配置变更按私管道 `configuration.changed` 事件更新。聊天、Compact 的私管道处理代次、插件授权、确认、取消、显示器拓扑和初次几何绑定。连续位移走普通环。详见[聊天进程边界](rust-chat-host.md#进程边界)。

### 实时数据与背压

- 播放线程在实时音频回调之外采样，`LipFrame` 复用行和编码缓冲。提醒播放每 33 ms 采样一次。播放任务切换、取消及完成时发送复位。较早来源的复位不能覆盖另一来源的活跃口型。Pet 在 750 ms 没有新口型时复位。批内按来源和角色合并，受阻的出口仅保留每个目标的最新帧并丢弃超时帧。
- 位置保留原坐标、尺寸、DPI、Wayland 逻辑坐标和输出信息，旧发送者缺少 instance 时补上。按来源及角色合并位置，按来源及拖动编号合并累计拖动。先校验再合并，保留项之间的顺序不变。首帧或尺寸可用性改变时单独标记受影响实例，取出时提供该实例最新位置。
- Router 先读可靠再读普通，通道内有序，跨环没有总顺序。结束、离线可越过暂时写不出的拖动或位置，路由同时丢弃失效缓存。原生端还会识别已经结束的拖动。
- 遇到文件锁，原生线程单独跳过被占用的环，1 至 50 ms 退避重试。输出延迟队列长度不超过该环的槽数。满时淘汰最旧项并计数告警。普通 owner 发布最多等 300 ms，期间不持有会话互斥锁。已提交状态允许延迟写入，超限值清除旧的重放缓存。
- 业务队列限 512 条，优先淘汰可覆盖项目。全是可靠事件时继续写会淘汰最旧事件并报告溢出。另为每个活动实例保留一位位置通知，为当前设置子进程保留退出完成通知。检查 `dropped_reliable`、`dropped_transient`、`publish_errors`、`read_errors`、`event_overflow`、`rejected` 和 `coalesced` 区分覆盖、错误和主动合并。
- 拒绝总数 `rejected` 分为三类。`rejected_retired` 统计已退役实例的迟到消息，`rejected_malformed` 统计信封或发送者字段无效的消息，`rejected_route` 统计未通过后续路由检查的消息。切换角色时应单独检查三项，避免把旧实例退役当作当前协议错误。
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

创建与回收按 `.owner` 独占锁、`.lease` 独占锁、`.shm` 数据锁的顺序进行。附加者持 `.lease` 共享锁至解除映射，读写只取数据锁。活动队列不能重复创建或清空。普通关闭先解除映射，再以非阻塞锁尝试清理，最后一个参与者在所有者退出后删除 `.shm`。断线恢复的 `close_after_disconnect` 可以等待至多 1 秒，让崩溃进程的操作系统锁释放。在旧代归属尚未确定时，读者继续持有旧租约。

生产主机使用临时映射和随机会话名。Windows 用 `FILE_FLAG_DELETE_ON_CLOSE` 在最后一个文件句柄关闭后清理。Unix 以 `0600` 独占创建，最后存活的读者可以清理对应的 FIFO。全部进程同时被强制终止时仍可能存在残留。新会话不重用旧会话的临时文件。稳定的 `.owner` 与 `.lease` 辅助锁文件有意保留，以免 Unix 文件名被重新创建后产生两套锁。

锁由 fs2 提供，Windows 使用 LockFileEx，Unix 使用 flock。数据锁仍锁定同一个 `.shm` 文件，能与旧 Python 的 Windows 首字节锁或 Unix flock 串行化。旧创建者不了解新租约，跨版本只承诺数据格式和读写互通。升级前应退出旧进程，再按新会话创建映射。

### 环形菜单独立通道

首次右键请求时，Rust 主机创建随机文件名的私有映射队列，通过 `--commands PATH --parent-pid PID`
启动 `bandori-radial`。主机等到 stdout 的 `READY` 后按序提交已暂存的请求。
环形队列有 8 个 32 KiB 的槽位，最多 7 条命令等待回执，另留一个槽给退出请求。
每次发布成功后，主机向菜单 stdin 写入一行 `WAKE`。菜单处理命令后向 stdout 写入
`ACK` 释放一个槽位。窗口打开和关闭另有状态事件。

主机最多暂存 256 条命令，仅合并相邻的显示器快照。遇到读锁时保留原命令，
在回执或维护时重试。超过 10 秒没有进展则回收该菜单进程。菜单输入和输出通道分别
容纳 16 条命令和 128 条事件，阻塞读写在后台线程执行。输出队列过载时菜单报错退出，
避免丢失回执后继续使用残缺会话。Windows 在最后一个文件句柄关闭时删除临时映射。
Unix 由映射所有者正常关闭，父进程意外退出时由菜单检测管道断开并清理。

除 `EXIT`、`WAKE`、`READY`、`ACK` 外，消息使用命令名、制表符和 UTF-8 JSON 对象。
窗口协议使用 `version: 1`。单个窗口的消息同时携带 `character_id` 和 `request_id`。

| 方向 | 消息 | 语义 |
| --- | --- | --- |
| 父 → 子 | SHOW | 新请求取代同角色的上次请求。传递菜单项、锁定值、原始点击坐标与坐标空间、输出标识和工作区 |
| 父 → 子 | CLOSE / DROP | 关闭对应请求 / 移除已离线角色的窗口 |
| 父 → 子 | SYNC / SCREENS | 同步全局拖动锁 / 输出列表、缩放、工作区和备用鼠标位置。仅在有活动菜单时发送 |
| 子 → 父 | STATE | `state` 为 `OPEN` 或 `CLOSED` |
| 子 → 父 | ACT / LOCK | `action` 为当前可用动作标识，`locked` 为布尔值 |

动作只在当前窗口已打开且请求编号匹配时执行一次。插件可以取消或改写动作，
无法通过事件补丁把点击转给别的角色。设置保存失败时，父进程向菜单回传已保存的锁定值。
角色移除、桌宠重启或菜单子进程退出后，旧请求失效。菜单进程崩溃后再次右键会启动新进程。

所有按钮均通过 `ACT` 返回主机。聊天主窗由 `bandori-host` 管理，其私有服务管道和菜单相互独立。
菜单不再接受聊天程序路径、启动参数或转发服务消息。旧版 `CHAT_CONFIG`、`CHAT_FRAME` 和
`CHAT_EXIT` 无法触发聊天操作。独立协议客户端对当前点击发送的 `CHAT` 只会收到一次
`CHAT_ERROR`。详见[菜单打开聊天](rust-radial.md#从菜单打开聊天)。


## 构建和验收

按[项目安装说明](../README.md)准备 Rust、Python、Qt 和系统图形依赖。以下命令在仓库根目录运行。两个 Cargo 工作区分别锁定依赖。开发测试需要完整扩展集，发行配置使用 `tools/build_extensions.py --runtime-only`。

```sh
cargo fmt --manifest-path native/pet_backend/Cargo.toml --all -- --check
cargo check --locked --manifest-path native/pet_backend/Cargo.toml --workspace --all-targets
cargo clippy --locked --manifest-path native/pet_backend/Cargo.toml --workspace --all-targets --no-deps -- -D warnings
cargo test --locked --manifest-path native/pet_backend/Cargo.toml -p pet-ipc -p bandori-host -p pet-services --all-targets
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p pet-ipc --examples
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-host --example runtime_peer
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-host
cargo build --locked --release --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-pet-native -p pet-assets
cargo fmt --manifest-path native/chat/Cargo.toml --all -- --check
cargo check --locked --manifest-path native/chat/Cargo.toml --workspace --all-targets
cargo clippy --locked --manifest-path native/chat/Cargo.toml --workspace --all-targets --no-deps -- -D warnings
cargo build --locked --release --manifest-path native/chat/Cargo.toml -p bandori-chat -p bandori-radial
python tools/build_extensions.py
python -m pytest -q tests/test_native_router.py tests/test_native_runtime_api.py tests/test_runtime_client.py tests/test_companion_runtime.py
```

- `pet-ipc/tests/router_process.rs` 通过不同进程检查多实例过滤、并发顺序、异常退出、超时、重连和锁回收。绑定测试 `tests/test_native_router.py` 另以保持 GIL 的系统睡眠和真实文件锁验证路由不依赖 Python 的调度。
- `tests/test_native_runtime_api.py` 通过受管的 `runtime_peer` 验证私管道、配置冲突、过期、取消和进程归属。`tests/test_companion_runtime.py` 在临时目录运行真实主机和受管 RuntimeClient，验证配对与撤销、证书 pin、无效请求和共享环脱敏。需要 Python cryptography。
- 安装包用 `tools/smoke_frozen_ipc.py` 验证打包扩展和真实事件助手。`tools/smoke_reminder_lip.py` 单独检查开发音频绑定。生产提醒、口型、OneBot、本地 HTTP 和退出后会话落盘通过 `tools/smoke_native_services.py --program <BandoriPet 路径> --audio` 运行，需要本地模型和可用音频输出。
- 在图形桌面上运行 `python tools/smoke_native_host.py --steady-seconds 300`，让 Pixel 和 Live2D 同时驻留五分钟，随后测试切换、异常退出和回收。`tools/smoke_main_router.py` 保留为同一探针的旧命令。当前主机的测量和局限见[迁移性能记录](rust-native-migration/PERFORMANCE.md)。

### Windows x86_64 历史路由测量

下列数据来自此前的 Qt 中继与独立原生路由器对照，当时仍有 Python 测量驱动。它们只反映当时的传输工作负载。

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
