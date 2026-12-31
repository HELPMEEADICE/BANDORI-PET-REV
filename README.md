# 🎸 BandoriPet — 把バンドリ角色养在桌面上！

<p align="center">
  <a href="https://github.com/HELPMEEADICE/BANDORI-PET-REV"><img alt="GitHub Repo" src="https://img.shields.io/badge/GitHub-BANDORI--PET--REV-ff69b4?logo=github"></a>
  <a href="https://github.com/HELPMEEADICE/BANDORI-PET-REV/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/github/license/HELPMEEADICE/BANDORI-PET-REV?color=blue"></a>
  <a href="https://github.com/HELPMEEADICE/BANDORI-PET-REV/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/HELPMEEADICE/BANDORI-PET-REV?color=yellow"></a>
  <a href="https://github.com/HELPMEEADICE/BANDORI-PET-REV/network/members"><img alt="Forks" src="https://img.shields.io/github/forks/HELPMEEADICE/BANDORI-PET-REV?color=orange"></a>
  <a href="https://www.python.org/"><img alt="Python" src="https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white"></a>
  <a href="https://www.rust-lang.org/"><img alt="Rust 1.95+" src="https://img.shields.io/badge/Rust-1.95%2B-DEA584?logo=rust&logoColor=white"></a>
  <a href="https://www.qt.io/qt-for-python"><img alt="PySide6" src="https://img.shields.io/badge/GUI-PySide6-41CD52?logo=qt&logoColor=white"></a>
  <a href="https://slint.dev/"><img alt="Slint" src="https://img.shields.io/badge/GUI-Slint-2379F4?logo=slint&logoColor=white"></a>
  <a href="https://wgpu.rs/"><img alt="wgpu" src="https://img.shields.io/badge/Renderer-wgpu-4B8BBE"></a>
  <a href="#1-环境要求"><img alt="Platforms: Windows, macOS and Linux" src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-6A5ACD"></a>
  <a href="https://www.live2d.com/"><img alt="Live2D" src="https://img.shields.io/badge/Live2D-Cubism%202--5.3-EE82EE?logo=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI+PHBhdGggZmlsbD0id2hpdGUiIGQ9Ik0xMiAyQzYuNDggMiAyIDYuNDggMiAxMnM0LjQ4IDEwIDEwIDEwIDEwLTQuNDggMTAtMTBTMTcuNTIgMiAxMiAyem0tMSAxNy45M2MtMy45NS0uNDktNy0zLjg1LTctNy45M3MzLjA1LTcuNDQgNy03LjkzdjE1Ljg2em0yLTE1Ljg2YzMuOTUuNDkgNyAzLjg1IDcgNy45M3MtMy4wNSA3LjQ0LTcgNy45M1Y0LjA3eiIvPjwvc3ZnPg=="></a>
  <a href="https://github.com/HELPMEEADICE/BANDORI-PET-REV"><img alt="Last Commit" src="https://img.shields.io/github/last-commit/HELPMEEADICE/BANDORI-PET-REV?color=green"></a>
</p>

> **⚠️ 免责声明：本项目仅供学习交流使用。角色模型版权归原作者及版权方所有，请勿用于商业用途。详情见 [DISCLAIMER.md](DISCLAIMER.md)。**

你是否曾幻想过香澄每天早上对你喊「キラキラドキドキ！」？你是否想在工作摸鱼的时候让友希那在一旁冷冷地盯着你（然后偷偷露出猫耳）？你是否想让爱音在你桌面上炫耀她刚学会的吉他 riff？你是否想把祥子和灯放在同一张桌面上上演属于你的 MyGO×AveMujica 小剧场……

**现在，你的梦想实现了！！！**

BandoriPet 是一款由 Rust 主程序运行的开源桌面宠物应用，使用 Neocari 和 wgpu 渲染角色、Slint 显示聊天，用 PySide6 提供按需启动的设置窗口，支持 **51+ 位** BanG Dream! 角色、**305+ 套**服装，让你的桌面一秒变成 CiRCLE 排练室！

QQ群：1033517952

![Example](example.png)

---

## ✨ 特性

- ⚡ **Neocari 原生渲染** — Rust + wgpu，支持模型动作、表情、物理与口型。
- 🧍 **VRM 3D 桌宠** — Rust + wgpu 正面正交渲染，支持 MToon、VRMA 动作，以及头发、裙摆和衣饰的弹簧骨骼物理；可直接导入 `.vrm`。详见 [VRM 使用说明](docs/VRM_DESKTOP_PET.md)。
- 💬 **LLM 角色扮演 + 好感度记忆系统** — 接入大语言模型，每个角色都有专属 System Prompt，支持中日英多语言 + 动作标签。交互越多角色越了解你，好感度影响情绪和回复风格，支持人设方案保存/切换。
- **屏幕感知主动搭话** — 需要支持图片输入的模型；纯文本主模型请搭配辅助视觉模型。明确开启后，原图仅发给所选读图模型；无法读取图片会提示检查模型与接口，辅助路线失败不会改送主模型。“立即测试”保存后可能产生费用，原卡片显示结果。主动短句以漫画式气泡临时显示在桌宠旁，点击即可接话，不需要开启常驻输入窗。截图隐私选项和场景规则可在卡片内展开调整。Windows 在截图、发送与展示前检查活动会话、解锁状态与输入桌面，无法确认时停止。Linux/macOS 保留原有能力，不提供本轮新增的 Windows 锁屏安全保证。
- 数据迁移只导出已保存的屏幕感知设置和主／辅助模型接收方，不会因导出而应用草稿或运行测试。导入时，配置保存成功后才导入好感度与记忆；若这一步失败，可单独重试，不覆盖之后修改的配置。
- 🎨 **像素风桌面宠物** — 也可以切成像素小人的形态，CPU 友好，可爱不减！
- 🎵 **节奏蹦迪** — 在“设置 → 显示设置”开启，角色就会跟随 Windows 默认播放设备的音乐像弹簧一样纵向压缩、拉伸，重拍压扁、拉伸回弹带余振；宽度与窗口位置不变，支持 Live2D 和像素模式，拖动时暂停，安静后恢复原比例。默认关闭，无需额外依赖。
- 🌓 **Fluent Design 设置面板** — 暗色/亮色主题切换，图形化选角选装界面。支持简中、繁中、英文、日文、韩文、葡萄牙语、西班牙语、法语、德语、俄语 i18n 国际化。
- 📌 **始终置顶 + 无边框** — 趴在你的窗口上方，赶都赶不走（误）。
- 🔔 **系统托盘** — 右键一键切角色 / 开设置 / 优雅退场。
- 🔊 **TTS 语音合成** — 接入 Qwen3TTS 后端，角色说话时自动语音播放 + Live2D 口型同步，支持中日英多语言。
- 🎙️ **ASR 语音输入** — 普通聊天和悬浮聊天内嵌 [SenseVKoice](https://github.com/HELPMEEADICE/SenseVKoice)，支持流式预览、插入模式和自动发送。安装包不含模型。可在设置中下载模型，选择系统默认或指定麦克风，设置推理设备（自动、CPU 或指定显卡），试录并查看实际推理设备。详见 [ASR_VOICE_INPUT_GUIDE.md](ASR_VOICE_INPUT_GUIDE.md)。
- 🔗 **聊天软件接入** — 本地 Webhook 端口可接收 QQ/微信/Telegram/Discord 等机器人转发消息，设置页支持复制地址、生成 Token 和一键测试。
- 👥 **多角色同时显示** — 不止一个！你想放几个就放几个（只要你 GPU 撑得住）。
- 🤖 **MCP + Computer Use 支持** — 通过 MCP 协议集成文件系统操作、浏览器控制等 AI Agent 扩展能力，让角色拥有"手"和"眼睛"。
- 🌐 **多 LLM 后端 & 搜索增强** — 支持多组 API 配置切换，多后端同时在线，内置 Bing/Google 等多搜索引擎增强检索。
- 🧩 **插件扩展** — 在「设置 → 插件管理」中安装 Python、Lua 或 WebAssembly 插件。WASM 插件由独立的 Rust 进程运行，支持聊天事件、命令、工具与私有存储。参见[插件开发文档](docs/PLUGIN_SYSTEM.md#webassembly-plugins)和 [Rust 示例](examples/plugins/wasm_managed)。

---

## 📦 快速开始

### 1. 环境要求

- 从源码构建需要 **Python 3.10+** 和 **Rust stable 1.95+**。完整安装包已包含原生程序及设置和插件需要的 Python 环境，运行时无需另装 Rust 或 Python。宠物与预览共用 Neocari，Lua 插件使用 LuaJIT 2.1，Linux ARM64 使用标准 Lua 5.1 以支持内存限制。
- Windows、macOS、Linux（原生 Wayland 或 X11）
- Windows 宠物窗口需要 DirectX 12（支持软件适配器）；Linux 使用 Vulkan，macOS 使用 Metal
- 宠物进程已使用 Neocari + wgpu 原生渲染，通过共享内存与主程序通信。构建、协议和平台范围见 [Neocari 后端说明](docs/NEOCARI_BACKEND.md)。
- Neocari 支持 Cubism 2 的 `.moc` 和最高 Cubism 5.3 的 `.moc3` 格式；具体模型特性和渲染限制见 [Neocari 后端说明](docs/NEOCARI_BACKEND.md)。
- 主聊天窗口、附属弹窗和迷你气泡使用 Rust + Slint。`native/chat` 独立构建，主窗与气泡使用同一个程序，分别在两个进程中运行。详见[原生聊天说明](docs/rust-chat-host.md)。
- 右键环形菜单同样使用 Rust + Slint，首次右键时启动 `bandori-radial`，所有角色共享一个菜单进程。菜单源码更新后请重新执行下方的菜单构建命令，启动桌宠时不会自动编译。详见[环形菜单说明](docs/rust-radial.md)。
- Linux 菜单使用系统字体。若图标或中日韩文字缺失，请安装 Noto Color Emoji 和 Noto Sans CJK。Ubuntu 上可执行 `sudo apt install fonts-noto-color-emoji fonts-noto-cjk`。

### 2. 克隆仓库

Windows 使用 GNU 工具链编译 LuaJIT 时需要 MSYS2 的 make。Linux 源码构建聊天程序需要 `pkg-config` 和 Fontconfig 开发文件；Ubuntu 可先运行 `sudo apt install pkg-config libfontconfig1-dev`。

```bash
git clone --single-branch --branch main --recurse-submodules https://github.com/HELPMEEADICE/BANDORI-PET-REV.git
cd BANDORI-PET-REV
cargo build --locked --release --manifest-path native/pet_backend/Cargo.toml -p bandori-host -p bandori-pet-native -p pet-assets -p bandori-wasm-worker -p bandori-lua-worker
cargo build --locked --release --manifest-path native/chat/Cargo.toml -p bandori-chat -p bandori-radial -p pet-agent-cli
```

### 可选 DLC · 少女☆歌剧 Revue Starlight -Re LIVE-

首次启动向导只下载 BanG Dream! 模型。点击设置左上角的图标切换至 Revue Starlight，在「下载管理」中按角色下载或更新 [ModelScope 模型包](https://modelscope.cn/datasets/HELPMEEADICE/Revue-Starlight-Live2D)。程序会将模型保存到数据目录的 `revue_starlight_models/` 并自动重新扫描。进入「角色列表」点击「添加 Live2D 模型」，按学校、角色、服装选择。两作可以同屏，切换主题不会移除已添加的角色。

- 人设选自 [POSITION ZERO](https://github.com/HELPMEEADICE/POSITION-ZERO)，按 [CC BY-SA 4.0](revue_starlight_characters/LICENSE) 授权。
- DLC 收录六个校组的 32 位舞台少女，共 1,019 套造型。部分服装没有原始名称，使用按画面整理的描述。
- 每位角色一个包，使用名字的全小写罗马字，例如 `karen.zst` 和 `hikari.zst`。两作的 `maya.zst`、`rui.zst` 同名，请分别保留在各自目录。
- Poppin’Party 和 RAISE A SUILEN 的 15 套联动造型已合并到本地 `models/` 下对应的十个角色包里。GitHub 不提供模型下载。
- `revue_starlight_outfit.json` 和 `revue_starlight_band.json` 记录服装和学校。人设、头像与参考音频分别位于 `revue_starlight_characters/` 和 `revue_starlight_audio_reference/`。参考音频的来源编号见 `sources.json`。TTS 选择「跟随当前角色」即可使用。
- 本地重新打包需要 `zstandard` 和 `opencc-python-reimplemented`。在项目根目录执行 `python tools/build_revue_starlight.py <资源根目录> <人设根目录>`。脚本会更新本地的十个联动角色包，请先备份自行修改的模型。

### 3. 下载模型文件（必需！）

> 💡 **推荐：zstd 压缩格式模型包**（~900MB，原生后端按服装解压并缓存）
>
> | 下载渠道 | 链接 |
> |----------|------|
> | 🚀 **ModelScope** | [models.zip](https://modelscope.cn/datasets/HELPMEEADICE/BanG-Dream-Live2D/resolve/master/models.zip) |
> | ☁️ **Google Drive** | [下载](https://drive.google.com/file/d/1rSwE6oHIyESYmbF7B_GtogAVbjASyBb9) |
> | 🐌 **百度网盘** | [下载](https://pan.baidu.com/s/1oapb5rxt1Qz5nRkyb3XZtw?pwd=3724) 提取码：`3724` |

> 🚨 **传统 7z 模型包**（~4GB，需解压到磁盘）
>
> | 下载渠道 | 链接 |
> |----------|------|
> | 🚀 **ModelScope** | [models.7z](https://modelscope.cn/datasets/HELPMEEADICE/BanG-Dream-Live2D/resolve/master/models.7z) |
> | ☁️ **Google Drive** | [下载](https://drive.google.com/file/d/1qX9rEhBviT5auwCLg7g3klBbT5wAbjnL) |
> | 🐌 **百度网盘** | [下载](https://pan.baidu.com/s/17GAJy2_WEZZbdVdZAMfXHQ?pwd=3724) 提取码：`3724` |

下载后将 `models/` 放入项目根目录。若使用 7z 包，解压后的目录结构应为：

```
BandoriPet/
├── models/
│   ├── kasumi/
│   ├── yukina/
│   ├── anon/
│   ├── tomorin/
│   └── ...
```

### 4. 创建虚拟环境 & 安装依赖

> 💡 **强烈建议在虚拟环境中运行**，避免与系统全局 Python 包冲突。

**创建虚拟环境：**

```bash
python -m venv venv
```

**激活虚拟环境：**

| 平台 | 命令 |
|------|------|
| **Windows** | `venv\Scripts\activate` |
| **Linux / macOS** | `source venv/bin/activate` |

激活后终端前面会出现 `(venv)` 提示符。

---

**Python 设置窗口、向导与插件开发环境（Windows / Linux）**

```bash
python -m pip install -r requirements.txt
python tools/build_extensions.py --runtime-only --side-by-side
```

首次启动没有可用角色时会打开向导。请先准备好设置环境。`--runtime-only` 构建设置和 Python 插件所需的 9 个 PyO3 扩展，`--side-by-side` 将它们安装至 `.runtime/python-extensions` 的独立解释器目录，保留已有扩展。仅做原生开发且已有配置和可用模型时，可直接启动下方的 Rust 程序。程序运行时不会调用 Cargo。

设置使用 [IPC](docs/rust-ipc.md)、[SQLite](docs/rust-database-migration.md)、配置、调度、进程、更新、[插件](docs/rust-plugin-migration.md)、[LLM](docs/rust-llm-migration.md) 与 [MCP](docs/rust-mcp-migration.md) 的适配层。日常播放与口型、[屏幕感知](docs/rust-screen.md) 和工具调用直接使用 Rust。开发测试如需全部 11 个扩展，请去掉 `--runtime-only`。也可按模块重建，例如 `python tools/build_extensions.py --debug --side-by-side ipc db config`。

> 在 Plasma 6 或 GNOME 的 Wayland 会话下，桌宠使用 winit 和 Vulkan，设置使用 Qt Wayland，聊天使用 Slint 的 winit 后端。在“设置 → 角色行为 → Wayland 原生集成”安装桌面伴侣即可使用窗口外鼠标追踪、窗口定位和透明区域点击穿透。详见 [Wayland 运行指南](docs/WAYLAND_NATIVE.md)。

**第三方依赖（从源码编译时需要）：**

```bash
# PyQt-Fluent-Widgets（必须用 PySide6 分支！）
git clone -b PySide6 --single-branch https://github.com/zhiyiYo/PyQt-Fluent-Widgets.git third_party/PyQt-Fluent-Widgets
pip install -e third_party/PyQt-Fluent-Widgets

# 原生渲染器通过 Git 子模块获取
```

**Python 包（macOS 源码运行）：**

macOS 在激活虚拟环境后执行下列命令，安装脚本会构建原生程序和 Python 扩展。

```bash
bash installer/macos/install_source_dependencies.sh
```

### 5. 启动

使用安装包时，直接打开 BandoriPet。使用源码时，在仓库根目录执行对应命令。

```powershell
.\native\pet_backend\target\release\BandoriPet.exe
```

```bash
./native/pet_backend/target/release/BandoriPet
```

- 如设置过 `CARGO_TARGET_DIR`，请从该目录执行相应程序并指定 `--root` 为仓库根目录。`--data-dir` 可指定独立的数据目录。
- `--settings` 和 `--chat` 可在启动时打开相应窗口。`--safe-mode` 禁用插件。主机先检查数据目录锁，再读取配置、创建 IPC、发现模型并管理桌宠和窗口。
- 需要指定开发用解释器时可设置 `BANDORI_PYTHON`。`python main.py` 仅供旧命令兼容，会移交给 Rust 主程序。
- [运行时架构与所有权](docs/ARCHITECTURE.md) · [运行接口](docs/rust-native-migration/RUNTIME_API.md) · [测量与限制](docs/rust-native-migration/PERFORMANCE.md)

---

## 🔊 TTS 语音合成（可选）

BandoriPet 支持接入本地 Qwen3TTS 推理后端，让角色用声音回应你，配合 Live2D 实时口型同步。

### 下载 TTS 后端

| 版本 | 适用场景 | 下载链接 |
|------|----------|----------|
| 🌟 **LoRA 多角色版**（推荐） | 基于 1.7b，按角色所属乐队加载对应 LoRA，声线更贴合角色 | [ModelScope](https://modelscope.cn/models/HELPMEEADICE/Qwen3TTS-Faster/resolve/master/Qwen3TTS-1.7b-API-LoRA.7z) |
| 🐓 **1.7b 标准版** | 显卡较好，追求音质 | [ModelScope](https://modelscope.cn/models/HELPMEEADICE/Qwen3TTS-Faster/resolve/master/Qwen3TTS-1.7b-API.7z) |
| 🐣 **0.6b 低参数版** | 显卡配置较低，追求速度 | [ModelScope](https://modelscope.cn/models/HELPMEEADICE/Qwen3TTS-Faster/resolve/master/Qwen3TTS-0.6b-API.7z) |

| 备用渠道 | 链接 |
|----------|------|
| ☁️ **Google Drive**（三个版本都有） | [下载](https://drive.google.com/drive/folders/17-FPovU0bVjZu-wuCmKUoXPujI2xUhB3) |
| 🐌 **百度网盘**（三个版本都有） | [下载](https://pan.baidu.com/s/1NGNECjBX0S-MEVLTLpfzjQ?pwd=3724) 提取码：`3724` |

下载后解压，运行后端 API 服务（默认监听 `http://127.0.0.1:9880/`），然后在设置面板 → **TTS 配置** 中开启并调整参数即可。

如需在聊天回复生成期间听到语音，可启动带 `--backend native` 的新版 `streaming_lora_service.app.server`，在 **TTS 配置** 中填写服务的 HTTP 基础地址并开启 TTS 流式请求。桌宠在 `/healthz` 确认 `capabilities.continuous_text_to_audio` 为 `true` 后使用双向 WebSocket。未确认支持时使用半流式 HTTP，在回复文本准备完成后边合成边播放。需要整段翻译或由插件处理完整台词的回复也使用 HTTP。

新版服务使用 `/v1/voices` 中与参考角色匹配的音色别名或说话人名称，找不到匹配项时使用服务的默认音色。旧版 API 继续使用本地参考音频及 LoRA 设置。

> 💡 **语音克隆**：`audio_reference/` 目录下已内置 63 位角色的日文参考音频（含泽海奏多、薇欧拉），TTS 会自动根据当前聊天角色选择对应的声线。

---

## 🤖 MCP + Computer Use（可选）

BandoriPet 集成了 **MCP（Model Context Protocol）** 和 **Computer Use** 能力，让 LLM 角色可以调用本地工具与你互动。

### MCP 服务器
- **文件系统操作** — 可通过配置的 MCP 服务器读取或操作授权目录；项目自带的文件系统服务器为只读
- **计算机操控** — 角色可以操控鼠标键盘、截屏（需要手动授权）
- **可扩展** — 可配置 stdio、HTTP 或服务商支持的原生 MCP 服务器，具体能力取决于服务器和模型接口

### 使用方式

在设置面板 → **屏幕感知与工具控制** 中配置并启用需要的工具。详细说明见 [MCP_COMPUTER_USE_GUIDE.md](MCP_COMPUTER_USE_GUIDE.md)。

---

## 💖 好感度 / 记忆系统

每和一个角色聊天，系统会自动记录好感度、信任、熟悉度和当前心情，让角色的回复风格随关系变化。

### 聊天命令

| 命令 | 效果 |
|------|------|
| `@状态` | 查看当前角色的好感度、信任、熟悉度和当前心情数值 |
| `@记忆` | 查看全局用户偏好和当前角色的专属记忆 |
| `@记住 xxx` | 手动让角色记住某件事 |
| `@忘记 xxx` | 删除指定记忆 |
| `@好感度 80` | 直接设置好感度数值（0-100） |
| `@信任 70` | 直接设置信任数值（0-100） |
| `@熟悉度 60` | 直接设置熟悉度数值（0-100） |
| `@当前心情 75` | 直接设置当前心情数值（0-100） |

以上命令也支持英文别名（`@status`, `@memory`, `@remember`, `@forget`, `@affection`, `@trust`, `@familiarity`, `@setmood`）和前导 `/`（如 `/状态`）。

### 自动记忆

角色会自动从聊天中提取你的个人信息（名字、生日、喜好等）并保存。你可以在设置面板 → **好感度/记忆** 页面查看和整理所有记录。

---

## 🧸 支持的乐队 & 角色

已收录 12 个乐团及其他角色；安装相应 Live2D 模型后可显示角色与服装。已配置 LLM 角色扮演 Prompt 的角色可开启 AI 对话。

| 乐队 | 角色 | 服装 | LLM |
|------|------|:---:|:---:|
| **Poppin'Party** | 户山香澄 · 花园多惠 · 牛込里美 · 山吹沙绫 · 市谷有咲 | ✅ | ✅ |
| **Afterglow** | 美竹兰 · 青叶摩卡 · 上原绯玛丽 · 宇田川巴 · 羽泽鸫 | ✅ | ✅ |
| **Pastel\*Palettes** | 丸山彩 · 冰川日菜 · 白鹭千圣 · 大和麻弥 · 若宫伊芙 | ✅ | ✅ |
| **Hello, Happy World!** | 弦卷心 · 濑田薰 · 北泽育美 · 松原花音 · 奥泽美咲 | ✅ | ✅ |
| **Roselia** | 凑友希那 · 冰川纱夜 · 今井莉莎 · 宇田川亚子 · 白金燐子 | ✅ | ✅ |
| **RAISE A SUILEN** | LAYER · MASKING · LOCK · PAREO · CHU² | ✅ | ✅ |
| **Morfonica** | 仓田真白 · 桐谷透子 · 广町七深 · 二叶筑紫 · 八潮瑠唯 | ✅ | ✅ |
| **MyGO!!!!!** | 千早爱音 · 高松灯 · 要乐奈 · 椎名立希 · 长崎素世 | ✅ | ✅ |
| **Ave Mujica** | 丰川祥子 · 若叶睦 · 三角初华 · 八幡海铃 · 祐天寺若麦 | ✅ | ✅ |
| **梦限大MewType** | 仲町阿拉蕾 · 宫永野乃花 · 峰月律 · 藤都子 · 千石由乃 | ✅ | ✅ |
| **millsage** | 汐见萤 · 伊泽枣 · 琴平凪 · 滨崎茉幌 · 和泉朋花 | ✅ | ✅ |
| **一家Dumb Rock!** | 须贺蕾叶 · 马桥心玖 · 矢仓蓬咲 · 梅里千樱梨 · 四宫宁月 | ✅ | ✅ |
| **其他角色** | 纯田真奈 · 户山明日香 等 | ✅ | ✅ |

> 角色已配置本地角色扮演 Prompt（`characters/` 目录）。更多角色的 Prompt 模板见 `PROMPT.md`，欢迎提交 PR 补全！

---

## 🎨 像素宠物 & 角色扮演扩展

`pixels/` 目录下目前有有咲和乐奈的像素小人（`.webp` + 动作帧配置）。

`characters/` 目录下有 40+ 位角色的高级 LLM 角色扮演 Prompt（含动作标签和表情系统）。

**想要更多像素角色？想要给未配置的角色注入灵魂？**

👉 **热烈欢迎 PR！** 只要你推的角色还没上，这就是你的回合！🎉

- 像素风格宠物：参考 `pixels/` 下的格式添加新角色动作帧即可。
- 高级角色扮演 Prompt：参考 `PROMPT.md` 和 `characters/` 下的现有 Prompt 格式。

只要你也推 XX，我们就是异父异母的亲兄弟姐妹！🥹

---

## 🏗️ 从源码打包

构建脚本编译 Rust 主程序、渲染器、原生窗口、工具及插件进程，并用 `cx_Freeze` 独立冻结设置和 Python 插件组件。请在单独的构建目录按[构建与安装验证](docs/rust-native-migration/BUILD.md)准备依赖。

```bash
python setup.py build
```

构建产物在 `BUILD/` 下。注意打包时模型文件不会被打包进去，用户需自行下载放入 `models/`。

如需生成 Windows 安装包：

```bash
python setup.py build_msi
```

### 自动构建安装包

[Build installers 工作流](.github/workflows/release.yml) 支持两种触发方式：

- 发布 GitHub Release（包括预发布版）后自动构建，全部成功后将安装包上传到该 Release。
- 在 **Actions → Build installers → Run workflow** 中选择分支或标签手动构建；
  完成后在该次运行底部 **Artifacts** 按原始文件名分别下载所需安装包，例如
  `BandoriPet-<版本>-win-x86_64.zip`、`BandoriPet-<版本>-win-x86_64.msi` 和
  `BandoriPet-<版本>-win-x86_64-setup.exe` 是三个独立文件。全部 18 个安装包均
  单独上传，不再按架构合并压缩；`SHA256SUMS.txt` 也可独立下载。产物保留 30 天。

所有版本号来自 `bandori_core/app_info.py` 的 `APP_VERSION`，必须为 `主版本.次版本.修订号`；
Release 标签应为同一版本号或加 `v` 前缀（例如 `v3.2.1`）。手动构建使用所选
分支或标签中的版本号，不会自动创建 Release。

| 平台 | x86_64 文件名 | aarch64 文件名 |
|---|---|---|
| Windows 便携包 | `BandoriPet-<版本>-win-x86_64.zip` | `BandoriPet-<版本>-win-arm64.zip` |
| Windows MSI | `BandoriPet-<版本>-win-x86_64.msi` | `BandoriPet-<版本>-win-arm64.msi` |
| Windows Inno Setup 6 | `BandoriPet-<版本>-win-x86_64-setup.exe` | `BandoriPet-<版本>-win-arm64-setup.exe` |
| Linux | `BandoriPet-<版本>-linux-x86_64.{AppImage,deb,rpm,tar.gz}` | `BandoriPet-<版本>-linux-aarch64.{AppImage,deb,rpm,tar.gz}` |
| macOS | `BandoriPet-<版本>-macos-x86_64.{dmg,zip}` | `BandoriPet-<版本>-macos-arm64.{dmg,zip}` |

六个目标分别在对应架构的 GitHub 托管 Runner 上原生构建，使用 Python 3.13。
Python 构建工具和 Qt 的版本固定在 [`installer/build-constraints.txt`](installer/build-constraints.txt)。
LuaJIT 由 Rust 插件工作进程构建，`mlua` 和 `luajit-src` 的版本见 [Cargo.lock](native/pet_backend/Cargo.lock)。
工作流固定第三方源码版本，Windows 显式安装 Inno Setup 6.7.3。

Linux 包基于 Ubuntu 24.04 构建，需要 glibc 2.39+ 和 OpenGL/音频系统库；
DEB、RPM 会声明依赖，AppImage、tarball 用户需自行安装相应系统库。
从 Actions 下载 AppImage 后，先执行 `chmod +x BandoriPet-*.AppImage` 再运行。
Linux 桌面伴侣需按 [Wayland 指南](docs/WAYLAND_NATIVE.md)
从源码安装。macOS 复用现有 ad-hoc 签名及首次打开辅助文件。
所有安装包均不含模型和用户数据，模型需另行下载。

### 持续集成与本地检查

[CI 工作流](.github/workflows/ci.yml) 在每次 push、Pull Request 及手动触发时运行：

- Python 3.10–3.14：编译检查所有 Git 跟踪的 `.py` 文件，包含测试和安装脚本。
- Ruff：检查语法、非法控制流和未定义名称等基础问题，规则见 `ruff.toml`。
- LuaJIT：检查 Lua 插件示例语法。
- WebAssembly：编译 Rust 示例，在 Windows 和 Linux 上测试安装、权限、回调、升级和回滚。
- 校验所有 Git 跟踪的 JSON 资源、插件清单及 Bash、PowerShell、JavaScript
  脚本语法，并用
  [actionlint](https://github.com/rhysd/actionlint) 校验工作流。
- Linux、Windows / Python 3.12：安装运行依赖，使用 Qt offscreen 模式运行完整
  pytest 测试集，并保存 JUnit XML 报告 14 天。

测试任务会检出固定修订的 Neocari 子模块和 PySide6 Fluent Widgets 源码；更新
Fluent Widgets 时，请同步调整相关工作流内的 `ref`。语法检查只检查本仓库跟踪的
文件，不会扫描本机虚拟环境、模型或第三方目录。

按照上文准备第三方源码后，在虚拟环境中执行下列命令。构建脚本与 CI 共用，生成 Debug 主机、渲染器、插件工作进程、CLI、进程测试探针、WASM 示例和隔离扩展。图形交互测试还需要上文的聊天和轮盘程序，以及可用的桌面。

```bash
python -m pip install -r requirements.txt -r requirements-dev.txt
rustup target add wasm32-unknown-unknown
python tools/build_test_artifacts.py
python -m ruff check .
```

插件进程测试优先使用这一步构建的 Debug 程序。验证 Release 时，先按上文构建两个插件工作进程，再执行 `cargo build --manifest-path native/pet_backend/Cargo.toml --locked --release -p pet-plugin-host --example plugin_test_host`，并设置环境变量 `BANDORI_PLUGIN_TEST_PROFILE=release`。

Linux / macOS：

```bash
QT_QPA_PLATFORM=offscreen python -m pytest tests -q
```

Windows PowerShell：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest tests -q
```

### 自动更新发布约定

设置页的「关于」中带有检查更新入口。不同运行方式会自动走对应的更新路径：

| 运行方式 | 更新方式 |
|----------|----------|
| `git clone` 后运行源码 | `git fetch` 检查上游，点击更新后执行 `git pull --ff-only`；仅在依赖清单变化时安装 `requirements.txt` |
| 便携版 exe | 从 GitHub Release 下载最新 `.zip` 或 `.7z`，关闭程序后覆盖当前目录并重启 |
| Inno Setup EXE 安装包 | 从 GitHub Release 下载最新 `.exe`，校验安装结果后重启 |
| MSI 安装包 | 从 GitHub Release 下载最新 `.msi`，启动安装器完成升级 |
| macOS App | 按 CPU 架构下载 `.dmg` 或 `.zip`，替换当前 `.app`、重新签名并重启 |

源码更新后，如 Neocari 子模块或 Rust 源码发生变化，需运行 `git submodule update --init --recursive`，并按上方源码构建步骤重新构建相应原生程序和扩展；更新器不会自动执行这些构建。

发布新版本时请同步修改 `bandori_core/app_info.py` 中的 `APP_VERSION`，并在 GitHub Release 上传匹配当前平台的资产，例如：

```text
BandoriPet-3.3.0-win-x86_64.zip
BandoriPet-3.3.0-win-x86_64.msi
BandoriPet-3.3.0-win-x86_64-setup.exe
BandoriPet-3.3.0-macos-arm64.dmg
BandoriPet-3.3.0-macos-x86_64.dmg
```

Release 标签必须高于旧版 `APP_VERSION`；不要只替换同一版本 Release 的资产，否则已安装客户端会判定为无更新。

如果你要从自己的仓库发布更新，请把 `bandori_core/app_info.py` 里的 `APP_REPOSITORY` 改成发布 Release 的仓库名。

---

## 🛠️ 技术栈

| 技术 | 用途 |
|------|------|
| **Rust / Tokio** | 应用主程序、进程监管、IPC、配置、AI、数据库和后台服务 |
| **PySide6** | 按需启动的设置窗口、模型预览和首次启动向导 |
| **Slint** | Rust 聊天窗口、迷你气泡和右键环形菜单的 UI 框架 |
| **Neocari / wgpu / winit** | Live2D 模型运行时与原生宠物窗口渲染 |
| **mlua / LuaJIT** | 原生 Lua 插件工作进程 |
| **wasmi** | Rust 工作进程中的 WebAssembly 解释器 |
| **PyQt-Fluent-Widgets** | Win11 风格 Fluent Design 组件库 |
| **cx_Freeze** | 打包独立应用 |
| **OpenAI 兼容 API / MCP** | LLM 接入与工具协议扩展 |
| **Rust 音频模块** | TTS 播放、口型同步、音乐检测及录音，设置页可独立测试音频设备 |

---

## 📄 许可

本项目代码基于 [GPLv3](LICENSE) 开源。

角色模型、贴图、动作等资源文件版权归原版权方所有，请勿用于商业用途。

---

## 🙏 致谢

- [Live2D Cubism SDK](https://www.live2d.com/)
- [PyQt-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets)
- 所有为 BanG Dream! 角色模型做出贡献的同人作者们 💙

## ⭐ Star History

[![Star History Chart](https://api.star-history.com/chart?repos=HELPMEEADICE/BANDORI-PET-REV&type=date&theme=dark&legend=top-left&sealed_token=92HgFwLMfA_dw1_sRCIqGIgNmU6LlqR-TuX8ouN6EhWpt-MwYw778h6LPYcQ0vpnlzfLB_Csf1FGzyZjs2JJovIi78-1CMdXeGBvi3l9Rxfwfn5FJhouag)](https://api.star-history.com/chart?repos=HELPMEEADICE/BANDORI-PET-REV&type=date&theme=dark&legend=top-left&sealed_token=92HgFwLMfA_dw1_sRCIqGIgNmU6LlqR-TuX8ouN6EhWpt-MwYw778h6LPYcQ0vpnlzfLB_Csf1FGzyZjs2JJovIi78-1CMdXeGBvi3l9Rxfwfn5FJhouag)

---

<p align="center"><strong>キラキラドキドキ！～ ✨</strong></p>
