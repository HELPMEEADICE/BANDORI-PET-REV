# 插件宿主迁移

初始提交 `1dbf09b23d4ced1502d171143f753d685331dce5`，主分支初始工作树干净。测试只使用独立临时目录、仓库示例、固定输入和本地进程。插件 API 1.0、Protocol v1 和原有状态文件格式保持兼容。

## 清单

|原模块及调用方|功能与下游|原状态、资源及生命周期|常驻、Qt、Python|目标与进度|测试与删除条件|
|---|---|---|---|---|---|
|main.py → plugin_system/supervisor.py|注册核心服务、启动已启用的插件，异步检查更新|Qt 主线程独占 RPC、会话、回调、计时器及进程表，退出时回收|常驻，Qt 和 Python|[x] pet-plugin-host|验证关停、超时、状态文件、服务链后移除运行入口|
|supervisor.py → worker_process.py|托管进程、授权及停机|每一代 QProcess 拥有启动时限，退出撤销授权|按插件，Qt 和 Python|[x] pet-plugin-host|崩溃、重载、重复退出和电路熔断|
|main_services.py、native_pet_services.py、native_chat_gateway.py|按权限调用配置、窗口、宠物及聊天|Python Controller、子进程私有通道|常驻，Qt 和 Python|[x] pet-plugin-host + Rust 主机|服务覆写权限、敏感键、请求边界、组件重连|
|settings_process.py → bridge.py / protocol.py|设置管理、原生插件和组件注册|组件持有本地连接与订阅，关闭撤销|按需，Qt 和 Python|[x] 保留客户端，Rust 监听本地通道|真实 QLocalSocket 及 Qt 管理页|
|installer.py、scanner.py、signing.py、paths.py|目录、压缩包、签名、更新、安装、卸载、回滚、授权|预览令牌与临时目录由安装方持有，plugins.json 采用跨进程锁和原子替换|按需，Python|[~] pet-plugin-package + pet-plugin-host|临时安装目录、篡改拒绝、更新后授权隔离、数据保留。离线设置和开发 API 保留|
|supervisor.py → registry.py / redaction.py|事件、服务链、组件贡献、敏感字段、鉴权|宿主持有每个会话的回调快照|常驻，Python|[x] pet-plugin-core + pet-plugin-host|同名服务、取消、旧授权、敏感键、断开|
|plugin_worker.py → worker_runtime.py / sdk.py|托管 Python 与 LuaJIT|每插件一个进程、仅本地 RPC|按需，Qt 和 Python|[x] Python 继续托管，Lua 改用独立 Rust Worker|SDK 兼容、脚本和内存指令上限|
|native.py|原生 Python 扩展入口和日志|设置 QWidget 工厂、启动日志和异常恢复|仅启用时，Qt 和 Python|[~] 设置页保持原入口，其余由独立兼容进程承载|异常恢复、原生扩展启动和关闭。Rust 进程内不嵌入解释器|
|bandori-wasm-worker|Wasmi、内存与燃料限制、嵌套 RPC|每个 WASM 插件独立进程|按需，无 Qt 或 Python|[x] 与 Lua 复用 pet-plugin-rpc worker 传输|原有 ABI 测试和实际进程回收|

## 改造前基线

Windows x86_64 GNU、CPython 3.11.3、Release PyO3 扩展，在隔离的初始提交副本运行 `venv/Scripts/python .runtime/migration/base/docs/benchmarks/plugins.py pyo3`。下表为该工具的中位数，单位微秒。回调路由只测订阅表查询，不包含 RPC 或执行插件代码。

|授权|清单|10/100/1000 个订阅|10/100/1000 个目录发现|签名验证|暂存|暂存加安装|
|---:|---:|---|---|---:|---:|---:|
|0.169|12.046|0.808 / 4.445 / 43.270|3406.6 / 16267.2 / 163753.9|63.392|3125.5|10136.1|

原脚本扫描 10/100/1000 个示例目录分别为 12741.6 / 145220.6 / 1386180.5 微秒，整次 Python 进程峰值工作集 46,866,432 字节。没有将进程内扫描与跨进程全链路时延直接对比。

## 设计边界

插件连接保留独立的用户本地套接字或命名管道和 4 字节大端帧头。桌宠共享内存不承载凭据、工具入参或插件配置。组件与每个受管 Worker 使用不同的随机凭据，授权从认证会话获取。主进程委托回调只接收已检查权限的服务。插件不得取得主程序 Runtime API 密钥。


## 集成记录

- [x] `7f6b065` 交付 Rust 插件宿主、LuaJIT Worker 和复用的 WASM/RPC 通道。在隔离目录运行 Python、Lua、WASM 的实际安装、授权、聊天拦截、工具注册、回滚和退出。
- [x] `311d4f9` 移除 `plugin_system/supervisor.py`、`worker_process.py`、`main_services.py` 及 Python 内 Lua 执行器。Windows 进程树由作业对象持有，Unix Worker 使用独立进程组。主动停机并行发送回收通知，单个 Worker 1.2 秒宽限，整体等待最多 2 秒，再关闭剩余连接。
- [x] 之前故障去重把两秒内连续发生的独立崩溃合并。改为新进程第一次故障始终计入，保留同一进程报告和退出的去重。实际强制终止三次后 `plugins.json` 持久化 `circuit_breaker`，重新加载未产生额外子进程。
- [x] 实际 `app.started` 触发两次持久化写入时，事件已到达，第二次原子替换偶发 Win32 errno 5。30 次并发读取与写入回归中修复前失败 6 次。在不破坏原文件的前提下对同一临时文件进行有界重试，再运行 30 次通过 30 次。持续锁定仍返回带 errno 的写入失败，原文件完整。
- [x] Windows x64 GNU 的 Rust 5 个 crate 共 40 项测试与严格 Clippy 通过。隔离 Release 测试驱动、Worker、PyO3 扩展配合 Qt，八个插件测试文件 118 项通过。解释器退出时 Qt UI 测试出现 29 个对象的 GC 警告，单独运行未使用宿主的原 UI 测试亦可复现，退出前显式收集没有遗留对象，退出阶段显示 PySide6.QtCore.Property。
- [~] 兼容 `main`、`pet`、`chat`、`radial` 原生扩展的独立进程和主程序桥接。新增的主控方法、模型和 IPC 视图、托盘动作代理、退出确认和多组件启动日志回归已运行。Rust 控制进程内部对象无法由 Python 猴子补丁直接替换。
- [x] 约 15:13 UTC 启动并通过 1805 秒真实进程稳定性测试，使用复制的 Release 驱动、Lua 和 WASM Worker 及临时目录，日志存放在 `.runtime/migration/plugin-soak.log`。Python 仅是树外测量器，采样包含系统控制台宿主。
- [ ] 未进行真实插件市场下载、生产更新、对外发布或其他平台实机验证。

## 接口边界

设置进程使用 `PluginComponentBridge("settings")`，沿用 `component.plugins.*` 版本 1 管理协议。Rust 持有预览实体，客户端只提交预览凭据和明确选择。受管插件只持有本代身份，更新、回滚和权限变化前先撤销其业务调用，只留日志、私有存储和清理接口。普通组件无法调用管理操作。Python 源码的安装检查按需使用独立 `--inspect-python`，只调用语法分析和现有 Rust 规则检查，绝不执行待安装插件。

Rust 聊天进程通过独立父子管道获取经授权的工具与页面快照。接收与返回都检查子进程令牌、注册代和用户档案。命中插件命令后不会把命令正文继续作为普通模型请求发送。模型、配置、托盘与窗口等主服务始终由 Rust 主线程或其专用服务履行。

## 后续验证

- [x] `190cee8` 通过主机和会话两端的权限校验，设置预览随发起连接失效，后台更新在关闭后不再通知或继续检查。托盘和轮盘共用 16 个动作槽，聊天有单独的 16 个并发请求槽。主机检查工具注册代，普通设置页关闭不再撤销有效工具。对单向通知卡死的受管插件，按批探测后最多等 10 秒再关闭，空闲时没有常驻轮询。
- [x] `c2e377a` Qt 设置管理页提交异步请求，处理重复回执、超时、取消、连接替换及关闭。真实 Qt 离屏测试用中文临时目录安装 Lua，拒绝超出声明的授权，操作动态控件，变更授权后重启，启停及卸载后验证数据保留。插件八个测试模块共 127 项通过，耗时 59.19 秒。
- [x] `6abe7cf` 旧 Python Gateway 中插件相关测试的 5 组场景已在 `tests/test_native_chat_plugins.py` 通过 17 项真进程测试。Rust 主机单测独立覆盖用户身份切换、进程代、注册代和请求关联。回调异常不挟带插件错误原文，动作钩子不能改写已验证的目标插件、角色或控件标识。
- [x] `a1ed146` 在真实 Windows 菜单打开后强制结束主进程，原先残留 `radial-*.shm`。新增私有随机路径专用 `Queue::create_temporary` 后相同测试进程和映射均回收。旧共享名称仍按原有方式创建。独占创建、附加读者、进程跳过析构和锁冲突重试均通过。
- [~] 接管 Rust 轮盘生命周期，正在迁移 `tests/test_native_radial.py` 和 `tools/benchmarks/radial_benchmark.py`。待原 Python 调用方改完后清理 `bandori_core/native_radial.py`。

同一台机器、相同 Python 和同一份 `docs/benchmarks/plugins.py pyo3`、新 Release 扩展的后测结果如下。单位微秒，脚本为进程内 API 基准，运行中存在其他编译或桌面工作负载，单次中位数的变化不能直接归因于重构。

|授权|清单|10/100/1000 个订阅|10/100/1000 个目录发现|签名验证|暂存|暂存加安装|
|---:|---:|---|---|---:|---:|---:|
|0.167|12.130|0.841 / 4.432 / 44.620|4039.3 / 12474.9 / 115099.7|69.788|3140.5|9959.0|

扫描 10/100/1000 个示例目录为 12880.7 / 129053.1 / 1248367.4 微秒，Python 基准进程峰值工作集 45,932,544 字节。10 个目录发现、签名验证和少数亚毫秒操作相对第一次有波动。

### 独立插件进程稳定性

在隔离副本运行 `python -u tools/benchmarks/plugin_host_soak.py --seconds 1805`。第一轮使用 `311d4f9` 的 Release 插件测试驱动、LuaJIT 和 WASM Worker，有两个 Windows 控制台宿主。每分钟及结束时检查进程树、已加载模块、注册代和进程 ID。基准程序在树外，通过独立管道发入固定文本，验证两个拦截器的有序拼接结果和 WASM 存储计数。测量包含测试驱动往返、插件注册表、回调、编解码开销。该数据只覆盖插件子系统。

|持续时间|采样数|消息 / 写入|往返 P50 / P95 / P99 毫秒|进程树 RSS 首末字节|进程树 RSS 范围|线程|句柄|单核等效 CPU|
|---:|---:|---|---|---|---|---|---|---:|
|1805.452 秒|32|1803 / 181|0.553 / 1.936 / 2.638|44,650,496 → 44,630,016|44,519,424–44,740,608|12–22|415–416|0.059%|

进程树处理器时间从 0.046875 秒至 1.109375 秒。0 条丢失或重复，注册代、Worker PID 和连接数稳定，未发现 Python 或 Qt 动态库。测试驱动正常退出并核实后代全部停止。后续修复加入后，使用另一个日志 `.runtime/migration/plugin-soak-recheck.log` 开展相同条件复测。
