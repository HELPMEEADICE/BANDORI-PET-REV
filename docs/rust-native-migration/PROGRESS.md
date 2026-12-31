# 进度

2026-12-31，初始 main 与 origin/main 一致，HEAD 1dbf09b23d4ced1502d171143f753d685331dce5，git status --short 无变化。Neocari e581889a。未修改用户配置、数据库、模型和既有四个未跟踪扩展。

阶段 0 已建立隔离副本 .runtime/migration/base，11 个 Release 扩展构建与导入通过。主机开始接管 Router 和进程。并行开发 pet-agent、pet-services 及 pet-plugin-host。下一步先跑主机真实像素模型，验证退出与零 Python，再接入交互和设置。风险为旧 IPC 接收顺序、插件权限、Qt 私有管道与跨平台打包。

## 主机首次真实桌面验证

已建立 bandori-host、pet-platform，接通 pet-ipc 四环、按需设置、原生聊天和轮盘、配置事务、双宠及崩溃退避。Windows Debug 主机配合原有 Release 桌宠，tools/smoke_native_host.py 验证成功。14:40 UTC 启动 .runtime/migration/soak1.exe 1830 秒双宠测试，证据 .runtime/migration/soak1.log。该构建不含后续服务、托盘和插件。正在接线后台服务与平台。待调查拒绝计数和关停行为，复测完整 Release。
