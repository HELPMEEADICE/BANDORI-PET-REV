# Rust 插件包管理

历史版本使用 Python 的 `PluginInstaller` 组织安装。现由 [BandoriPet](../native/pet_backend/crates/bandori-host/src/main.rs) 内的 [pet-plugin-host](../native/pet_backend/crates/pet-plugin-host/src/admin.rs) 持有在线安装事务、临时目录、预览令牌和确认状态。Qt 设置展示预览与权限，发出明确的确认或取消。离线工具和 SDK 的 Python 适配器继续复用原生规则。当前回归见[插件验收记录](rust-native-migration/PLUGINS.md)。

`pet-plugin-package` 依赖 `pet-plugin-core` 的 Manifest、授权规则和状态文件接口，不加载 Qt、Python 或网络客户端。宿主的[网络模块](../native/pet_backend/crates/pet-plugin-host/src/network.rs) 校验下载目标和重定向。更新描述文件必须经 HTTPS 获取。Rust 解析最多 256 KiB 的描述文件，检查 ID、版本、下载地址字段及 64 位十六进制 SHA-256，并按 PEP 440 比较版本。宿主将下载包的预期摘要和 Rust 实际读取的 ZIP 快照摘要进行比较。

## 发现与安全扫描

`scan_plugins(root)` 查看根目录的直接子目录，按文件名排序。相同 ID 保留首个成功解析并完成静态检查的候选目录，后续重复项返回错误。至少 32 个目录项时最多启用 4 个临时扫描线程，全部返回后按原顺序处理重复项。发现阶段不执行插件、不更新注册表、不缓存结果。已安装列表以 `plugins.json` 中的活动版本为准，按 ID 排序。

发现结果不能单独用来批准安装。安装扫描包括二进制魔数、编译代码、序列化数据、脚本、入口文件和权限声明检查。Python 解释器提供 AST 信息，LuaJIT 只编译语法，WASM Worker 校验模块及 ABI。Rust 汇总风险与阻断判定。硬编码密钥和大段编码内容的证据已脱敏，远程 URL 仅记录文件级提示，避免把令牌写入安装报告。

## 安装、回滚与卸载

```mermaid
sequenceDiagram
    participant H as 宿主
    participant P as pet-plugin-package
    participant S as plugins.json
    H->>P: 本地目录或 ZIP、可信发布者
    P->>P: 限额、路径、签名、清单和内容检查
    P-->>H: 暂存内容、摘要和语言检查输入
    H->>P: 语言诊断
    P-->>H: 风险报告
    H->>P: 确认私有预览
    P->>P: 检查阻断项，移入私有目录，重验内容
    P->>S: 加锁，读取最新版本和授权
    P->>P: 检查降级并重命名到新版本目录
    P->>S: 原子保存活动版本、授权与信任记录
    alt 保存失败
        P->>P: 按相反顺序恢复目录
    else 保存成功
        P->>P: 释放锁并清理临时目录
    end
```

- 预览的公开包摘要继续使用原始 ZIP 字节或原目录格式。目录摘要按平台路径顺序依次写入 4 字节大端路径长度、UTF-8 相对路径和文件内容。内部校验额外绑定每个文件的大小及路径，防止确认前内容被换掉。
- 同一版本已存在时拒绝覆盖。安装新版本时保留旧目录和对应授权。跨文件系统移动时，先复制到包目录所在卷的临时目录并重新校验，再在同卷发布。显式回滚会交换活动与上一个版本并恢复其授权。
- 默认卸载只隔离包目录，显式选择删除数据时才隔离对应数据目录。写入状态失败会尝试还原隔离目录。Windows 文件锁可能阻止移动或后续清理，应先关闭相关 Worker 和占用进程再重试。
- 目录重命名和状态文件替换是两个独立的文件系统操作。进程被强制终止或还原目录时遇到文件锁，可能留下 `.install-*`、`.uninstall-*` 或未登记版本。恢复前备份整个插件目录并对照 `plugins.json` 核实活动路径。不要直接删除含用户数据的隔离目录。

## 包限制与签名兼容

| 项目 | 上限或规则 |
| --- | --- |
| 压缩包、单个文件、解压总量 | 256 MiB、256 MiB、1 GiB |
| 文件及目录 | 20,000 个文件，合计至多 40,000 个条目 |
| 相对路径 | NFC 规范化后最多 1,024 个字符、64 层，每段最多 240 个字符 |
| ZIP | 单卷常规目录，拒绝 ZIP64 目录、加密、重复名称、不一致的本地头与目录头、符号链接，LZMA 字典至多 64 MiB |
| 元数据 | plugin.json 最多 2 MiB，单个签名元数据文件最多 32 MiB |
| 静态扫描 | 单个脚本最多 16 MiB，文本与文件扫描最多 20,000 项诊断 |
| 批量发现 | 最多 20,000 个直接目录项，累计结果最多 128 MiB |

路径检查在所有平台拒绝 Windows 保留名、非法字符、大小写折叠冲突、目录穿越和链接。新增的层级、元数据、脚本和发现结果限制用于约束遍历、解析及诊断内存。超限时应缩减包或拆分资源。对于 ZIP64 目录，可按上述限制重新生成普通 ZIP。

签名沿用 `META-INF/files.json`、`META-INF/public_key.ed25519` 和 `META-INF/signature.ed25519`。对非签名文件逐个计算 SHA-256，文件集合必须完全相同。发布工具使用排序、紧凑的 UTF-8 JSON。验证直接针对包内原始文档字节，用 ed25519-dalek 严格验证。公钥接受原始、Base64 和 PEM，签名接受原始或 Base64。固定长度的二进制值保留首尾空白字节。发布者身份由原始公钥 SHA-256 决定，信任不会跳过验签。签名不完整或错误会拒绝安装。未签名本地目录继续按未签名处理。

## 验证

在 `native/pet_backend` 下运行以下命令。

```sh
cargo test --locked -p pet-plugin-package
cargo clippy --locked -p pet-plugin-package --all-targets -- -D warnings
cargo run --release --locked -p pet-plugin-package --example package_bench
```

在仓库根目录构建扩展后运行 `python -m pytest tests/test_plugin_system.py tests/test_plugin_signing.py tests/test_wasm_plugins.py`。

[Windows 实测](benchmarks/package-rust-windows.json) 使用 `examples/plugins/python_managed` 的两个文件和临时目录。每项预热一次，键名末尾数字是采样次数，结果为中位微秒。发现测试仅修改 ID，签名验证测试使用固定测试密钥生成签名，安装使用普通未签名 ZIP。Rust 独立测试不含跨语言转换、Python AST 和 LuaJIT 语法检查。完整宿主基准见 [plugins.py](benchmarks/plugins.py)。
