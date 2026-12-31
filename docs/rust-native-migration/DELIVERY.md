# BANDORI-PET 3.3.0 Windows x64 本地交付

按最新要求，完成 Windows 托盘追加回归后收尾。交付范围为本地构建、原生化代码和已记录的验证，未做生产发布。**原始跨平台全量验收仍有缺项**，详见[未验证范围](REMAINING_WORK.md)。

## 打开和安装

本机构建产物位于 `BUILD/BandoriPet-3.3.0-win-x86_64/`，不进入 Git。解压 ZIP 后启动根目录 `BandoriPet.exe`。首次无模型时会打开原 Qt 向导。左键托盘打开或恢复设置，右键显示原生菜单。可用 `--settings` 直接进入设置，`--safe-mode` 禁用插件。安装程序和 MSI 是两种独立分发方式。未运行系统安装或修改用户启动项。

| 文件名 | 字节 |
|---|---:|
| BandoriPet-3.3.0-win-x86_64.zip | 142874091 |
| BandoriPet-3.3.0-win-x86_64-setup.exe | 92815395 |
| BandoriPet-3.3.0-win-x86_64.msi | 142237696 |

同目录 `SHA256SUMS-windows-x86_64.txt` 已回读并核对。ZIP 内主程序与托盘实测副本完全相同，MSI 的 1452 个文件与冻结目录逐一吻合。[详细校验值和打包步骤](BUILD.md)

## 进程与数据

```text
BandoriPet.exe (Rust)
├── 配置、进程管理、IPC、系统托盘、快捷键
├── bandori-pet-native.exe × 角色
├── chat_process.exe 和 bandori-radial.exe
├── Rust AI、服务、音频、数据库、定时器
├── Rust 插件宿主 → WASM、Lua、按需 Python Worker
└── 按需 settings_process.exe → Python + Qt 设置、向导和预览
```

| 范围 | 迁移前 | 本地交付版 |
|---|---|---|
| 入口与生命周期 | main.py、Qt 常驻、Python 进程表 | bandori-host 拥有事件循环、角色代际和回收。main.py 仅转交 |
| 通信与配置 | Python 主进程消费事件并写入 | Rust Router 管理二进制通道，设置使用 v1 私有请求、按键比较与异步回执 |
| 对话、语音、提醒 | Python 编排和原生能力混用 | pet-agent、chat-services、pet-speech 与 pet-services 共享原生能力 |
| 插件 | Python 监督、分发和服务 | pet-plugin-host 负责授权、分发和监督，按需创建对应语言进程 |
| 设置 | 主控依赖 Qt | 独立 Qt 子进程，保留原页面、样式、语言、插件管理和预览 |

新增 crate 为 bandori-host、pet-platform、pet-services、pet-plugin-host、bandori-lua-worker、pet-agent、pet-agent-cli、pet-speech。复用 pet-memory，扩展了 pet-config、pet-process、pet-ipc、pet-db、pet-llm、pet-mcp、pet-screen、pet-update、渲染、聊天、轮盘和 Worker 等组件。两工作区保持独立锁文件，发布 ABI 独立构建。

已移除 Python 主控、main_events、main_ipc、owned_processes、settings_owner、native_pet_services、旧 Qt 像素窗口、llm_manager、旧语音和服务编排、插件监督与旧托盘工具。保留设置和离线编辑、兼容 CLI、Python 插件 SDK 与 Worker、开发及测试工具。原生 Python 插件仍有用户级 OS 权限。逐项去留见[迁移矩阵](MIGRATION_MATRIX.md)，启动与数据见[架构](../ARCHITECTURE.md)、[协议](RUNTIME_API.md)和[兼容说明](COMPATIBILITY.md)。

## 验证结果

1. Windows 托盘在安装目录 08 复现 Explorer 同步回调丢失。8780665 统一处理回调，d37ff95 修复菜单展开时丢失更新和热键。安装版 10 的真实左右点击、同步与排队回调、恢复原设置窗口、三次设置关闭、图标重建、菜单展开时切换语言、向测试窗口发送热键消息和退出均通过。
2. 安装版实测主机 92384，双宠 103240、103260，聊天 54388，轮盘 10704。加载映射未见 Python 或 Qt，按需设置 116064、57988 均退出。另一次托盘专项结束回收两只宠物和三个设置进程。10 项原生程序和资产 DLL 的导入表及选定依赖图未见解释器或 Qt。
3. Windows GNU 的 Debug、Release 均已编译，双工作区格式与分阶段检查通过。后端工作区阶段测试 586 项通过、3 项 ignored。收尾主机、配置、平台 84 项通过。聊天 224 项通过，另有 5 项真实窗口测试通过。最终发行绑定专项 Python 467 项、进程专项 26 项通过。全量测试曾有探针路径不一致，修复后的复测范围和未跑项目见[测试报告](TEST_REPORT.md)。
4. 中间 Release 长稳 1850 秒，184 个样本，两个角色与主机 PID 保持，接收 21567 帧，可靠和瞬时丢失均为 0，末尾故障恢复及窗口操作后回收 10 个子进程。没有对最终包重复该长稳。

## 性能

中间 Release 同条件配对，启动各 5 次，双宠稳定段约 60 秒。这些数字不代表严格冷启动或最终包的重复结果。

| 指标 | Python 主控 | Rust 主控 |
|---|---:|---:|
| 首个可见窗口中位 ms | 478.636 | 62.923 |
| 首个有效位置中位 ms | 1000 | 577.581 |
| 主机 RSS 字节 | 79278080 | 16171008 |
| 双宠整树 RSS 字节 | 352845824 | 294895616 |
| 双宠整树线程 | 41 | 44 |
| 双宠整树单核 CPU | 5.9380% | 7.2413% |

可见窗口指标可能早于第一帧实际绘制。总 CPU、线程数和部分服务 P99 回退，未完成独立归因。详见[测量条件](PERFORMANCE.md)、[渲染](RENDERER.md)和[服务](SERVICES.md)。

## 构建和变更

在准备好仓库子模块和构建依赖后，按 [BUILD.md](BUILD.md) 构建两个 Cargo 工作区与按需绑定。Windows 可使用 `python setup.py build_msi build_inno`，再运行 `python installer/package_release.py windows --target windows --arch x86_64`。源码 Release 主程序位于 `native/pet_backend/target/release/BandoriPet.exe`。

基线 1dbf09b，冻结验证提交 0c29701。变更涉及 Rust、Python、测试、工具、CI、打包及说明文档。所有提交仅在本地，旧版 BUILD 产物和用户文件保留。执行 `git diff --stat 1dbf09b HEAD` 可复核最终范围。
