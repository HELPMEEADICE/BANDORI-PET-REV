//! Resolve input preferences against the same PortAudio snapshot used to record.
//! A device index is local to that snapshot. Never persist it as a preference.
use super::{load_error, GetDeviceInfo, CONTROL};
use libloading::Library;
use std::{
    ffi::{c_char, c_int, CStr},
    marker::PhantomData,
    path::{Path, PathBuf},
    rc::Rc,
    time::Duration,
};

type Control = unsafe extern "C" fn() -> c_int;
type HostInfo = unsafe extern "C" fn(c_int) -> *const HostApi;

#[repr(C)]
struct HostApi {
    version: c_int,
    kind: c_int,
    name: *const c_char,
    count: c_int,
    default_input: c_int,
    default_output: c_int,
}

/// Own one PortAudio initialization. End it on its original thread (Windows
/// COM) so the next session can see hot-plugged devices and default changes.
/// PortAudio keeps a reference count while playback and recording overlap.
pub struct AudioSession {
    library: Library,
    path: PathBuf,
    terminate: Control,
    _thread: PhantomData<Rc<()>>,
}

#[derive(Debug)]
pub struct Microphone {
    pub id: String,
    pub name: String,
    index: c_int,
}

impl AudioSession {
    /// # Safety
    /// The handle and path must both refer to the same trusted PortAudio v19 library.
    pub unsafe fn initialize(library: Library, path: PathBuf) -> Result<Self, String> {
        let _control = CONTROL.lock().unwrap();
        // SAFETY: Both functions are part of the supplied PortAudio ABI.
        let (start, terminate) = unsafe {
            (
                *library
                    .get::<Control>(b"Pa_Initialize\0")
                    .map_err(load_error)?,
                *library
                    .get::<Control>(b"Pa_Terminate\0")
                    .map_err(load_error)?,
            )
        };
        let status = unsafe { start() };
        if status != 0 {
            return Err(format!("初始化录音与播放设备失败：{status}"));
        }
        Ok(Self {
            library,
            path,
            terminate,
            _thread: PhantomData,
        })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Return actual recording endpoints only. This never opens a stream.
    pub fn microphones(&self) -> Result<Vec<Microphone>, String> {
        let _control = CONTROL.lock().unwrap();
        let library = &self.library;
        let mut inputs = Vec::new();
        // SAFETY: The initialized library owns the device and host records.
        // Copy all strings before releasing CONTROL or ending this session.
        unsafe {
            let count = library
                .get::<Control>(b"Pa_GetDeviceCount\0")
                .map_err(load_error)?();
            if count < 0 {
                return Err(format!("获取录音设备失败：PortAudio {count}"));
            }
            let info = library
                .get::<GetDeviceInfo>(b"Pa_GetDeviceInfo\0")
                .map_err(load_error)?;
            let host_info = library
                .get::<HostInfo>(b"Pa_GetHostApiInfo\0")
                .map_err(load_error)?;
            let mut wasapi = false;
            for index in 0..count {
                let Some(device) = info(index).as_ref() else {
                    continue;
                };
                let Some(host) = host_info(device.host_api).as_ref() else {
                    continue;
                };
                wasapi |= host.kind == WASAPI;
                if device.max_input_channels <= 0 || device.name.is_null() {
                    continue;
                }
                let name = CStr::from_ptr(device.name)
                    .to_string_lossy()
                    .trim()
                    .to_owned();
                if name.is_empty() {
                    continue;
                }
                #[cfg(not(windows))]
                let endpoint = None;
                #[cfg(windows)]
                let endpoint = if host.kind == WASAPI {
                    match wasapi_endpoint(library, index) {
                        Endpoint::Capture(id) => Some(id),
                        Endpoint::Skip => continue,
                        Endpoint::Unsupported => None,
                    }
                } else {
                    None
                };
                inputs.push(Input {
                    index,
                    name,
                    host: host.kind,
                    endpoint,
                });
            }
            Ok(choices(inputs, wasapi))
        }
    }

    /// As with stream_microphone, supply normalized mono 16 kHz chunks.
    pub fn stream_microphone(
        &self,
        preference: &str,
        max_seconds: f64,
        wait_for_stop: impl FnMut(Duration) -> bool,
        on_chunk: impl FnMut(Vec<f32>) -> Result<(), String>,
    ) -> Result<(), String> {
        let device = if preference == "default" {
            None
        } else {
            let mic = self
                .microphones()?
                .into_iter()
                .find(|m| m.id == preference)
                .ok_or("所选麦克风不可用，请在语音识别设置中刷新列表或选择其他录音设备")?;
            Some(mic.index)
        };
        // SAFETY: The session retains the initialized library throughout the
        // recording, including every sample rate and channel count retry.
        unsafe {
            crate::streaming::stream_input(&self.path, device, max_seconds, wait_for_stop, on_chunk)
        }
    }
}

impl Drop for AudioSession {
    fn drop(&mut self) {
        let _control = CONTROL.lock().unwrap();
        // SAFETY: Balance this session's successful initialize exactly once.
        unsafe {
            (self.terminate)();
        }
    }
}

const WASAPI: c_int = 13;

struct Input {
    index: c_int,
    name: String,
    host: c_int,
    endpoint: Option<String>,
}

fn choices(mut inputs: Vec<Input>, wasapi: bool) -> Vec<Microphone> {
    // MME, DirectSound and WDM-KS duplicate the same Windows endpoints and
    // may also list aliases, disconnected jacks or speaker loopback pins.
    if wasapi {
        inputs.retain(|input| input.host == WASAPI);
    }
    let mut result = Vec::new();
    for (i, mic) in inputs.iter().enumerate() {
        let matches = |other: &&Input| other.name == mic.name;
        let ordinal = inputs[..i].iter().filter(matches).count() + 1;
        let name = if ordinal > 1 || inputs[i + 1..].iter().any(|x| x.name == mic.name) {
            format!("{} ({ordinal})", mic.name)
        } else {
            mic.name.clone()
        };
        let id = match &mic.endpoint {
            Some(id) => format!("mic:wasapi:{id}"),
            None => {
                let n = inputs[..i]
                    .iter()
                    .filter(matches)
                    .filter(|other| other.host == mic.host)
                    .count();
                format!("mic:{}:{n}:{}", mic.host, mic.name)
            }
        };
        result.push(Microphone {
            id,
            name,
            index: mic.index,
        });
    }
    result
}

#[cfg(windows)]
enum Endpoint {
    Capture(String),
    Skip,
    Unsupported,
}

#[cfg(windows)]
fn wasapi_endpoint(library: &Library, index: c_int) -> Endpoint {
    use std::{ffi::c_void, ptr};
    use windows::{
        core::Interface,
        Win32::{
            Media::Audio::{eCapture, IMMDevice, IMMEndpoint},
            System::Com::CoTaskMemFree,
        },
    };
    type GetDevice = unsafe extern "C" fn(c_int, *mut *mut c_void) -> c_int;
    // SAFETY: PaWasapi_GetIMMDevice lends its COM pointer for the lifetime of
    // this inventory. Only the string returned by GetId belongs to us.
    unsafe {
        let Ok(device) = library.get::<GetDevice>(b"PaWasapi_GetIMMDevice\0") else {
            return Endpoint::Unsupported;
        };
        let mut raw = ptr::null_mut();
        if device(index, &mut raw) != 0 {
            return Endpoint::Skip;
        }
        let Some(endpoint) = IMMDevice::from_raw_borrowed(&raw) else {
            return Endpoint::Skip;
        };
        // A WASAPI loopback device advertises input channels but wraps a
        // render endpoint. Never let it masquerade as a physical microphone.
        if !matches!(endpoint.cast::<IMMEndpoint>().and_then(|e| e.GetDataFlow()), Ok(flow) if flow == eCapture)
        {
            return Endpoint::Skip;
        }
        let Ok(id) = endpoint.GetId() else {
            return Endpoint::Skip;
        };
        let value = id.to_string();
        CoTaskMemFree(Some(id.0.cast()));
        match value {
            Ok(id) if !id.is_empty() => Endpoint::Capture(id),
            _ => Endpoint::Skip,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mic(index: c_int, host: c_int, name: &str, endpoint: Option<&str>) -> Input {
        Input {
            index,
            host,
            name: name.into(),
            endpoint: endpoint.map(String::from),
        }
    }

    #[test]
    fn wasapi_suppresses_legacy_aliases_even_when_only_outputs_are_present() {
        let legacy = || vec![mic(0, 2, "Sound Mapper", None), mic(1, 1, "Array", None)];
        assert!(choices(legacy(), true).is_empty());
        let mut devices = legacy();
        devices.push(mic(5, WASAPI, "Array", Some("internal")));
        let choices = choices(devices, true);
        assert_eq!(choices.len(), 1);
        assert_eq!(choices[0].index, 5);
        assert_eq!(choices[0].name, "Array");
    }

    #[test]
    fn wasapi_preference_survives_rename_and_reorder_but_not_replacement() {
        let old = choices(
            vec![
                mic(4, WASAPI, "USB", Some("a")),
                mic(6, WASAPI, "USB", Some("b")),
            ],
            true,
        );
        assert_ne!(old[0].id, old[1].id);
        assert_ne!(old[0].name, old[1].name);
        let new = choices(
            vec![
                mic(4, WASAPI, "Desk", Some("b")),
                mic(6, WASAPI, "USB", Some("c")),
            ],
            true,
        );
        assert_eq!(old[1].id, new[0].id);
        assert!(new.iter().all(|mic| mic.id != old[0].id));
    }

    #[test]
    fn portable_ids_only_count_matching_devices_on_the_same_host() {
        let old = choices(
            vec![mic(0, 8, "桌面", None), mic(1, 8, "桌面", None)],
            false,
        );
        let new = choices(
            vec![
                mic(0, 12, "桌面", None),
                mic(1, 8, "Other", None),
                mic(2, 8, "桌面", None),
                mic(3, 8, "桌面", None),
            ],
            false,
        );
        assert_ne!(new[0].id, old[0].id);
        assert_ne!(old[0].id, old[1].id);
        assert_eq!(new[2].id, old[0].id);
        assert_eq!(new[3].id, old[1].id);
    }
}
