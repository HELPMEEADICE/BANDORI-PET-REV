# 后台服务迁移记录

基线为 `1dbf09b23d4ced1502d171143f753d685331dce5`。本页追踪 `pet-services` 模块。音乐弹性子进程、配置持久化和 IPC 由宿主直接管理。聊天服务提供方负责 `pet-agent` 和 `pet-speech`。

| 旧模块及职责 | 调用方 → 依赖 | 所有者和生命周期 | 常驻、Qt／Python | 目标模块 | 状态、测试与删除条件 |
|---|---|---|---|---|---|
| bandori_services/local_integrations、local_http_server、local_port_security、ai_status_server，bandori_chat/chat_integration_server | main → HTTP、DB、overlay | 主进程持有 loopback listener，授权后惰性开库 | 按配置，HTTP 无 Qt，Python | http、external | [x] 主机接入，鉴权、批次和超时通过，已清理旧服务 |
| bandori_services/onebot_message、napcat_adapter、napcat_replies | main → WebSocket、外部历史、LLM | 每连接拥有回复任务，断线全部撤销 | 按配置，Qt + Python | onebot、napcat | [x] 规范化差分及本地 WebSocket + LLM 验证通过，已清理旧服务，未连接外部 QQ |
| bandori_core/alarm_manager、reminder_core、proactive_care_policy | main → pet-scheduler、提示词、通知、TTS | 服务持有定时器和后台任务，配置由主机合并 | 调度常驻，Qt + Python | schedule、care、voice | [x] 过期、并发、保存冲突、语音取消通过，已移除旧调度器，保留设置编辑 |
| bandori_core/screen_round，bandori_platform/screen_awareness、screen_transport、desktop_state、capture_safety、screen_capture | 提醒和电脑工具 → 授权检查、pet-screen、视觉模型、compact、DB | 每轮独占，退役需取消，展示确认后记历史 | 按配置，Qt + Python | pet-services/screen、desktop、pet-screen、chat-services/computer | [x] 合成场景、Windows 会话结构与 TLS 回环通过，旧 Python 服务和包装均移除。开发构建保留 PyO3 合成图像测试，实际屏幕权限未验证 |
| bandori_core/event_db_manager、special_event_manager | main → 资源 JSON、系统通知 | 首次及本地午夜检查，每日一次 | 常驻，Qt + Python | events | [x] 生日开关、跨年、失败重试、挂起恢复调度通过，已清理 Qt 定时器。提示词所用 event_db_manager 随 LLM 迁移 |
| bandori_companion/companion_server、companion_controller、companion_security，bandori_core/native_chat_gateway | Chat gateway → TLS、WebSocket、chat-host 私管道 | 仅启用后绑定局域网端口，设备认证与 profile 隔离 | 按配置，Qt + Python | companion | [x] 配对、撤销、权限、音频分片和回执回环测试通过，已清理 Python 网络服务、网关和身份认证逻辑，保留 Qt 配对与撤销控件 |
| bandori_audio/tts_manager、tts_realtime、tts_common | 提醒、屏幕、设置试听 → TTS 和 pet-audio | 最新一次语音独占，取消清口型。试听请求由设置进程持有 | 按需，Qt + Python | voice → pet-speech，Qt → audio.test_speech | [x] 语音、双宠口型、原生和离线试听及断线关闭已验证。移植测试，删除旧 Python 请求、翻译、流式消费和播放实现 |
| bandori_audio/asr_manager.ASRMicrophoneQuery | Qt 设置 → RuntimeClient → PortAudio | 页面显示或手动刷新时一次，关闭取消 | 按需，Qt + Python | audio.list_devices → pet-speech → pet-audio | [x] 托管设置通过私管道查询，不启用录音，独立设置保留原生 chat 离线命令。设备 ID、取消、断线和销毁后迟到结果通过 |
| bandori_models/outfit_description，bandori_ui/native_pet_services，bandori_core/main_events | 就绪模型 → NATIVE_CONTROL → 渲染器 → pet-agent → 配置 | 单独临时目录，按实例绑定，最多两路并发，关闭或换角色取消 | 按配置，Qt + Python | outfit、outfit/capture | [x] 真机 Live2D、Pixel、回环模型与缓存通过。清理旧提示词调用方和 Python Worker 后，独立设置规范化及生命周期共 5 项测试通过 |
| bandori_services/usage_session | main → pet-db | 启动后 1.3 秒建立独立连接，300 秒心跳，关闭时结束一次 | 常驻，Qt + Python | usage | [x] 故障注入、提前退出和真实 SQLite 关账验证通过，已删除旧模块 |
| main.apply_chat_attachment_retention | main → bandori_chat/chat_attachment_manager → pet-db | 显式启用才在启动后 2.5 秒及每 6 小时清理受管副本和数据库引用，修改设置时立即重新评估 | 定时，Qt + Python | attachments | [x] 临时目录、时间边界、禁止递归和引用清理通过，设置页保留手动清理入口 |
| main.repair_windows_startup_command、startup_manager | main → 旧 Run 值、Qt 设置 | 已启用时启动后一次，离线仅用户主动编辑 | Windows、Qt + Python | pet-platform/startup、pet-window/placement/registry | [x] 策略、命令格式、错误和作用域以模拟值验证，移除无条件 Python 修复逻辑，未修改真实注册表 |

## 主机边界

`Services::start(data_dir, assets, cfg, send)` 仅启动独立的 Tokio 服务线程。通过 `reload(cfg)` 收取主机已确认的配置，`state(facts)` 覆盖最近桌面事实，`screen_test(operation)` 请求手动检查，`screen_resumed()` 撤销旧轮并延迟恢复，`chat_audio(msg)` 接收 Chat 专管道音频，`shutdown()` 关闭。事实包括 chat_busy、notification_available、screen_busy 和 pets 数组。每只宠物携带 character、instance、visible、pressed、position。回调 `send(Event) -> bool` 必须快速返回队列接收结果。

- `Broadcast(String, Permit)` 向既有可靠或实时 IPC 路由投递。主机出队前重新检查授权。不得把专用 RPC、凭据和二进制音频混入全局广播。
- `Notify { title, text, permit, reply }` 由主机提交系统通知并回复是否成功。屏幕感知通知和气泡的 permit 随最初的操作发放，在配置授权变化或恢复时同步撤销。主机分派通知、气泡与接收回执时再校验。提醒的屏幕展示不能以入队代替展示回执。
- `Patch { expected, changes, permit, reply }` 在主机复核授权、对比所列键并原子合并，失败返回 false。调用后需要经 reload 获得新快照。Permit 只包含当前操作的授权代次，始终留在 Rust 进程内。
- `Chat { source, method, params, permit, reply }` 经 chat-host 专管道发 kind=request，携带独立 id、来源 android:<uuid> 或 android:state、method、params、expires_ms，3.5 秒超时。permit 仅在 Rust 进程内复核用户及设备授权，不进入任何传输帧。回复 result 或 error。断开立即清理未答复项。
- `android:state` 是仅限内部状态轮询的来源。120 毫秒内最多发出一个未完成请求，最后一个授权设备退出后暂停。私有 `_ifRevision` 含进程内连接标识、SQLite 本地和外部写入计数、活动会话及生成状态。修订相同时只返回流式文本，跳过完整历史读取。设备传入的内部字段先剥离，变更标识只留在本机。
- `PresentScreen { context, text, permit, reply }` 请求 compact 展示并等待真实回执，context 含 character、instance、user_key、conv_id、request、expires_ms。compact 在展示后核对消息尾部并保存历史，主机仅在授权有效且 presented 时用回执中的 conv_id 发送 SCREEN_HISTORY。服务依据回执触发语音和冷却。状态通过 `ScreenStatus(Value)` 发布。
- `set_lip_queue(paths[0])` 在启动后绑定一次当前 main-in 映射。语音工作线程通过 pet-ipc 原生 LipFrame 发送口型和结束归零，UI 线程不转发逐帧数据。
- `audio.test_speech` 接收 text、character 和只含允许的 TTS、翻译字段的 config。设备接受首个数据包后按请求 ID 发一次私有 `audio.started` 事件，播放完成才回复。取消或断开撤销所属任务，超时上限 120 秒。离线 Qt 通过 `BandoriPet --test-speech <root>` 使用同一协议，单个私有管道只许一个试听请求。此路径不读取主配置，不初始化托盘、数据库和桌宠。进程参数和文件不携带试听文本及密钥。
- 私有 `facts.outfit_targets` 仅含当前已就绪实例。服装识别默认关闭，显式授权后由渲染器生成模型图像。按实例和精确临时路径验收 `outfit_snapshot`，限制文件类型、8 MiB 文件长度和 1024 像素边长，重新编码 PNG 后回收文件。显式开启辅助视觉时优先尝试辅助模型，失败可以回退主模型。服务通过有前置条件的 Patch 合并描述，旧 `OUTFIT_DESCRIPTION` 仅接受归属当前活动角色的发送者。服装识别和桌面抓屏为独立的授权路径。
- `facts.characters` 为可选系统通知角色 ID 列表。气泡目标必须可见，定位消息的 instance 必须匹配，宽高必须为正。只有启用屏幕感知且有可用目标时，单个可取消工作线程才会检查前台策略、身份和会话尾部、Windows 活动会话及默认输入桌面。截图之前与模型每次实际写入之前复核。权限撤销再立即恢复也会改变路由代次。沿用已有 pet-screen 的 Scope::Python 选择显示器，该枚举表示抓屏范围，不会调用 Python。原有 Linux 和 macOS 路径只依靠系统抓屏权限，尚无与 Windows 锁屏检查等价的证据。
- `companion.issue_pairing` 接受 profile_key 和 port，校验当前用户和已启用端口后在私管道回复 uri、expiresAt。签发的令牌有效 120 秒。新请求轮换摘要，完成配对会消费摘要。`companion.revoke` 接受 device_id，移除成功返回 true，已撤销返回 false。诊断管道不能执行这两项操作。设置页等待配置持久化后才发请求。旧版 Python 身份准备与持久化只供独立设置的存储线程调用，托管请求失败不得切换到离线写入。

## 基准与验证

2026-12-31 18:38 UTC，修订[宿主 IPC](../rust-ipc.md)、[音乐采样](../native-music-bounce.md)、[历史路由](../rust-ipc-benchmarks.md)及[TTS 端点历史测量](../benchmarks/tts-playback.md)。`cargo test --all-targets --locked --offline -p pet-ipc` 37 项通过，不重复计入测试子进程。Windows 18:31:01 UTC Release 主机配合 Debug 测试端通过 7 项路由和 13 项音乐测试。另以 `music_bounce_benchmark.py --seconds 1 --roles 1 8` 在隔离目录复核 4 对场景的输出结构、每角色探针与启用时唯一的服务。该次与其他构建并行，仅检查工具可用性。20 条本地文档链接有效，34 行历史数值表未变化。

2026-12-31 18:35 UTC，`native-backend.yml` 在托管 Runtime API 测试中加入真实配对、撤销和脱敏校验。先等待受管桌宠观测到变更再检查控制环，避免把进程退出误当成广播已送达。本机 `actionlint`、Ruff 通过。Windows 18:29:45 UTC Debug 主机副本复跑工作流对应的 5 个测试文件，36 项通过。18:31:01 UTC Release 主机副本复跑配对、Qt 和安全测试，18 项通过。仅本地检查，未运行远端 CI。

2026-12-31 18:27 UTC，托管配对、撤销及二维码生成使用设置存储线程，配置保存成功后才发起配对。独立设置在线程中使用独立配置副本。新增防重复、关闭取消、切换用户、撤销确认、离线子线程和私管道失败禁止降级测试。`tests/test_companion_settings_ui.py`、`test_companion_security.py`、`test_companion_runtime.py` 共 18 项通过，Ruff 通过。界面测试使用 offscreen 与模拟设备，实际管理管道测试由 Debug 主机创建受管 RuntimeClient 进程，无外部模型或局域网连接。

2026-12-31 18:25 UTC，新增独立于公开 `--stdio` 的设置配对和撤销服务。签发与撤销串行，TLS 身份、SPKI、地址枚举和随机令牌由 Rust 负责，落盘前复核配置代次、端口和用户，配置只保存摘要与到期时间等元数据。113 项服务单元、6 项 HTTP、2 项 SQL、Windows / Linux x86_64 / macOS arm64 全目标严格 Clippy 均通过。18:25:05 UTC 的 Debug 主机副本与受管 Python RuntimeClient 子进程在显式用户、默认用户和旧用户名三种配置下通过，涵盖未授权入口拒绝、过期、轮换、重复撤销、证书 pin 和配置广播脱敏。临时目录的专用回环监听阻止 WSS 对外开放，未发布真实局域网服务。

2026-12-31 18:13 UTC，模拟 mDNS 注册器与单槽阻塞池在修复前证明监听关闭后仍发生发布，重命名后旧端点也仍有效。现按最初身份写入后的配置代次绑定 TLS 准备、连接与发布。重命名或关闭撤销旧代次，关闭监听时取消尚未开始的注册，已开始的工作仍等待并释放。首次配置写入、重命名再改回、排队取消和在途释放 4 个用例各重跑 25 轮均通过。Windows `pet-services` 单元 108、HTTP 6、SQL 2 测及格式通过。Windows、Linux x86_64 与 macOS arm64 的全目标严格 Clippy 通过。未实际广播局域网或接入手机。

2026-12-31 18:11 UTC，`tools/smoke_native_services.py --audio` 复跑 18:10:27 UTC 构建的 Release 主机 Unicode 路径副本。构建含 `2c7aaaa` 与 `1371208`，早于本轮 mDNS 修复。Pixel + Live2D 就绪、HTTP 两端口鉴权、OneBot 去重及断线、提醒仅一次、目标口型归零（31 毫秒）、输入设备枚举 3 个、托管和独立 Qt 试听、主机关闭及 SQLite 使用会话完整关账均通过。回收 3 个子进程，未录音、未接入真实模型。日志 `.runtime/migration/services-post-saturation-release-audio.log`。

2026-12-31 18:08 UTC，四个共享阻塞槽均被合成任务占用时，原使用会话在 1.5106824 秒后仍未结束，临时 SQLite 的记录与已结束数为 (1, 0)。改为启动、每 300 秒心跳和结束时串行调用专用短期线程，等待 SQL 完成后回收。空闲时没有新增常驻线程。异常释放最后一个所有者时也只结束一次。原场景在未让出任何共享槽的 1.5 秒时限内通过，断言 (1, 1)。8 项 pet-db、105 项服务单元、6 项 HTTP 和 2 项 SQL 争用测试均通过。Windows、Linux x86_64 和 macOS arm64 的严格全目标 Clippy 通过，未连接真实数据库。

2026-12-31 18:04 UTC，无托盘或恢复广播丢失时，屏幕感知在原有计时器与授权检查点对比系统时间、活动时长和定时器延后量。Windows 读取 `QueryUnbiasedInterruptTime`，其他平台以单调时钟作比较。偏差超过 2 秒时撤销旧操作，自动触发至少冷却 60 秒。无新线程或定时器。四项新增测试覆盖两类时钟、无广播自动截止、调整时钟、更换配置与布局探测中断。Windows `pet-services` 单测 103、HTTP 6、数据库集成 2、格式、全目标检查及严格 Clippy 通过。Linux x86_64 和 macOS arm64 上 `pet-services`、`pet-screen`、`pet-db` 的全目标严格 Clippy 交叉检查通过。未实际挂起设备。相同速率推进的两种时钟且未错过回调时，无法证明发生过短暂停顿。

2026-12-31 17:54 UTC，移除仅旧测试导入的 `bandori_platform/capture_safety.py` 和 `screen_capture.py`。`pet-screen/src/safety.rs` 覆盖 WTS 结构偏移、缺失或截断数据、锁屏、非默认桌面、句柄释放、Win7 标记和 Linux / macOS 旧证据级别。`tests/capture.rs`、`src/geometry.rs` 及 `chat-services::computer` 覆盖原来的采集锁等待、布局查询期间撤权、取整、尺寸、边界、隐藏底层错误和回退元数据。真实 `_pet_screen` 合成图像、Qt 和主机共 30 测及 3 子测。`pet-screen` Debug 17 项通过，另 1 项原手动基准在 Release 连同常规测试共 18 项通过。服务包 99 + 6 + 2 项通过。聊天电脑工具 8 测通过，完整 chat-services 74 通过，2 个既有 SenseVoice 模型样本测试未运行。相关严格 Clippy、Ruff、Linux x86_64 与 macOS arm64 的 pet-screen 全目标交叉检查通过。未采集真实桌面。

2026-12-31 17:42 UTC，新增两项真实 SQLite 争用测试。临时库先由另一连接执行 `BEGIN IMMEDIATE`，修复前退出等待至少 3.0169 秒并触发失败。`pet_db::Database::open_with_busy_timeout` 在第一条 PRAGMA 和迁移前设置等待。使用会话按 800 毫秒分段，仅在 SQLite 的 busy / locked 错误时重试，期间响应关闭。其他用户继续默认 10 秒。相同测试在写锁未释放时 3 秒内退出且无迟到写入，在写锁稍后释放时只产生一条已结束的记录。8 项 pet-db、99 项服务单元、6 项 HTTP、2 项服务数据库测试和两包严格 Clippy 均通过。

2026-12-31 17:40 UTC，`_pet_screen` 在生产环境的唯一导入点是仅测试引用的旧抓屏包装。`--runtime-only` 排除该 PyO3 扩展，完整开发构建保留截图编码测试和 `tools/benchmarks/screen_pipeline.py`。Windows、Linux 与 macOS 发行测试均禁止打包开发抓屏绑定。原构建反例的首个模拟 DLL 未落盘，导致未触发预期的第二组件校验。补入真实临时构件并覆盖缺失目录项、缺失文件和多构件三个情形，保留旧文件内容断言。80 项构建和打包测试与 Ruff 通过。

2026-12-31 17:34 UTC，屏幕感知的原始操作同时绑定屏幕和语音授权。展示回执待定期间新开语音、更换服务或关闭再打开均不能把旧回复提交给新服务。已展示文本仍记录冷却。系统恢复撤销在途屏幕朗读，普通闹钟朗读继续。合成截图、模拟回执和本地 HTTP 语音服务覆盖上述情形。99 项服务单测、6 项 HTTP 集成测试、`cargo check --all-targets` 和严格 Clippy 均通过。

2026-12-31 17:25 UTC，20 个设置和服务测试文件在 Debug、Release 主机副本环境各通过 153 个 pytest 用例和 11 个子用例。两轮均使用 Debug `runtime_peer`、`llm_probe`、`agent_probe` 和隔离的 Qt offscreen。首次隔离目录漏复制 `llm_probe`，导致五个本地提醒用例报 FileNotFoundError。按原测试要求补入探针后重跑，无删改断言和跳过。

2026-12-31 17:25 UTC，`6db92ec` 的服务 Debug 与 Release 均通过 97 个单测和 6 个 HTTP 测试。主机副本分别在带空格的中文目录运行 `tools/smoke_native_services.py --audio` 和 `tools/smoke_native_outfit.py` 两种模式（默认与 `--fallback`）。发布副本含 `d9a3868`。认证 AI、聊天、OneBot 去重、提醒和使用会话落盘、双宠语音隔离、三台输入设备枚举、托管及离线试听、父进程退出、Live2D 279×317 模型快照、辅助视觉失败回退、重开缓存和所有子进程回收均通过。语音停止后目标口型首个零值分别在 31 和 63 毫秒内出现。该单次回环仅验证功能，未录音、抓取用户桌面或连接外部模型。

2026-12-31 17:17 UTC，主机分派前复核广播和写入授权，保留 apply_service 的配置比较和冲突处理。测试覆盖待定的 HTTP 事件、伴侣配对写入、服装识别写入和屏幕感知状态写入在撤销后失效。97 个服务单测、6 个 HTTP 测试、31 个主机测试和两套严格 Clippy 通过。打包回归另确认 Release 主机在真实打包目录副本连续 5 次无托盘启动未再出现日历告警，曾有一次独立的配置并发争用由主机模块跟进。

2026-12-31 17:12 UTC，提醒在计算到期项时绑定用户、模型和语音授权。用户切换会撤销旧请求，更换模型密钥时仍使用原有本地闹钟文案。附件清理在取出过期文件及清理数据库引用前复核授权，临时目录中的旧授权不会删除副本。94 个服务单测、5 个 HTTP 测试和严格 Clippy 通过。

2026-12-31 17:09 UTC，冻结向导的无托盘场景曾触发节日通知投递告警。日历服务现在等待主机通知可用后再读资源，不会把无托盘时间记为已检查。合成节日测试验证恢复通知后只发送一次。92 个服务单测、5 个 HTTP 集成测试和严格 Clippy 通过。冻结应用回归由打包检查另行记录。

2026-12-31 17:07 UTC，伴侣语音在等待接纳、解码和二进制分片发送时检查同一份授权。用户 A→B→A 或 TTS 开关往返后，慢速解码结果不再发送，下一次状态轮询请求完整快照，已有的流式增量不再重放。合成音频与状态测试、91 个服务单测、5 个 HTTP 测试及严格 Clippy 通过。

2026-12-31 17:05 UTC，临时目录中两个独立 WSS 客户端测试通过。移除再恢复同一设备时原登录被拒绝，另一设备保持可用，重新认证后的新连接可用。切换用户、禁用端口或撤销设备时，已排队的 Chat 请求在主机分派前失效。90 个服务测试、5 个 HTTP 测试、5 个主机服务测试和严格服务 Clippy 通过。未连接真实 Android 或广播到局域网。

2026-12-31 17:02 UTC，HTTP 双端口在真实 100 Continue 后分别快速关闭再开启，旧请求体连接关闭，新请求可用。SQLite 队列中的过期写入不会开库。NapCat 本地回环新增授权和保留策略往返的撤销测试，语音排队和合成中撤销也通过。88 个服务单测、5 个 HTTP 测试和严格 Clippy 通过。首轮语音测试误将默认的 LoRA 列表 GET 当作合成 POST，现用显式 Irodori 并断言首个合成请求正文。

2026-12-31 16:56 UTC，屏幕测试覆盖排队后、读取显示器布局后且取像前、气泡回执返回前的快速禁用再启用。即使 Tokio watch 将两次变更合并，过期授权也不能获取像素、恢复语音或发布历史。使用受控探针、合成图像及模拟回环，共 85 个服务单测、4 个 HTTP 集成测试、5 个宿主服务测试和严格服务 Clippy 通过。未采集真实桌面。

2026-12-31 16:50 UTC，语音识别设置和适配器 56 项测试、Ruff 通过。Debug 与 Release 主机均用隔离资源运行 `smoke_native_services.py --audio`，输入设备检查均返回 3 个唯一 ID，未记录设备名、未请求打开输入流。受管和离线试听、双宠定向口型、SQLite、HTTP 和 OneBot 回环复测均通过。麦克风录音与真实语音推理未运行。

2026-12-31 16:45 UTC，Release 主机也通过整文件流式、500 重试、415 回退和缓存、受控与离线试听、断线撤销。开机项迁移通过 `pet-platform` 5 项及 `pet-window` 19 项测试、严格 Clippy 和 Python 的 4 项离线控制测试。只接受 REG_SZ 格式中已失效的无参数 BandoriPet.exe，或本项目原先的 python[w].exe main.py 命令。读取时不创建键，写入前再次校验旧值，保留平行安装、自定义参数、网络路径和异常值。托管 Qt 只读主机快照。旧 Python 的“失效命令”和“缺失时不启用”测试分别迁至 startup 和 placement::registry，用模拟对象验证策略，未对当前用户注册表或登录过程做实机写入。

2026-12-31 16:39 UTC，`pet-speech` 21 个单测、Rustfmt 及严格 Clippy 通过，旧 Python 语音模块清理后 34 个 Python 用例和 5 个子测试通过，Ruff 通过。Debug 实机 `smoke_native_services.py --audio` 还覆盖整段 WAV 代替分片响应、模拟 500 后仍尝试流式、415 后常规播放成功再缓存。协议拒绝缓存只保留最多 16 个端点摘要，5 分钟后失效，不留原始地址。开发工具 `smoke_reminder_lip.py` 在 Python GIL 被阻塞时实际收发 18 帧，零丢弃、零拒收、零读写错误。`tts_playback_benchmark.py` 以 Git 历史中的 Qt 播放类对比开发绑定，两种类的初始化与关闭已验证，未将该工具用作原生主机的性能证据。

| 旧验证来源 | 新验证位置及断言 |
|---|---|
| test_tts_reference_text、test_revue_starlight | Qt 仍测控件布局、预设联动、配置落盘和资源完整性。pet-speech 的 voice/compatibility 验证各角色、跨作品选择、日语参考文本开关、情感、协议、媒体类型和语言 |
| test_model_request_headers、test_worker_helper_deduplication、test_worker_cancellation | voice/compatibility 使用真实回环校验用户代理、鉴权、动作和推理文本过滤、共用翻译决策、翻译失败时禁止直接合成、取消会关闭模型连接。Python 保留前置取消及非语音用例 |
| test_tts_realtime | realtime/markup 逐字符验证分裂的动作和来源元数据，voice/realtime_tests 和 voice/compatibility 覆盖 4096 字符分段、首包、缺少能力、握手被拒、消息终止、断线和收到首包后禁止回退重播 |
| test_audio_runtime_safety | 开发绑定直接验证设备库缺失、时钟回收及 PCM / WAV / Ogg 差分。lip_delta 验证累计文本增量、重复音频不重复附带口型和切换布局先重置。实际输出及结束信号分别由主机回环和 test_tts_settings_ui 观察 |

2026-12-31 16:27 UTC，发布入口和冻结构建均改用 `RUNTIME_NAMES`，开发用 `_pet_audio` 仍供差分工具和 ABI 测试编译。包校验拒绝该开发绑定，Windows 还核验 PortAudio、libsndfile 两个 DLL 的实际架构和路径。保留 sounddevice、soundfile 的原生 wheel 资源，Linux 沿用系统库依赖。仓库检索未见 SDK 或示例依赖 aiohttp、zeroconf。移除旧监听器的 zeroconf，aiohttp 仅留开发工具使用。音频库和安装包测试合计 75 项通过，包括合成 x86_64、aarch64 的 PE 文件及缺失和错误架构拒绝，Ruff 通过。完整冻结包由打包任务单独验证。

2026-12-31 16:24 UTC，主机 Release 构建和受控试听、离线 Qt 试听、关闭离线管道的撤销回环均通过。原 companion 网络服务与网关删除后，Rust 82 项服务单测及 4 项 HTTP 测试、Python 配对、设置界面和 RuntimeClient 共 20 项测试、Python Ruff 均通过。新增检查同时配对同一令牌仅一条写入，设备记录仅有摘要，绑定用户、名称和时间戳与授权一致且无明文令牌。Qt 配对验证令牌轮换和有效期、撤销不影响另一设备。此处未连接真实手机或向局域网广播。

2026-12-31 16:22 UTC，主机 Debug 编译和 23 项主机测试、严格 Clippy 通过。Qt 的 RuntimeClient、TTS 设置测试 11 项通过，包含试听按钮恢复、仅响应当前请求一次、窗口关闭撤销及迟到结果丢弃。基线归档中的旧音频、翻译、回退、参考文本、设置及取消测试 40 项和 11 个子测试通过。扩展后的 `tools/smoke_native_services.py --audio` 在 Debug 真机验证受控试听、离线 Qt 工作线程启动独立 Rust 进程、一次性播放、提前关闭标准输入后回环断开，均使用隔离目录和本地模型。

2026-12-31 16:14 UTC，`venv/Scripts/python tools/smoke_native_services.py --program native/pet_backend/target/release/BandoriPet.exe --audio` 用隔离的模型与 Irodori 回环，向默认音频输出播放低电平校准信号。主机加载临时安装目录内的 PortAudio，进程树只有 Rust 主机、Pixel、Live2D 和 compact。通过订阅 `pet.event` 和 `pet.control` 读取渲染器真实状态，目标 Pixel 在间隔 800 毫秒后仍有非零口型，另一只口型为零。关闭语音到观察到归零实测 Debug 15 毫秒、Release 31 毫秒，均早于 750 毫秒过期时间。IPC 可靠和实时消息丢弃、事件溢出、读写错误计数为零，三个子进程全部回收。未改动系统音量，未获取麦克风或录音，未评估模型音质。省略 `--audio` 的默认无声路径也通过。

2026-12-31 16:09 UTC，Release `pet-services` 通过 82 个单元及 4 个 HTTP 集成测试。Debug、Release 真实 Windows 主机都通过 `venv/Scripts/python tools/smoke_native_services.py --program native/pet_backend/target/release/BandoriPet.exe`（Debug 替换对应目录）。驱动仅提供回环 HTTP、OneBot 和模拟模型。验证了双 HTTP 鉴权、重复消息只回复一次、无关线程内容不进入请求、保存和显式已读、单次闹钟经辅助模型生成并启动原生 compact、一个 usage_sessions 记录从打开到结束、停用后监听口关闭和 SQLite 完整性。两次主机进程树均为 BandoriPet、bandori-pet-native、bandori-chat，进程及映射库未见 Python 或 Qt，退出后两个子进程均回收。

同一 Release 主机也通过 `tools/smoke_native_outfit.py` 的辅助模型优先及 `--fallback` 两条分支。两轮均收到 279×317 的角色图像且重开未发送额外请求，临时文件全部回收。以上均以隔离模型和临时 SQLite 运行，不代表实网 QQ、计费服务或移动设备互通已经验证。

2026-12-31 16:06 UTC，服务端与设置页分别用 8 个并发线程验证 TLS 身份初始化。两个进程都先写临时文件，再以不覆盖方式发布，已有私钥可用于补建缺失证书。缺少匹配私钥或证书不匹配时拒绝配对。共享文件检查拒绝符号链接与 Windows 重解析点。Qt 配对与安全测试 9 项及 Ruff 通过。中断后首次 Debug 链接缺少多个 Rust 内部符号，在单独的 services-target 中仅清理 pet-services 的 dev 编译产物后重建，82 个单元、4 个集成、Rustfmt 及严格 Clippy 通过。

2026-12-31 15:52 UTC，pet-services 81 单元、4 HTTP 集成、严格 Clippy 通过。旧 test_special_event_manager_errors 的重复失败及恢复断言移入 events::tests，同时检验损坏日历恢复时不会重复提交另一份已完成日历。日历延用原启动后 1150 毫秒执行，系统恢复时复查日期。模拟日期和文件验证通过，未对实机执行休眠。

2026-12-31 15:51 UTC，pet-services 79 单元、4 HTTP 集成、Clippy 通过。旧 test_outfit_description 和 test_background_worker_lifecycle 中的提示词、图片、视觉优先级与取消行为迁入 outfit/tests，配置兼容和 Qt 设置 Worker 的 5 项 Python 测试及 Ruff 通过。真实测试执行以下命令，各一次。

```powershell
venv/Scripts/python tools/smoke_native_outfit.py --program native/pet_backend/target/debug/BandoriPet.exe
venv/Scripts/python tools/smoke_native_outfit.py --program native/pet_backend/target/debug/BandoriPet.exe --fallback
```

Windows 隔离临时目录包含中文和空格。Debug 主机带 Release 渲染器启动 Pixel 及 Live2D。两轮均禁用桌面抓屏。只有 Live2D 发出视觉请求，渲染图片为 279×317 像素，模型服务仅在 127.0.0.1 监听。首轮辅助成功，第二轮辅助 HTTP 400 后主模型成功。两轮均验证了文件落盘、重新加载命中指纹缓存、临时目录为空、应用进程树和内存映射无 Python/Qt，每轮先后启动的 6 个桌宠子进程全部回收。此混合构建仅作为功能测试。

2026-12-31 15:41 UTC，pet-services 72 个单元、4 个 HTTP 集成、Clippy 通过。真实回环 WSS 的两台模拟设备验证了 `tts.replay` 重放、伪造来源、PCM 分片及重复包处理。测试还覆盖了解码中换用户、开始新一次播放、端口冲突、挂起的 mDNS 注册与异步注销、无凭据的公告字段。基线仅运行不会启动局域网监听的 8 个旧伴侣测试。其余 4 个原来会绑定通配地址的测试改用受限回环和模拟 mDNS，未在局域网广播。

| 原用例 | 原生验证 |
|---|---|
| test_native_chat 的 remote_send、profile_switch、android_state_requests | companion/tests/lifecycle 的 private_requests、polling_is_serial 验证输入过滤、换用户、拒绝方法、单个在途 RPC 和禁止迟到结果 |
| test_native_chat 的 companion_audio、test_companion_server_protocol 的音频测试 | companion/tests 的 replay_forwards、stream_is_bound 和 lifecycle 的 switch_or_newer_playback 验证一次性流、错误分片、合成 PCM 编号及迟到解码。旧非原生 Qt 逐段推送已由原生单次 WAV 分片取代，保留 BPAT 序号 |
| test_companion_server_protocol 的授权、监听和公告 | companion/tests 的 pinned_wss_pair 及 lifecycle 的 occupied_port、pairing_refuses、advertisement、shutdown_waits 覆盖设备、来源、吊销、限速、冲突、异步注册、关闭 |
| test_companion_controller | bandori-chat 的 desktop/remote::tests 及 companion/tests/lifecycle 的 polling_is_serial 覆盖私有字段、历史、群组、流式去重、数据库版本及订阅 |

2026-12-31 15:39 UTC，新增陪伴状态测试。pet-services 67 单元及 4 HTTP 集成通过，bandori-chat 37、chat-services 59 通过，原有 5 个桌面和 2 个 ASR 用例依赖实机/模型，在此命令中未执行。三个 crate 的 Clippy 以 `--all-targets --no-deps -- -D warnings` 通过。SQLite 临时库验证了同一连接和第二连接的写入、重开后修订失效、私聊清单、群聊不可见、完成消息不重复发送。授权设备测试覆盖请求中途换用户、未授权方法、无客户停止轮询、串行轮询及迟到结果丢弃。

2026-12-31 15:33 UTC，Rust 服务 64 个单测及 4 个 HTTP 集成测试、严格 Clippy 通过。基线归档的提醒、屏幕、桌面测试共 146 项及 3 个子测试通过。当前配置、历史及平台安全 24 项和 3 个子测试及 Ruff 通过。屏幕用合成图像和隔离 TLS 服务，未读取用户桌面。移除 5 个无调用方的 Python 运行时模块，继续保留设置页使用的 screen_awareness_config、reminder_core、proactive_care_policy 及电脑工具引用的 capture_safety。

| 旧验证来源 | 迁移后验证位置及断言 |
|---|---|
| test_desktop_state、test_screen_awareness | desktop 和 desktop/windows 核对进程身份、窗口标题最小披露、空闲时钟回绕及 WTS 状态。设置规范化和旧版迁移留在 Python |
| test_reminder_scheduler | schedule/tests 与 schedule/lifecycle 核对启动推迟、批次、停用、通知降级、四路并发、会话变更撤销、幂等持久化及主动跳过。voice 验证取消后映射口型归零 |
| test_screen_round、test_screen_round_independent | screen/tests/authorization 核对非授权、撤销、锁屏、换人、401、剩余预算和独占工作线程。receipts 核对气泡与系统回执、去重、会话和语音。transport 在子测试进程设置代理和临时 CA，核对 DNS、TLS、连接、标头和响应体阶段取消。pet-agent 的 guarded 测试复核同源重定向和跨源拒绝 |
| test_screen_round 保留部分 | 独立覆盖 WTS ABI、跨午夜静默时间、SQLite 尾部竞态和设置失败回滚、导入归一化及回执顺序 |

2026-12-31 15:21 UTC，Rust 42 个单测、4 个 HTTP 集成及 Clippy 严格检查通过。新增 5 秒慢请求超时测试时暴露出更换令牌与重建监听套接字之间的竞态，旧连接刚断时新连接可能被复位。修复后同一端口保留监听器并撤销旧请求，再连续运行 25 次轮换测试通过。下列旧测试先在基线归档运行，37 个用例通过，移植后清理无调用方的 Python 监听器与旧测试绑定。保留的 Python 外部历史查询 10 个测试通过。Python 验证使用隔离目录中的基线 PyO3 模块，打包环境仍需整体回归。

| 旧验证来源 | 迁移后验证位置及断言 |
|---|---|
| test_chat_integration_batch_semantics | http::batch_contract 在归一化前拒绝后续非法项，验证完整批次先归一化。tests/http.rs 另核对部分提交索引 |
| test_local_http_server_lifecycle | tests/http.rs 覆盖关停、超时、CORS、令牌生成持久化及复用、重复消息、显式已读、未读不会因入队丢失 |
| test_napcat_delivery_semantics | napcat::lifecycle 和 onebot::tests 覆盖 CQ 精确匹配、编码、去重、发送被拒、启动清理、原 Python 差分数据 |
| test_external_chat_context_privacy | 保留 Python 存储测试，napcat::lifecycle 的真实请求检查隔离不同平台、群、私聊和空 thread_id 的上下文 |

2026-12-31 15:16 UTC，39 个单元和 3 个 HTTP 集成测试通过，Clippy 严格检查通过。`tests/test_main_shutdown_policy.py` 中的 UsageSession 和 NapCat 工作线程用例分别迁入 `src/usage.rs` 与 `src/napcat/lifecycle.rs`。覆盖 UsageSession 的 start / heartbeat / end 失败、双重关闭、提前退出、配置重载不重复建账，以及本地 OneBot + 模型回环上的成功、写入失败、超时、换连接、断线、停用和 SQLite 去重。

Windows GNU，CPython 3.11.3，隔离 git archive。执行 `venv/Scripts/python native/pet_backend/crates/pet-services/tests/http_measure.py --baseline .runtime/migration/base`。短连接每次向本机 AI 端口发一个带鉴权的 JSON 请求，预热 20 次，再采样 500 次。2026-12-31 首轮旧版 P50 / P95 / P99 为 0.671 / 16.151 / 24.799 毫秒，全部请求及回调均通过校验。并行构建期间单轮数据只用于建立可复现的起点。正式对照需要相同条件交替运行。

2026-12-31 15:06 UTC，`cargo test --manifest-path native/pet_backend/Cargo.toml --locked -p pet-services --all-targets` 已通过 29 个单测和 3 个真回环 HTTP 集成测试。覆盖 OneBot 跨语言规范化、SQLite 未读语义、鉴权轮换、部分请求断开、闹钟批次、番茄钟、主动关怀、日历和设备安全判定。合成截图和回环模型覆盖拒绝后不开库、恢复时断开请求、气泡展示后去重，关闭感知时迟到回执不能记录成功。Ruff、Rustfmt、Clippy（--all-targets --no-deps -- -D warnings）通过。

陪伴服务只在显式启用后绑定 TLS 监听端口。复用现有配对证书，首次生成 P-256 PKCS#8 身份。证书缺少匹配私钥、凭据无效、浏览器来源、配对超时或重放均拒绝。设备请求限于原 Android 方法集合，音频流由网关按会话生成随机 ID，收到原生聊天进程的确认后才可发送。无活动用户的授权设备时不轮询聊天状态。回环测试以临时证书校验 TLS，覆盖配对、重放、限速、替换连接、吊销、切换用户、流式增量、音频顺序与双设备隔离。测试使用合成 PCM 解码器和模拟聊天进程。尚未实测物理 LAN、mDNS 可见性、移动设备互通、真实桌面截图和手机音频输出。

运行 `cargo build --release --locked --manifest-path native/pet_backend/Cargo.toml -p pet-services --example http_probe`，使用同一 Python 驱动并将参数换为 `--native <http_probe.exe>`。每版 5 轮交替，报告各轮分位数的中位数，单位毫秒。驱动在每轮校验了全部 520 个事件，无外部模型请求。

|阶段|Python P50 / P95 / P99|Rust P50 / P95 / P99|
|---|---|---|
|原始 HTTP 服务|1.152 / 3.394 / 20.776|0.607 / 14.983 / 22.513|
|本地连接开启 TCP_NODELAY 后重跑|0.846 / 15.537 / 24.361|0.584 / 15.699 / 17.689|
|2026-12-31 17:25 UTC，加入授权代次和主机分派复核后|2.008 / 3.114 / 18.083|0.704 / 1.768 / 24.033|

首轮尾延时出现回退。独立运行 `--diagnose` 分解同一工作负载，每版另做 3 轮。P95 的建连阶段中位数为旧 15.291、新 15.263，发送完成到收到响应头为旧 0.495、新 0.333。Windows 上短连接时间主导长尾，两次不同负载下的结果不支持声称尾延时稳定改善。此处只测试 HTTP 路径及投递回调开销，未测 IPC 到界面和模型渲染。

2026-12-31 17:26 UTC，最后一次对照的 P99 回退。用同一驱动另跑 5 轮 `--diagnose`，结果保存在本地 `.runtime/migration/services-http-guarded-stages.jsonl`。下表给出每一轮中达到或超过该轮总时间 P99 的那组请求，各阶段耗时中位数的跨轮中位数。阶段数值不能相加推算总 P99。

|版本|建连 ms|发送 ms|等待响应头 ms|读取及关闭 ms|
|---|---:|---:|---:|---:|
|Python 基线|20.861|0.793|0.346|0.245|
|Rust Release|24.773|0.319|0.396|0.206|

本次建连耗时仍主导长尾，另计所有请求的等待响应头 P99 为旧 1.678、新 0.474 毫秒。保留旧协议每连接一条请求、令牌复核和超时。正常和分段回环每版各 2,600 个鉴权事件均验证投递数相符。该负载为连续短连接，无法据此推断真实桌面交互、长连接或不同平台的尾延时。
