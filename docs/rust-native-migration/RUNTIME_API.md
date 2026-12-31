# Rust 运行时接口 v1

主机从拥有者继承匿名管道。仅显式 --stdio 时外部控制器可用。Qt 子进程通过自己独有的 stdin 和 stdout，使用 RUNTIME 加一个制表符作为前缀。两者按 UTF-8 JSON 行传输。命令行和普通日志不携带请求正文，插件走独立 RPC，不授予 RuntimeClient。未启用此控制器的正常桌面启动不读取 stdin。

## 消息

```json
{"version":1,"id":11,"method":"config.get","params":{"key":"fps"}}
{"version":1,"id":11,"result":{"value":120,"revision":1}}
{"version":1,"id":12,"error":{"code":"conflict"}}
{"version":1,"event":"configuration.changed","data":{"revision":2,"changes":{"fps":60}}}
```

id 在每个连接内是无符号 64 位整数。请求可附加 expires_ms 表示 Unix 毫秒绝对截止时间。未提供的后台任务默认 30 秒，最大 120 秒。回应顺序由任务完成顺序决定。当前错误分类包括 malformed、version、timeout、forbidden、invalid_request、conflict、busy、unavailable、connection_failed、update_unavailable 和 database。超时后取消尚未返回的请求，晚到结果由连接代数和任务编号拒绝。主线程不等待网络。Qt worker_call 只能在工作线程使用。

| 调用 | 主要参数与效果 |
| --- | --- |
| runtime.status / runtime.shutdown / runtime.restart | 返回主机 PID、子进程、实例、位置、向导状态、活动菜单和配置版本。普通设置通道不能调用 shutdown |
| runtime.subscribe / runtime.cancel | topics 替换本连接的订阅，支持 configuration.changed、process.exited、pet.event、window.ready。取消以 params.id 定位本连接任务 |
| config.get / config.patch | key 或 changes，可传 revision、expected。版本或预期值不匹配时拒绝。受保护字段不可直接读取 |
| models.list / models.switch / character.list | 按角色列出可用装扮，使用 character 和可选 costume 定位，切换时以目录中存在的资源为准 |
| pet.reload / pet.control | 重扫再启动选定实例。控制器可发 position、status、motion、expression、visibility，主机覆盖 character、instance 和 command |
| chat.open / radial.open | 打开或聚焦，可指定 character。轮盘需要活动实例 |
| settings.open / settings.close / settings.command | 按需启动、复用或关闭。command 仅限所有者启动的设置进程私有管道 |
| llm.test_connection / llm.list_models | 向指定配置的服务发请求，仅在用户操作时调用。测试以回环服务代替外部提供方 |
| memory.context / database.usage | 按 character 读取记忆上下文，按 period 读取今天、week 或 all |
| audio.list_devices / scheduler.reload / screen.status | 获取麦克风、重载当前调度配置、查询屏幕服务状态 |
| plugin.status / platform.displays / diagnostics.ipc | 插件状态、显示器与鼠标、四队列计数 |
| update.version / update.check | 读取版本与架构。check 根据本机渠道查询发布元数据，下载和安装另需显式操作 |

## 可靠性和权限

- 业务事件进入容量 256 的主机队列。子进程写入队列最多 256 帧，同时限制总字节数约 4 MiB，单独预留退出消息容量，诊断输出 64 帧，后台最多并发 16 项。Qt 端最多 64 个在途请求，限制每帧 2 MiB。管道意外断开时清理该连接的请求，重新打开设置会新建受管通道、重订阅并查询状态。不会在断线后自动重复可能付费的请求。
- 设置保存和导入用 screen_settings_operation 标识，缓存最近 128 个操作回执。丢包时只通过 SCREEN_SETTINGS_QUERY 查询回执，不能重发测试命令。设置进程退出前读完管道尾部，随后同步控制环。旧代的迟到事件不可提交新改动。
- 不改变 [原 IPC](../rust-ipc.md) 的 BDIPC01! 四个环、BDLEVEL! 音频级别、口型、拖动和位置编码。共享环的发送者标识不能替代私有授权。配置含敏感字段时只广播失效字段名。高频实时数据在 Rust 内合并，常规 Qt 窗口只跟踪控制通道。
- 工作实现与具体字段见 native/pet_backend/crates/bandori-host/src/api.rs、settings.rs 和 bandori_core/runtime_client.py。

## 设置回执与诊断

- audio.test_speech 使用 text、character 和经白名单校验的 config。只在用户发起预览后打开设备，audio.started 事件与请求共用 id。离线设置通过 BandoriPet --test-speech 传相同的单个请求，配置在管道内传递。
- 共享队列上的闹钟、番茄钟和聊天偏好通知只触发重新读取磁盘，不能借此写入配置。alarms、pomodoros 等敏感值不进入订阅或广播。导入以字段名通知，过大的常规数据也通过已持久化字段失效通知传输。屏幕测试在保存成功后触发，界面按操作号、epoch 和 revision 处理迟到的进度。
- diagnostics.ipc 返回 rejected 总计和三个互斥子计数 rejected_retired、rejected_malformed、rejected_route，分别表示已退役实例、损坏内容和路由校验失败。拒绝时不记录消息正文。

## 重启的管道语义

runtime.restart 先回复发起者，随后关闭原会话。设置进程从同一专用管道依次读取回复和 EOF，避免共享关停帧抢先退出。替换进程重建独立 IPC 会话并重新读取持久化配置。保留 --root、--data-dir、--safe-mode、--debug、--no-tray，不继承 --stdio、--settings、--chat 或旧的标准句柄。正常启动的第 0 号桌宠持有主进程意外退出后的恢复命令。诊断模式关闭这一恢复路径，确保测试控制器结束时不会留下后台实例。

## 配置所有权与切换

- 配置 expected 用于原子值比较。客户端无法借此改写主动关怀的时间戳或跳过原因。嵌套凭据、含敏感参数的连接地址、配对数据及未分类字段不经公共增量发出。名称列表表示重新读取最新已提交状态，可能包含已删除的旧字段。
- 客户端选角切换先验证角色及服装，避免重复角色。工作进程创建失败时保留现有代，并按已写字段比较后再回复原值，保留独立编辑者的提交。配置导入保留可移植数据，不因本机未安装的模型撤销已确认的导入。
- 位置写入遇到临时文件锁时，Rust 主机按实例及像素/普通窗口合并，约 30 ms 后重新尝试，最长 2 秒。常规请求继续处理，退出时排空仍有效的位置。超过期限会记录失败，退出时失败会返回错误。

## 私有聊天管道上的窗口切换

聊天进程在 ready 中声明 focus_ack。已有进程的 focus 携带 character 和非零递增 seq，在绘制后回复 focused 并回显 seq。closing 含 exiting，以及本轮已绘制的最后一个 seq（可选）。主机仅为相同进程代保留最后一次未显示请求，丢弃过期或已确认的请求。伴侣模式隐藏时可重新聚焦原窗，退出时要等待旧进程回收和单实例文件锁释放。未声明能力的旧客户端沿用单向聚焦，不会因正常关闭而重新打开。RPC 不自动重放，离线时返回 UNAVAILABLE。

## 设置写入与伴侣管理

- Qt 页面在继承的专用管道提交 config.patch。changes 只带修改项，expected 比较持久化原值及此前排队写入的目标值，Rust 在同一次文件事务中校验。页面收到 revision 才继续。配置更新通知只用作失效提示。settings.values 限当前设置连接读取最多 32 个屏幕感知、提醒及接收端字段，不包含 API 密钥。导入重新读取和关系数据操作在设置工作线程完成。
- companion.issue_pairing 参数为 profile_key 和 port，结果含一次性 uri 与 expiresAt。companion.revoke 接收 device_id，结果为布尔值。只允许当前设置进程使用，诊断 --stdio 无权使用，插件和其他客户端不能代为请求。Rust 服务检查当前用户、端口及授权状态，提交时比较旧状态。同一时间仅允许一项配对操作。配对值不送入通知、日志或主进程状态。
- Qt 按单窗口将待完成的页面操作限制为 24 项，私有客户端上限 64 个请求。页面事务默认 5 秒超时，超时不自动重放写入或付费试听。关闭后丢弃延迟回执，已接受的离线写入由单线程存储队列结束。
