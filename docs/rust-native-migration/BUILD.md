# 原生构建与安装验证

## 交付快照 10

Windows x86_64 GNU 3.3.0 的独立构建基于 `a180c96` 和当时的工作区。构建脚本对照了 29 个关键文件，覆盖后来提交的托盘修复 `d37ff95`、Hyprland 改动 `3e83dbf`、行为设置页和插件权限。产物保留在本机的 `.runtime/migration/ai-install-src/BUILD/release`。没有覆盖仓库根目录的 BUILD、开发扩展或用户数据。没有发布版本、执行真实升级或登记系统安装。

| 文件 | 字节 | SHA-256 |
|---|---:|---|
| BandoriPet-3.3.0-win-x86_64-setup.exe | 92815395 | `bce4566373df632fc86bfcdc3c187175ef95569424626e99729f31b45bdf7a4e` |
| BandoriPet-3.3.0-win-x86_64.msi | 142237696 | `3e3b74de5355dd0365414eb40083b215a0edf4940cf271d1fa7f6013154c075d` |
| BandoriPet-3.3.0-win-x86_64.zip | 142874091 | `5dfdbe7ce2246d592f2649be968be61d8cb706474e4c24589824e3aaa86ab2d0` |

三个交付文件的 SHA-256 均已读回复核。ZIP 通过完整 CRC 校验，在中文和空格路径解压后通过插件检查、设置私管道和向导关闭测试。冻结目录为 318818492 B。其中主机 14279503 B，聊天 29013237 B，渲染器 11837001 B，轮盘 12926419 B，资产动态库 5387549 B。MSI 快捷方式正确，内嵌的 1452 个文件和目录映射全部与冻结目录一致。便携更新测试覆盖替换、移除旧程序、失败回滚、篡改拒绝、普通后代回收和显式获准的脱离哨兵。

以只含 9 个发行绑定的独立副本运行了 467 项 Python 测试。聊天工作区通过格式、严格 Clippy 和 224 项普通测试。另以独立 Windows 进程执行了 5 项 Slint 窗口用例，发行版聊天、插件、语音及双宠联测 26 项通过。两个 ASR 实际识别测试缺少指定模型和音频样本。主机团队在同一冻结版本复测托盘点击、恢复、菜单更新、快捷键和展开时退出。

静态核对 10 个 Rust 可执行文件及资产动态库的 PE 导入表，两个工作区运行目标的普通依赖树分别含 397 个聊天依赖包名和 325 个后端依赖包名，未检测到 Python 或 Qt 运行库。桌面实测主机 92384、Pixel 103240 和 103260、聊天 54388、轮盘 10704 均未映射 Python 和 Qt。设置进程 116064 和 57988 按需启动并实际加载 Python 与 Qt，两次关闭均已退出。宿主关闭后所有子进程均已回收。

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

在独立、干净、已初始化子模块的检出目录运行以下命令。Python 构建依赖以 .github/workflows/release.yml 和 installer/build-constraints.txt 为准，Windows Inno 需要 ISCC，Windows GNU 本地验证的 PATH 末尾另有 MSYS2 的 usr/bin 供 LuaJIT 调用 make。Windows CI 使用 MSVC 工具链。开发扩展使用侧载目录，发行扩展在临时目录单独编译和校验，冻结结果写入 BUILD。构建器拒绝含配置、数据库、插件、运行目录或非空模型的输出目录。

```sh
cargo build --locked --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-pet-native -p bandori-wasm-worker -p bandori-lua-worker
cargo build --locked --manifest-path native/chat/Cargo.toml -p bandori-chat -p bandori-radial -p pet-agent-cli
python tools/build_extensions.py --debug --side-by-side
python setup.py build
```

Windows 完整安装包用 `python setup.py build_msi build_inno`，再执行 `python installer/package_release.py windows --target windows --arch x86_64`。Linux 使用 installer/linux/build_portable.sh 及 build_packages.sh。Linux 新增两架构更新所需的 ZIP。macOS 使用 installer/macos/build_dmg.sh。发布检查核对二进制格式、目标架构、资源、模型目录、禁止出现的私有数据和旧程序。MSI 构建后检查 File 和 Shortcut 表。

## 隔离验证

在装有 7-Zip 的 Windows 构建环境，可执行 `python tools/smoke_msi_payload.py <本地生成的.msi> <与其同轮的冻结目录>`。此工具以只读方式核对开始菜单入口、目录父子关系、每个组件和文件的长名称。它在临时目录读取内嵌 Cabinet，把解压后的数据逐块对照原文件。它不调用 Windows Installer 安装操作，不按归档中的路径写出文件。08 的 1452 个文件全部一致。异常测试覆盖路径越界、目录循环、重复条目、错误大小、内容替换、截断与多余字节。加入这些测试后构建、安装和更新相关的四组测试共有 183 项通过。

Windows GNU x86_64、Python 3.11.3、cx_Freeze 8.7.1 和 Inno Setup 6。仅使用 .runtime/migration/ai-install-src 源码副本、独立 target 与中文空格临时安装目录。未改动仓库已有 BUILD 或扩展。原始日志保存在该机器的 .runtime/migration 中，不随代码发布。

- 首轮真实构建得到 MSI 153214976 B，Inno 100721004 B，ZIP 153850363 B。MSI 数据库的 Shortcut、File 和 Component 已核对。数据对应当时的中间构建。
- 在仅系统 PATH、隔离用户目录下运行 `python -IS tools/smoke_frozen_runtime.py <发布目录>`。插件检查、设置私有订阅、状态查询、父端 EOF、真实宿主首次向导及退出均成功。第一轮发现的 EOF 回调异常和无托盘日历通知告警均已修复并加入自动失败检测。ai-smoke-app06.log 通过。
- ai-smoke-desktop04a.log 的桌面实测记录了 BandoriPet 93972、两只桌宠 37000 / 50464、聊天 114708、轮盘 55768 的进程树与动态映射。默认进程未加载 Python 或 Qt。两次启动 Qt 设置后 98504、38108 均退出，主进程最后回收全部后代。追加的五轮中有一轮退出时发生配置写锁争用，工具已增加这一错误的检测。宿主 d9a3868 在安装 05 副本连续八轮通过。
- 私有 staging 06 在隔离源码内保留 12 个 .pyd，其中两个刻意写入无效内容作为旧 ABI 和开发组件。实际打包前后的 SHA256 字典完全一致，冻结目录只含该轮选择的 10 个真实运行组件，发布版逐字节比对 Cargo 制品。随后设置和截图进一步解耦，发行集合降为 9 个，拒绝 _pet_audio 与 _pet_screen。开发侧仍可用 `--side-by-side` 构建全部组件。
- cx_Freeze 8.7.1 在三套 PySide6 发行元数据之间选择不稳定，曾将应用目录从约 327 MiB 扩张至约 608 MiB。构建阶段局部固定为基础 PySide6 元包，具体 Qt 动态库由真实依赖和打包钩子收集。移除旧 Python 图形路径后不再主动预载 OpenGL 和 QtOpenGL 绑定，保留 QtGui 和系统图形库。
- `python tools/smoke_portable_upgrade.py --host <BandoriPet.exe>` 在合成临时文件上验证替换、移除旧程序、出错回滚和保护用户目录。另用真实宿主与临时设置进程验证普通后代已回收，唯一显式允许脱离的 PowerShell 哨兵在主机关闭后可写入私有临时文件，且无继承会话、PID 或插件令牌。测试没有启动安装器、访问外部更新服务或变更系统安装。
- ai-job-guard2.log 还记录了篡改已下载的合成 ZIP 后，脱离宿主的升级程序重新计算 SHA256 并在替换前拒绝。macOS 数据迁移辅助函数在本机 MSYS2 Bash 中实际执行，确认双目录、旧模型链接、同名冲突及保留旧数据的失败路径。未运行 macOS 签名与系统级更新。
- test_app_update、test_release_packaging、test_native_chat_package 和 test_build_extensions 共 166 项通过。三个 workflow YAML 可以解析，installer 下 shell 文件均通过 bash -n，变更的 Python 文件通过 Ruff。此处不等同于远程 CI 执行。

## Windows x86_64 GNU 发行演练

两轮均从独立源目录编译，在含空格与中文的路径验证冻结目录和解压后的便携包。插件检查、设置订阅与状态请求、私管道断开、主机首启向导和退出通过。核对了 MSI 数据库、ZIP CRC 和交付校验值。源码目录中保留了故意损坏的两个测试扩展，冻结组件来自私有暂存目录，打包前后源码扩展的 SHA-256 完全相同。

| 构建快照 | 安装目录 B | BandoriPet.exe B | MSI B | Inno B | ZIP B |
|---|---:|---:|---:|---:|---:|
| 07 | 335964979 | 13935334 | 147034112 | 95895689 | 147647227 |
| 08，含聊天聚焦回执 | 319626604 | 14232441 | 142454784 | 92895265 | 143088986 |

08 的 `tools/smoke_frozen_desktop.py` 启动了主机 47060、Pixel 35484 和 89580、聊天 16788、轮盘 64704。原生进程映射的文件中未发现 Python 和 Qt。两次显式打开设置生成进程 31504 和 37732，均在关闭窗口后退出。主机退出后未遗留子进程。这一版的 `chat_process.exe` 为 29015470 B，`bandori-pet-native.exe` 为 11831892 B。聊天进程、插件、重开和语音联合验证 26 项通过。私有升级演练再次验证正常替换、模拟回滚、篡改拒绝和设置进程的 Windows Job 边界。

07 与 08 的体积差异主要来自 `pet_assets.dll`，不能归因于架构优化。两个工作区共享 `CARGO_TARGET_DIR` 时，依赖图不同的同名动态库写入同一 `deps` 目录，后端增量构建可能把聊天工作区的库硬链接为顶层产物。顺序实测后端、聊天、后端三次构建，顶层库分别为 23212988、23212988、6268089 B，最后一次文件标识与聊天生成的依赖文件一致。

自 `650b247` 起，打包单独以 `--lib -p pet-assets` 在 `pet-assets-ffi` 子目录构建发布 ABI，拒收其他目录的同名文件。两次构建均为 5386013 B，SHA-256 相同，耗时分别为 44.11 秒和 0.25 秒。三份 DLL 各通过 54 项资产和预设测试。冻结结束后还要由包内的 `bandori_models.native_assets` 实际读取预设，覆盖 ABI、请求、返回缓冲区及释放。构建、安装、升级四组测试合计 175 项通过。

## 其他平台与限制

Linux x86_64 和 macOS ARM64 交叉检查使用锁定依赖和 Zig 工具链。两个目标的 `pet-agent`、`pet-agent-cli`、`pet-speech`、`chat-host`、`chat-services`、`bandori-chat`、`pet-mcp`、`pet-llm`、`pet-memory`、`pet-update` 及 Python 3.11 的 config、llm、mcp、update 绑定均通过 `cargo clippy --locked --all-targets --no-deps -- -D warnings`。Unix MCP 子进程退出检查中的跨任务所有权问题在首轮交叉检查中发现并修复。Linux 便携脚本的清单、空模型目录及校验值生成逻辑在合成目录中执行通过。

cx_Freeze 本机报告了部分可选 Windows DLL 探测警告，包括 MSVCR90、WINSPOOL 和系统 api-ms 系列，隔离启动验证通过。交叉检查没有运行 Linux 或 macOS 程序。非 Windows 实机、Windows MSVC、签名、真实系统安装、卸载及生产更新未实测。07、08 均为中间快照。
