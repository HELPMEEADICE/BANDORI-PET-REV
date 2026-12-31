# 运行时所有权

```text
BandoriPet  (Rust / bandori-host)
├─ 配置与进程管理 ─ pet-config、pet-process、pet-platform
├─ 二进制 IPC ─ pet-ipc Router
├─ 原生子进程
│  ├─ bandori-pet-native × 角色
│  ├─ chat_process（聊天、迷你窗口）
│  └─ bandori-radial
├─ AI 与服务 ─ pet-agent、pet-llm、pet-mcp、pet-memory
│             pet-services、pet-speech、pet-db、pet-scheduler
├─ pet-plugin-host ─ WASM、Lua、按需 Python 插件
└─ 按需 settings_process ─ Python + Qt，含首次向导和模型预览
```

图中库表示职责归属。原生聊天和服务会在各自进程内调用共享库。Rust 负责启动、配置、事件循环、故障恢复、重启和退出。只有打开相应功能时才建立 Python 私管道。Windows 上的进程树和映射检查见 [TEST_REPORT.md](TEST_REPORT.md)。详细分工见[运行时架构](../ARCHITECTURE.md)。
