# AI、会话与语音迁移记录

## 范围

起点为 1dbf09b23d4ced1502d171143f753d685331dce5。源码已包含独立的 Rust 聊天进程。Chat 和 Compact 直接持有会话、工具及数据库状态，主程序只作进程监督与授权。新宿主需复用同一套角色、请求、语音业务，同时避免将窗口、ASR 或 Qt 引入宿主。

| 原模块与调用者 | 被调用方与功能 | 状态及生命周期 | 旧依赖 | 目标及状态 | 复核与移除条件 |
|---|---|---|---|---|---|
| bandori_llm/llm_manager.py → NapcatReplies | NonStreamWorker、最近外部上下文 | WS 连接代次，超时与断开即失效 | Python Qt | [x] pet-agent external | 回环 HTTP、无工具、按角色及所在群过滤 |
| bandori_core/alarm_manager.py | 提醒、番茄钟、主动陪伴 | 触发后 50 秒，最多四项，调度器回收 | Python Qt | [x] pet-agent reminder | 控制组验证任务描述、关系、动作及降级 |
| bandori_core/screen_round.py、bandori_platform/screen_awareness.py | 主辅视觉、授权、截图 | 单轮授权及写入前安全检查 | Python Qt | [x] pet-agent screen | 主模型直发、辅助摘要、权限撤销、超时 |
| bandori_llm/character_prompts.py、outfit_description.py | 角色 Markdown、人设、服装、POV、事件 | 应用资源版本，按角色有界缓存 | Python Qt | [x] pet-agent prompt | Python 固定输入差分，保留 Qt 人设编辑 |
| bandori_core/relationship_memory.py | 用户隔离及长期记忆 | SQLite 会话，归用户角色键 | Python | [x] pet-agent、pet-db、pet-memory | 区分用户、角色及全局记忆，设置还使用本地标签 |
| bandori_llm/token_usage.py、stream_text.py、llm_thinking.py | 流式、估计、用量、推理和工具 | 按请求，底层 pet-llm 取消、限流 | Python Qt | [x] pet-agent、chat-services | 混合 Unicode、工具与两套 API 回放，保留 Qt 滑块换算 |
| bandori_llm/llm_api_compat.py、native.py、settings_window/workers.py | 连接测试及模型列表 | Qt 请求，默认 30 秒取消 | Python Qt | [x] pet-agent 探测 | 旧设置 UI 与离线模式保留，拒绝响应体外泄 |
| bandori_llm/vision_fallback.py、emotion_tool.py、bandori_audio/tts_manager.py | 辅助视觉、合成、播放与口型 | 单次请求、设备线程 | Python Qt | [x] pet-agent、pet-speech | HTTP/WS、声音设备和取消，多处复用 |
| bandori_ai_event.py、bandori_codex_runner.py | JSON 事件与外部工具进度 | 一次命令，拥有其子进程 | Python | [x] pet-agent-cli | 已验本地假 Codex、事件顺序、退出码、UTF-8 和命令行保密 |
| bandori_mcp_server.py、filesystem_mcp_server.py | stdio 事件与授权目录读取 | 独立按需 JSON-RPC 进程 | Python | [x] pet-agent-cli | 已验错误分帧恢复、授权根和越界拒绝，原脚本只转调编译产物 |
| chat-services、pet-llm、pet-mcp | 分片、工具、回复、记忆、数据库与语音 | 既有 Rust Chat/Compact | Rust | [x] 复用和提取 | 主控无 Qt，工具隔离与撤销有回归测试 |

## 隔离基准

使用干净检出的 .runtime/migration/base、Python 3.11.3、Release 扩展和仓库 tools/benchmarks/llm_runtime.py。每项预热 3 次，采样 31 次。测试未发外网请求，未读取用户对话及配置。原始结果为 .runtime/migration/ai-before.json。测量期间有本地编译负载，最终应在相同条件下重测。

| 操作 | 旧版 P50 ms | P95 ms |
|---|---:|---:|
| 角色 Markdown 缓存 | 0.1168 | 0.1289 |
| 8192 次增量累积 | 8.4469 | 8.7734 |
| 4096 字符流回放，4096 B 分块 | 6.6353 | 6.8115 |
| 4096 字符流回放，37 B 分块 | 13.8529 | 14.3053 |
| 混合 Unicode 估算 | 5.1100 | 5.2159 |

## Rust 业务边界

- pet-agent 管理人设缓存、服装和事件、用户与长期记忆、外部回复、提醒、设置探测及屏幕视觉。桌宠服务和设置测试以配置快照调用，Future 被取消时停止请求。图片与工具使用不同的授权。屏幕请求逐次复核授权，首次 HTTP 写入前另行通知调度器。辅助摘要模式下主模型只接收摘要。
- chat-services 持有聊天会话、流式生成、工具状态和聊天数据库。复用 pet-llm、pet-memory、pet-mcp 和 pet-agent。无状态 Responses 按 call_id 回填调用及结果。启用辅助视觉时，辅助模型只收当轮用户显式上传的图片与问题。Irodori 的终态工具只允许 emotion_text，按气泡传给 Chat、Compact 和 Companion，包含独立用量和降级记录。
- pet-speech 从 Chat 提取合成、播放、口型和实时文本输入，使用有界合并和取消。主机无须加载聊天窗口或 ASR。pet-agent 和 pet-speech 均无 Qt、Python、Slint 依赖。
- pet-agent-cli 提供 bandori-ai-event、bandori-codex-runner、bandori-mcp-server 和 filesystem-mcp-server。仅替换应用目录内的两个旧 MCP 命令，保留原审批快照、参数和工具白名单。其他命令仍需用户预先批准。Windows 由 pet-process 的 Job 持有 MCP 服务进程树，Unix 创建独立进程组并在回收前观察退出。

## 原生主机复核

以下记录以独立目录下的原始日志为准。下文保留的早期数据仅供定位当时的变更。各组存在交集，不累加通过数。

- `ai-diff-memory.json` 与 `ai-diff-release238.json` 分别记录 Debug 和 Release 的 238 组差分，均无差异。覆盖 94 组提示词、2 组情绪、14 组文本估算、14 组推理分离、5 组用量、4 组嵌套值、4 组多模态转换、35 组无用量历史分页、1 组记忆系统词、5 组用户键和 60 组关系上下文。十种界面语言使用固定时间和离线样本。
- `ai-test-mcp.log` 为 native/chat 全工作区全部目标的 Windows GNU Debug 结果，217 项通过，7 项既有手动测试未默认执行。另在 `ai-desktop-rust.log` 按独立进程逐个执行 Slint 听写输入、直接输入、交互、中断缩放、拖动缩放共 5 项并通过。剩余两项 ASR 真实转录缺少项目可用的模型及采样文件，未执行。没有读取用户语音或下载外部模型。语音输入框交互通过不代表真实转录通过。
- `ai-pytest-release.log` 在隔离 Python 包与 Release 原生扩展上运行 213 项 AI、设置、工具、授权与取消测试。`ai-native-process05.log` 另有 24 项真实聊天、语音及插件联调通过。先前的 GIL 口型测试使用旧 Release 时遗漏方向请求，重编新版聊天后复验通过。
- e1e1f99 统一设置与聊天对旧内置 MCP 命令的识别，安装态不搜索 Cargo，也不需要系统 Python。Windows `pet-mcp` 33 项及两个 crate 的严格 Clippy 通过。七个 Python 测试文件 65 项通过，覆盖授权撤销、无 PATH、安装根带空格和中文、外部同名脚本、超时与实际 Rust 子进程读取 200 MiB 文件时的峰值内存。Windows 采用 `peak_wset`，Unix 在独立进程内读取 `RUSAGE_CHILDREN`。后者已接 CI，未在 Windows 执行。
- 原始 Python 基线只在 `tools/benchmarks` 接受显式独立源码目录时导入，应用及安装目录没有双重业务实现。保留设置页的接口编辑、上下文滑块、人设预览、关系标签、附件清理和公开 MCP 接口。网络仅用本地回环。真实厂商兼容性、企业代理和外部授权没有通过网络验证。

### 快速重开与最后一帧

3aca882 配合 d47783d 修复旧聊天进程已隐藏、主机仍向旧进程请求焦点的问题。私有管道在 ready 中声明 focus_ack，非零 seq 只来自该管道。窗口请求绘制，处理完 RedrawRequested 后于下一次事件循环回送 focused。关闭前报告 exiting 和最近一次实际展示的 seq，退出时释放计时器再等待写端最多 250 毫秒。伴侣留驻可以重新显示同一窗口，已确认的请求不会重开窗口，过期确认不会清掉较新的请求。

Windows 的 `ai-focus-pytest.log` 使用真实 HWND 和 WM_CLOSE 验证退出、留驻后立即重开两种情形。chat-host 与 bandori-chat 51 项默认测试及严格 Clippy 通过。更新的宿主 CI 组包含真实 runtime_peer，`ai-ci-focus.log` 33 项通过。使用 9 个发行扩展的 `ai-pytest-complete.log` 对设置、档案、工具、授权、MCP、连接测试和取消等 242 项回归全部通过。上述测试数不与中期结果相加。

## 迁移中期验证

Windows x86_64 GNU，独立 CARGO_TARGET_DIR 为 .runtime/migration/ai-target。使用临时数据库、虚构密钥、合成文本和回环监听器。没有访问真实 Codex、模型账号、外部 MCP 或真实聊天。

- 原 chat-services 61 项通过，2 项依赖音频及模型的既有测试忽略。重构后 chat-services 59 项、pet-speech 9 项、pet-agent 单测 7 项、回环 6 项、pet-agent-cli 7 项通过。另有 pet-mcp 32 项通过，覆盖畸形分帧、超时、并发取消、进程树与连接释放。四个 CLI 均有 Debug 和 Release 产物。各库已执行严格 Clippy，修正首次报告的问题。
- 隔离副本以 CPython 3.11.3、pytest 8.3.4 和新编译的 MCP 绑定运行相关 Python 测试，145 项通过，1 项原有 Unix resource 测试在 Windows 跳过。项目锁定的 pytest 9.1.1 首次下载遇到 TLS EOF。Windows venv 重定向器会额外持有管道，模拟最后一个句柄关闭的两个测试改用底层解释器并重新验证。其余取消及回收用例保留 venv 启动路径。
- 以包含空格和中文的独立目录执行 smoke_frozen_db.py --verify-missing 和 smoke_frozen_ipc.py，通过独立数据库自检、设置扩展缺少和存在两种检查、真实队列单次交付及退出清理。此处只验证辅助程序与扩展，完整安装包另见 BUILD.md。
- tools/benchmarks/agent_differential.py 与干净基线比对 137 项固定输入，覆盖 94 项提示词、两套情绪请求、14 项文本估算、14 项思考分离、5 项 usage、4 项嵌套值、4 项多模态消息。首次差异是空角色在节日期间触发旧预览的空字符匹配，兼容后再测 0 项差异。

## Release 性能复测

同一台机器，固定 3 次预热和 31 次采样。旧侧使用原始 tools/benchmarks/llm_runtime.py 与 Release 扩展。Rust 侧使用 cargo build --locked --release --manifest-path native/chat/Cargo.toml -p pet-agent --example agent_probe 的编译产物。两次采样先后执行，后台仍有构建活动。原始文件为 .runtime/migration/ai-old-comparable.json、ai-after.json。旧侧存在明显调度抖动，不能将两组数据外推为应用提速百分比。增量累积衡量旧 Qt worker 与新纯文本消费者，未包含 UI 投稿及绘制。

| 操作 | 旧 P50 ms | 旧 P95 ms | Rust P50 ms | Rust P95 ms |
|---|---:|---:|---:|---:|
| 角色 Markdown 缓存 | 0.6545 | 1.4212 | 0.1220 | 0.1395 |
| 8192 次增量累积 | 20.8649 | 30.0799 | 0.7204 | 0.9596 |
| SSE 回放，4096 B 分块 | 12.4569 | 20.2972 | 5.9901 | 6.5708 |
| SSE 回放，37 B 分块 | 31.9873 | 42.1818 | 6.7153 | 7.6763 |
| 混合 Unicode 估算 | 10.0604 | 11.4569 | 0.6017 | 0.7331 |
| 40 条记录与角色上下文 | 无同口径数据 | 无同口径数据 | 0.4873 | 1.6443 |
| 请求构建及 JSON 序列化 | 无同口径数据 | 无同口径数据 | 0.0225 | 0.0250 |

## 取消与工具边界

- 4672894 统一聊天轮次，保留 256 个事件槽与至多 16 个活动请求。后台记忆提取在 4 个许可内执行，使用弱引用并可取消。两套 API 的思考、工具、来源、缺失调用 ID、上限、动作位置、空回包与取消分别由固定输入和真实回环覆盖。32 次工具调用上限按整个轮次累计。
- f494bf4 把 Windows WTS 会话与桌面检查移到 pet-screen，原桌面服务与手动工具都在获取屏幕时复核。Windows 7 锁定标志的取值与新系统相反。Linux 与 macOS 原有非 WTS 路径仍需各平台的锁屏实测。pet-screen 单测 3 项和 pet-services 82 项通过，另 1 项设备依赖的原有忽略保持不变。
- 5e63d1e 的桌面工具仅可由本地编辑器请求。远程伴侣沿用原生聊天的限制，不能调桌面工具、MCP、提醒、插件、搜索或网页读取。网页访问校验所有 DNS 结果，固定每跳地址并拒绝重定向。传输和 gzip 解压分别限为 4 MiB。搜索和电脑操作互斥。授权或会话在截图前后和模型续发前改变都会使本轮失效。MCP 省略图像二进制，保留文本和结构化值。
- 设置写入成功后通过 SETTINGS 发送只含键名的 JSON 数组。可写键为 alarms、pomodoros、llm_show_reasoning、llm_web_search_enabled 和 llm_custom_system_prompt_enabled。宿主重新读取磁盘。保存失败不发布，发布失败保留磁盘结果并提示重启。测试驱动只在临时目录制造锁失败和关闭管道。
- 191cf14 将非流式思考分离和兼容请求头下沉到 pet-llm。回环核对辅助模型使用单个 User-Agent、独立授权与无私密推理的正文。与旧实现的 137 条差分在清理后复跑仍无差异。

## 旧实现移除与测试对应关系

| 旧路径 | 承接位置与实际检查 |
|---|---|
| bandori_llm/llm_manager.py、stream_text.py、llm_error_hints.py | chat-services、pet-agent、pet-llm，tests/test_llm_wire.py 及 tests/test_llm_stream_lifecycle.py 经 llm_probe 连接本机模拟服务，真实写入隔离数据库。 |
| emotion_tool.py、vision_fallback.py、event_db_manager.py | pet-agent 的 emotion、vision、prompt 与事件读取。辅助视觉失败时禁止改投主模型。事件对照使用独立基线目录。 |
| bandori_tools/local_tools.py、computer_tools.py | chat-services 的 tools、commands、web、computer。test_local_tool_safety.py、test_local_reminder_tool_save_semantics.py 使用真实 Rust 调用，模拟错误配置路径和恶意请求。 |
| tests/test_screen_computer.py | 原设备模拟、无效坐标、会话隔离、授权撤销、捕获期间中断、锁定、安全探测和键盘限制移植到 chat-services/src/computer/mod.rs 原生测试。 |
| tests/test_screen_stream_permissions.py | chat-services/src/tests/screen.rs 使用隔离的模拟设备和真实 HTTP，分别覆盖 Chat、Responses 有状态和无状态。核对同批截图不能授权鼠标，先前截图不能在撤销后重发，HTTP 错误及持久化历史都无屏幕数据。 |

最近一次 Windows Debug 实测 bandori-chat 37 项、chat-services 73 项、pet-agent 8 项单测和 9 项回环、pet-llm 11 项通过，7 项原有设备或交互忽略单列。针对上述 crate 运行全部目标的 Clippy 并拒绝警告。Python 私有目录中本轮 17 项工具、保存与思考测试通过。旧实现仅可在外部独立检出的测试基线运行，正式程序不再导入上述模块。

## 原生基准驱动

bc0b416 提供 Release 的 agent_probe 与 llm_bench 示例程序。前者无网络，后者只接受数字端口并固定连接 127.0.0.1。原始旧驱动在独立进程中运行。测量不加载真实会话或密钥。

~~~powershell
cargo build --locked --release --manifest-path native/chat/Cargo.toml -p pet-agent --examples
python tools/benchmarks/llm_runtime.py --root . --samples 31
python tools/benchmarks/llm_runtime.py --root .runtime/migration/base --samples 31
python tools/benchmark_llm_backend.py --baseline .runtime/migration/base
~~~

移除 Python 主控后重测。ai-replay-base.json 与 ai-replay-new.json 各预热 3 次并采样 31 次。ai-loopback-1.json 至 ai-loopback-3.json 记录相同 SSE 固定响应的 3 轮独立比较。数据位于未提交的 .runtime/migration 下。表中首字和取消为 3 轮中位数的中位数，每轮分别采样 9 与 5 次。初次单轮首字延迟为 0.430 和 0.718 毫秒，随后三轮分别为 0.619、0.458、0.345 与 0.324、0.446、0.258 毫秒。编译进程并发及调度波动使单轮结果不能说明稳定提速。

| 测量 | 旧主控 | Rust |
|---|---:|---:|
| 角色 Markdown 缓存 P50 / P95 毫秒 | 0.3284 / 0.3719 | 0.0793 / 0.0880 |
| 8192 次增量累积 P50 / P95 毫秒 | 11.1305 / 19.7058 | 0.4331 / 0.5073 |
| 4096 B 分块回放 P50 / P95 毫秒 | 7.0329 / 12.5028 | 3.4894 / 6.3425 |
| 37 B 分块回放 P50 / P95 毫秒 | 14.3177 / 17.2415 | 3.7146 / 6.3233 |
| Unicode 估算 P50 / P95 毫秒 | 5.3804 / 9.4101 | 0.3591 / 0.4482 |
| 40 条上下文 P50 / P95 毫秒 | 未测 | 0.4113 / 0.5141 |
| 请求构建与序列化 P50 / P95 毫秒 | 未测 | 0.0288 / 0.0397 |
| 回环 10 / 100 / 1024 KiB 毫秒 | 0.600 / 1.306 / 10.283 | 0.282 / 0.587 / 3.759 |
| 4096 个单字节增量毫秒 | 5.305 | 4.027 |
| 首字 / 取消毫秒 | 0.458 / 0.169 | 0.324 / 0.033 |
| 客户端 100 次请求前后线程 | 10 / 10 | 10 / 10 |
| 客户端 100 次请求前后句柄 | 259 / 259 | 104 / 104 |
| 客户端采样峰值 RSS MiB | 45.621 | 8.789 |

RSS 仅指基准驱动进程，两个驱动都排除同一个外部回环服务与测量进程。应用总体内存、设备及长期稳定性须采用完整进程树另测。旧 Python 驱动依赖工作线程，Rust 使用 Tokio 任务，调度机制不同。没有计入真实供应商响应或绘制耗时。

## 权限复核和平台回归

- `8c58a44` 在原生服务发现前读取最新的服务器授权，在每轮模型请求携带连接器时核对服务定义和模型地址、模式、模型标识与凭证。模拟 Responses 在第一轮收到工具定义后撤销授权，下一轮请求被拦截。伴侣端请求不能发现或委托本机工具。HTTP(S) 端点拒收内联凭证、片段和控制字符。
- `pet_mcp::tool_scope` 统一聊天、Python 兼容入口和设置探测中的范围解释。缺省与空列表保持兼容，畸形非空列表不会转换成不限工具的授权。两轮保存验证了启用开关、传输模式与工具范围损坏时禁用服务并恢复审批。
- 对应检查通过 `chat-services` 76 项、`pet-config` 与 `pet-mcp` 75 项、Python 配置和 MCP 等 109 项。Windows 桌面使用五个独立进程执行既有 Slint 交互用例，全部通过。音频设备枚举和模拟转写已测，两个依赖 SenseVoice 真实模型和指定中文 PCM 的识别测试仍缺少匹配材料，未下载外部模型或音频。
- Windows 冻结程序和 Linux、macOS 静态检查结果见[构建与安装验证](BUILD.md)。配置变更、允许范围及兼容协议见[MCP 迁移](../rust-mcp-migration.md)。
- 追加双回环场景复现了本机代理在 `tools/call` 等待期间被撤权后，迟到结果仍进入模型回填的问题。修复后，工具结果写入历史和再次发给模型之前均复核授权，已发送的操作不会被重试。另测首个服务发现期间撤销第二个服务、取消挂起的工具列表并实际关闭 HTTP 连接、供应商原生授权撤回。四项各连续 20 次通过。更新后的 `chat-services` 79 项通过，另两项依赖真实模型。Windows、Linux 和 macOS 目标再次通过严格 Clippy。
