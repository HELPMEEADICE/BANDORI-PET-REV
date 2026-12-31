# 原生 IPC 路由历史实测

本页记录 Qt 主线程中继和独立 Rust 路由的早期对照。下文的 Python 驱动负责建队列和计时，当时仍由 Qt 管理进程。当前 `bandori-host` 在 Tokio 事件循环中等待 `Router::ready`，通过 `drain` 批量读取业务事件。下列延迟、CPU 和工作集只对应记录中的版本与负载。当前进程边界见[路由说明](rust-ipc.md)，本次主机测试见[性能记录](rust-native-migration/PERFORMANCE.md)。

## 早期路由对照

三路位置加一路口型、每路 60 Hz 时，在同样的 8/32/8/8 槽配置下，实时帧 P95
从 **15.255 ms** 降至 **2.020 ms**。空订阅的 Rust 路由在整个测量期间没有向 Python 交付事件，
也没有观测到 Python 主线程调用 PyO3 中继数据。桌宠渲染、服务业务处理和 UI 不在计时范围内。

[原始数据和二进制哈希](benchmarks/router-windows-x86_64.json) 对应同一个 `router_load`
负载二进制（`864ae61`）和两次 release 扩展构建（旧版 `888f759`，Rust Router `e4e6223`）。
旧版与等容量 Rust 组的四个槽数按 main-in、main-reliable-in、main-out、main-control 排列。
默认 Rust 组使用 Windows 默认 64/128/64/128 槽。每槽最大 65536 字节。
三组各运行三轮，每轮每场景持续 10 秒。表中为各轮对应指标的中位数，CPU 另按总时长计算。

## 实时传输与交付量

| 场景 | 路由 | 输出条/s | P50 ms | P95 ms | P99 ms | Python 实时帧/轮 | PyO3 数据调用/s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 宠 60 Hz | 旧版 | 120.99 | 8.498 | 15.261 | 16.371 | 1200 | 251.3 |
| 1 宠 60 Hz | Rust 等容量 | 120.99 | 1.031 | 2.038 | 2.176 | 0 | 0.0 |
| 1 宠 60 Hz | Rust 默认 | 121.00 | 1.046 | 2.030 | 2.115 | 0 | 0.0 |
| 3 宠 60 Hz | 旧版 | 240.99 | 8.517 | 15.255 | 16.139 | 2400 | 368.0 |
| 3 宠 60 Hz | Rust 等容量 | 241.00 | 1.026 | 2.020 | 2.115 | 0 | 0.0 |
| 3 宠 60 Hz | Rust 默认 | 241.00 | 1.021 | 2.009 | 2.154 | 0 | 0.0 |
| 3 宠 240 Hz | 旧版 | 334.49 | 3.524 | 8.138 | 9.179 | 5336 | 459.3 |
| 3 宠 240 Hz | Rust 等容量 | 960.95 | 1.024 | 2.017 | 2.127 | 0 | 0.0 |
| 3 宠 240 Hz | Rust 默认 | 960.98 | 1.042 | 2.013 | 2.128 | 0 | 0.0 |

每组累计发送 39600 条实时帧和 90 条可靠控制。三组均收到所有控制，均无未匹配或重复输出。
旧版 240 Hz 组较 60 Hz 组的分位延迟更低，同时大量过时帧在读取前就被覆盖，幸存帧的分位数不能代表被覆盖帧。

| 三轮合计 | 成功匹配 | 输入环覆盖 | 合并 | 输出环覆盖 | 控制丢失 | Python 收取总条数 | PyO3 数据调用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 旧版 | 20888 | 12788 | 6014 | 0 | 0 | 27022 | 34200 |
| Rust 等容量 | 39690 | 0 | 0 | 0 | 0 | 0 | 0 |
| Rust 默认 | 39690 | 0 | 0 | 0 | 0 | 0 | 0 |

Python 收取总条数含注册、心跳和控制消息。等容量试跑还暴露了慢消费者的限制。
并行编译时进行的一次 1 秒、三路位置加一路口型各 240 Hz 试跑，Rust 已转出全部 961 条，
观察线程在 8 槽输出环上漏读 124 条实时帧，唯一一条控制到达。
这次试跑单列在原始数据的 `pilot` 中，不并入上面的正式三轮。
v1 有限环允许覆盖，成功写入不代表消费者确认。控制通道也不能承诺任意长时间停读之后完整回放。

## 父进程资源

| 场景 | 路由 | 单核 CPU | 主线程 CPU 合计 ms | Rust 路由线程 CPU 合计 ms | RSS 中位 MiB |
| --- | --- | ---: | ---: | ---: | ---: |
| 空闲 | 旧版 | 0.052% | 15.62 | — | 42.48 |
| 空闲 | Rust 等容量 | 0.000% | 0.00 | 0.00 | 38.24 |
| 空闲 | Rust 默认 | 0.000% | 0.00 | 0.00 | 38.40 |
| 1 宠 60 Hz | 旧版 | 0.304% | 93.75 | — | 42.97 |
| 1 宠 60 Hz | Rust 等容量 | 0.051% | 15.62 | 0.00 | 38.39 |
| 1 宠 60 Hz | Rust 默认 | 0.000% | 0.00 | 0.00 | 39.00 |
| 3 宠 60 Hz | 旧版 | 0.405% | 109.38 | — | 42.70 |
| 3 宠 60 Hz | Rust 等容量 | 0.000% | 0.00 | 0.00 | 38.42 |
| 3 宠 60 Hz | Rust 默认 | 0.000% | 0.00 | 0.00 | 39.03 |
| 3 宠 240 Hz | 旧版 | 1.217% | 375.00 | — | 42.77 |
| 3 宠 240 Hz | Rust 等容量 | 0.101% | 0.00 | 31.25 | 38.42 |
| 3 宠 240 Hz | Rust 默认 | 0.152% | 0.00 | 46.88 | 39.03 |

CPU 百分比为各场景三轮父进程 CPU 时间之和除以墙钟时间之和。近零读数受 Windows 采样精度限制，
不能断言绝对零消耗。空闲期间可以确认旧版每秒约 32 次跨语言空读取在新版消失。
扩大映射容量有成本，四个环的文件总大小从约 3.5 MiB 增至约 24 MiB，工作集只反映取样时驻留的页。

## 可复现对照

被测对象是主进程的四队列中继。旧版和新版都依赖 `pet-ipc` 的 BDIPC01! 环形队列。
[单队列基准](../tools/benchmarks/ipc_benchmark.py) 测的是队列本身，无法测出经过 Qt 主线程的等待时间。

* [Python 驱动程序](../tools/benchmarks/router_benchmark.py) 为每个场景分配新的会话和临时映射目录。
  旧版使用基线 `888f7592b5d4ebf5f1f168db93121979ce3266bf` 的独立 Python 模块和 release 扩展。
  校验 `main.py` 内容哈希后，驱动程序仅提取创建队列、读取、分发、转发、清理过期成员与关闭会话的实际函数。
  `QCoreApplication` 运行原来的 15/75 ms 自适应定时器和 `SettingsIngress`。不执行启动配置、不创建模型或窗口。
  新版通过 PyO3 启动原生路由线程，订阅集为空。所有组均保留 Qt 的子进程生命周期和超时保护。
* [Rust 负载程序](../native/pet_backend/crates/pet-ipc/examples/router_load.rs) 与被测路由分属两个进程。
  负载进程中的发送和观察线程分别连接映射，使用同一 `Instant` 单调时钟。
  发送线程先注册 CHAT 和每个 PET，每 3 秒续注册。每帧送一条 `LIP` 和每个实例各一条 `PEER_POS`，
  位置带独立实例、尺寸、坐标、比例及显示器原点。最后一帧关闭嘴形。每秒另送一条带序号的 `NATIVE_CONTROL/status`。
  实例数表示并发输入流数，输出由同一个观察线程接收，不涉及多个渲染器的总 CPU。
* 延迟从编码完成、调用 `Queue::publish` 前开始，至观察线程整批读取完毕。两版均用约 1 ms 的观察线程休眠间隔，
  结果包含系统实际唤醒延迟。仅匹配到的实时帧进入百分位数，旧版过载时较旧的帧会被覆盖或合并，
  必须结合交付量解读。吞吐为匹配到的实时帧与控制消息之和除以实际发送时长，排除注册和收尾等待。
* CPU 为父进程 CPU 时间与墙钟之比，以单核为 100%。主线程用 `time.thread_time`，
  路由线程用 `psutil` 读取启动路由期间新增的线程 CPU 增量。CPU 和 PyO3 频率的分母包括进程启动、100 ms 注册等待和 150 ms 排空。
  本机 CPU 计时粒度约 15.6 ms，零读数只表示未达到可分辨精度。
  RSS 是场景末父进程工作集，含 Qt、Python 模块和测量工具。新旧版导入集有差异，无法由此单独推断路由堆内存变化。
* 旧版在队列接口累计每次 `read_batch` 与 `publish`，空批次也计入。
  新版用主线程 CPython `c_call` 记录 Qt 循环期间 `NativeRouter` 和 `NativeQueue` 的实际调用，结束后读取统计和剩余订阅事件。
  启动、统计、最终排空和关闭不计入数据调用。两种计数方式本身都有少量开销。
  报告中的“Python 实时帧”在旧版按入站读取计，在新版按业务信箱实际返回计。
* 本机 Windows 10 x86_64，CPython 3.14.6，Rust 1.100.0 GNU release。
  未独占主机或固定 CPU 频率，三轮结果用于比较本机运行条件下的数量级。
  未测外部音频设备、窗口绘制、网络推理、Linux 或 macOS。

### 运行方法

在已安装项目 Python 和 Rust 构建依赖的当前仓库中执行。旧版单独检出，避免用新扩展覆盖旧基线。
两种路由必须传入同一个 `router_load` 二进制。旧版没有唤醒监听端，原生写入者仍按 v1 协议发布。

```sh
git worktree add --detach ../bandori-ipc-before 888f7592b5d4ebf5f1f168db93121979ce3266bf
git -C ../bandori-ipc-before submodule update --init --recursive
python ../bandori-ipc-before/tools/build_ipc.py
python ../bandori-ipc-before/tools/build_scheduler.py
python tools/build_ipc.py
cargo test --locked --manifest-path native/pet_backend/Cargo.toml -p pet-ipc --test router_process
cargo build --release --locked --manifest-path native/pet_backend/Cargo.toml -p pet-ipc --example router_load
python tools/benchmarks/router_benchmark.py --project ../bandori-ipc-before --baseline --output before.json
python tools/benchmarks/router_benchmark.py --output matched.json
python tools/benchmarks/router_benchmark.py --defaults --output defaults.json
```

独立的 [Rust 进程测试](../native/pet_backend/crates/pet-ipc/tests/router_process.rs)
把生产者和消费者放到不同子进程，验证无 Python 中继、暂停消费订阅事件、同角色多实例、
两名发送者并发投递 1024 条控制命令和 1024 条口型帧、强杀后离线复位、重连及锁回收。
其中控制顺序按发送者校验，每批 16 条命令，限定未读数量在环容量以内。

自定义 Cargo 产物目录时，三次测量均通过 `--peer` 指定同一个可执行文件。
可用 `--seconds` 和 `--repeats` 更改持续时间与轮数。旧版 240 Hz 组预期出现环形队列覆盖日志。
原始 JSON 每个场景独立记录读取、覆盖、合并、控制消息缺失、意外输出、线程 CPU、工作集和分位数。

## `c397c1f` 的历史复测

当时的 `tools/smoke_main_router.py` 运行 Qt 主程序。该命令现已转至 `tools/smoke_native_host.py`，测试 Rust 宿主、原生桌宠和受管进程。重复执行当前命令会产生新版本的测量。

[Windows 传输与桌面记录](benchmarks/router-steady-windows-x86_64.json) 单列 `c397c1f` 的两次验证。其间另有编译及桌面负载，不与前面的三轮受控对照混算。

- 沿用同一 `router_load`、Windows 默认容量和空订阅，取 `--defaults --seconds 65 --repeats 1` 中的三宠 240 Hz 场景。62,465 条全部匹配，含 65 条可靠控制，P50 / P95 / P99 为 1.030 / 2.028 / 2.112 ms。未观察到覆盖、合并、意外输出、Python 交付或 PyO3 数据中继。
- `python tools/smoke_main_router.py --steady-seconds 300` 在隔离目录中运行主程序、Pixel 和 Live2D 两个真实进程。五分钟内 Router 入站 3,501 条，广播 2,299 条，合并 598 条，业务队列收到 6 条。受管 Pet 每秒重报可见性和按下状态，Rust 仅将状态变化送到 Qt。此组包含心跳、UI 和启动时的业务事件。业务事件数受手动交互、鼠标悬停等影响，不能作为固定阈值。
- 第 30 秒和第 300 秒主进程句柄数为 429、424，两个 Pet 分别为 499、495 和 503、502。退出时检查所有受管子进程、监听线程及四个映射。第一轮 9 个子进程和重启后的 1 个均已回收。切换时拒收 9 条退役实例的迟到消息，两轮均未发生读写错误、环覆盖或业务队列溢出。
