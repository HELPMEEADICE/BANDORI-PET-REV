# 进度

2026-12-31，初始 main 与 origin/main 一致，HEAD 1dbf09b23d4ced1502d171143f753d685331dce5，git status --short 无变化。Neocari e581889a。未修改用户配置、数据库、模型和既有四个未跟踪扩展。

阶段 0 已建立隔离副本 .runtime/migration/base，11 个 Release 扩展构建与导入通过。主机开始接管 Router 和进程。并行开发 pet-agent、pet-services 及 pet-plugin-host。下一步先跑主机真实像素模型，验证退出与零 Python，再接入交互和设置。风险为旧 IPC 接收顺序、插件权限、Qt 私有管道与跨平台打包。

## 主机首次真实桌面验证

已建立 bandori-host、pet-platform，接通 pet-ipc 四环、按需设置、原生聊天和轮盘、配置事务、双宠及崩溃退避。Windows Debug 主机配合原有 Release 桌宠，tools/smoke_native_host.py 验证成功。14:40 UTC 启动 .runtime/migration/soak1.exe 1830 秒双宠测试，证据 .runtime/migration/soak1.log。该构建不含后续服务、托盘和插件。正在接线后台服务与平台。待调查拒绝计数和关停行为，复测完整 Release。

## 主从反转和第一轮集成

05dcf45 提交可共享的目录、作业对象及会话路径。333a8e1 提交 Rust 主机、API、平台及工作区锁。cf53de6 用 execv 兼容层取代原 Qt 主程序。并行开发的 pet-services、pet-agent、pet-speech、pet-plugin-host 已接入。原生聊天工具的回环差分见 AI.md，插件见 PLUGINS.md。

Windows 主机 Debug 和 Release 均构建，full3.log、full4.log 整流程通过。首次 soak1.exe 在约 735 秒触发进程集合断言，旧采样器缺少触发样本，不能据此判断是主动打开窗口、崩溃、重启或系统枚举偏差。第二轮 14:55:38 UTC 启动的 soak2.exe 使用真实主机、两个 Release 桌宠，加入受管进程、系统进程、PID 存活和事件回放比对。15:14 仍在运行。完整版本还要再测。Windows 环境已安装 x86_64-unknown-linux-gnu 和 aarch64-apple-darwin Rust 标准库，pet-platform 两者均通过 cargo check。

当前工作为 settings 私有管道的超时回执、使用统计迁至 Services、旧运行时清理和测试迁移。pytest 9.1.1 和 Ruff 0.17.3 通过 uv 安装于 .runtime/migration/qa-deps，隔离副本 .runtime/migration/qa-initial 首轮全量测试进行中。命令使用 venv/Scripts/python。重建的开发扩展放 .runtime/extensions/bandori_core，工作树原四份 pyd 不覆盖。

## 15:26 UTC

第二次稳定性测试完成，详见 TEST_REPORT、PERFORMANCE。已修复基于 venv 转发进程而非实际持锁进程的错误测试前提（ipcfix3）。当前正在处理实际 Qt Apply 额外重启和延迟保存值，后续交叉构建、清理旧路由、LLM、服务、测试迁移、全量 Release 实测及对照仍必需。主机已启用异步有界诊断写出、配置订阅与私有设置管道。入口 cf53de6。

## 15:42 UTC

后续版本按用户指示在 main 本地分批提交，不推送。727c7ec 修复冻结向导在宿主 EOF 时触发二次退出异常。4cc2cc6 引入独立原生测试端点及主机真进程测试。3b69c33 接入可取消的 update.check，冻结设置使用同一服务。39c2e43 迁移并验证退出策略。当前处理配置校验、只对用户确认的更新允许脱离设置作业对象、临时队列崩溃清理、残留 Qt 业务测试。下一步切换全部运行时测试并据此清理旧模块，完整重编和复测。
## 16:11 UTC

e34ead7 已接入屏幕回执与服装识别的实例检查，旧进程晚到消息不会替代新角色。6b3dd0c 收紧文件抓取与退出命令权限。已提交 3b79719 安装更新、d4c76d5 聊天与工具、b5f5262 轮盘、64007cb 原生服务回环验证。Windows Release 第一次复测 soak3 的最后样本约 40 秒，随后诊断管道失效，未获取子程序退出码，不计为通过。16:07:11 UTC 起运行新构建 soak4，程序和桌宠文件独立复制，1850 秒目标。当前正在删除旧 Qt 窗口所有者，接续设置传输与 IPC 兼容测试、剩余服务及性能复核。

## 16:41 UTC

Windows Release 双宠 soak4 达 1850 秒，184 个样本身份稳定。退出回收全部十个测试期间启动的子进程。性能、拒收计数和实验边界见 PERFORMANCE、TEST_REPORT。Windows 已用独立开发扩展目录编译并验证 11 个绑定，cf81c7f 保留原有扩展文件。dbc40d4、782e767、ef4da31、f20d79f 移除了旧 Qt 桌宠与聊天主控、Python TTS、AI 主业务。仍需清理旧 IPC 和设置所有者。

Linux GNU x86_64、macOS arm64 的宿主中间版本已通过包含测试和示例目标的交叉检查，尚无两平台实机证据。当前继续原生配置事务、屏幕回执和路由测试，随后全套复测、开机启动与重启、发布包和性能对照。

## 17:04 UTC

- 6cd6617 将可靠队列等待移出主事件循环，并在启动失败时释放子进程资源。1d6ccfd 撤销已离开会话或已切换用户的迷你窗口回复。88aa8f7 清理旧 Qt 主进程所有者、IPC 转发与不再调用的绑定。
- d52cbed 分离 Windows 继承句柄、顺序发送重启回执与 EOF，恢复时保留安装路径、数据目录、角色编号及安全模式。e0d65b2、0ef922d 处理四种平台的显示坐标，按桌宠逻辑中心定位聊天工作区。主机 28 项测试通过。
- 首次全量隔离 pytest 1374 通过，96 失败。86 个缺少测试探针，其余 10 项涉及旧二进制和过时断言。已补编探针，其余项目在单独构建上通过。正在重建两个工作区 Release，随后重新隔离全测。当前继续处理配置的字段权限、模型切换失败和基准。

## 17:27 UTC

- 6a854e9 分离服务写权限与配置比较条件，受保护字段和未知字段只公开名称。30294f1 新模型先创建进程、取得路由，再退出旧组。失败时按字段比较并回滚原始值。c007872 增加外部保存删除旧字段的回归。d9a3868 对配置锁竞争延迟重试最新的各角色、各窗口模式位置，在退出前排空。
- Windows 重新编译两个工作区启动程序，qa-desktop2 通过 1460 项及 213 个子测试，1 项 Unix-only。该快照早于模型回滚和位置修复。另跑 qa-select2 通过 133 项，qa-positions1 通过 58 项，两个位置争用用例另测五轮。unittest 两轮均 412 通过、同一 Unix-only 跳过，Ruff 工程规则通过。
- 安装副本 06 是冻结版本 05 加 d9a3868 Rust 主机，frozendesktop6 连续八轮通过。92194d1 真进程无诊断通道恢复探针三轮通过。准备重建最终发布包并重新全测。
- 17:25 UTC 起，配对基准 paired1（新版渲染器）、paired2（原版本渲染器）均在旧宿主下超时。独立图形探针也遇到 Windows D3D12 创建设备等待，暂停并行图形验证，未将失败轮次计为样本。正在排查图形就绪与子进程终止、全工作区检查和旧入口审计。后续运行 tools/benchmarks/owner_benchmark.py、正式 IPC 与业务基准，更新矩阵并做完整发布复核。

## 17:51 UTC

- c6c7110、2092f7e、4008f3c、696e2e0、2195704 依次提交启动期限、托盘恢复和角色映射复用、Qt GL 删除、无调用方发布器清理及显式模型重扫兼容。保留设置、预览和插件 SDK。配对性能数据及测试失败经过已归档。
- 当前处理聊天关闭时紧接快捷键的竞态，编译产物 host44，正在跑 qa-bus2。下一步结合 winit 真窗口重开探针，复测有序退出，清理剩余旧适配器和重构设置事务，完成双工作区质量门禁与安装包重验。首轮配对显示总 CPU 与线程数回退，需要重复测量。
