# Rust MCP 客户端迁移

基线 `6436a38fc4d86dd086cf594a855ca9f7d5df95d5`。对应实测见 [Release 基准](rust-mcp-benchmarks.md)。用户配置示例见 [MCP 教程](../MCP_COMPUTER_USE_GUIDE.md)。

## 调用链和边界

旧版 Python 代理在 `mcp_bridge.py` 启动 Popen，每个服务器一条 Python 读线程，按 4 KiB 拼接不可变字节串。调用者持锁写请求并以 50 到 100 ms 的间隔等待 Queue。取消会终止整个进程。HTTP 由每线程的 Qt Network、嵌套事件循环和计时器处理，读完响应才拆 SSE。Slint Chat 另有一份逐行和整包解析代码。

现在两套工作区只维护一份客户端源码。两个 Cargo.lock 均需提交。

| 入口 | 责任 |
| --- | --- |
| 配置和设置 | `ConfigManager` 和 `pet-config-python` 同步规范化服务器数组。设置页保留 JSON 编辑、错误定位、国际化和工作线程探测 |
| 对话 | `chat-services` 和 `pet-llm` 处理连续工具调用。每轮复核授权后把结果与原 call ID 回填。Qt 设置进程只在测试连接时发起探测 |
| Python 接口 | `mcp_proxy_tools`、`mcp_native_tools`、`call_mcp_tool`、`test_mcp_servers`、`StdioMcpClient` 和 `close_mcp_clients` 保留。结果文本、图片省略、结构化内容、空结果和业务错误前缀仍由 Python 统一格式化 |
| 原生扩展 | `bandori_core._pet_mcp` 由 `pet-mcp-python` 提供。用 `pet-python-json` 做有界对象转换，PyO3 仅持有请求句柄和取消令牌。没有导入时构建或旧网络后端回退 |
| Slint Chat | `native/chat/crates/chat-services/src/tools.rs` 直接使用 `pet_mcp::Client` 和原有 Tokio Runtime，按对话回合保存服务器和授权快照，保留插件、远程伴侣及计算机工具隔离 |
| Rust 核心 | `pet-mcp` 中 protocol、codec、sse 管理消息和分帧，client 管理握手、分页和并发，stdio 管理管道与子进程，http 管理传输和会话，pool 与 runtime 管理同步宿主资源，error 定义错误 |

服务商原生 MCP 仍由模型服务商执行。Responses 满足原生选项、URL 或 connector、无需逐次审批等条件后才传原生描述，并从代理发现中排除。Slint 仅对显式 native 配置传递连接器。用户自己的 stdio 命令保留程序和参数，插件 RPC 使用独立的权限检查。

原生聊天每次发现服务前检查当前授权。模型请求携带供应商原生连接器或本机代理工具时，每轮发出前复核服务原始定义、MCP 开关、模型地址、凭证、模式与模型标识。等待代理工具时如发生撤权，迟到结果不会进入聊天历史和下一次模型请求。已经交付给工具的外部操作可能完成，客户端不会自动重试。需逐次审批的服务保持阻断，伴侣端请求也不能发现或执行本机工具。

`allowed_tools` 缺省、空列表或空白文本保留原先的全部工具语义。非空数组中的每项都必须是非空名称，逗号分隔文本必须至少包含一个名称。畸形范围不能转成全工具授权。Qt 规范化配置时会禁用该服务并恢复逐次审批。HTTP 地址只接受带主机的 HTTP(S) URL，不能包含认证信息、片段或控制字符。密钥通过明确的授权字段传递。

`pet-agent-cli` 生成 `bandori-mcp-server` 和 `filesystem-mcp-server`。两者保留 JSON-RPC 标准输入输出和原有文件根目录检查。Rust 对话与 Qt 设置共用 `pet_mcp::bundled_server`，对指向安装根的 `python bandori_mcp_server.py` 和 `python filesystem_mcp_server.py` 旧命令直接使用随附二进制，传递后续参数、工作目录和原授权范围。外部同名脚本、软链接和自定义解释器参数不参与替换。源码根的两个 Python 脚本仅供旧开发命令转发。安装缺少二进制时直接报错，禁止回到开发目录搜索。

## 协议和资源

按项目使用的 [2025-06-18 生命周期](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle) 发起 initialize，客户端不声明采样、根目录或用户输入能力。兼容服务器选择 2025-03-26 和 2024-11-05，以及历史服务省略版本或能力元数据。拒绝未知版本和非法能力对象。成功后发 notifications/initialized。只实现工具客户端需要的协议子集。tools/list 顺序取 nextCursor，合并上限 128 页、16384 项、64 MiB 工具数据。tools/call 只发一次。

- 每个 Client 独立递增 ID。整数和字符串 ID 分开匹配，缺失与 null 都不能完成等待。服务端请求、通知、重复或迟到响应不会消费其他等待者。合法 JSON-RPC error 保留 code、message 和 data。isError 是工具业务结果。
- 标准 stdio 发 UTF-8 JSON Lines，另接收历史 Content-Length 帧。按字节计长，支持 CRLF 和 LF。头部上限 8 KiB，消息上限 64 MiB。解析器保留扫描位置。能确定边界的坏 JSON 被消费，坏长度、超限和 EOF 截断会结束该流。单条坏行后没有合法响应时请求仍受总时限保护。
- 读写和退出由客户端监督任务负责。stderr 指向空设备，stdin 通过 256 槽的有界队列和 128 MiB 排队预算写入。只合并已经就绪的行。写入停滞或断管使连接失效，未完成请求一起收到错误。请求登记表只在插入、提交、移除和取走等待者时持锁。Unix 使用异步管道。Windows 以系统随机数生成 128 位管道名称，在创建子进程前同时打开两端，限制本机单实例、拒绝远程访问和名称冲突。子进程继承同步读写端，父进程通过 Tokio 和 IOCP 处理重叠 I/O，无须为每个客户端常驻一个阻塞读线程。
- `_validated_stdio_command` 保留命令解析、PATH、工作目录和 Windows 后缀规则，分离参数和环境变量，不拼 shell 命令。Windows 使用 CREATE_NO_WINDOW 和专属 Job Object，Unix 使用独立进程组。连接结束时清理所属后代并等待直接子进程，Child 另有 kill_on_drop。即使后代进程仍持有输出管道，检测到直接子进程退出后也只留 100 ms 排空已缓冲的响应。
- [Streamable HTTP](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports) 使用单端点 POST，接受 JSON 和 SSE。兼容错误或缺失的媒体类型，按内容选择解码器。支持多行 data、注释、心跳、不同换行和末事件无空行的历史行为。累计读取上限 64 MiB。收到匹配事件即可返回。202 和空体可确认通知，不能代替请求结果。旧版没有 GET 建立双端点 SSE、事件续传、OAuth 发现或持续推送监听，本次没有新增这些能力。
- 首次握手后复用 Mcp-Session-Id 和协商的 MCP-Protocol-Version。带会话的 404 使该代会话失效。自动分页发现最多重新从第一页开始一次，旧页与游标一起丢弃。显式游标、工具调用和普通网络失败不重放。关闭释放本地会话和连接池，不主动要求远端 DELETE。
- 按完整传输配置隔离客户端。身份包括标签、参数数组边界、命令、cwd、env、URL、认证、自定义头、时限与并发。不同配置不复用，旧配置在空闲清理时释放。Python 共享池和单独构造的私有客户端合计最多 64 个。每 30 秒检查一次，淘汰 300 秒未使用且没有外部引用的共享项，容量不足时可提前逐出最久未使用项。直接构造的 StdioMcpClient 支持 with 和显式 close。退出钩子负责清理两种客户端。
- 每客户端最多接纳 256 个请求，进程内同一核心实例合计 512 个。超限立即失败。并行执行上限为 1 到 128，stdio 默认串行，HTTP 默认 16。需要严格顺序的服务设为 1，并由调用方按顺序提交。握手通过 OnceCell 协调。总超时包括排队、初始化和分页。设置保存时仍限制在 3 到 120 秒，桥接直接调用保留 1 到 3600 秒。
- PyO3 宿主共享两个 Tokio 工作线程。同步调用在 Qt 工作线程发起，等待时释放 GIL，Rust 不触碰 GUI。普通同步 API 在主线程直接调用仍会阻塞调用线程。聊天中断同时设置 Event 并唤醒原生令牌。外部 threading.Event 适配在原调用线程每次最多等待约 2 ms 后检查事件，无额外 Python 监控线程。运行时由进程持有，关闭清空客户端并允许下次重新连接。

## 取消、异常与权限

遵循 [取消语义](https://modelcontextprotocol.io/specification/2025-06-18/basic/utilities/cancellation)。请求结束即移除登记，已发送的工具请求尽力发 notifications/cancelled，不取消 initialize。HTTP 通知最多 32 个并行、每个 2 秒，stdio 不等待队列空间。取消不会保证远端停止执行。Python 映射 InterruptedError、TimeoutError、FileNotFoundError、OSError 与 RuntimeError，最上层保留原有取消文本和状态工具。原来依赖 Popen、Queue 和 QNetworkReply 私有细节的测试改为检查实际字节、通知、断管和进程退出。

发现和执行都保留请求作用域，执行时重新检查总开关、远程伴侣、服务器快照、允许列表绑定和 require_approval。只有 never 允许执行。修复了清洗或截断后名称碰撞导致绑定被覆盖、插件同名时抢先执行的问题。MCP 保留名称空间不能被插件覆盖。启用 stdio 本身就会为发现启动程序，只应配置可信命令。审批限制工具调用，不能将外部程序沙箱化。

HTTP 只允许无用户信息的 HTTP(S) URL，禁用自动重定向和传输重试。保留 rustls 系统与 WebPKI 根证书验证，回环地址不经代理，其他地址使用 reqwest 系统代理。连接超时最多 20 秒，每端点最多 8 条空闲连接，60 秒回收。拒绝 Host、Proxy-Authorization、分帧、会话及协商保留头。网络错误只报告状态或类别，不转发原始 HTTP 错误页。不要记录工具参数、配置、凭证或不可信的服务端业务结果。

## 构建和验证

从仓库根目录使用与应用一致的 CPython 3.10+ 和 Rust 工具链。依赖沿用工作区的 serde、serde_json、thiserror、PyO3 0.29、reqwest 0.12 和 Tokio 1，另直接使用 bytes、memchr 和 tokio-util。Windows 使用 getrandom 0.4 生成管道名称。Windows 和 Linux 使用相同构建脚本。

```sh
python tools/build_extensions.py --side-by-side
cargo build --manifest-path native/chat/Cargo.toml --locked -p pet-agent-cli
cargo build --manifest-path native/chat/Cargo.toml --locked -p chat-services --example llm_probe -p pet-agent --example agent_probe
python -c "from bandori_core import _pet_mcp as m; assert m.BACKEND == 'rust-pet-mcp'"
cargo test --manifest-path native/pet_backend/Cargo.toml -p pet-mcp --locked
cargo test --manifest-path native/chat/Cargo.toml -p chat-services --locked
python -m pytest -q tests/test_mcp_native.py tests/test_mcp_compatibility.py tests/test_mcp_cancellation.py tests/test_mcp_tool_authorization.py tests/test_llm_wire.py
```

构建脚本复用 tools/build_ipc.py 的 Cargo 制品定位和导入验证。发布流程通过 setup.py 构建 abi3-py310 模块并验证冻结目录，installer/package_release.py 校验目标架构，macOS 安装脚本和 CI 同步构建。缺少模块时应按上面步骤构建，安装版应重新安装包含对应原生模块的完整软件包。外部 Python 和 Node 服务仍需可用解释器和正确的脚本路径。

## 原生主机复核

Windows GNU 隔离副本执行 `pet-mcp` 的单元、回环与互操作测试共 33 项通过，绑定与 Rust 核心严格 Clippy 通过。七个 Python 测试文件共 65 项通过，包含 200 MiB 文件读取期间 Rust 服务的实际峰值工作集限制。另覆盖旧命令、空 PATH、无旧脚本、中文根路径、拒绝越界、缺少二进制、权限变更、取消及断开。详细记录见 [AI 迁移记录](rust-native-migration/AI.md)。未调用付费 API。

## 历史客户端迁移验收记录

生产源码对应 `8545460b30e2cd1361ca2ec310f8dfd57683cadb`。后续提交补充测试、基准和文档。测试服务只使用本机回环、临时文件或无副作用的内置工具。协议对照使用上文链接的、与仓库协商版本一致的官方规范。

| 检查 | Windows x64 结果 |
| --- | --- |
| 迁移前指定的六个 Python 文件 | 旧源码复核 52 通过，1 跳过，另有 2 个子测试通过 |
| MCP、LLM、打包和配置专项 | 143 通过，1 跳过，另有 2 个子测试通过。包含内置两个服务、Python 和 Node 路径、权限冲突、原生扩展标识及 LLM 工具往返和聊天中断 |
| Python 全量 | 临时检出副本，Qt offscreen，开启原生 Chat、GPU Pet 和 Radial 测试，1546 通过，2 跳过，另有 221 个子测试通过。专项为其子集。Ruff 全仓通过 |
| Rust | pet_backend 375 通过，3 忽略。chat 154 通过，7 忽略。pet-mcp 的 11 个单元、5 个 stdio 和 15 个 HTTP 集成测试全部通过，已计在工作区内 |
| 原生构建 | 两工作区均通过 fmt、check、Clippy 和工作区测试。MCP 含 PyO3 的 Release 构建、模块导入和冻结后调用通过。pet-db 与 pet-window 原有 Cargo 清单未使用依赖告警仍存在 |
| 打包 | 隔离副本执行项目发布流程。Windows x64 MSI、Inno EXE、ZIP 的 SHA-256 均与清单一致，ZIP 1779 个条目通过 CRC 检查。读取 MSI 内嵌 CAB 和 ZIP，逐字节比对 MCP 扩展、配置扩展和 chat_process.exe。未执行系统安装 |
| 冻结运行 | 直接从 lib/library.zip 加载桥接模块，stdio、HTTP JSON 和 HTTP SSE 均完成工具发现、中文日文和 Emoji 回显、审批变更拒绝和关闭 |
| 交叉构建 | 两个 MCP crate 通过 Linux 与 macOS 各 x86_64、ARM64 和 Windows ARM64 检查。另构建 Linux 两架构 Release 扩展并校验 ELF，链接了 Linux x86_64 测试程序。没有在上述目标系统上运行 |

两处 Python 跳过分别为 Unix resource 模块与实际扬声器播放。Windows 另用 psutil 的 peak_wset 对同一 200 MiB 临时文件执行 100000 字符截断检查，峰值仅增加 385024 字节，低于原测试 100 MiB 限额。Rust 忽略项为原有手工渲染、窗口交互、图形性能及外部 ASR 模型测试。未使用真实模型密钥、第三方生产端点或企业代理。未验证远程 CI 的执行结果。

Windows 上插件存储错误测试会在 Lua SDK 路径输出异常诊断 `0xe24c4a02`。在迁移前的 `6436a38` 单独复跑该测试也能复现，旧版和新版均正常返回，pytest 退出码均为 0。

从仓库根目录运行 Python 全量检查前，应按 README 构建所有依赖扩展。在临时副本为桌面测试设置 BANDORI_CHAT_TEST_EXE、BANDORI_CHAT_GPU_PET_EXE 和 BANDORI_RUST_RADIAL_EXE，指向该副本的原生程序。运行 `python -m pytest tests -q -rs` 和 `ruff check .`。分别在两个工作区运行下列命令，chat 的 Clippy 加 `--no-deps` 只检查本工作区，pet_backend 另行检查。

```sh
cargo fmt --all -- --check
cargo check --workspace --all-targets --locked
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked --no-fail-fast
```
