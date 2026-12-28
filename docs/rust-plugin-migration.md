# Rust 插件后端迁移

API 1.0、Protocol v1、WASM 导出、Native Python 入口和 SDK 调用方式保持不变。用户无需迁移插件目录、声明、版本记录或存储。扩展随应用发布，没有常驻插件守护进程。现有 Python、Lua、WASM 插件仍各自在托管 Worker 中运行。Native Python 插件依旧拥有宿主权限。

```mermaid
flowchart TD
    UI[设置和桌宠] --> QT[Qt Supervisor / RpcPeer]
    PY[Python 和 Lua Worker] --> SDK[Python SDK / RpcPeer]
    QT --> P[pet-plugin-python]
    SDK --> P
    P --> C[pet-plugin-core]
    P --> R[pet-plugin-rpc]
    P --> K[pet-plugin-package]
    K --> C
    W[bandori-wasm-worker / Wasmi] --> R
    W <-->|本地管道或 Unix socket| QT
    SDK <-->|QLocalSocket| QT
```

## 宿主与执行边界

- [核心](rust-plugin-core.md) 校验清单、版本与访问规则，维护 Worker 阶段、会话、事件索引、服务链和贡献，管理 plugins.json、storage.json 与临时响应。停止时先撤销令牌。旧 Worker 在更新、回滚、重载期间只保留关闭所需的有限操作。新旧版本的授权独立保存。
- [协议](rust-plugin-rpc.md) 共享编解码、校验、请求所有权和超时。Qt 持有套接字、计时器、回调对象和等待中的事件循环。排队处理 readyRead 允许嵌套请求；同一同步 Guest 自调用仍返回 plugin_busy。Rust Worker 的 Wasmi 执行预算保持原值。
- [包管理](rust-plugin-package.md) 负责发现、静态规则、清单、ZIP、签名、更新描述及事务。存档签名仍验证原始 files.json，算法为 Ed25519，摘要与指纹为 SHA-256。预览令牌指向宿主私有副本，提交前重新核对暂存内容。Windows 文件占用导致替换失败时保留当前版本。
- PyO3 0.29 使用 abi3-py310。对 Python 字典只读访问授权路径，转换普通值时限制嵌套和展开规模。原生文件操作及编解码释放 GIL。回调只在返回 Python 后执行。通用状态修改在无文件锁时运行 Python 回调，保存时检测并拒绝过期快照。
- Python 保留 Qt 进程管理、SDK、动态导入、应用服务和 HTTP 客户端。解释器提取 Python AST，LuaJIT 校验语法，Wasmi Worker 校验二进制 ABI。设置 RPC 的下载、扫描、安装和卸载使用临时 QThread，等待期间 Qt 继续派发事件，拒绝并发管理操作。直接调用 PluginInstaller 的 API 仍然同步。

## 构建和验证

先按 [README](../README.md) 安装依赖，初始化子模块，构建项目其他扩展。使用启用 GIL 的 CPython 3.10+ 与匹配架构的稳定 Rust。Workspace 声明 edition 2021 和 rust-version 1.87；完整依赖树按 CI 的 stable 工具链构建，未单独认证最低版本。

```sh
python tools/build_plugin.py
cargo build --locked --release --manifest-path native/pet_backend/Cargo.toml -p bandori-wasm-worker
rustup target add wasm32-unknown-unknown
cargo build --locked --release --target wasm32-unknown-unknown --manifest-path examples/plugins/wasm_managed/Cargo.toml
python -c "from bandori_core import _pet_plugin as p; print(p.BACKEND, p.__file__)"
python -m pytest -q tests/test_plugin_backend.py tests/test_plugin_rpc.py tests/test_plugin_system.py tests/test_plugin_signing.py tests/test_plugins_ui.py tests/test_wasm_plugins.py tests/test_release_packaging.py
python -m ruff check .
cargo fmt --manifest-path native/pet_backend/Cargo.toml --all -- --check
cargo check --manifest-path native/pet_backend/Cargo.toml --locked --workspace
cargo test --manifest-path native/pet_backend/Cargo.toml --locked --workspace --all-targets
cargo clippy --manifest-path native/pet_backend/Cargo.toml --locked --workspace --all-targets -- -D warnings
```

`python setup.py build_exe` 运行 cx_Freeze，构建并从冻结目录加载扩展。Windows 可在停用自动启动的隔离测试账户下运行 `python tools/smoke_frozen_plugin.py BUILD_DIR`，使用干净发行目录的临时副本，实际启动桌宠、Native 插件和托管 Worker。Linux 保留原 Wayland 资源和本地套接字，插件无需显示服务器相关协议变更。详见[性能实测](benchmarks/README.md)。

## 故障处理与回退

缺失扩展、DLL 加载错误或导出缺失时检查当前解释器、架构与模块路径，使用同一源码重新构建宿主扩展和 Worker。导入不会启动 Cargo，也不会绕过权限或签名检查。插件导致启动故障时用 `--safe-mode`，检查插件日志和设置内的扫描报告。不要将令牌、原始 RPC、完整用户配置或密钥粘贴进问题报告。

升级前关闭全部宿主及 Worker，备份插件根目录的 plugins.json、packages 和 data。插件版本回滚使用设置页的回滚功能。程序回退应整体恢复上一发行版，开发环境可在独立目录检出基线并重建全部组件。遇到损坏文件先保留原件，勿清空目录。文件和注册表之间没有跨文件系统的崩溃原子性，断电后按包管理文档核对暂存、隔离目录与活动记录。
