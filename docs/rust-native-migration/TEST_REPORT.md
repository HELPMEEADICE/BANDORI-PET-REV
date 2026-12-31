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
