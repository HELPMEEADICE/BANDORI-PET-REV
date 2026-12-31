# 验证记录

基线为 Windows x86_64 GNU，rustc 1.97.0、CPython 3.11.3、PySide6 6.11.1。初始隔离环境运行 tools/smoke_main_router.py --project .runtime/migration/base --startup-only 五次通过。测试数据由脚本合成，禁用网络服务和插件，设置独立 HOME 与 TEMP。

## 初次端到端测试

基线 60 秒全流程回收 9 个子进程，独立重启回收 1 个，拒绝 9 条，可靠丢失 0。Debug 主机 .runtime/migration/full1.log 记录像素宠物、双宠、强杀自动恢复、Live2D 切换、轮盘 OPEN、Chat 和 Compact READY、两次设置进入与退出，回收 10 个进程。可靠与实时丢失、溢出、读写错误均为零，拒绝 13 条。psutil 对宿主和全部存活后代枚举映射，启动、双宠、打开原生窗口、两次设置关闭后均未发现 Python 或 Qt。此处暂未包含后台服务及插件。旧版与新版的切换操作不同，不直接比较拒绝数。

## 2026-12-31 15:14 UTC

- coretests2.log 包含 pet-assets、pet-ipc、pet-process、pet-window 测试及进程间测试，全部通过。hosttests1 的追加模式句柄在 Windows 上不能 set_len，测试改为用 File::create 准备真实大文件，hosttests2、hosttests3 通过，未取消轮换断言。
- full3 与 full4 分别使用带服务和托盘的 Debug、Release 主机。均完成双宠、强杀自动恢复、模型切换、轮盘、聊天、迷你窗、两次设置开关和清理。Release 退出回收 10 个进程，可靠丢失、实时丢失、事件溢出、读写错误均 0，拒绝 13。保留拒绝待分类。
- 交叉命令 cargo check --manifest-path native/pet_backend/Cargo.toml -p pet-platform --target TARGET，目标为 x86_64-unknown-linux-gnu 及 aarch64-apple-darwin。linux1、mac2 通过。未运行这两个平台的桌面。
- 兼容入口 python main.py --version 返回 BandoriPet 3.3.0。Get-Item VersionInfo 校验产品名、版本、原文件名。首次成功的 Windows GNU Release 主机大小 12,089,583 字节，仅供追踪版本，非最终包体。
- 测试限制与异常见 PROGRESS.md。

## 15:26 UTC 双宠实测与 IPC 故障排查

- .runtime/migration/soak2.log 完成 1840.01 秒，183 次采样，主机和两只桌宠身份全部保持，21441 条接收，14086 次转发，3663 次合并，3 次初始拒绝，可靠/瞬时丢失、事件溢出、读写错误均为零。随后强杀 Live2D、恢复、换模、轮盘和聊天、两次设置开关，最终回收 10 个子进程。该轮为中间 Debug 版本，不代表发布版。
- qa-initial 首轮全套 1521 通过，56 失败，16 错误，22 跳过。49 条缺失 Lua worker 的断言，另有旧 Python 源码检查、缺少测试样例与 Windows 进程退出竞态。补齐 Lua/WASM、CLI 和两套 examples 后，qa-round2 128 通过、1 失败、5 错误、1 跳过。补齐 wasm32 样例且重建最新插件 fixture 后，qa-round3 中 53 个 IPC、原生插件服务及 WASM 等回归测试全部通过。全量仍需复测。
- Windows venv 启动的解释器和转发进程 PID 不同。ipc40 旧测试 40 次中 21 次断言失败，venv_probe 观察到前者仍在运行，后者已退出。改为校验父子关系后终止持锁解释器并等待其退出，保留队列清理与复用断言，ipcfix3 40/40 通过。排查期间的存储层改动已撤回。
- wizard2 真实 Qt 从已有模型自动跳到第二步，返回资源页再选择角色服装，提交后 Rust 启动 Live2D，重新打开设置修改帧率并核对落盘。此轮发现重复重启，已追加实例身份断言，待复测。

wizard3 修复验证成功。已将重新启动判断改为比较旧、新模型标识和实际 vsync 变化。应用 FPS 后继续使用 PID 112992，无多余重启。向导和设置关闭后均检查进程映射无 Python 和 Qt。

## 15:42 UTC

- RuntimeClient 8 项通过，含断线、入队拒绝、超时、取消和迟到回执。fixture2 中 7 项通过。新增原生示例 runtime_peer，测试使用隔离目录、真实 Rust 所有者、受控子进程、真实共享内存和 stdio，渲染与 Qt 实机证据另计。
- qa-runtime1 首轮 25 通过、7 失败。环境默认 RUST_LOG=warn 导致 6 项缺少回收记录，测试端点使用控制台子系统导致 conhost 进程不符合预期。显式保留测试信息日志并与发行子系统一致后，qa-runtime2 32/32 通过，含两次目标进程退出、已完成与启动失败、停止读取、拒绝退出、标准输入 EOF、子进程 PID 与 DLL。
## 16:11 UTC 过程验证

- .runtime/migration/target2.log 主机 14 项，包括屏幕回复顺序、撤销、替换和越权；ipc-native1.log 原生路由，禁止子进程自行请求窗口文件快照和关停。api1.log 使用实际宿主和测试进程验证独立会话、取消、回收、强制终止等 7 项。qa-runtime2.log 32 项，含程序启动、关停。wizard3.log 验证真实 Qt 首启选择及再应用 FPS 时 PID 保持不变。
- snap1.log 14 项、auto2.log 15 项、chat1.log 13 项，均执行真实 BandoriPet 主机和运行时测试端点。自动隐藏时间从非默认值更改到合法范围，验证入盘及 control 消息；首次测试把未改变的默认值误当作需要发布的差异，auto1.log 13 通过、2 失败。流式测试验证 80 条事件及替换时的位置刷新。聊天私有通道验证碎片 UTF-8、未握手、委托、离线、隐藏草稿、过时代际。
- 原 tests/test_native_chat.py 的 Python Gateway 分支现由 tests/test_native_chat_plugins.py、bandori-host::plugin_chat、pet-services 的 companion/tests/lifecycle 与 companion/tests 原生双设备会话覆盖。包含插件动作取消与身份、工具授权和配对、远程附加参数过滤、权限撤销、订阅才轮询、音频仅回发一次。屏幕请求的四种回执、取消、写历史和广播顺序由 bandori-host::services 的两个测试直接断言。轮盘已失去转接聊天权限，改测伪造的旧聊天包无法启动或替换新窗口。
- 测试端点通过临时目录安装、使用真实共享内存和命令管道。渲染、点击与声音需另外做实际运行验证，不能从端点测试推断。工具脚本在管道异常时现在附带主机退出状态。

## 16:41 UTC

- soak4.log 退出码 0。1850 秒末次 IPC 快照收到 21,567 帧，转发 14,176，合并 3,681，拒绝 3。可靠与瞬时丢失、事件溢出、发布与读取错误均为 0。再测强杀恢复、切换、迷你聊天与轮盘、两次设置开关，全程拒绝累计 13，回收 10 个子进程。该二进制早于分类计数。后续 full6.log 的 13 次拒绝均为已退役进程消息，格式和路由拒绝为零。
- linuxhost1.log、machost1.log 分别为 x86_64-unknown-linux-gnu 和 aarch64-apple-darwin 的 bandori-host --all-targets 交叉检查，两者通过。交叉检查不执行目标程序。
- screen25.log 通过主机 24 项、原生服务单元 82 项、HTTP 集成 4 项。含重复手动请求共用一次捕获、旧操作回执失效、休眠取消和更新内容保护。ipc-native3.log 验证瞬时入站被锁时，首个坐标仍可在注册所用的可靠入站送达，后续坐标用瞬时通道。

- qa-imports1 首次调整使用 Rust 设置进程后，39 个正常断言中一次错误分类和 14 个 Qt 页面创建错误。二次修复错误分类并改用隔离模型扫描，qa-imports3 又暴露真实配置了角色时导出发送了多余的 models 通知，另一个测试还在写假目录对象。导出时只保存模型数据、改用真实临时目录模型后，qa-imports4 的配置包、屏幕布局和屏幕服务接口合计 72 项通过。包含失败回执晚到、重放、确认后导入、重试、无效类型、隐私字段、内存与磁盘合并。

## 17:04 UTC

- 88aa8f7 之后的 qa-clean2 通过 146 项，含真实管道的配置事务、重复关闭、保存失败、异步设置及旧 UI 兼容验证。qa-router1、qa-ipc-ui1 分别 34、27 项通过。
- test31、test32 先后检出 Windows 子树继承旧标准流、跨通道关停早于回执的问题。d52cbed 的 test34 通过 12 项。重启、设置重启与领导角色再次崩溃的三个真进程测试额外运行 8 轮，restarts1 共 24 例通过。验证旧进程和流均退出，新主机重建会话且没有再开一次性请求的窗口。
- qa-desktop1 为重建测试目标之前的隔离快照。404.27 秒，1374 项通过、96 项失败、1 项 Unix resource 模块用例在 Windows 不适用，另有 187 个子测试通过。86 项缺失 llm_probe / agent_probe，已补编。旧版插件、渲染二进制与源断言合计 9 项在 qa-plugin-render-repro 重编后所在的 46 项全部通过。聊天音频方向请求在 ai-native-gil3 冻结程序通过，仍待统一全测。各次复测数据有交集，不累加为套件总数。
- target35 主机单元测试 28 项通过，包含多屏工作区域的负坐标、跨界、缩放及移出屏幕回退。Linux、macOS 桌面验证仍需对应设备。

## 17:27 UTC

- Windows 统一目标目录补编 chat-services 的 llm_probe、pet-agent 的 agent_probe、pet-plugin-host 的 plugin_test_host，重新生成原生工作程序和两个工作区发布程序。qa-desktop2 的 pytest 385.06 秒，1460 项和 213 子测试通过，1 项跳过。启用真实聊天、音频、GPU 和轮盘测试程序。unittest discover -s tests 两个隔离目录分别用时 63.121、68.527 秒，均发现 413 项，412 通过。两套都只有 tests/test_filesystem_mcp_server.py 的 Unix resource 内存上限测试在 Windows 不适用。ruff check . 使用仓库 ruff.toml 通过。
- qa-select1 在旧字段删除的通知路径有 1 项失败、132 项通过。c007872 验证字段列表不会包含未提交的模型模式，完整对象仍按原语义断言。qa-select2 133 项全通过。新建的真实多进程测试验证无效模型、缺少模型资源、重复角色、坏二进制、重试、原实例继续响应和配置回滚。target38、target39 各通过 31 项主机单元测试。
- 旧冻结主机在双宠退出时有 1/5 的复现率出现 configuration busy。d9a3868 后 58 项原生控制测试通过，活跃和关停时持锁两个场景再跑 5 轮全部通过。frozendesktop6 在独立安装目录连续八次开双宠、原生聊天和轮盘，16 次设置开关，均无配置忙错误，进程树与动态库检查通过。Qt 仅在设置进程确认载入。05 原包的单独测试与更换主机的 06 不能混同。
- frozenrecovery2 用系统 PATH 启动三个独立测试会话，每次进行首次宿主强杀、唯一主桌宠恢复、冷却期重复强杀、再次手动启动和原生托盘正常关闭。总计观察 9 棵三进程树，宿主和两个可见 Pixel 窗口未加载 Python/Qt，已核对渲染器父 PID、可重启角色、子进程及队列和会话记录清理。无 --stdio，未向非测试窗口发出输入。

## 17:51 UTC 差异修复

- c6c7110 的 16 项进程测试通过，包含 45 秒未登记的真实进程、有限重试及再次打开设置。watchdog1 主机 32、配置 41、平台 8 项 Rust 测试通过。
- 2092f7e 后主机 33、资源 24、平台 9 项通过，qa-collection1 的 32 项设置和父进程测试通过。tools/smoke_native_tray.py 在 Windows Explorer 删除隔离进程图标，TaskbarCreated 与无事件周期重建分别耗时小于 1 ms 与 4969 ms。测试结束独立进程退出。侧载 pyd7 构建包含新版 MCP。
- qa-bus1 共 52 项及 14 个子测试通过，1 项发现显式删除旧版 fallback 服装后重新扫描被拒绝。2195704 修复，test43 中 34 项通过，含旧服装删除与多宠部分不可用时保留旧代两种语义。
- 后端 workspace-check2 锁定依赖、离线、全工作区全目标检查成功，时长 2m22s。chatfocus1 的 52 项通过，1 项失败，测试向导选择了隔离目录中不存在的 kasumi/default。ackprobe1 确认拒绝原因是模型不可用。保留真实选择检查并为测试添加模拟安装和最终角色确认。

qa-bus2 隔离复跑通过 106 项及 14 个子测试。覆盖设置 ACK 迟到或丢失、启动挂起、失效角色、关闭或隐藏时收到新焦点、旧序号确认、主机关闭、原生 CLI、角色映射和 IPC 路由。

## 18:11 UTC 补充

- workspacetest2 在 Windows GNU 工具链下使用后端工作区 --locked --offline --workspace --all-targets，586 passed，0 failed，3 ignored。三项分别为 SMAA 边缘、DirectComposition 窗口重配和内存 DC 基准，不将其记入本轮通过。
- 真实回执小组 txn1 中已销毁测试窗口被 fixture 再次 deleteLater 引起 1 失败。清理前检查 isValid，txn2（test_settings_transactions 和 test_settings_model_list_responsiveness）14 项通过，4.46 s。事务组由运行中的 Rust 主机和注册为设置的测试子进程交换回执，测试端可延迟回执，验证事件循环和被关闭的 Qt 对象。没有向第三方模型发送请求。

## 2026-12-31 UTC 托盘修复与收尾

在独立安装目录 08，原生鼠标和 SendMessageTimeoutW 都无法唤出窗口，PostMessageW 可以。8780665 由窗口过程识别传统及带图标 ID 的回调，投递给托盘线程，避免在 Explorer 的同步调用内进入菜单。回归单测还验证其他图标和鼠标移动不触发动作。

第二次复现见 popup1.log。展开菜单后删除测试图标并切换语言，TrackPopupMenu 的嵌套消息循环消费了命令，关闭后图标未按配置更新恢复。d37ff95 在菜单结束时处理有界队列，转交快捷键和退出请求。popup3（Debug）和 popup4（Release）都验证图标恢复、菜单中更新配置、单独快捷键及展开时退出。快捷键只向自己的 HWND 投递 WM_HOTKEY。真实鼠标仅在图标仍属于测试进程且位置一致时发送。

- tray49full1 在测试图标移动后主动中止。tray49full2 发现枚举窗口与读取类名间菜单已销毁。b179d59 只处理该处 ERROR_INVALID_WINDOW_HANDLE，其他错误仍失败。tray49full3 全部通过。
- 安装目录 10 的隔离副本，tray10installed.log 通过 Explorer 真鼠标、同步发送和异步投递三种路径。每次确认右键可见原生 #32768 菜单、左键真实 Qt 窗口、最小化后恢复原 PID、再关闭并核对映射。主机 36732 和两只 Pixel 128820、109700 无 Python 或 Qt。设置 71700、34084、81460 关闭后均退出。主机结束时回收 5 个子进程。
- popup10installed.log 同一发行主程序配合独立测试角色，TaskbarCreated 通知后首轮检查即恢复，定时兜底 4922 ms。菜单中切语言、快捷键、展开时退出通过。ai-smoke-desktop10.log 另测双宠、聊天、轮盘及两次真实设置。包内主程序 SHA-256 为 `81288e6f18a7fcb31f15faa66469b73cce6b99f7a8a4c8f4a4d82b7734633dba`，与实际验收副本一致。
- closing-platform 的 bandori-host 33、pet-config 41、pet-platform 10 项通过。Windows 和 Linux 目标的收尾组件 Clippy 拒绝所有警告，双工作区 fmt 和全仓 Ruff 通过。wl-windows1 的 22 项包含 3 个合成 Hyprland 探针测试。首次授权回归错误地从公开接口读取受保护字段，被拒绝。改为核对持久值并断言公开读写被拒后 closing-txn2 共 16 项通过。
- 早期 qa-desktop2 通过 1460 项与 213 子测试，跳过 Unix 专用 resource 测试 1 项。qa-units6 运行 413 项，含同一平台跳过 1 项。随后 qa-desktop-sidecar3 有 1531 项及 213 子测试通过，1 项误用了旧 Release 插件探针。e126279 修正后该项和 32 项 Release 隔离回归通过。另一次扩大插件测试为 136/137，8a436d7 修正混合目录期望后 WASM 两构建各通过 9 项。最终冻结版本专项结果见 [BUILD.md](BUILD.md)。没有重跑最终代码的所有测试组合。

复测时使用独立测试目录。第二个命令还需要构建 runtime_peer 示例。有 --explorer 的测试会操作自己图标处的鼠标，需本地已解锁且空闲的 Windows 桌面。

```powershell
venv/Scripts/python tools/smoke_native_tray_clicks.py --program <冻结目录>/BandoriPet.exe --explorer
venv/Scripts/python tools/smoke_native_tray.py --program <冻结目录>/BandoriPet.exe
```
