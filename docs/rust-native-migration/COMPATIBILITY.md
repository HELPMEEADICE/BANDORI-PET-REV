# 兼容性和边界

- 源码与冻结版均从 BandoriPet 启动，保留 main.py 和原生工具的薄命令行适配。开发环境可通过 BANDORI_PYTHON 指定按需解释器，冻结版携带独立组件。
- 保留 settings_window 页面、Qt 主题和多语言、首启向导、角色和服装选择、预览、插件管理、导入导出。设置进程使用带请求编号的私管道，超时不会自动重放写操作。离线页面保存保留本地绑定。
- pet-config 处理配置兼容、事务和角色投影。SQLite 继续使用 pet-db，保留历史数据和附件路径检查。没有对用户存档执行升级测试。
- 保留 Live2D、VRM、Pixel、Revue 与模型目录格式。Windows 桌面用隔离模型测试，实际资源和硬件范围见 [RENDERER.md](RENDERER.md)。
- 既有 SDK、清单、插件管理和声明式授权继续使用。拒绝插件写入受保护配置、访问内部消息主题或自行声明读取密钥的权限。Python 原生插件并非操作系统级沙箱。
- 既有实时通道不经过设置 JSON 管道。外部平台和模型验证使用回环及固定数据。无生产凭据、真实付费调用或外部发布。详见 [AI.md](AI.md)、[SERVICES.md](SERVICES.md) 和 [PLUGINS.md](PLUGINS.md)。
