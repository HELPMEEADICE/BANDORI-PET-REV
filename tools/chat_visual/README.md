# 聊天窗口视觉回归

在仓库根目录、已安装项目 Python 依赖的环境中执行。对照组使用原版聊天组件、仓库内的 Fluent 控件和 PySide6 6.10.2。若环境中的 PySide6 版本不同，先把指定版本安装到忽略目录中。已有匹配版本时可以省略安装步骤和 `--qt-path`。

```powershell
python -m pip install --only-binary=:all: --target test-results/chat-visual/pyside610 PySide6==6.10.2
python tools/chat_visual/capture.py --qt-path test-results/chat-visual/pyside610
python -m pytest -q tests/test_chat_visual.py
```

采集过程无需网络。每种缩放和主题使用单独的临时工作目录和 Python 进程，替换配置、角色资源和历史记录，阻止 Python 网络连接及访问外部配置与历史文件。在 Windows 上用原生 Qt 平台隐藏绘制，检查中文字体、96 逻辑 DPI 和实际缩放。图片预览尺寸还依赖当前显示器的可用区域。跨机器复测时应保持显示器、字体和系统版本一致。

默认输出在 `test-results/chat-visual/qt/{100,125,150}-{light,dark}/`。可用 `--output` 指定新的采集目录，用 `--scales 100 --themes light` 单独重测。每组 18 个场景，共 108 张 PNG 和同名 JSON。请勿提交本地采集物。

| 范围 | 场景名 |
| --- | --- |
| 主窗、侧栏收起、系统标题栏群聊 | `messages`、`collapsed`、`group` |
| 拖入遮罩、多行附件、推理与来源、切换推理、编辑消息 | `drop`、`attachment`、`reasoning`、`reasoning-toggle`、`edit` |
| 角色选择、历史、侧栏菜单、改名、临时背景、来源、图片 | `picker`、`history`、`sidebar-menu`、`rename`、`background`、`source`、`preview` |
| 迷你输入、被动气泡、临时回复 | `compact`、`passive`、`ephemeral` |

## 采集 Slint 候选图

在 Windows 上运行下列命令。采集程序仅加载合成数据、仓库内置文案和纯色附件，使用 Winit 软件渲染器。每个窗口置于屏幕外，直接采集客户区。图片预览使用 2560 × 1540 物理像素工作区作为固定输入。与其他工作区采集的原版预览对比时会报告尺寸差异。

```powershell
cargo build --offline --manifest-path native/pet_backend/Cargo.toml -p chat-ui --example capture
python tools/chat_visual/capture.py --slint native/pet_backend/target/debug/examples/capture.exe
```

候选图默认输出到 `test-results/chat-visual/slint/`，可用相同的 `--themes`、`--scales` 和 `--output` 参数。候选 JSON 仅记录已从 Slint 实例取得的物理坐标，尚未导出的子控件会在严格比较中列为缺失。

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

## 透明边缘诊断

Windows 主进程、迷你进程和采集程序都通过 `chat-ui` 的安装函数绑定同一套绘制回调。纯色底上的中英文标签使用 DirectWrite，半透明底上的文字使用单通道覆盖率。缺少目标字体、复杂文字或不支持的尺寸会交回 Slint 绘制。窗口仍通过 Slint 负责事件分发、键盘选择和输入法。

Slint 1.18.1 软件渲染器使用 8 位预乘通道。保存直通 RGBA 截图时，部分低透明度下的颜色无法表示。可对照原始基准和候选截图，单独核查这个量化步骤的影响。

```powershell
python tools/chat_visual/alpha_audit.py test-results/chat-visual/qt test-results/chat-visual/slint --scenes compact passive ephemeral --aa-delta 2 --output test-results/chat-visual/alpha
```

`alpha-audit.json` 给出原始颜色无法表示的像素数、在指定抗锯齿范围内仍必然被拒绝的像素下界，以及两套截图重新预乘后的差异。预乘会丢失信息。诊断数据仅供定位原因，验收始终以独立采集的原始 PNG、布局坐标和 `compare.py` 报告为准。
