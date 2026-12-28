# 插件基准

Windows 10 x86_64，CPython 3.14.6，Rust Release。基线为 1cf83124a5d774644735c4bedd5203a01fc59fa5。Python 脚本通过 git archive 或 git show 取得同一提交的旧实现，在不同进程测量，使用临时插件目录。需要包含基线的 Git 历史。以下命令在仓库根目录执行。

```sh
python tools/build_plugin.py
python docs/benchmarks/plugins.py
python docs/benchmarks/rpc.py
cargo run --release --locked --manifest-path native/pet_backend/Cargo.toml -p pet-plugin-rpc --example rpc_bench
cargo run --release --locked --manifest-path native/pet_backend/Cargo.toml -p pet-plugin-core --example core_benchmark
cargo run --release --locked --manifest-path native/pet_backend/Cargo.toml -p pet-plugin-package --example package_bench
```

## 宿主调用与包管理

[原始结果](plugins-windows.json) 的时间单位为微秒。权限、Manifest、订阅快照和签名验证为预热后五轮中位数，扫描三轮，安装和暂存各十五轮。扫描逐目录解析清单并运行完整的语言静态检查。样本取自 examples/plugins/python_managed，批量时仅替换 ID。安装从无压缩 ZIP 开始，包含暂存、检查、写入与清理。签名验证使用同样文件的 Ed25519 签名包。路由只测获取顺序稳定的订阅快照，不执行回调。

| 操作 | 旧 Python | Python 调用 Rust | 纯 Rust |
|---|---:|---:|---:|
| config.read | 0.520 | 0.188 | 0.034 |
| 解析清单 | 31.448 | 11.496 | 5.237 |
| 10 条订阅 | 1.334 | 0.799 | 0.058 |
| 100 条订阅 | 14.858 | 5.187 | 0.156 |
| 1000 条订阅 | 185.370 | 54.470 | 1.319 |
| 完整扫描 10 个 | 13,086 | 12,304 | 不含解释器检查 |
| 完整扫描 100 个 | 130,404 | 126,509 | 不含解释器检查 |
| 完整扫描 1000 个 | 1,308,725 | 1,244,891 | 不含解释器检查 |
| 验签 | 139.108 | 70.796 | 72.9 |
| 暂存与扫描 | 3,720.7 | 2,399.9 | 994.2 |
| 安装 | 5,666.2 | 4,435.1 | 2,739.7 |

[纯 Rust 核心](core-rust-windows.json) 和 [纯 Rust 包管理](package-rust-windows.json) 在独立进程计时，后者不含 AST、LuaJIT 或实际 WASM 校验。单独发现 10、100、1000 个候选目录时 PyO3 为 2.69、10.47、95.90 毫秒，纯 Rust 为 3.03、10.44、122.98 毫秒。该接口仅供发现，不能据此安装。独立运行的文件系统缓存、并发负载和调度差异会影响耗时，无法用两列之差估算跨语言开销。

宿主套件进程峰值工作集从 38,871,040 增至 51,900,416 字节。新进程还运行了批量发现并持有其结果，旧版没有此操作。该数字不能推断常驻内存变化。首次测试完整复制授权树导致单次检查耗时 0.922 微秒，改用借用路径后得到上表结果。首次并行编译期间 1000 个完整扫描耗时曾达到 1.84 秒，最终表格为结束并行编译后的复测。

## RPC

[帧延迟、批量解码与峰值](../rust-plugin-rpc.md) 使用相同的 128 B 到 2 MiB 数据。下表为每秒帧数，按单帧中位耗时换算，四舍五入到整数。空输入计入 Python 调用、GIL 切换与空结果分配。

| 载荷 | 旧编码 | 新编码 | 旧解码 | 新解码 |
|---|---:|---:|---:|---:|
| 128 B | 450,857 | 714,796 | 345,901 | 747,943 |
| 1 KiB | 217,202 | 594,884 | 267,094 | 643,501 |
| 16 KiB | 24,548 | 169,549 | 71,777 | 246,609 |
| 256 KiB | 1,608 | 4,549 | 2,572 | 21,930 |
| 2 MiB | 162 | 515 | 335 | 964 |
