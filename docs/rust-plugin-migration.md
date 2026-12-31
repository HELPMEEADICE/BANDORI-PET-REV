# Rust 插件后端迁移

历史版本由 Qt 监督进程连接宿主扩展。现在 [BandoriPet](../native/pet_backend/crates/bandori-host/src/main.rs) 启动 Rust 插件宿主。运行、回归和已有兼容差异见[插件验收记录](rust-native-migration/PLUGINS.md)。

API 1.0、Protocol v1、WASM 导出、Native Python 入口和 SDK 调用方式保持兼容。用户沿用现有插件目录、声明、版本记录和存储。受管插件仍在各自的 Worker 中运行。Native Python 是受信任代码，主程序按组件授权 RPC 操作。扩展可以定制本进程的代理对象，不能修改另一个进程里的 Rust 函数。

```mermaid
flowchart TD
    BP[BandoriPet] --> H[pet-plugin-host]
    H --> R[pet-plugin-rpc]
    H --> K[pet-plugin-package]
    K --> C[pet-plugin-core]
    H --> C
    W[bandori-wasm-worker / Wasmi] <--> R
    L[bandori-lua-worker / LuaJIT] <--> R
    PY[Python SDK / plugin_worker] <--> R
    QT[按需 Qt 设置] <--> R
    QT --> P[pet-plugin-python]
    PY --> P
    P --> C
    P --> K
```

## 宿主与执行边界

- [核心](rust-plugin-core.md) 校验清单、版本与访问规则，维护 Worker 阶段、会话、事件索引、服务链和贡献，管理 plugins.json、storage.json 与临时响应。停止时先撤销令牌。旧 Worker 在更新、回滚、重载期间只保留关闭所需的有限操作。新旧版本的授权独立保存。
- [协议](rust-plugin-rpc.md) 共享编解码、校验、请求所有权和超时。Rust 持有各宿主连接、任务、取消信号和截止时间。Qt 仅在按需组件内处理自身套接字和回调。允许嵌套请求，同一同步 Guest 自调用仍返回 plugin_busy。Wasmi 继续限制执行预算。
- [包管理](rust-plugin-package.md) 负责发现、静态规则、清单、ZIP、签名、更新描述及事务。存档签名仍验证原始 files.json，算法为 Ed25519，摘要与指纹为 SHA-256。预览令牌指向宿主私有副本，提交前重新核对暂存内容。Windows 文件占用导致替换失败时保留当前版本。
- PyO3 0.29 使用 abi3-py310。对 Python 字典只读访问授权路径，转换普通值时限制嵌套和展开规模。原生文件操作及编解码释放 GIL。回调只在返回 Python 后执行。通用状态修改在无文件锁时运行 Python 回调，保存时检测并拒绝过期快照。
- Rust 监督子进程、管理组件授权，持有安装预览和事务。Python 提供设置页、SDK、动态导入与源码检查。检查 Python 包时按需启动解释器提取 AST，不执行候选包。Lua 与 WASM 使用独立原生 Worker 进行语法或 ABI 验证。设置页异步发起操作，保留独立安装工具的同步接口。

## 构建和验证

先按 [README](../README.md) 准备依赖和原生程序。只在开发环境为 Qt 设置、Python Worker 和兼容性测试构建 Python 扩展。宿主入口为 `native/pet_backend/target/release/BandoriPet`，Windows 文件名为 `BandoriPet.exe`。

```sh
python tools/build_plugin.py
cargo build --locked --release --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-lua-worker -p bandori-wasm-worker
cargo build --locked --release --manifest-path native/pet_backend/Cargo.toml -p pet-plugin-host --example plugin_test_host
rustup target add wasm32-unknown-unknown
cargo build --locked --release --target wasm32-unknown-unknown --manifest-path examples/plugins/wasm_managed/Cargo.toml
python -c "from bandori_core import _pet_plugin as p; print(p.BACKEND, p.__file__)"
python -m pytest -q tests/test_plugin_backend.py tests/test_plugin_rpc.py tests/test_plugin_system.py tests/test_plugin_signing.py tests/test_plugins_ui.py tests/test_wasm_plugins.py tests/test_main_plugin_services.py tests/test_plugin_lifecycle.py
python -m ruff check .
cargo fmt --manifest-path native/pet_backend/Cargo.toml --all -- --check
cargo check --manifest-path native/pet_backend/Cargo.toml --locked --workspace
cargo test --manifest-path native/pet_backend/Cargo.toml --locked --workspace --all-targets
cargo clippy --manifest-path native/pet_backend/Cargo.toml --locked --workspace --all-targets -- -D warnings
```

完整发行版构建使用[打包说明](rust-native-migration/BUILD.md)。`tools/smoke_frozen_plugin.py` 用于隔离发行目录的启动验证。旧 Qt 宿主的[性能基线](benchmarks/README.md)仅供历史比较，当前实测数据见[插件验收记录](rust-native-migration/PLUGINS.md)。

## 故障处理与回退

缺失扩展、DLL 加载错误或导出缺失时检查当前解释器、架构与模块路径，使用同一源码重新构建宿主扩展和 Worker。导入不会启动 Cargo，也不会绕过权限或签名检查。插件导致启动故障时用 `--safe-mode`，检查插件日志和设置内的扫描报告。不要将令牌、原始 RPC、完整用户配置或密钥粘贴进问题报告。

升级前关闭全部宿主及 Worker，备份插件根目录的 plugins.json、packages 和 data。插件版本回滚使用设置页的回滚功能。程序回退应整体恢复上一发行版，开发环境可在独立目录检出基线并重建全部组件。遇到损坏文件先保留原件，勿清空目录。文件和注册表之间没有跨文件系统的崩溃原子性，断电后按包管理文档核对暂存、隔离目录与活动记录。
