# TTS 设备播放与解码历史基准

本页比较设备输出和解码的早期两版实现。当前原生聊天、提醒和屏幕语音通过 `pet-speech` 与 `pet-audio` 播放，Qt 设置通过 `audio.test_speech` 按需试听。PyO3 `_pet_audio` 保留用于开发测试，完整安装包不依赖该扩展。历史 Qt 路径的端点延迟和 CPU 不能代替本次主机测量。当前用例、回环服务和限制见[后台服务记录](../rust-native-migration/SERVICES.md)。

## 2026-12-07 的测试条件

2026-12-07，在 Windows 10 x86_64 上用 CPython 3.14.6、Rust 1.100.0 GNU release 和系统默认的 Realtek 扬声器（PortAudio MME）对比 `498d22a` 与 Rust 设备输出。两版使用相同的合成音频和实际 Qt 播放入口。

Rust 以项目现有的 libsndfile 解码 WAV、OGG Vorbis 和 OGG Opus。解码结果直接交给播放队列，PortAudio 回调在 Rust 中写入设备缓冲。设备启动前已收到首包，输出优先采用设备报告的低延迟配置，打开失败时回退到 PortAudio 默认缓冲。测试时聊天、设置和提醒仍使用当时的 Qt 接口，手机伴侣复用同一解码器。

## 首包到端点输出

以调用 `TTSPlayer.enqueue()` 前为起点，第一次读到默认渲染端点的峰值超过 0.003 为终点。每轮冷开设备，每种格式预热一次后测 20 次。输入为 24 kHz 单声道，PCM 首包 20 ms，WAV 和 OGG Vorbis 首包 200 ms。端点电平按设备周期更新，包含设备缓冲和电平采样的等待时间。 [Windows 端点电平接口](https://learn.microsoft.com/en-us/windows/win32/api/endpointvolume/nf-endpointvolume-iaudiometerinformation-getpeakvalue)

| 首包格式 | P50，迁移前 → 后 | P95，迁移前 → 后 |
| --- | ---: | ---: |
| PCM16 | 255.57 → 155.00 ms | 258.14 → 168.76 ms |
| WAV | 256.46 → 156.54 ms | 257.89 → 165.47 ms |
| OGG Vorbis | 256.66 → 155.97 ms | 261.08 → 165.58 ms |

## 持续播放 CPU

Qt 定时器按音频长度投递 20 ms PCM 或 200 ms OGG Vorbis 数据。每种格式测三轮，每轮约 15 秒，取中位数。CPU 百分比为进程 CPU 时间除以墙钟时间，100% 相当于一个逻辑核心。另测进程所有线程的每秒 CPU 周期数，辅助观察低占用场景的差异。 [Windows 进程周期计数接口](https://learn.microsoft.com/en-us/windows/win32/api/realtimeapiset/nf-realtimeapiset-queryprocesscycletime)

| 流式输入 | 单核 CPU 占用，迁移前 → 后 | 每秒 CPU 周期，迁移前 → 后 |
| --- | ---: | ---: |
| PCM16 | 0.208% → 0.625% | 33.514 → 40.549 百万周期 |
| OGG Vorbis | 0.416% → 1.146% | 36.716 → 41.047 百万周期 |

这台设备的低、高延迟建议值分别为 90 ms 和 180 ms。结果反映了设备缓冲和播放实现一起变化后的端到端表现。迁移后两种流式负载的 CPU 开销均上升，首包到达端点的中位数约缩短 100 ms。

同一设备也验证了 PCM 连续补包、24 kHz 单声道切到 48 kHz 立体声、OGG Vorbis 和 Opus 输出，以及播放完成和口型复位。

## 复现

[基准脚本](../../tools/benchmarks/tts_playback_benchmark.py) 从本地 Git 提取历史 `TTSPlayer`。`legacy` 默认取 `498d22a`，`native` 取 `1dbf09b` 的 Qt 播放外层和当前开发绑定。运行时需要完整的相关 Git 历史。先在独立基线目录构建并保留 `bandori_core/_pet_audio.pyd`，再从当前源码构建扩展。保持默认输出端点空闲，两轮基准依次运行。该测试会实际播放合成音频。

```powershell
python tools/build_audio.py
python tools/benchmarks/tts_playback_benchmark.py --backend legacy --legacy-extension C:/path/to/baseline/_pet_audio.pyd
python tools/benchmarks/tts_playback_benchmark.py --backend native
```
