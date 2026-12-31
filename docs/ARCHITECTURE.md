# 运行时架构与所有权

源码版和安装版共用 Rust 入口 `BandoriPet`。旧开发命令 `python main.py` 通过 `os.execv` 移交控制权。设置与首次向导继续使用 Python、PySide6 和原有 Qt 页面。

## 进程与入口

| 组件 | 所有者 | 主要职责 |
| --- | --- | --- |
| BandoriPet | bandori-host | 数据目录锁、运行时状态、配置事务、路由、平台事件、服务和子进程回收 |
| 桌宠 | 每个实例独立的 bandori-pet-native | 窗口、Live2D、VRM、Pixel、物理、输入、透明合成、位置和动作 |
| 聊天、迷你窗口 | 主机启动 bandori-chat，发行名 chat_process | Slint 窗口、会话、语音、工具和流式事件 |
| 轮盘 | 主机启动 bandori-radial | 原生输入、菜单与选择回执 |
| 设置与向导 | 按需启动 settings_process | 独立 Qt 事件循环、表单、导入导出、预览和异步提交 |
| 插件 | pet-plugin-host | 发现、授权、服务分派、RPC、故障隔离及回收。按类型启动 bandori-lua-worker、bandori-wasm-worker 或 plugin_worker |

## 主进程生命周期

1. 主机解析安装、资源、数据路径与启动参数，独占数据目录中的锁文件，初始化日志、配置和独立 IPC 会话。
2. Rust 发现模型，管理平台托盘、快捷键、服务和各角色。需要首次引导或显式打开设置时启动 Qt。关闭设置不会结束正常桌宠。
3. 主机区分当前代、候选代和退役实例。切换和故障恢复使用独立身份，拒绝已退役实例的事件。启动有登记期限和有限重试，聊天使用聚焦序号避免关闭与立即重开的竞态。
4. 托盘、会话结束、信号和主机命令通向统一关停路径。停止接受新工作，取消任务并收回子进程。重启使用同一宿主程序和原有路径参数。

## 数据流与线程边界

- **IPC**　`pet-ipc` 负责共享内存、身份、可靠队列、瞬时合并和转发。Rust 订阅业务事件。高频位置和口型保留二进制通道。[接口与时序](rust-native-migration/RUNTIME_API.md)
- **设置**　`RuntimeClient` 通过子进程私管道发送版本化请求。页面保存携带原值，主机检查冲突后用 `pet-config` 写入并传播变更。敏感项不会通过公共配置接口公开。设置窗口在 Qt 线程接收回执，离线编辑通过本地绑定。详情图、预览和元数据随当前选择失效。
- **平台**　Windows 使用独立 HWND 线程，同步和排队的 Explorer 回调统一由窗口过程识别。右键菜单返回后排空待处理更新。Linux 使用 StatusNotifierItem 和桌面门户，macOS 保留 AppKit 主线程。[平台与渲染验证](rust-native-migration/RENDERER.md)
- **服务**　`pet-services` 负责本地 HTTP、WebSocket、外部消息、陪伴、提醒及会话管理。SQLite 的 SQL、迁移和事务由 `pet-db` 实现。音频、屏幕、更新和调度复用已有原生库。[服务记录](rust-native-migration/SERVICES.md)
- **对话**　`pet-agent`、`chat-services` 复用 `pet-llm`、`pet-memory`、`pet-mcp`、`pet-speech`，处理提示词、上下文、Chat Completions、Responses、语音和工具轮次。敏感能力按调用方复核。[AI 验证](rust-native-migration/AI.md)
- **插件**　`pet-plugin-host` 在服务调用和实际执行边界检查权限。宿主只允许指定配置和消息，保留插件 SDK 与按需 Python 兼容组件。[权限与限制](rust-native-migration/PLUGINS.md)

## 图形和构建

`pet-assets` 发现与校验模型，`pet-behavior` 和 `pet-input` 处理行为，`pet-live2d`、`pet-vrm`、`pet-pixel` 更新模型，`pet-render` 和 `pet-window` 负责呈现。模型更新与 GPU 提交解耦。隐藏窗口仍可截图，恢复显示后提交当前状态。VRM 更新仅重算受弹簧影响的子树，按实际材质建立管线。

两个 Cargo 工作区分别锁定 GUI 依赖，原生业务库通过路径依赖复用。PyO3 绑定在适配层。开发扩展可用 `python tools/build_extensions.py --debug --side-by-side` 构建。发行包独立构建所需组件，运行时不调用 Cargo。[构建方法](rust-native-migration/BUILD.md) · [迁移矩阵](rust-native-migration/MIGRATION_MATRIX.md) · [验收边界](rust-native-migration/REMAINING_WORK.md)
