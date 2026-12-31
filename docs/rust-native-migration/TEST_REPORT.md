# 验证记录

基线为 Windows x86_64 GNU，rustc 1.97.0、CPython 3.11.3、PySide6 6.11.1。初始隔离环境运行 tools/smoke_main_router.py --project .runtime/migration/base --startup-only 五次通过。测试数据由脚本合成，禁用网络服务和插件，设置独立 HOME 与 TEMP。

## 初次端到端测试

基线 60 秒全流程回收 9 个子进程，独立重启回收 1 个，拒绝 9 条，可靠丢失 0。Debug 主机 .runtime/migration/full1.log 记录像素宠物、双宠、强杀自动恢复、Live2D 切换、轮盘 OPEN、Chat 和 Compact READY、两次设置进入与退出，回收 10 个进程。可靠与实时丢失、溢出、读写错误均为零，拒绝 13 条。psutil 对宿主和全部存活后代枚举映射，启动、双宠、打开原生窗口、两次设置关闭后均未发现 Python 或 Qt。此处暂未包含后台服务及插件。旧版与新版的切换操作不同，不直接比较拒绝数。
