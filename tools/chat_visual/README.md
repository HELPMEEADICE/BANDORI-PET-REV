# 聊天窗口视觉回归

在仓库根目录执行。当前采集器只启动 Rust/Slint 示例，使用 Python 标准库调度。比较和透明度诊断依赖 NumPy 与 Pillow，测试另需 pytest。读取历史基准无需安装 Qt。

## 采集 Slint 候选图

在 Windows 上构建并运行 `chat-ui` 的采集示例。合成角色、对话、纯色附件和场景都由 `native/chat/crates/chat-ui/examples/capture.rs` 提供，中文文案在构建时嵌入。每种缩放和主题各启动一个独立的 Rust 进程，使用单独的临时工作目录和数据目录。示例使用 Winit 软件渲染器，将窗口置于屏幕外，直接采集客户区。

```powershell
cargo build --offline --locked --manifest-path native/chat/Cargo.toml -p chat-ui --example capture
python tools/chat_visual/capture.py --slint native/chat/target/debug/examples/capture.exe
python -m pytest -q tests/test_chat_visual.py tests/test_chat_alpha_audit.py
```

采集过程无需网络。默认输出在 `test-results/chat-visual/slint/{100,125,150}-{light,dark}/`，每组 18 个场景，共 108 张 PNG 和同名 JSON。可用 `--output` 指定新目录，或追加 `--scales 100 --themes light` 单独重测。当前采集器会拒绝写入仓库的 `test-results/chat-visual/qt/` 历史基准目录。请勿提交本地采集物。

候选 JSON 仅记录从 Slint 实例取得的物理坐标。图片预览使用 2560 × 1540 物理像素工作区作为固定输入。与其他工作区采集的原版预览对比时会报告尺寸差异。

| 范围 | 场景名 |
| --- | --- |
| 主窗、侧栏收起、系统标题栏群聊 | `messages`、`collapsed`、`group` |
| 拖入遮罩、多行附件、推理与来源、切换推理、编辑消息 | `drop`、`attachment`、`reasoning`、`reasoning-toggle`、`edit` |
| 角色选择、历史、侧栏菜单、改名、临时背景、来源、图片 | `picker`、`history`、`sidebar-menu`、`rename`、`background`、`source`、`preview` |
| 迷你输入、被动气泡、临时回复 | `compact`、`passive`、`ephemeral` |

## 读取和重采历史基准

已有原版 PNG 和同名 JSON 时，直接将基准目录传给比较器。下文使用 `test-results/chat-visual/qt/`。缺少基准时，可从 Git 归档版本 `7eafc1e` 创建独立 worktree，在其中重采旧版窗口。以下命令在当前仓库根目录运行，旧版依赖、采集脚本和新基准都留在独立工作树中。

```powershell
$archive = Join-Path $PWD '..\BANDORI-PET-REV-qt-7eafc1e'
git worktree add --detach $archive 7eafc1e
python -m venv "$archive\.venv"
$oldPython = "$archive\.venv\Scripts\python.exe"
& $oldPython -m pip install -r "$archive\requirements.txt" "PySide6==6.10.2" "PySide6-Fluent-Widgets==1.11.2"
& $oldPython "$archive\tools\chat_visual\capture.py"
python tools/chat_visual/compare.py "$archive\test-results\chat-visual\qt" test-results/chat-visual/slint --output test-results/chat-visual/archive-diff
```

原版样本使用 Windows、96 逻辑 DPI、Segoe UI 和微软雅黑。重采时请保持操作系统、中文字体和显示器工作区一致，并核对 JSON 中的 `qt`、`fluent`、`font`、`dpi` 和 `size`。使用重采基准时，查看器和诊断命令也应指向同一工作树里的基准目录。

## 比较

将候选端独立测得的 PNG 和 JSON 按相同相对路径保存，或传入一对 PNG。依赖 NumPy 和 Pillow。

```powershell
python tools/chat_visual/compare.py test-results/chat-visual/qt test-results/chat-visual/slint
python tools/chat_visual/review.py test-results/chat-visual/qt test-results/chat-visual/slint test-results/chat-visual/diff/report.json
python tools/chat_visual/compare.py test-results/chat-visual/qt/100-light/messages.png test-results/chat-visual/slint/100-light/messages.png --pixels-only
```

比较器在发现差异时仍会保存报告，并以状态码 1 退出。在生成报告后运行 `review.py`，可在报告同一目录打开 `index.html`，选择主题、缩放和场景，拖动分界线或勾选差异图。查看器仅使用本地相对路径。移动报告时请保留两套截图和差异图的目录结构。

严格模式要求同名 JSON 中 `scene`、`theme`、`scale`（百分比整数）、`lang` 和 `size`（物理宽高）一致。`controls` 按控件名存放物理坐标列表，以截图左上角为原点，每个框形如 `[left, top, right, bottom]`，不含右边和下边。重复控件按原版遍历顺序排列。比较器逐项核对 `compare.py` 中的 `LANDMARKS`，不通过缩放、移动或裁剪对齐图像。缺图、缺元数据、控件偏移 1 像素或颜色不同均会失败。

报告默认写到 `test-results/chat-visual/diff/report.json`，有像素变化的同尺寸图像会生成 `*.diff.png`。使用独立的 `--output` 目录可保留每轮结果。红色代表拒绝的像素。可选的 `--aa-delta 2` 只标黄两张图中均位于高对比边缘中间色、且各通道偏差不超过 2 的像素。这是启发式筛查，仍需检查黄色区域是否确为抗锯齿差异。`--pixels-only` 跳过坐标和元数据检查，仅用于定位问题。缺少候选端同名 JSON 时无法判定布局验收通过。

重复采集原版只能验证样本稳定性。静态截图未验证真实模型头像、系统窗口边框、跨屏 DPI、焦点、键盘及输入法、拖放事件、动画时间、流式消息、网络或进程生命周期。这些项目需要单独测试。

## 消息与侧栏交互

在 Windows 构建同一份采集程序后，可单独复查焦点、选区、消息编辑、接收状态、指示条、两个右键菜单和引用预览。

```powershell
python tools/chat_visual/capture.py --slint native/chat/target/debug/examples/capture.exe --interactions
```

默认输出至 `test-results/chat-visual/interactions`。对每种缩放和主题，检查 `sent-click`、`received-click` 与 `messages` 的文字区域逐像素相同，`received-selection` 有选区高亮，`streaming` 的状态文字保持在一行。用 `sidebar-down` 和 `sidebar-up` 的实际粉条位置检查移动过程，`sidebar-arrived` 和 `sidebar-returned` 检查动画结束时的落点。中间帧受事件循环调度影响，坐标探针读取时动画可能还没开始，不能拿中间帧位置作固定基准。检查 `message-menu` 和 `sidebar-menu` 的图标、分组及文字。

消息编辑通过原地更新消息行触发。对照 `messages`、`edit-opening` 和 `edit-open` 检查发送气泡右边缘保持固定，宽高逐步展开。程序会输入一个字符并点击取消，`edit-cancelled` 应恢复原文和原尺寸。`edit-long` 在 360 像素宽的窗口内编辑收到的长消息，检查滚动条和确认图标是否可见。采集程序会点击对勾并校验提交的消息索引和正文。

引用预览用默认场景 `source` 检查短标题，用交互场景 `source-long` 和 `source-overflow` 检查换行与省略。标题最多两行，网址占一行，分隔线下方的两个复制命令应保持等高。每个预览应仅有一个 `SearchSourceUrl` 坐标框。

语音场景只模拟播放事件，不会访问音频设备。`speech-start` 和 `speech-playing` 应在同一条回复的圆角边缘显示不同强度的粉色波纹，正文与其他消息始终保持不变。`speech-ended` 应与 `messages` 逐像素一致。

## 过渡动画与输入

同一条 `--interactions` 命令还会采集以下场景。中间帧用于检查运动方向和范围，稳定帧用于逐像素复核。

| 操作 | 检查要点 |
| --- | --- |
| 新消息、流式更新、保存 | `arrival-start` 到 `arrival-rest` 只有头像和气泡底板移动，正文与“接收中”保持原位。保存时去掉“接收中”，`arrival-saved` 应与 `messages` 一致。 |
| 发送、停止、恢复 | `send-switch` 在切换途中，`send-stop` 显示停止图标，`send-restored` 回到 `messages`。按钮的点击范围保持固定。 |
| 文件拖入 | 对比 `drop-enter` 和默认场景 `drop`。静态采集等卡片回弹结束后再记录控件坐标。 |
| 重命名 | `rename-enter` 到 `rename-rest` 检查遮罩和面板。`rename-dismissed` 在关闭的同一轮事件中向主输入框输入“测”，程序会校验草稿。 |
| 迷你聊天 | `mini-enter` 到 `mini-rest` 仅改变透明度。`mini-busy` 检查按钮反馈，`mini-hiding` 淡出时重新唤起，`mini-restored` 应与 `mini-rest` 一致。 |

## 本机性能对比

在同一台 Windows 机器上交替运行两版程序，保持渲染后端、缩放、构建配置和系统负载一致。比较更早的版本时，在两份工作树中使用相同的 `motion_probe.rs`。该示例只使用合成数据。

```powershell
$env:SLINT_BACKEND = "winit-femtovg-wgpu"
$env:SLINT_SCALE_FACTOR = "1"
cargo run --locked --manifest-path native/chat/Cargo.toml -p chat-ui --example motion_probe
```

探针打开一个含 120 条消息的主窗口和两个迷你窗口。输出 `idle` 后有 3 秒静置期，可在此时采样进程 CPU。接着滚动 100 次，再模拟 100 次流式更新和按键，同时切换发送状态。每阶段跳过前 5 次，输出 95 个样本的中位数和第 95 百分位数，单位为微秒。

`scroll_interval` 和 `stream_interval` 测量连续两次定时回调的间隔。`scroll_snapshot` 和 `key_to_snapshot` 分别从滚动更新之后、按键派发之前计时，直到主窗口完成截图。读回 GPU 像素会增加开销，结果仅适合同机相对比较，不能换算为屏幕帧率或实际按键显示延迟。

## 透明边缘诊断

Windows 主进程、迷你进程和采集程序都通过 `chat-ui` 的安装函数绑定同一套绘制回调。纯色底上的中英文标签使用 DirectWrite，半透明底上的文字使用单通道覆盖率。缺少目标字体、复杂文字或不支持的尺寸会交回 Slint 绘制。窗口仍通过 Slint 负责事件分发、键盘选择和输入法。

Slint 1.18.1 软件渲染器使用 8 位预乘通道。保存直通 RGBA 截图时，部分低透明度下的颜色无法表示。可对照原始基准和候选截图，单独核查这个量化步骤的影响。

```powershell
python tools/chat_visual/alpha_audit.py test-results/chat-visual/qt test-results/chat-visual/slint --scenes compact passive ephemeral --aa-delta 2 --output test-results/chat-visual/alpha
```

`alpha-audit.json` 给出原始颜色无法表示的像素数、在指定抗锯齿范围内仍必然被拒绝的像素下界，以及两套截图重新预乘后的差异。预乘会丢失信息。诊断数据仅供定位原因，验收始终以独立采集的原始 PNG、布局坐标和 `compare.py` 报告为准。
