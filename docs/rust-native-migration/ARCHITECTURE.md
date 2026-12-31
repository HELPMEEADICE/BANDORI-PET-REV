# 目标所有权

原 main.py 在 Qt 主线程持有业务订阅、子进程和托盘。目标 BandoriPet 持有数据目录锁、pet-ipc Router、配置快照、当前代和退役子进程。Pet、Chat、Compact 与 Radial 保留现有原生窗口事件循环。按需设置和插件组件经受限通道交互。服务和 AI 不获取 UI 所有权。
