# 决策

1. 保留原二进制实时通道与 Rust 消费端，实现主机业务订阅。避免重复转发和引入逐帧 JSON RPC。
2. 暂保留两个工作区。渲染后端与聊天的 MSRV 和 GUI 依赖不同，主机只复用不含界面的业务 crate。
3. 通过 git archive 固定测试基线，扩展装入副本，开发树已有 pyd 不覆盖。每次桌面测试独立生成配置和数据库。

4. Windows 通过 CREATE_NO_WINDOW 和标准输入输出管道调用按需设置，保留 Qt 的控件和生命周期。敏感设置只允许通过该私有管道，公开环仅广播字段失效信息。没有在调试命令中开启 TCP 控制口。
5. Windows 托盘用专有 HWND 线程，Linux 用 StatusNotifierItem、桌面通知与快捷键门户，macOS 在主线程保留 AppKit 事件循环并以代理连接 Rust 运行时。平台失败保留错误，不能把交叉编译当实机 QA。
6. 兼容入口通过 os.execv 移交 BandoriPet，开发和冻结模式均不运行 Cargo。启动项、任务栏快捷方式及重启命令使用 Rust 可执行文件。
