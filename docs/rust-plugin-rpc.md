# Rust 插件 RPC v1

插件和桌宠之间的请求、事件与回调使用独立的本地字节流协议。它与 [pet-ipc](rust-ipc.md) 的共享内存队列分开。旧 Qt 监督器已退出正常路径。现在 [BandoriPet](../native/pet_backend/crates/bandori-host/src/main.rs) 内的 [pet-plugin-host](../native/pet_backend/crates/pet-plugin-host/src/supervisor.rs) 持有宿主端连接和身份。Qt 只在需要它的独立组件中运行。历史编解码测量保留在本文末尾，当前实测见[插件验收记录](rust-native-migration/PLUGINS.md)。

```mermaid
sequenceDiagram
    participant W as Python / Lua / Wasmi Worker
    participant R as pet-plugin-rpc
    participant H as Rust 插件宿主
    W->>R: auth 请求（插件 ID、令牌）
    R->>H: 校验帧和信封
    H-->>W: ok、identity
    W->>H: 注册回调，报告 plugin.ready
    H->>W: callback.invoke
    W->>H: 内层能力请求（独立 ID）
    H-->>W: 内层响应
    W-->>H: 外层响应
    H->>W: plugin.shutdown
    W-->>H: 响应后断开
```

## 数据边界

- `pet-plugin-rpc` 与 Qt、PyO3、Wasmi 解耦。所有入口使用四字节无符号大端长度（不含帧头）和 UTF-8 JSON 对象。载荷允许 1 至 2,097,152 字节。`FrameDecoder(max_message_bytes=...)` 可以进一步收紧上限。
- `v` 必须是整数 1。`kind` 为 request、response 或 event。前两者要求非空字符串 `id`，最多 128 个 Unicode 字符。request 与 event 要求非空 `method`，最多 256 个字符。响应中的 `error` 必须为对象。插件回调 ID 仍随 params 发送，区别于帧的请求 ID。
- 生成消息仍可用 Python SDK 的 `request_message`、`event_message`、`response_message`。PyO3 承担对象转换和编解码。JSON 层拒绝非有限数、错误编码和过深嵌套，使用 serde_json 的数字范围与递归限制。超过 64 位整数范围的 Python 整数不应直接作为参数，建议用字符串传递标识符。
- 增量解码直接从输入解析完整帧，只复制跨批次的载荷。遇到非法数据后 decoder 不可继续使用，Qt 中止连接。独立读取者在 EOF 调用 `finish()` 检查截断，Worker 的阻塞读取使用 `read_exact`。错误报告保留位置，避免记录原始 JSON。
- `PendingRequests` 按连接最多保留 1,024 个 ID 和单调时钟截止时间。重复提交返回错误。取消、超时和断开均使 ID 失效，首个有效响应取走 ID。Qt 只管理等待结果的事件循环和计时器。通过排队连接离开 readyRead 信号栈后再调用用户处理函数，允许回调中的内层 RPC 得到响应。断开时先处理最后的缓冲数据，再唤醒未完成调用。
- `bandori-wasm-worker` 继续打开命名管道或 Unix socket，使用共享 codec、消息构造与请求表。握手等待 5 秒，网络调用 30 秒，其余能力调用 10 秒。看门狗继续约束同步 I/O，超时以退出码 70 结束。Guest 执行时遇到递归请求只允许 ping，其他普通请求返回 `plugin_busy`，事件和 shutdown 最多延迟 16 帧。Wasmi 内存与执行预算保持原设置。

## 复现

先照项目构建说明安装 Rust 扩展。以下命令从仓库根目录执行。

```shell
cargo test --locked --manifest-path native/pet_backend/Cargo.toml -p pet-plugin-rpc -p pet-plugin-host -p bandori-lua-worker -p bandori-wasm-worker
cargo build --release --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-lua-worker -p bandori-wasm-worker
cargo build --release --locked --manifest-path native/pet_backend/Cargo.toml -p pet-plugin-host --example plugin_test_host
rustup target add wasm32-unknown-unknown
cargo build --release --locked --manifest-path examples/plugins/wasm_managed/Cargo.toml --target wasm32-unknown-unknown
python -m pytest -q tests/test_plugin_rpc.py tests/test_wasm_plugins.py -rs
python docs/benchmarks/rpc.py
cargo run --release --manifest-path native/pet_backend/Cargo.toml -p pet-plugin-rpc --example rpc_bench
```

[固定向量](../native/pet_backend/crates/pet-plugin-rpc/tests/v1.json) 同时供 Python 和 Rust 测试使用。若出现协议失败，请检查扩展和 Worker 是否由相同版本构建，核对长度和 ID，避免将原始认证帧写入日志。测试输出有 skip 时检查 Worker 或示例 guest 是否缺失。

## Windows 测量

以提交 `1cf83124a5d774644735c4bedd5203a01fc59fa5` 为 Python 基线。脚本需要能读取该提交的 Git 历史。Windows 10 x64、Python 3.14.6、release 构建。每组预热后取五轮中位数，使用 ASCII 字符串补齐 event 载荷，大小不含头部。单位为微秒，前两列含 Python 到 Rust 的调用及对象转换成本。单帧吞吐量（帧/秒）为 1,000,000 除以对应耗时。

| 载荷 | Python → PyO3 编码 | Python → PyO3 解码 | 纯 Rust 编码 / 解码 | 整批解码 Python → PyO3 |
|---|---:|---:|---:|---:|
| 128 B | 2.218 → 1.399 | 2.891 → 1.337 | 0.438 / 0.831 | 32 帧 88.629 → 40.027 |
| 1 KiB | 4.604 → 1.681 | 3.744 → 1.554 | 0.651 / 0.952 | 32 帧 116.294 → 48.424 |
| 16 KiB | 40.736 → 5.898 | 13.932 → 4.055 | 4.233 / 2.776 | 32 帧 457.200 → 124.525 |
| 256 KiB | 621.875 → 219.825 | 388.825 → 45.600 | 193.656 / 100.950 | 16 帧 5248.500 → 2153.000 |
| 2 MiB | 6181.475 → 1941.450 | 2987.750 → 1037.400 | 1171.000 / 631.675 | 2 帧 5968.850 → 2089.600 |

[Python 与扩展原始数据](benchmarks/rpc-windows.json) 使用单独进程，工作集峰值含解释器、两种实现和测试数据，分别为 59,428,864 与 53,915,648 字节。空 feed 从 0.098 增到 0.126 微秒，包含进入扩展、释放和重获 GIL 及返回空列表的成本。[纯 Rust 进程](benchmarks/rpc-rust-windows.json) 使用独立的分配器与构建产物，不能用两组时间相减推算 FFI 成本。结果不含网络、Qt 调度或插件处理逻辑，不能代表应用端到端延迟。
