//! OLE delivers a browser's HTML and URI formats through the drag's IDataObject.
//! Do not open the system clipboard or render delayed formats while hovering.
use super::{browser_drop::BrowserDrop, WindowInputs};
use chat_ui::{
    slint::{
        winit_030::{
            winit::raw_window_handle::{HasWindowHandle, RawWindowHandle},
            WinitWindowAccessor,
        },
        ComponentHandle,
    },
    ChatWindow,
};
use std::{cell::Cell, rc::Rc};
use windows::{
    core::{implement, w, Ref, Result as ComResult},
    Win32::{
        Foundation::{E_POINTER, HGLOBAL, HWND, POINTL, S_OK},
        System::{
            Com::{IDataObject, DVASPECT_CONTENT, FORMATETC, STGMEDIUM, TYMED_HGLOBAL},
            DataExchange::RegisterClipboardFormatW,
            Memory::{GlobalLock, GlobalSize, GlobalUnlock},
            Ole::{
                IDropTarget, IDropTarget_Impl, OleInitialize, OleUninitialize, RegisterDragDrop,
                ReleaseStgMedium, RevokeDragDrop, CF_HDROP, CF_TEXT, CF_UNICODETEXT, DROPEFFECT,
                DROPEFFECT_COPY, DROPEFFECT_LINK, DROPEFFECT_NONE,
            },
            SystemServices::MODIFIERKEYS_FLAGS,
        },
        UI::Shell::{DragQueryFileW, HDROP},
    },
};

const FIELD_LIMIT: usize = 1024 * 1024;

struct Apartment;
impl Drop for Apartment {
    fn drop(&mut self) {
        // SAFETY: balance the successful OleInitialize, including S_FALSE.
        unsafe { OleUninitialize() }
    }
}

pub(super) struct Registration {
    hwnd: HWND,
    target: IDropTarget,
    // Field order releases the interface before ending this OLE apartment.
    _apartment: Apartment,
}

impl Drop for Registration {
    fn drop(&mut self) {
        // SAFETY: registration belongs to the window's STA and is removed before hide.
        unsafe {
            let _ = self.target.DragLeave();
            let _ = RevokeDragDrop(self.hwnd);
        }
    }
}

pub(super) fn install(
    window: &ChatWindow,
    input: Rc<WindowInputs>,
) -> Result<Registration, String> {
    let hwnd = window
        .window()
        .with_winit_window(|raw| match raw.window_handle().ok()?.as_raw() {
            RawWindowHandle::Win32(win) => Some(HWND(win.hwnd.get() as _)),
            _ => None,
        })
        .flatten()
        .ok_or("Chat window has no native HWND")?;
    // SAFETY: installed on the UI thread after show, with winit's own handler disabled.
    unsafe { OleInitialize(None) }.map_err(|e| e.to_string())?;
    let apartment = Apartment;
    let target = Target::interface(input, formats());
    // SAFETY: the HWND is live and RegisterDragDrop retains the COM interface.
    unsafe { RegisterDragDrop(hwnd, &target) }.map_err(|e| e.to_string())?;
    Ok(Registration {
        hwnd,
        target,
        _apartment: apartment,
    })
}

#[derive(Clone, Copy)]
enum Format {
    Html,
    Url,
    WideUrl,
    Mozilla,
    WideText,
    Text,
}

fn formats() -> Vec<(u16, Format)> {
    let mut result = Vec::new();
    for (name, kind) in [
        (w!("HTML Format"), Format::Html),
        (w!("text/html"), Format::Html),
        (w!("UniformResourceLocatorW"), Format::WideUrl),
        (w!("text/uri-list"), Format::Url),
        (w!("text/x-moz-url-data"), Format::Url),
        (w!("text/x-moz-url"), Format::Mozilla),
        (w!("UniformResourceLocator"), Format::Url),
    ] {
        // SAFETY: these are static, NUL-terminated format names. This only
        // looks up a format ID, without accessing the user's clipboard.
        let id = unsafe { RegisterClipboardFormatW(name) };
        if id != 0 {
            result.push((id as u16, kind));
        }
    }
    result.extend([
        (CF_UNICODETEXT.0, Format::WideText),
        (CF_TEXT.0, Format::Text),
    ]);
    result
}

fn request(id: u16) -> FORMATETC {
    FORMATETC {
        cfFormat: id,
        dwAspect: DVASPECT_CONTENT.0,
        lindex: -1,
        tymed: TYMED_HGLOBAL.0 as u32,
        ..Default::default()
    }
}

fn offered(data: &IDataObject, id: u16) -> bool {
    // SAFETY: QueryGetData only borrows the FORMATETC for this call.
    unsafe { data.QueryGetData(&request(id)) == S_OK }
}

struct Medium(STGMEDIUM);
impl Drop for Medium {
    fn drop(&mut self) {
        // SAFETY: GetData transfers one medium, possibly with a custom releaser.
        unsafe { ReleaseStgMedium(&mut self.0) }
    }
}

impl Medium {
    fn get(data: &IDataObject, id: u16) -> Option<Self> {
        if !offered(data, id) {
            return None;
        }
        // SAFETY: request one HGLOBAL, then check the actual discriminant.
        let medium = Self(unsafe { data.GetData(&request(id)) }.ok()?);
        (medium.0.tymed == TYMED_HGLOBAL.0 as u32).then_some(medium)
    }

    fn handle(&self) -> Option<(HGLOBAL, usize)> {
        // SAFETY: Medium::get checked the union tag. The medium owns this handle.
        let h = unsafe { self.0.u.hGlobal };
        if h.is_invalid() {
            return None;
        }
        let size = unsafe { GlobalSize(h) };
        // Allow UTF-16 data plus a terminator and allocation padding.
        (size > 0 && size <= FIELD_LIMIT * 2 + 16).then_some((h, size))
    }

    fn read<T>(&self, consume: impl FnOnce(HGLOBAL, &[u8]) -> Option<T>) -> Option<T> {
        let (handle, size) = self.handle()?;
        // SAFETY: this HGLOBAL remains owned and locked for the entire read.
        let ptr = unsafe { GlobalLock(handle) };
        if ptr.is_null() {
            return None;
        }
        let bytes = unsafe { std::slice::from_raw_parts(ptr.cast::<u8>(), size) };
        let value = consume(handle, bytes);
        // SAFETY: paired with the successful lock above, before ReleaseStgMedium.
        let _ = unsafe { GlobalUnlock(handle) };
        value
    }

    fn paths(&self) -> Vec<String> {
        let Some(drop) =
            self.read(|handle, bytes| valid_file_list(bytes).then_some(HDROP(handle.0)))
        else {
            return Vec::new();
        };
        // SAFETY: CF_HDROP is an HGLOBAL containing a DROPFILES list. The
        // shell reads both ANSI and wide paths. ReleaseStgMedium owns cleanup.
        let count = unsafe { DragQueryFileW(drop, u32::MAX, None) };
        (0..count.min(256))
            .filter_map(|i| {
                let len = unsafe { DragQueryFileW(drop, i, None) };
                if len == 0 || len > 32_767 {
                    return None;
                }
                let mut path = vec![0; len as usize + 1];
                let read = unsafe { DragQueryFileW(drop, i, Some(&mut path)) };
                if read != len {
                    return None;
                }
                String::from_utf16(&path[..len as usize]).ok()
            })
            .collect()
    }
}

// DragQueryFileW takes no size argument. Before handing a foreign DROPFILES
// list to the shell, check the pFiles offset, fWide and double terminator.
fn valid_file_list(bytes: &[u8]) -> bool {
    let Some(header) = bytes.first_chunk::<20>() else {
        return false;
    };
    let start = u32::from_le_bytes([header[0], header[1], header[2], header[3]]) as usize;
    if start < header.len() || start >= bytes.len() {
        return false;
    }
    let files = &bytes[start..];
    if header[16..20] == [0; 4] {
        files.windows(2).any(|pair| pair == [0; 2])
    } else {
        start.is_multiple_of(2) && files.windows(4).step_by(2).any(|pair| pair == [0; 4])
    }
}

fn decode(bytes: &[u8], kind: Format) -> Option<String> {
    let wide = matches!(kind, Format::WideText | Format::WideUrl)
        || bytes.starts_with(&[0xff, 0xfe])
        || bytes.get(1) == Some(&0);
    let value = if wide {
        let words: Vec<_> = bytes
            .strip_prefix(&[0xff, 0xfe])
            .unwrap_or(bytes)
            .as_chunks::<2>()
            .0
            .iter()
            .copied()
            .map(u16::from_le_bytes)
            .take_while(|&c| c != 0)
            .collect();
        String::from_utf16(&words).ok()?
    } else {
        let bytes = bytes.split(|&c| c == 0).next()?;
        std::str::from_utf8(bytes).ok()?.to_owned()
    };
    (!value.is_empty() && value.len() <= FIELD_LIMIT).then_some(value)
}

fn browser_data(data: &IDataObject, formats: &[(u16, Format)]) -> BrowserDrop {
    let mut result = BrowserDrop::default();
    for &(id, kind) in formats {
        if matches!(kind, Format::Html) && !result.html.is_empty()
            || matches!(kind, Format::WideText | Format::Text) && !result.text.is_empty()
        {
            continue;
        }
        let Some(value) =
            Medium::get(data, id).and_then(|medium| medium.read(|_, bytes| decode(bytes, kind)))
        else {
            continue;
        };
        match kind {
            Format::Html => result.html = value,
            Format::WideText | Format::Text => result.text = value,
            _ => {
                // Firefox alternates URL and title lines. A title can itself
                // look like a URL, so it must never become a separate request.
                let step = if matches!(kind, Format::Mozilla) {
                    2
                } else {
                    1
                };
                for url in value.lines().step_by(step).map(str::trim) {
                    if url.is_empty() || url.starts_with('#') || url.len() > 8192 {
                        continue;
                    }
                    if result.urls.len() + url.len() + 1 > FIELD_LIMIT {
                        break;
                    }
                    result.urls.push_str(url);
                    result.urls.push('\n');
                }
            }
        }
    }
    result
}

// The input queue and its generation are confined to the window thread.
#[implement(IDropTarget, Agile = false)]
struct Target {
    input: Rc<WindowInputs>,
    formats: Vec<(u16, Format)>,
    generation: Cell<Option<u64>>,
    hover: Cell<bool>,
}

impl Target {
    fn interface(input: Rc<WindowInputs>, formats: Vec<(u16, Format)>) -> IDropTarget {
        Self {
            input,
            formats,
            generation: Cell::new(None),
            hover: Cell::new(false),
        }
        .into()
    }

    fn highlight(&self, active: bool) {
        if self.hover.replace(active) != active {
            let _ = self
                .input
                .send(("hover".into(), i32::from(active), String::new()));
        }
    }

    fn effect(&self, allowed: DROPEFFECT) -> DROPEFFECT {
        if self.generation.get() == Some(self.input.generation.get()) {
            // Never report MOVE, which would authorize deletion at the source.
            if allowed.contains(DROPEFFECT_COPY) {
                return DROPEFFECT_COPY;
            }
            if allowed.contains(DROPEFFECT_LINK) {
                return DROPEFFECT_LINK;
            }
        }
        DROPEFFECT_NONE
    }

    fn deliver(&self, data: &IDataObject, generation: u64) -> bool {
        let mut browser = browser_data(data, &self.formats);
        if !browser.text.is_empty() && offered(data, CF_HDROP.0) {
            // Shell text may be a UNC path such as //server/share/image.jpg.
            // Only an explicit HTTP(S) URL should override a file in plain text.
            let text = browser.text.trim_start_matches('\u{feff}').trim();
            if text.chars().any(char::is_whitespace)
                || !text.split_once("://").is_some_and(|(scheme, _)| {
                    scheme.eq_ignore_ascii_case("http") || scheme.eq_ignore_ascii_case("https")
                })
            {
                browser.text.clear();
            }
        }
        // COM data requests can pump messages. Do not retarget a drop when a
        // new conversation became current while rendering delayed formats.
        if generation != self.input.generation.get() {
            return false;
        }
        if self.input.drop_browser(&browser) {
            return true;
        }
        let Some(files) = Medium::get(data, CF_HDROP.0) else {
            return false;
        };
        let paths = files.paths();
        if generation != self.input.generation.get() || paths.is_empty() {
            return false;
        }
        paths
            .into_iter()
            .all(|path| self.input.send(("drop".into(), 0, path)).is_ok())
    }
}

impl IDropTarget_Impl for Target_Impl {
    fn DragEnter(
        &self,
        object: Ref<'_, IDataObject>,
        _: MODIFIERKEYS_FLAGS,
        _: &POINTL,
        effect: *mut DROPEFFECT,
    ) -> ComResult<()> {
        // SAFETY: OLE passes a writable in/out effect valid during the callback.
        let effect = unsafe { effect.as_mut() }.ok_or(E_POINTER)?;
        let generation = self.input.generation.get();
        let supported = object.as_ref().is_some_and(|data| {
            offered(data, CF_HDROP.0) || self.formats.iter().any(|(id, _)| offered(data, *id))
        });
        self.generation.set(supported.then_some(generation));
        *effect = self.effect(*effect);
        self.highlight(*effect != DROPEFFECT_NONE);
        Ok(())
    }

    fn DragOver(
        &self,
        _: MODIFIERKEYS_FLAGS,
        _: &POINTL,
        effect: *mut DROPEFFECT,
    ) -> ComResult<()> {
        // SAFETY: same in/out contract as DragEnter.
        let effect = unsafe { effect.as_mut() }.ok_or(E_POINTER)?;
        *effect = self.effect(*effect);
        self.highlight(*effect != DROPEFFECT_NONE);
        Ok(())
    }

    fn DragLeave(&self) -> ComResult<()> {
        self.generation.set(None);
        self.highlight(false);
        Ok(())
    }

    fn Drop(
        &self,
        object: Ref<'_, IDataObject>,
        _: MODIFIERKEYS_FLAGS,
        _: &POINTL,
        effect: *mut DROPEFFECT,
    ) -> ComResult<()> {
        self.highlight(false);
        // SAFETY: same in/out contract as DragEnter.
        let effect = unsafe { effect.as_mut() }.ok_or(E_POINTER)?;
        let chosen = self.effect(*effect);
        *effect = DROPEFFECT_NONE;
        if let (Some(generation), Some(data)) = (self.generation.take(), object.as_ref()) {
            if chosen != DROPEFFECT_NONE && self.deliver(data, generation) {
                *effect = chosen;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use windows::{
        core::{BOOL, HRESULT},
        Win32::{
            Foundation::{GlobalFree, DV_E_FORMATETC, E_NOTIMPL, E_OUTOFMEMORY},
            System::{
                Com::{IAdviseSink, IDataObject_Impl, IEnumFORMATETC, IEnumSTATDATA, STGMEDIUM_0},
                Memory::{GlobalAlloc, GMEM_MOVEABLE, GMEM_ZEROINIT},
                Ole::DROPEFFECT_MOVE,
            },
        },
    };

    // These IDs exist only inside the synthetic data object. No window, OS
    // clipboard, filesystem or browser is involved in exercising the COM ABI.
    const HTML: u16 = 0xc010;
    const MOZ: u16 = 0xc011;
    const URL: u16 = 0xc012;

    #[implement(IDataObject, Agile = false)]
    struct Source {
        values: Vec<(u16, Vec<u8>)>,
        reads: Rc<Cell<u32>>,
    }

    impl Source {
        fn lookup(&self, request: *const FORMATETC) -> Option<&[u8]> {
            // SAFETY: the test only passes FORMATETC pointers from Medium::get.
            let f = unsafe { request.as_ref() }?;
            if f.dwAspect != DVASPECT_CONTENT.0
                || f.lindex != -1
                || f.tymed != TYMED_HGLOBAL.0 as u32
            {
                return None;
            }
            self.values
                .iter()
                .find(|(id, _)| *id == f.cfFormat)
                .map(|(_, data)| data.as_slice())
        }
    }

    impl IDataObject_Impl for Source_Impl {
        fn QueryGetData(&self, f: *const FORMATETC) -> HRESULT {
            if self.lookup(f).is_some() {
                S_OK
            } else {
                DV_E_FORMATETC
            }
        }

        fn GetData(&self, f: *const FORMATETC) -> ComResult<STGMEDIUM> {
            self.reads.set(self.reads.get() + 1);
            let bytes = self.lookup(f).ok_or(DV_E_FORMATETC)?;
            // SAFETY: copy exactly the requested allocation, transferring
            // ownership to the caller through a real HGLOBAL medium.
            unsafe {
                let handle = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, bytes.len())?;
                let dest = GlobalLock(handle);
                if dest.is_null() {
                    let _ = GlobalFree(Some(handle));
                    return Err(E_OUTOFMEMORY.into());
                }
                std::ptr::copy_nonoverlapping(bytes.as_ptr(), dest.cast(), bytes.len());
                let _ = GlobalUnlock(handle);
                Ok(STGMEDIUM {
                    tymed: TYMED_HGLOBAL.0 as u32,
                    u: STGMEDIUM_0 { hGlobal: handle },
                    ..Default::default()
                })
            }
        }

        fn GetDataHere(&self, _: *const FORMATETC, _: *mut STGMEDIUM) -> ComResult<()> {
            Err(E_NOTIMPL.into())
        }
        fn GetCanonicalFormatEtc(&self, _: *const FORMATETC, _: *mut FORMATETC) -> HRESULT {
            E_NOTIMPL
        }
        fn SetData(&self, _: *const FORMATETC, _: *const STGMEDIUM, _: BOOL) -> ComResult<()> {
            Err(E_NOTIMPL.into())
        }
        fn EnumFormatEtc(&self, _: u32) -> ComResult<IEnumFORMATETC> {
            Err(E_NOTIMPL.into())
        }
        fn DAdvise(&self, _: *const FORMATETC, _: u32, _: Ref<'_, IAdviseSink>) -> ComResult<u32> {
            Err(E_NOTIMPL.into())
        }
        fn DUnadvise(&self, _: u32) -> ComResult<()> {
            Err(E_NOTIMPL.into())
        }
        fn EnumDAdvise(&self) -> ComResult<IEnumSTATDATA> {
            Err(E_NOTIMPL.into())
        }
    }

    fn wide(value: &str) -> Vec<u8> {
        value
            .encode_utf16()
            .chain([0])
            .flat_map(u16::to_le_bytes)
            .collect()
    }

    fn files() -> Vec<u8> {
        let mut list = vec![0; 20];
        list[0] = 20; // DROPFILES::pFiles
        list[16] = 1; // DROPFILES::fWide
        list.extend(wide("C:\\临时\\图.png\0D:\\folder with spaces\\2.jpg\0"));
        list
    }

    fn source(values: Vec<(u16, Vec<u8>)>) -> (IDataObject, Rc<Cell<u32>>) {
        let reads = Rc::new(Cell::new(0));
        let source = Source {
            values,
            reads: reads.clone(),
        };
        (source.into(), reads)
    }

    fn target(input: Rc<WindowInputs>) -> IDropTarget {
        Target::interface(
            input,
            vec![
                (HTML, Format::Html),
                (URL, Format::WideUrl),
                (MOZ, Format::Mozilla),
                (CF_UNICODETEXT.0, Format::WideText),
            ],
        )
    }

    fn perform(target: &IDropTarget, data: &IDataObject) -> ComResult<()> {
        let mut effect = DROPEFFECT_COPY | DROPEFFECT_MOVE;
        // SAFETY: local COM interfaces remain alive for these synchronous calls.
        unsafe {
            target.DragEnter(data, MODIFIERKEYS_FLAGS(0), POINTL::default(), &mut effect)?;
            assert_eq!(effect, DROPEFFECT_COPY);
            target.DragOver(MODIFIERKEYS_FLAGS(0), POINTL::default(), &mut effect)?;
            target.Drop(data, MODIFIERKEYS_FLAGS(0), POINTL::default(), &mut effect)?;
        }
        assert_eq!(effect, DROPEFFECT_COPY);
        Ok(())
    }

    #[test]
    fn html_takes_precedence_over_temporary_files() -> ComResult<()> {
        let (input, queue) = WindowInputs::channel();
        let html =
            "Version:1.0\r\nSourceURL:https://example.test/folder/\r\n<img src='photo.jpg'>\0";
        let (object, reads) = source(vec![
            (CF_HDROP.0, files()),
            (HTML, html.as_bytes().to_vec()),
        ]);
        perform(&target(input), &object)?;
        assert_eq!(reads.get(), 1);
        let events = queue.try_iter().map(|(_, event)| event).collect::<Vec<_>>();
        assert_eq!(
            events,
            [
                ("hover".into(), 1, String::new()),
                ("hover".into(), 0, String::new()),
                (
                    "drop-images".into(),
                    0,
                    "https://example.test/folder/photo.jpg".into()
                ),
            ]
        );
        Ok(())
    }

    #[test]
    fn shell_file_drop_preserves_unicode_paths_and_order() -> ComResult<()> {
        let (input, queue) = WindowInputs::channel();
        let (object, _) = source(vec![(CF_HDROP.0, files())]);
        perform(&target(input), &object)?;
        let paths: Vec<_> = queue
            .try_iter()
            .filter(|(_, event)| event.0 == "drop")
            .map(|(_, event)| event.2)
            .collect();
        assert_eq!(paths, [r"C:\临时\图.png", r"D:\folder with spaces\2.jpg"]);
        Ok(())
    }

    #[test]
    fn file_paths_in_text_are_not_protocol_relative_browser_urls() -> ComResult<()> {
        for (text, expected) in [
            ("//nas.invalid/shared/image.jpg", "drop"),
            ("file:///C:/image.jpg", "drop"),
            ("https://example.test/image.jpg", "drop-images"),
        ] {
            let (input, queue) = WindowInputs::channel();
            let (object, _) = source(vec![(CF_HDROP.0, files()), (CF_UNICODETEXT.0, wide(text))]);
            perform(&target(input), &object)?;
            assert_eq!(queue.try_iter().last().unwrap().1 .0, expected);
        }
        let mut broken = files();
        broken.truncate(broken.len() - 2);
        assert!(!valid_file_list(&broken));
        broken[0] = 255;
        assert!(!valid_file_list(&broken));
        Ok(())
    }

    #[test]
    fn url_formats_do_not_import_mozilla_titles_or_padding() -> ComResult<()> {
        for (id, kind) in [(URL, "a"), (MOZ, "b"), (CF_UNICODETEXT.0, "c")] {
            let (input, queue) = WindowInputs::channel();
            let url = format!("https://example.test/{kind}.png");
            let mut bytes = if id == MOZ {
                wide(&format!("{url}\r\nhttps://title.invalid/example.png"))
            } else {
                wide(&url)
            };
            bytes.extend(wide("https://padding.invalid/another.png"));
            let (object, _) = source(vec![(id, bytes)]);
            perform(&target(input), &object)?;
            assert_eq!(
                queue.try_iter().last().unwrap().1,
                ("drop-images".into(), 0, url)
            );
        }
        assert!(decode(&[0, 0xd8], Format::WideText).is_none());
        assert!(decode(&vec![b'x'; FIELD_LIMIT + 1], Format::Html).is_none());
        Ok(())
    }

    #[test]
    fn cancellation_and_chat_switch_read_no_payload() -> ComResult<()> {
        let (input, queue) = WindowInputs::channel();
        let target = target(input.clone());
        let (object, reads) = source(vec![(URL, wide("https://example.test/p.jpg"))]);
        let mut effect = DROPEFFECT_MOVE;
        let point = POINTL::default();
        let keys = MODIFIERKEYS_FLAGS(0);
        // SAFETY: local COM interfaces, no window or shell drag initiated.
        unsafe {
            target.DragEnter(&object, keys, point, &mut effect)?;
            assert_eq!(effect, DROPEFFECT_NONE);
            target.DragLeave()?;
            effect = DROPEFFECT_COPY;
            target.DragEnter(&object, keys, point, &mut effect)?;
            target.DragLeave()?;
            target.DragEnter(&object, keys, point, &mut effect)?;
            input.invalidate();
            target.Drop(&object, keys, point, &mut effect)?;
        }
        assert_eq!(effect, DROPEFFECT_NONE);
        assert_eq!(reads.get(), 0);
        let flags: Vec<_> = queue.try_iter().map(|(_, event)| event.1).collect();
        assert_eq!(flags, [1, 0, 1, 0]);
        Ok(())
    }
}
