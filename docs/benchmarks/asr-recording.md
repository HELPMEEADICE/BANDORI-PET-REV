# 旧版 Qt 录音基准

这份历史基准测量旧版 Qt 录音线程从请求停止到 WAV 就绪的延迟和进程内存占用。当前聊天窗口直接将浮点 PCM 分块交给内嵌的 SenseVKoice。下列数字不涵盖当前采集链路、模型加载、流式预览、识别耗时或设置页与聊天进程间的通信。

2026-12-07，在 Windows 10 x86_64 上用 CPython 3.14.6 和 Rust 1.100.0 GNU release 对比 `498d22a` 与当时的 Rust 录音实现。两版都从 Qt 线程发出 `audio_ready(bytes, "audio/wav")`。Rust 复用 `sounddevice` 初始化的 PortAudio，设备回调直接累计 PCM16，Qt 侧约每 33 ms 取一次最新音量。

## 合成设备输入

每组使用独立进程并预先加载相同的 Python 依赖。合成设备以 320 帧为一块输入相同的 16 kHz 单声道浮点样本。每组预热一次后测 30 次。峰值为进程峰值工作集，括号内是它相对录音前工作集的增量。延迟从调用 `requestInterruption()` 前计到 `audio_ready` 发出，包含线程唤醒、WAV 封装和跨语言转换。合成设备的停流立即完成。

| 录音长度 | 峰值工作集，Python → Rust | 停止至 WAV P50 | 停止至 WAV P95 |
| --- | --- | --- | --- |
| 60 秒 | 67.95 → 55.81 MiB（增量 15.72 → 5.27 MiB） | 28.67 → 0.60 ms | 48.08 → 1.23 ms |
| 180 秒 | 91.32 → 63.53 MiB（增量 39.67 → 12.77 MiB） | 41.73 → 1.51 ms | 60.30 → 2.41 ms |

同一输入生成的 WAV 长度、媒体类型和 CRC32 在两版间一致。脚本只使用合成设备，无需麦克风或 ASR 模型。

## 复测合成输入

请在包含 `498d22a` 和 `d9d7047` 的本地 Git 仓库中运行。脚本从这两个提交分别读取 Python 录音线程和 Rust 录音器的 Qt 包装代码，并将后者连接到当前构建的 `_pet_audio.NativeRecorder`。运行时需要 C 编译器，可用环境变量 `CC` 指定。

```sh
python tools/build_audio.py
python tools/benchmarks/asr_recording_benchmark.py
```

快速检查可附加 `--seconds 1 --repetitions 2`。如用 `--baseline` 更换 Python 录音实现，请指定可信提交，脚本会执行其中的录音代码。

## Windows 默认麦克风的历史测量

预热后交替运行两版各 8 次短录音，从收到首个音量信号后继续录约半秒，再调用 `requestInterruption()`。含真实停流的 P50 从 75.97 ms 降到 28.43 ms，范围从 64.13–105.45 ms 降到 23.44–32.58 ms。两版都返回了有效的 16 kHz 单声道 PCM16 WAV。另测了 Rust 的 2 秒自动停止，返回 32,000 帧。真实设备结果取决于驱动和缓冲设置。
