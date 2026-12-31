# Rust LLM 与会话迁移

当前入口采用 Rust 宿主和独立原生聊天进程。两套 Cargo 工作区依赖同一份协议、提示词和语音源码，各自锁定依赖。本文末尾单独保留早期协议后端的迁移记录。最新差分、回环与桌面数据见 [AI 迁移记录](rust-native-migration/AI.md)。

## 调用路径与边界

| 入口 | 持有状态的组件 | 共享能力 |
| --- | --- | --- |
| 原生桌面、紧凑聊天、群聊与伴侣客户端 | `chat-services` 管理会话、上下文、工具授权、增量回复和记忆写入 | `pet-agent`、`pet-llm`、`pet-db`、`pet-memory`、`pet-mcp`、`pet-speech` |
| 提醒、主动交互、外部消息、服装描述与屏幕感知 | `bandori-host` 与 `pet-services` 管理事件、权限和截止时间 | `pet-agent` 按受限配置、角色和场景构造请求，外部消息单独筛选群和用户 |
| 模型连接测试和列表 | 设置页的工作线程按请求保留可关闭句柄 | 在线通过 `llm.test_connection` 和 `llm.list_models` 调宿主，离线通过 `_pet_llm.ProfileProbe` 调相同的 Rust 函数 |
| 人设编辑与预览 | Qt 只维护草稿、选择和预览结果 | `_pet_llm.PromptStore` 读取与运行时相同的角色资源，同一时间只保留一个读取线程和一次待处理的最新选择 |
| 事件、Codex 和内置 MCP 服务 | `pet-agent-cli` 中的独立原生进程 | 兼容脚本只转发参数与退出码，未配置的外部程序不会自动调用 |

`pet-llm` 负责 Endpoint、历史转换、解码器、事件和网络传输。`pet-llm-python` 为按需设置和兼容调用提供 abi3 绑定。原 `llm_manager.py`、`native.py`、`llm_thinking.py` 和本地工具的双重编排已移除。`llm_api_compat.py` 只为设置页检查 Responses 选项可用性，并在用户编辑尚未完成时保留输入内容。流式对话、裁剪、记忆与重试不再依赖 Qt 事件循环。

## 协议与权限

- Chat Completions 与 Responses 共享 `Endpoint`。保留 Google 兼容入口、DeepSeek 的 reasoning 字段、Gemini 工具附加元数据、图像和调用结果。Responses 按是否保留服务端状态，分别传 `previous_response_id` 或按 `call_id` 重放调用和结果。
- 解析 SSE、JSON Lines 和普通 JSON，覆盖分片、BOM、CRLF、多行 data、心跳与终止事件。工具参数未闭合、非法 JSON 或未完成的流返回分类错误。诊断中不返回原始错误网页、认证头、用户输入或截图。
- 普通生成请求不盲目重放。工具格式不兼容时仅在尚未输出内容或执行有副作用的调用前做受限兼容处理。模型列表 GET 可因限流或暂时服务错误有限重试，测试连接在 Responses 返回 400、403、404 或 422 时可尝试 Chat。
- 不把数据行的用户键、来源主键或时间戳发给记忆辅助模型。来源对话被删除或重生成时丢弃迟到结果。用户档案跨角色生效，关系记忆仍按角色隔离。
- 屏幕感知由 Rust 独立传输路径复核授权、代理、截止时间与桌面状态。图像写入之前再次检查，跨源重定向失败，辅助模式的主模型仅接收摘要。MCP、插件和计算机工具各自重新鉴权，不能凭模型返回的名字自行增加权限。

## 生命周期

`pet-llm` 延迟初始化 Tokio 运行时和本地、外部两套 HTTP 客户端。普通连接超时 20 秒，连接池每端点保留至多 8 条空闲连接，60 秒回收。回环地址不使用代理。其他路径使用配置的系统代理，TLS 验证保持开启。Qt 绑定在等待时释放 GIL。

聊天端的事件队列最多 256 个槽位，同一服务最多 16 个前台请求和 4 个记忆提取任务。每轮业务工具总数有限，取消时会丢弃晚到的正文、错误和更新。流中的思考内容先于同批正文交付。角色预览、设置连接测试和列表请求均由原窗口的线程管理器回收。探测默认超时 30 秒，接受 1 到 120000 毫秒的覆盖值。设置关闭或断线时不会再发起一次离线网络请求。

## 构建与复测

从项目根目录执行。先按 README 安装依赖并初始化子模块。设置和协议回归用当前解释器的侧载扩展，Cargo 示例只在测试和基准中使用。

```sh
python tools/build_extensions.py --side-by-side
cargo test --manifest-path native/pet_backend/Cargo.toml -p pet-llm -p pet-memory --locked
cargo test --manifest-path native/chat/Cargo.toml --locked -p chat-services -p pet-agent -p pet-speech
cargo build --manifest-path native/chat/Cargo.toml --locked -p chat-services --example llm_probe -p pet-agent --example agent_probe
cargo build --manifest-path native/chat/Cargo.toml --locked -p pet-agent-cli
python -m pytest -q tests/test_llm_wire.py tests/test_llm_native.py tests/test_responses_tool_runtime.py tests/test_relationship_extraction.py tests/test_character_persona_ui.py
cargo build --manifest-path native/chat/Cargo.toml --locked --release -p pet-agent --examples
python tools/benchmarks/llm_runtime.py --root . --samples 31
python tools/benchmark_llm_backend.py
```

若提供带其原始扩展的独立 `1dbf09b` 工作副本，可把 `--baseline <路径>` 传给 `tools/benchmark_llm_backend.py`。对照 `tools/benchmarks/agent_differential.py --baseline <路径> --probe <Release 目录>/examples/agent_probe` 时，Windows 在探针文件名后加 `.exe`。差分只报告类别、偏移与长度，运行时无须检出旧代码。回滚应恢复完整版本并保留用户数据，不要混用不同版本的可执行文件与扩展。

## 早期协议迁移的历史数据

以下是 `9f505ac4645e34bd7305050b40db5dbed193b914` 所在阶段的 [Windows JSON](benchmarks/llm-windows.json)。该阶段仍有 Python 对话线程，与当前原生业务层的测试范围不同。

Windows x64、CPython 3.14.6、Rust 1.100 GNU Release，一次实测。常规响应取 7 次中位数，首字取 9 次，取消取 5 次。请求准备取 100 次中位数，包含创建 worker，计时截止于打开传输的函数入口。Rust 端的实际 HTTP 序列化在此后进行，已计入端到端耗时。

| 场景 | 基线 | Rust |
| --- | ---: | ---: |
| 单建 worker，µs | 13.4 | 16.1 |
| 准备到传输入口，µs | 40.1 | 21.6 |
| 首字，后续内容暂停 40 ms | 50.916 ms | 0.657 ms |
| 等待后续内容时取消至工作者返回 | 179.088 ms | 0.328 ms |
| 10 KiB 文本 | 15.256 ms | 0.874 ms |
| 100 KiB 文本 | 17.656 ms | 4.323 ms |
| 1 MiB 文本 | 118.930 ms | 47.557 ms |
| 4096 次单字符增量，端到端 | 47.231 ms | 6.551 ms |
| 4096 字节分块离线回放含 Qt | 18.825 ms | 7.474 ms |
| 37 字节分块离线回放含 Qt | 18.939 ms | 15.173 ms |
| 并发 1、5、20，各 100 次 10 KiB，次/秒 | 66 / 464 / 821 | 1023 / 1223 / 1176 |
| 整轮 TCP 接入数 | 469 | 10 |
| 连续 100 次 100 KiB，进程 CPU 时间 | 609.375 ms | 406.250 ms |
| 同一阶段 CPU 时间 / 墙钟时间 | 27.5% | 92.0% |
| 整进程工作集峰值，MiB | 56.59 | 54.81 |
| 100 次请求前后 RSS，MiB | 50.26 → 50.23 | 48.46 → 50.36 |
| 100 次请求前后句柄、线程 | 212 → 212，6 → 6 | 223 → 223，10 → 10 |

纯 Rust 解码 192526 字节、4096 个文本事件，4096 与 37 字节分块分别为 3.779 和 3.907 ms（21 次中位数，约 48.6 和 47.0 MiB/s）。同一数据经 PyO3 整批回传为 4.140 ms，空回放调用约 0.3 µs。两者含不同的内存分配，不能简单相减当作精确的 FFI 成本。37 字节测试刻意在每个分块跨语言，生产路径只回传解析出的批次。优化前每次回放还会创建元数据快照，37 字节回放耗时 20.558 ms。改为按需快照后得到表中结果。

单建 worker 较慢，整轮 CPU 时间减少但单位时间 CPU 占比上升，运行时还多保留四个线程。采样时 RSS 增长约 1.9 MiB，未见句柄或线程持续累积。短测无法证明长时间零泄漏。首字差异主要来自旧版定长读等待后续字节，取消测试的服务端暂停为 200 ms，不能用来推算服务端是否停止计费。

## 早期测试边界

本地覆盖模拟 HTTP、协议分片、Qt 信号和退出、工具回合、屏幕授权、两个工作区及打包校验。未使用真实账号和模型，无法验证第三方服务的实时兼容性、企业代理、在线费用或真实硬件上的长期运行。补充测试位于 tests/test_llm_wire.py、tests/test_llm_native.py 和 pet-llm/tests/http.rs。原始工作树的 BUILD 是生成目录，安装资源清单由 setup.py 和 installer/package_release.py 维护。
