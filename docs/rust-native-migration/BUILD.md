# 原生构建与安装验证

## 入口与组件

`bandori_core/release_layout.py` 定义构建、审计和升级使用的同一套交付清单。可执行文件名保留已有 CLI、轮盘和聊天进程的契约。Cargo 通过 JSON 消息提供精确的产物路径，支持自定义 `CARGO_TARGET_DIR`。

| 来源 | 产物 | 启动时机 |
|---|---|---|
| native/pet_backend | BandoriPet、bandori-pet-native | 应用入口和每个桌宠 |
| native/pet_backend | bandori-wasm-worker、bandori-lua-worker | 已批准的插件 |
| native/chat | chat_process、bandori-radial | 主聊天、紧凑聊天或轮盘 |
| native/chat | bandori-ai-event、bandori-codex-runner、bandori-mcp-server、filesystem-mcp-server | 显式调用或配置 |
| cx_Freeze | settings_process、plugin_worker | 向导或设置、已批准的 Python 插件和插件检查 |

Windows GUI 主程序是原生 BandoriPet.exe。两个 Python 辅助程序使用控制台子系统，宿主通过 CREATE_NO_WINDOW 启动，以保留标准输入输出和私有回执。MSI 的开始菜单目标直接指向 [TARGETDIR]BandoriPet.exe，Inno、Linux 桌面入口和 macOS CFBundleExecutable 也使用 Rust 入口。发行包内不冻结 Python 主控、旧桌宠或旧轮盘。

## 构建

在独立、干净、已初始化子模块的检出目录运行以下命令。Python 构建依赖以 workflows/release.yml 和 installer/build-constraints.txt 为准，Windows Inno 需要 ISCC，Windows GNU 本地验证的 PATH 末尾另有 MSYS2 的 usr/bin 供 LuaJIT 调用 make。Windows CI 使用 MSVC 工具链。构建会向当前检出目录写入本地扩展和 BUILD，应避免指向用户正在运行的安装目录。构建器拒绝含配置、数据库、插件、运行目录或非空模型的输出目录。

```sh
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-pet-native -p bandori-wasm-worker -p bandori-lua-worker
cargo build --locked --manifest-path native/chat/Cargo.toml -p bandori-chat -p bandori-radial -p pet-agent-cli
python tools/build_extensions.py --debug
python setup.py build
```

Windows 完整安装包用 `python setup.py build_msi build_inno`，再执行 `python installer/package_release.py windows --target windows --arch x86_64`。Linux 使用 installer/linux/build_portable.sh 及 build_packages.sh。Linux 新增两架构更新所需的 ZIP。macOS 使用 installer/macos/build_dmg.sh。发布检查核对二进制格式、目标架构、资源、模型目录、禁止出现的私有数据和旧程序。MSI 构建后检查 File 和 Shortcut 表。

## 隔离验证

Windows GNU x86_64、Python 3.11.3、cx_Freeze 8.7.1 和 Inno Setup 6。仅使用 .runtime/migration/ai-install-src 源码副本、独立 target 与中文空格临时安装目录。未改动仓库已有 BUILD 或扩展。原始日志保存在该机器的 .runtime/migration 中，不随代码发布。

- 首轮真实构建得到 MSI 153214976 B，Inno 100721004 B，ZIP 153850363 B。MSI 数据库的 Shortcut、File 和 Component 已核对。数据对应当时的中间构建。
- ai-smoke-app2.log 记录了在仅系统 PATH、隔离用户目录下运行 `python -IS tools/smoke_frozen_runtime.py <发布目录>`。插件检查、设置私有订阅、状态查询、父端 EOF、真实宿主首次向导及退出均成功。禁用托盘时记录一条日历通知警告。第一轮发现的 EOF 回调异常已修复并加入自动失败检测。
- `python tools/smoke_portable_upgrade.py --host <BandoriPet.exe>` 在合成临时文件上验证替换、移除旧程序、出错回滚和保护用户目录。另用真实宿主与临时设置进程验证普通后代已回收，唯一显式允许脱离的 PowerShell 哨兵在主机关闭后可写入私有临时文件，且无继承会话、PID 或插件令牌。测试没有启动安装器、访问外部更新服务或变更系统安装。
- test_app_update、test_release_packaging、test_native_chat_package 共 119 项通过。三个 workflow YAML 可以解析，installer 下 shell 文件均通过 bash -n，变更的 Python 文件通过 Ruff。此处不等同于远程 CI 执行。

尚需在最后一轮清理后重编、验证最终体积。cx_Freeze 本机报告了部分可选 Windows DLL 探测警告，包括 MSVCR90、WINSPOOL 和系统 api-ms 系列，隔离启动验证通过。非 Windows 目标、Windows MSVC 以及真实系统安装、卸载和生产更新未实测。
