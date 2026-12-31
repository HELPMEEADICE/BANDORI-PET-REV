//! All HWND, HMENU and HICON operations stay on one window thread.
//! The host exchanges bounded commands and never shares a native pointer.
use super::{Action, Spec};
use std::{
    io,
    os::windows::ffi::OsStrExt,
    ptr::{null, null_mut},
    sync::mpsc::{self, SyncSender},
    thread::{self, JoinHandle},
    time::Duration,
};
use windows_sys::Win32::{
    Foundation::{HWND, LPARAM, LRESULT, POINT, WPARAM},
    Globalization::GetUserDefaultLocaleName,
    System::LibraryLoader::GetModuleHandleW,
    UI::{
        Input::KeyboardAndMouse::{
            RegisterHotKey, UnregisterHotKey, MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT,
            MOD_WIN,
        },
        Shell::*,
        WindowsAndMessaging::*,
    },
};

const ICON: u32 = WM_APP + 101;
const ICON_ID: u32 = 1;
// NIN_KEYSELECT in the Shell headers is NIN_SELECT | NINF_KEY.
const KEY_SELECT: u32 = NIN_SELECT | 1;
const TRAY_CLICK: u32 = WM_APP + 108;
const COMMAND: u32 = WM_APP + 102;
const RESUME: u32 = WM_APP + 103;
const DISPLAY: u32 = WM_APP + 104;
const END: u32 = WM_APP + 105;
const TASKBAR: u32 = WM_APP + 106;
const EXIT: u32 = WM_APP + 107;
const CHECK_TRAY: usize = 1;
const VISIBILITY_MS: u32 = 5000;

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}
fn field<const N: usize>(s: &str) -> [u16; N] {
    let mut dst = [0; N];
    for (out, unit) in dst.iter_mut().take(N - 1).zip(s.encode_utf16()) {
        *out = unit
    }
    dst
}
pub(super) fn system_language() -> String {
    let mut buf = [0; 85];
    // SAFETY: the array has space for the documented maximum locale name.
    let n = unsafe { GetUserDefaultLocaleName(buf.as_mut_ptr(), buf.len() as i32) };
    String::from_utf16_lossy(&buf[..(n - 1).max(0) as usize])
}

unsafe extern "system" fn procedure(hwnd: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    // SAFETY: Windows calls this procedure only for our live window. Forward
    // synchronous notifications to the message loop without user pointers.
    unsafe {
        match msg {
            ICON => {
                // Explorer can send the callback directly to this procedure,
                // bypassing the MSG returned from GetMessageW. Posted callbacks
                // also reach here via DispatchMessageW. Never enter a modal menu
                // inside the shell's synchronous call.
                let packed = l as u32;
                let event = packed & 0xffff;
                let id = packed >> 16;
                if (if id == 0 {
                    w == ICON_ID as usize
                } else {
                    id == ICON_ID
                }) && matches!(
                    event,
                    WM_LBUTTONUP | NIN_SELECT | KEY_SELECT | WM_RBUTTONUP | WM_CONTEXTMENU
                ) {
                    PostMessageW(hwnd, TRAY_CLICK, 0, event as LPARAM);
                }
                return 0;
            }
            // TrackPopupMenu runs a nested pump. It dispatches messages to
            // the procedure instead of returning them through GetMessageW.
            // Keep the open menu's snapshot stable. The command payloads
            // stay in our bounded queue until the outer loop drains them.
            COMMAND => return 0,
            EXIT => {
                EndMenu();
                PostQuitMessage(0);
                return 0;
            }
            WM_HOTKEY | TRAY_CLICK | END | RESUME | DISPLAY | TASKBAR => {
                // Finish tracking before the outer loop handles the action.
                // These scalar messages are consumed there, never dispatched
                // back here by our own pump.
                EndMenu();
                PostMessageW(hwnd, msg, w, l);
                return 0;
            }
            WM_POWERBROADCAST
                if matches!(w as u32, PBT_APMRESUMEAUTOMATIC | PBT_APMRESUMESUSPEND) =>
            {
                PostMessageW(hwnd, RESUME, 0, 0);
                return 1;
            }
            WM_DISPLAYCHANGE | WM_DPICHANGED | WM_SETTINGCHANGE => {
                PostMessageW(hwnd, DISPLAY, 0, 0);
            }
            WM_ENDSESSION if w != 0 => {
                PostMessageW(hwnd, END, 0, 0);
            }
            WM_CLOSE => {
                PostMessageW(hwnd, END, 0, 0);
                return 0;
            }
            _ if msg >= 0xc000
                && msg == RegisterWindowMessageW(windows_sys::core::w!("TaskbarCreated")) =>
            {
                PostMessageW(hwnd, TASKBAR, 0, 0);
            }
            _ => {}
        }
        DefWindowProcW(hwnd, msg, w, l)
    }
}

enum Command {
    Update(Spec),
    Notify(String, String, tokio::sync::oneshot::Sender<bool>),
}
pub struct Tray {
    window: isize,
    commands: SyncSender<Command>,
    thread: Option<JoinHandle<()>>,
}

impl Tray {
    pub fn start(spec: Spec, send: impl Fn(Action) + Send + 'static) -> io::Result<Self> {
        let (commands, rx) = mpsc::sync_channel(32);
        let (ready, start) = mpsc::sync_channel(1);
        let thread = thread::Builder::new()
            .name("Windows tray".into())
            .spawn(move || {
                let mut state = match Window::create(spec) {
                    Ok(w) => w,
                    Err(e) => {
                        let _ = ready.send(Err(e));
                        return;
                    }
                };
                if ready.send(Ok(state.hwnd as isize)).is_err() {
                    return;
                }
                let mut msg = MSG::default();
                // SAFETY: thread-local resources outlive the loop, msg is writable
                // and no messages carry borrowed data across threads.
                unsafe {
                    while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
                        match msg.message {
                            COMMAND => state.drain_commands(&rx),
                            EXIT => break,
                            END => send(Action::Exit),
                            RESUME => send(Action::Resume),
                            DISPLAY => send(Action::Displays),
                            TASKBAR => state.install(),
                            WM_TIMER if msg.hwnd == state.hwnd && msg.wParam == CHECK_TRAY => {
                                state.check_visibility();
                            }
                            WM_HOTKEY => match msg.wParam {
                                1 => send(Action::Chat),
                                2 => send(Action::Settings),
                                3 => send(Action::Toggle),
                                _ => {}
                            },
                            TRAY_CLICK if msg.hwnd == state.hwnd => match msg.lParam as u32 {
                                WM_LBUTTONUP | NIN_SELECT | KEY_SELECT => send(Action::Settings),
                                WM_RBUTTONUP | WM_CONTEXTMENU => {
                                    if let Some(action) = state.menu() {
                                        send(action)
                                    }
                                    // The modal loop may have consumed all COMMAND wakes.
                                    state.drain_commands(&rx);
                                }
                                _ => {}
                            },
                            _ => {
                                TranslateMessage(&msg);
                                DispatchMessageW(&msg);
                            }
                        }
                    }
                }
            })?;
        let window = start
            .recv_timeout(Duration::from_secs(3))
            .map_err(|_| io::Error::other("tray startup failed"))??;
        Ok(Self {
            window,
            commands,
            thread: Some(thread),
        })
    }
    fn post(&self, command: Command) -> bool {
        // SAFETY: the thread owns the window until the exit message. A stale
        // handle fails the operation and never exposes a Rust address.
        self.commands.try_send(command).is_ok()
            && unsafe { PostMessageW(self.window as HWND, COMMAND, 0, 0) != 0 }
    }
    pub fn update(&self, spec: Spec) -> bool {
        self.post(Command::Update(spec))
    }
    pub fn notify(&self, title: String, text: String, reply: tokio::sync::oneshot::Sender<bool>) {
        if !self.post(Command::Notify(title, text, reply)) {
            tracing::warn!("tray queue unavailable")
        }
    }
}
impl Drop for Tray {
    fn drop(&mut self) {
        // SAFETY: send only integer signals. Cancel an open popup before join.
        unsafe {
            PostMessageW(self.window as HWND, WM_CANCELMODE, 0, 0);
            PostMessageW(self.window as HWND, EXIT, 0, 0);
        }
        if let Some(t) = self.thread.take() {
            if t.join().is_err() {
                tracing::error!("tray thread failed")
            }
        }
    }
}

struct Window {
    hwnd: HWND,
    icon: HICON,
    spec: Spec,
    registered: Vec<i32>,
    available: Option<bool>,
}
impl Window {
    fn create(spec: Spec) -> io::Result<Self> {
        // SAFETY: class and title strings are static and the class procedure
        // stores no pointer to the caller. The hidden top-level window also
        // receives power, monitor and session broadcasts.
        unsafe {
            let name = windows_sys::core::w!("BandoriPet.Runtime.Tray");
            let module = GetModuleHandleW(null());
            let class = WNDCLASSW {
                lpfnWndProc: Some(procedure),
                hInstance: module,
                lpszClassName: name,
                ..Default::default()
            };
            RegisterClassW(&class);
            let hwnd = CreateWindowExW(
                WS_EX_TOOLWINDOW,
                name,
                name,
                WS_POPUP,
                0,
                0,
                0,
                0,
                null_mut(),
                null_mut(),
                module,
                null(),
            );
            if hwnd.is_null() {
                return Err(io::Error::last_os_error());
            }
            let mut window = Self {
                hwnd,
                icon: null_mut(),
                spec,
                registered: vec![],
                available: None,
            };
            window.configure();
            if SetTimer(hwnd, CHECK_TRAY, VISIBILITY_MS, None) == 0 {
                tracing::warn!("tray visibility timer unavailable");
            }
            Ok(window)
        }
    }
    fn drain_commands(&mut self, rx: &mpsc::Receiver<Command>) {
        while let Ok(command) = rx.try_recv() {
            match command {
                Command::Notify(title, text, reply) => {
                    let _ = reply.send(self.notify(&title, &text));
                }
                Command::Update(spec) => {
                    self.spec = spec;
                    self.configure();
                }
            }
        }
    }
    fn data(&self) -> NOTIFYICONDATAW {
        NOTIFYICONDATAW {
            cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
            hWnd: self.hwnd,
            uID: ICON_ID,
            uCallbackMessage: ICON,
            hIcon: self.icon,
            szTip: field(&self.spec.tooltip),
            uFlags: NIF_ICON | NIF_MESSAGE | NIF_TIP,
            ..Default::default()
        }
    }
    fn install(&mut self) {
        // SAFETY: both the data and copied HICON outlive these synchronous calls.
        let data = self.data();
        let available = unsafe {
            Shell_NotifyIconW(NIM_ADD, &data) != 0 || Shell_NotifyIconW(NIM_MODIFY, &data) != 0
        };
        if self.available.replace(available) != Some(available) && !available {
            tracing::warn!("notification area unavailable, will retry")
        }
    }
    fn check_visibility(&mut self) {
        // A no-op modify tests registration without rewriting the image or
        // showing the icon if the user has chosen to hide it in Explorer.
        let data = NOTIFYICONDATAW {
            uFlags: 0,
            ..self.data()
        };
        // SAFETY: Explorer copies our complete fixed-size structure.
        if unsafe { Shell_NotifyIconW(NIM_MODIFY, &data) } == 0 {
            self.install();
        } else {
            self.available = Some(true);
        }
    }
    fn configure(&mut self) {
        // SAFETY: load_icon returns only owned handles. The default application
        // icon is shared, so we take a private copy before storing it.
        unsafe {
            let mut next = load_icon(&self.spec.icon);
            if next.is_null() {
                tracing::warn!("failed to load tray image");
                next = CopyIcon(LoadIconW(null_mut(), IDI_APPLICATION));
            }
            if !next.is_null() {
                if !self.icon.is_null() {
                    DestroyIcon(self.icon);
                }
                self.icon = next;
            }
            self.install();
            for id in self.registered.drain(..) {
                UnregisterHotKey(self.hwnd, id);
            }
            for (id, key) in [(1, "chat"), (2, "settings"), (3, "toggle")] {
                let Some(text) = self.spec.hotkeys[key].as_str() else {
                    continue;
                };
                if let Some((flags, vk)) = shortcut(text) {
                    if RegisterHotKey(self.hwnd, id, flags | MOD_NOREPEAT, vk) != 0 {
                        self.registered.push(id);
                    } else {
                        tracing::warn!(key, "shortcut already in use")
                    }
                }
            }
        }
    }
    fn notify(&self, title: &str, text: &str) -> bool {
        let data = NOTIFYICONDATAW {
            uFlags: NIF_INFO,
            szInfoTitle: field(title),
            szInfo: field(text),
            dwInfoFlags: NIIF_INFO,
            ..self.data()
        };
        // SAFETY: data is local and the shell copies the fixed-length fields.
        unsafe { Shell_NotifyIconW(NIM_MODIFY, &data) != 0 }
    }
    fn menu(&self) -> Option<Action> {
        // SAFETY: the HMENU is private to this call and released after the
        // modal tracking loop returns. IDs are checked against the current spec.
        unsafe {
            let menu = CreatePopupMenu();
            if menu.is_null() {
                return None;
            }
            for (i, (label, _, enabled)) in self.spec.items.iter().enumerate() {
                AppendMenuW(
                    menu,
                    MF_STRING | if *enabled { MF_ENABLED } else { MF_GRAYED },
                    i + 1,
                    wide(&label.replace('&', "&&")).as_ptr(),
                );
            }
            let mut pos = POINT::default();
            GetCursorPos(&mut pos);
            SetForegroundWindow(self.hwnd);
            let choice = TrackPopupMenu(
                menu,
                TPM_RETURNCMD | TPM_RIGHTBUTTON,
                pos.x,
                pos.y,
                0,
                self.hwnd,
                null(),
            );
            PostMessageW(self.hwnd, WM_NULL, 0, 0);
            DestroyMenu(menu);
            self.spec
                .items
                .get((choice as usize).checked_sub(1)?)
                .filter(|i| i.2)
                .map(|i| i.1.clone())
        }
    }
}
impl Drop for Window {
    fn drop(&mut self) {
        // SAFETY: all resources were acquired on this thread and are no
        // longer used after the final notification removal.
        unsafe {
            KillTimer(self.hwnd, CHECK_TRAY);
            for id in self.registered.drain(..) {
                UnregisterHotKey(self.hwnd, id);
            }
            Shell_NotifyIconW(NIM_DELETE, &self.data());
            if !self.icon.is_null() {
                DestroyIcon(self.icon);
            }
            DestroyWindow(self.hwnd);
        }
    }
}
fn load_icon(path: &std::path::Path) -> HICON {
    if path
        .file_name()
        .is_some_and(|name| name == "revue_starlight.png")
    {
        // Windows accepts a PNG as an RT_ICON resource. Only pass the trusted
        // embedded image to the raw resource parser, never arbitrary bytes.
        #[repr(align(4))]
        struct Png<const N: usize>([u8; N]);
        let png = Png(*include_bytes!(
            "../../../../../band_logo/revue_starlight.png"
        ));
        // SAFETY: the resource is DWORD aligned and lives until the call
        // returns. LR_SHARED is intentionally absent: the window owns it.
        return unsafe {
            CreateIconFromResourceEx(
                png.0.as_ptr(),
                png.0.len() as u32,
                1,
                0x00030000,
                0,
                0,
                LR_DEFAULTSIZE,
            )
        };
    }
    let wide: Vec<_> = path.as_os_str().encode_wide().chain([0]).collect();
    // SAFETY: the path remains NUL-terminated until LoadImageW returns.
    unsafe {
        LoadImageW(
            null_mut(),
            wide.as_ptr(),
            IMAGE_ICON,
            0,
            0,
            LR_LOADFROMFILE | LR_DEFAULTSIZE,
        )
    }
}

#[test]
fn collection_png_creates_an_owned_icon() {
    let icon = load_icon(std::path::Path::new("revue_starlight.png"));
    assert!(!icon.is_null());
    // SAFETY: no shell registration references this test image.
    assert_ne!(unsafe { DestroyIcon(icon) }, 0);
}

fn shortcut(text: &str) -> Option<(u32, u32)> {
    let mut flags = 0;
    let mut vk = None;
    for token in text.to_ascii_uppercase().split('+').map(str::trim) {
        match token {
            "CTRL" | "CONTROL" => flags |= MOD_CONTROL,
            "ALT" => flags |= MOD_ALT,
            "SHIFT" => flags |= MOD_SHIFT,
            "WIN" => flags |= MOD_WIN,
            key if vk.is_none() && key.len() == 1 && key.as_bytes()[0].is_ascii_alphanumeric() => {
                vk = Some(u32::from(key.as_bytes()[0]))
            }
            _ => return None,
        }
    }
    (flags != 0).then_some((flags, vk?))
}

#[test]
fn plain_typing_is_never_captured() {
    assert_eq!(shortcut("A"), None);
    assert_eq!(shortcut("Ctrl+Alt+B"), Some((MOD_CONTROL | MOD_ALT, 66)));
    assert_eq!(shortcut("Ctrl+A+B"), None);
}

#[test]
fn sent_and_posted_shell_callbacks_reach_the_same_tray_loop_once() {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        DispatchMessageW, PeekMessageW, SendMessageW,
    };

    let state = Window::create(Spec {
        icon: std::path::PathBuf::new(),
        tooltip: "BandoriPet callback test".into(),
        items: Vec::new(),
        hotkeys: serde_json::Value::Null,
    })
    .unwrap();
    let window = state.hwnd;
    // SAFETY: The window is owned by this thread for the whole test. Only
    // scalar values are sent and the loop never enters a real popup.
    unsafe {
        let mut msg = MSG::default();
        for event in [WM_LBUTTONUP, WM_RBUTTONUP, WM_CONTEXTMENU, KEY_SELECT] {
            for queued in [false, true] {
                if queued {
                    assert_ne!(PostMessageW(window, ICON, 1, event as LPARAM), 0);
                    assert_ne!(PeekMessageW(&mut msg, window, ICON, ICON, PM_REMOVE), 0);
                    DispatchMessageW(&msg);
                } else {
                    SendMessageW(window, ICON, 1, event as LPARAM);
                }
                assert_ne!(
                    PeekMessageW(&mut msg, window, TRAY_CLICK, TRAY_CLICK, PM_REMOVE),
                    0
                );
                assert_eq!(msg.lParam as u32, event);
                assert_eq!(
                    PeekMessageW(&mut msg, window, TRAY_CLICK, TRAY_CLICK, PM_REMOVE),
                    0
                );
            }
        }
        SendMessageW(window, ICON, 2, WM_RBUTTONUP as LPARAM);
        SendMessageW(window, ICON, 1, WM_MOUSEMOVE as LPARAM);
        assert_eq!(
            PeekMessageW(&mut msg, window, TRAY_CLICK, TRAY_CLICK, PM_REMOVE),
            0
        );
        SendMessageW(window, ICON, 0, ((ICON_ID << 16) | NIN_SELECT) as LPARAM);
        assert_ne!(
            PeekMessageW(&mut msg, window, TRAY_CLICK, TRAY_CLICK, PM_REMOVE),
            0
        );
        assert_eq!(msg.lParam, NIN_SELECT as LPARAM);
    }
}
