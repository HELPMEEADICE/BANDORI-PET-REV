# Rust LLM 后端迁移

基线为 `9f505ac4645e34bd7305050b40db5dbed193b914`。仓库的两个 Rust workspace 使用同一份源码，各自提交锁文件。以下命令从仓库根目录运行。

## 调用路径与边界

过去，Qt 的 `LLMStreamWorker` 和 `ResponsesStreamWorker` 分别用 urllib 读取 4096 字节并在 Python 中拆行、解码 JSON 和拼工具调用。非流式回复、图像描述、语音翻译和设置探测也分别操作 HTTP 响应。Slint Chat 则在 `chat-services/model.rs` 创建客户端，在 `stream.rs` 解析流。新实现从这两个 Rust 文件提取了协议代码。

| 入口 | 现在的实现 |
| --- | --- |
| 桌面、紧凑聊天、伴侣、群聊、辅助翻译、视觉和记忆提取 | `chat-services` 直接调用 `pet_llm::Endpoint`，无需 Python。Rust 业务层仍持有会话、工具许可和持久化状态 |
| Python 流式、非流式、提醒、表情工具 | `bandori_llm/llm_manager.py` 组装业务内容，`bandori_llm/native.py` 对接 `bandori_core._pet_llm` |
| 服装描述、电脑工具辅助视觉、TTS 翻译、连接测试和模型列表 | 同一个原生请求句柄。设置窗口保留 Responses 测试被拒时原有的 Chat 探测 |
| 主动屏幕感知 | 特例。保留 `screen_transport.py` 的 Python 传输，逐次写入前检查桌面锁定、用户授权、代理隧道和截止时间。由显式注入的 opener 选择，普通请求失败不会切换过去 |
| Codex runner、MCP server、插件、TTS 音频、附件、升级 | 独立业务或非 LLM 协议，继续使用各自的执行器。没有移除 requests 或 aiohttp |

`native/pet_backend/crates/pet-llm` 仅依赖 Rust。Endpoint 负责路径、模型设置和 Chat 请求体，history 转换结构化 Responses 历史，Decoder 与 Output 处理增量帧、元数据和工具，transport 负责 HTTP 和生命周期。`pet-llm-python` 提供 abi3-py310 绑定。`pet-python-json` 复用原插件扩展的有界对象转换，限制嵌套和展开预算。Python 到 Rust 传字典和列表，Rust 在异步任务中序列化 HTTP 请求体。文件对象注入及屏幕保护路径可通过 Request.data 取兼容字节。

Qt 保留提示词、人格、动作标签、思考标签清理、来源展示、token 缺失时的估算、工具选择和执行、继续对话及 Signal。Chat 保留原生标签提取和业务层的 ReplyEvent。两端都在完成一轮且通过权限校验后才执行工具。禁止把包含请求头或用户内容的对象写入诊断日志。

## 支持范围

- Chat Completions 兼容服务包括 OpenAI、DeepSeek、OpenRouter、xAI 及自定义或本地兼容端点。Google AI Studio 走 Gemini 的 OpenAI 兼容入口。没有引入 Anthropic Messages、Gemini 原生协议或 Ollama 原生协议。LM Studio 等需要提供兼容接口。
- Responses 保留原有选择条件。Python 的自动选择要求官方主机及 responses 模式，Rust Chat 按配置选择，Google 走 Chat。URL 按 path 改写，保留 query。每次请求独立携带认证和自定义头，模型和密钥变更在下一请求生效。拒绝 URL 用户信息、Host、Proxy-Authorization 和影响消息分帧的请求头。禁用重定向，需配置最终地址。
- 保留主辅模型、enable_thinking、thinking、reasoning_effort、stream_options、tool_choice、tools、previous_response_id、图像与工具结果。Python 的兼容选项和工具 schema 仍由既有业务代码传入。自定义 JSON 可直接传给 Request，包括 null、空数组和扩展字段。DeepSeek 回传 reasoning_content，Google 保留工具 extra_content。系统提示、assistant 的 output_text 和 function_call_output 由结构化转换处理。
- 流支持 SSE、JSON Lines、兼容服务返回的普通 JSON。逐字节缓存至换行，SSE 用空行提交，处理多行 data、心跳、BOM、CRLF、[DONE]、finish_reason、response.completed 和 response.done。上限为每行及累计事件 4 MiB、每次响应 64 MiB、每轮 1024 个工具。未完成流、错误帧、非法 JSON 和截断工具参数失败。无分隔空行的历史兼容流可以在末尾解析，首字可能延迟。
- 事件为零到多个 Deltas 批次，随后一次 Finished、Json、Http、Error 或 Cancelled。Finished 带 usage、finish_reason、response_id 和按索引组织的完整调用。Python 将同一片段中的 reasoning 先于 text 交给 Qt。模型 HTTP 错误仅读取最多 8 KiB 作固定分类，异常不转发原始响应、认证头、URL 或提示词。排障可使用状态码。

## 生命周期

进程内共享四个 Tokio 工作线程和两个客户端池，回环地址不经代理，其他地址使用 reqwest 系统代理发现。TLS 使用 rustls、系统根与 WebPKI 根，不关闭验证。代理和根证书在池初始化时读取，变更后重启。每个主机最多保留八条空闲连接，60 秒回收。最多接纳 128 个任务，其中最多 32 个并行网络请求。每个请求有独立编号、64 个数据批次槽位和保留的终止槽位。关闭句柄或 drop 中止任务，取消时丢弃未读批次。Qt 继续使用原 QThread，Rust 不回调 Python 或操作窗口。Chat 的同步数据库和插件编排在 Tokio 阻塞池运行。

连接上限 20 秒。Rust 默认首事件及事件间隔各 180 秒，总计 900 秒。Python Chat 为 120 秒，Responses 为 180 秒，总计同为 900 秒。非流式总时限沿用调用方的秒数，Rust Chat 辅助模型为 45 秒。生成 POST 不做网络重试。仅模型列表 GET 在 429、500、502、503、504 时最多重试两次，等待 250、500 毫秒或服从 Retry-After 秒数或 HTTP 日期，超过 30 秒不重试。业务层配置探测和明确的工具不兼容处理独立于传输重试。

## 调用与构建

```python
from bandori_core import _pet_llm

handle = _pet_llm.start(url, headers, body, 120)
try:
    while True:
        kind, value = handle.receive()  # 在工作线程调用，等待期间释放 GIL
        if kind != "delta":
            break
        for text, reasoning in value:
            consume(text, reasoning)
finally:
    handle.close()  # 也可由取消按钮所在的线程调用
```

Rust 端调用 `Endpoint::new(&cfg, false)?`，然后 `endpoint.body(messages)`，在业务层补入已获许可的工具，再用 `endpoint.request(body)?.start()?` 和 `stream.recv().await`。取消可克隆 `stream.cancel` 后调用 `cancel()`。详细示例见 `chat-services/src/model.rs` 及 `pet-llm/tests/http.rs`。

```sh
git submodule update --init --recursive
python tools/build_llm.py
python tools/build_plugin.py
cargo test --manifest-path native/pet_backend/Cargo.toml -p pet-llm --locked
cargo test --manifest-path native/chat/Cargo.toml --workspace --locked
python -m pytest -q tests/test_llm_wire.py tests/test_llm_native.py tests/test_responses_tool_runtime.py
python -m ruff check .
```

全新检出还要按 README 构建其他扩展。构建脚本支持 --debug 和 --target。完整 pytest 需要 CI 中的 pet-assets、WASM worker 和 IPC 示例程序。setup.py 在冻结前构建扩展，冻结后检查模块架构及隔离导入。源码缺少扩展时，用运行应用的相同解释器重建并检查 `_pet_llm.BACKEND == "rust-pet-llm"`。不在导入时编译或回退到 urllib。无响应时先确认接口路径、代理、系统 CA、SSE 空行以及结束事件，再用本地测试排查。

## 回滚

升级不修改数据库或用户配置。紧急回退可重新部署迁移前的完整发布包。源码回滚应在新分支按逆序 revert 本次提交，保留之后的其他改动，重建 Chat 和所有原生扩展并跑回归。避免只替换一个动态库造成 Python 接口错配。

## 性能复测

在有完整基线历史的检出中运行下列命令。原始结果见 [Windows JSON](benchmarks/llm-windows.json)。工具只访问回环地址，旧版通过固定 SHA 读取 llm_manager.py 和 llm_api_compat.py，在单独子进程中执行。服务端与客户端分进程，使用同一组虚构消息和 HTTP/1.1。没有 TLS 或模型推理时间。结果受本机调度、编译负载、代理发现和内存分配器影响，不能直接外推到公网。

```sh
python tools/build_llm.py
python tools/benchmark_llm_backend.py
cargo run --manifest-path native/pet_backend/Cargo.toml -p pet-llm --example decode --release --locked
```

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

## 验证范围

本地覆盖模拟 HTTP、协议分片、Qt 信号和退出、工具回合、屏幕授权、两个工作区及打包校验。未使用真实账号和模型，无法验证第三方服务的实时兼容性、企业代理、在线费用或真实硬件上的长期运行。补充测试位于 tests/test_llm_wire.py、tests/test_llm_native.py 和 pet-llm/tests/http.rs。原始工作树的 BUILD 是生成目录，安装资源清单由 setup.py 和 installer/package_release.py 维护。
