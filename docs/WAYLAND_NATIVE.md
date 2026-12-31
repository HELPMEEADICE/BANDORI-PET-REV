# BandoriPet 原生 Wayland

在 Wayland 会话启动 `BandoriPet` 后，每个角色使用独立的 Rust / winit 窗口，通过 Vulkan 绘制透明背景。聊天和环形菜单使用 Rust + Slint，设置窗口使用 Qt Wayland。在 Plasma 6 和 GNOME Shell 上，桌面伴侣把合成器的鼠标坐标、窗口位置和显示器工作区传给对应的角色进程。

## 首次运行

1. 安装发行版提供的 Qt 6 Wayland 插件和 Vulkan 驱动。从源码运行时，按 [Neocari 构建说明](NEOCARI_BACKEND.md) 构建桌宠和 Python 扩展，再构建[聊天](rust-chat-host.md)和[环形菜单](radial-platforms.md)。使用发行版 PySide6 时，可创建 `python -m venv --system-site-packages .venv` 并在激活后安装 `requirements-linux-wayland.txt`。
2. 在目标用户的图形会话中，打开“设置 → 角色行为 → Wayland 原生集成”，点击“安装/修复伴侣”。也可以在项目根目录执行以下命令。

   ```sh
   python installer/linux/wayland/manage_companion.py --install
   ```

3. 启动 `BandoriPet`。在角色行为设置里开启“头部跟随鼠标”，将鼠标移到其他应用上，角色应继续看向鼠标。KDE 使用 KWin 脚本，GNOME 使用 Shell 扩展。GNOME 首次安装后如未加载，注销再登录，然后在“扩展”中启用 BandoriPet。

可用 `--status` 检查安装文件，`--remove` 移除当前桌面的伴侣。已经安装过 KDE 伴侣的用户，更新后再点一次“安装/修复伴侣”，即可启用窗口规则。KDE 安装器使用 `kpackagetool6`、`kreadconfig6`、`kwriteconfig6` 和 `qdbus6`。GNOME 使用 `gnome-extensions`。桌宠本身无需编译 LayerShellQt 桥，旧桥仍可供 Qt 辅助窗口使用。

如需使用 Qt 辅助窗口的 LayerShellQt 桥，先安装系统 PySide6、Shiboken6、Qt 6 Base、Qt 6 Wayland 和 LayerShellQt 的开发文件，以及 CMake 和 C++17 编译器。在使用系统 PySide6 的虚拟环境中运行：

```sh
BANDORIPET_PYTHON="$VIRTUAL_ENV/bin/python" bash installer/linux/wayland/build_native_bridge.sh
```

构建脚本校验系统 Qt 与 PySide6 的版本，将扩展放入 `wayland/_native/`。Hyprland 全局鼠标授权可以在 Wayland 设置卡中授予或撤销。默认关闭，缺失或无效的值都不构成授权。启用后先把鼠标移到角色窗口内校准，Rust 角色进程仅为可见且开启头部跟踪的模型查询 `j/cursorpos`，最高每秒 60 次，不请求应用列表。超过 250 毫秒的样本失效。此路径经跨目标编译和模拟套接字测试，尚未实测 Hyprland 会话。

## 桌面行为

| 功能 | Plasma 6 | GNOME Shell |
|---|---|---|
| 透明模型、动画、窗口内鼠标事件 | 原生 Wayland | 原生 Wayland |
| 窗口外鼠标追踪和悬停、透明像素点击穿透 | KWin 脚本 | Shell 扩展 |
| 拖动、位置恢复、程序移动、普通窗口置顶 | 合成器提供和应用桌面坐标 | 合成器提供和应用桌面坐标 |
| 右键菜单 | KWin 按目标工作区放置透明覆盖窗口 | Shell 扩展按目标工作区放置透明覆盖窗口 |
| 全屏游戏 | 使用 KWin 的普通置顶层，全屏窗口可能覆盖桌宠 | 游戏置顶使用 Shell 窗口层，锁屏时撤销 |

在 Plasma 上，KWin 窗口规则让角色和环形菜单在显示、点击及拖动时保留其他应用的键盘焦点，同时从任务栏中隐藏这两类窗口。从菜单打开聊天后，聊天窗口可以正常获得焦点并出现在任务栏。移除伴侣时会一并移除 BandoriPet 的窗口规则。

所有角色共享 `bandori-radial`。菜单使用独立的 `radial_overlay` 窗口标识，沿用伴侣的 `PetWayland1` 接口。Rust 在所选工作区内按点击位置绘制菜单，无法获取全局坐标时使用对应输出的工作区中心。菜单不加载 Qt 或 LayerShellQt。没有伴侣时，合成器仍决定顶层窗口实际放在哪个输出上。详见[环形菜单的原生窗口与验证方法](radial-platforms.md)。

伴侣坐标使用桌面逻辑像素，渲染和模型命中检测使用窗口的实际缩放比例。伴侣停用后，桌宠继续显示，鼠标追踪限于窗口内，拖动交给合成器。该基础模式下，窗口的绝对位置和透明像素穿透受限。其他 Wayland 桌面使用基础模式；Hyprland 在明确授权后支持上述鼠标跟踪，Qt 辅助窗口仍可单独配置。

## 验证

在具有模型和桌面伴侣的 Wayland 会话中执行：

```sh
python tools/smoke_native_backend.py --wayland-companion \
  --model 'models/kasumi.zst::live_default/model.json' \
  --output /tmp/bandori-wayland.png
```

此测试用临时配置启动真实桌宠，清除角色进程的 `DISPLAY`，截图并请求移动窗口，再从合成器返回的位置验证移动。要观察协议，可对独立运行的桌宠启用 `WAYLAND_DEBUG=client`，查看 `xdg_toplevel.set_app_id` 和 `wl_surface.set_input_region`。

迁移前的版本曾在 Arch Linux 虚拟机的 Plasma 6.8.3 登录会话、125% 缩放下实测 Kasumi 的显示、窗口外鼠标、透明处点击、拖动、Qt 右键环形菜单、隐藏/显示和重启恢复。在同一台机器上另启 GNOME Shell 51.2 和 1280 × 800 虚拟显示器，验证了扩展自动识别、窗口外鼠标采样、模型渲染和窗口定位。上述历史记录未覆盖新版 Rust 菜单。
