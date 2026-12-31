# AI、会话与语音迁移记录

## 范围

起点为 1dbf09b23d4ced1502d171143f753d685331dce5。源码已包含独立的 Rust 聊天进程。Chat 和 Compact 直接持有会话、工具及数据库状态，主程序只作进程监督与授权。新宿主需复用同一套角色、请求、语音业务，同时避免将窗口、ASR 或 Qt 引入宿主。

| 原模块与调用者 | 被调用方与功能 | 状态及生命周期 | 旧依赖 | 目标及状态 | 复核与移除条件 |
|---|---|---|---|---|---|
| bandori_llm/llm_manager.py → NapcatReplies | NonStreamWorker、最近外部上下文 | WS 连接代次，超时与断开即失效 | Python Qt | [~] pet-agent external | 回环 HTTP、无工具、按角色及所在群过滤 |
| bandori_core/alarm_manager.py | 提醒、番茄钟、主动陪伴 | 触发后 50 秒，最多四项，调度器回收 | Python Qt | [~] pet-agent reminder | 控制组验证任务描述、关系、动作及降级 |
| bandori_core/screen_round.py、bandori_platform/screen_awareness.py | 主辅视觉、授权、截图 | 单轮授权及写入前安全检查 | Python Qt | [~] pet-agent screen | 主模型直发、辅助摘要、权限撤销、超时 |
| bandori_llm/character_prompts.py、outfit_description.py | 角色 Markdown、人设、服装、POV、事件 | 应用资源版本，按角色有界缓存 | Python Qt | [~] pet-agent prompt | Python 固定输入差分，保留 Qt 人设编辑 |
| bandori_core/relationship_memory.py | 用户隔离及长期记忆 | SQLite 会话，归用户角色键 | Python | [~] pet-agent、pet-db、pet-memory | 区分用户、角色及全局记忆 |
| bandori_llm/token_usage.py、stream_text.py、llm_thinking.py | 流式、估计、用量、推理和工具 | 按请求，底层 pet-llm 取消、限流 | Python Qt | [~] pet-agent、chat-services | 混合 Unicode、工具与两套 API 回放 |
| bandori_llm/llm_api_compat.py、native.py、settings_window/workers.py | 连接测试及模型列表 | Qt 请求，默认 30 秒取消 | Python Qt | [~] pet-agent 探测 | 旧设置 UI 与离线模式保留，拒绝响应体外泄 |
| bandori_llm/vision_fallback.py、emotion_tool.py、bandori_audio/tts_manager.py | 辅助视觉、合成、播放与口型 | 单次请求、设备线程 | Python Qt | [~] pet-agent、pet-speech | HTTP/WS、声音设备和取消，多处复用 |
| bandori_ai_event.py、bandori_codex_runner.py | JSON 事件与外部工具进度 | 一次命令，拥有其子进程 | Python | [x] pet-agent-cli | 已验本地假 Codex、事件顺序、退出码、UTF-8 和命令行保密 |
| bandori_mcp_server.py、filesystem_mcp_server.py | stdio 事件与授权目录读取 | 独立按需 JSON-RPC 进程 | Python | [x] pet-agent-cli | 已验错误分帧恢复、授权根和越界拒绝，原脚本只转调编译产物 |
| chat-services、pet-llm、pet-mcp | 分片、工具、回复、记忆、数据库与语音 | 既有 Rust Chat/Compact | Rust | [~] 复用和提取 | 主控无 Qt，工具隔离与撤销持续测试 |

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

## 验证记录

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

## 尚待复核

原生宿主与 UI 联调、第三方凭据、真实音频设备、macOS 与 Linux 实机、完整安装包验证及旧 Python AI 运行时代码清理分别跟踪。通过离线回环并不代表真实网络或设备已验收。
