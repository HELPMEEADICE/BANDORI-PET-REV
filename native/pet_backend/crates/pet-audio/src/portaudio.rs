use libloading::Library;
use std::ffi::{c_char, c_double, c_int, c_ulong, c_void, CStr};
use std::path::Path;
use std::ptr::{self, NonNull};
use std::sync::Mutex;

mod microphones;
pub use microphones::{AudioSession, Microphone};

const PA_FLOAT32: c_ulong = 1;
pub(crate) const PA_CONTINUE: c_int = 0;
pub(crate) const PA_COMPLETE: c_int = 1;

// ASR and TTS can open and close streams from different Qt threads. PortAudio
// requires callers to serialize its control calls. Device callbacks never take this lock.
static CONTROL: Mutex<()> = Mutex::new(());

pub(crate) type StreamCallback = unsafe extern "C" fn(
    *const c_void,
    *mut c_void,
    c_ulong,
    *const c_void,
    c_ulong,
    *mut c_void,
) -> c_int;

type OpenDefaultStream = unsafe extern "C" fn(
    *mut *mut c_void,
    c_int,
    c_int,
    c_ulong,
    c_double,
    c_ulong,
    StreamCallback,
    *mut c_void,
) -> c_int;
type StreamOperation = unsafe extern "C" fn(*mut c_void) -> c_int;
type ErrorText = unsafe extern "C" fn(c_int) -> *const c_char;
type GetDefaultDevice = unsafe extern "C" fn() -> c_int;
type GetDeviceInfo = unsafe extern "C" fn(c_int) -> *const DeviceInfo;
type OpenStream = unsafe extern "C" fn(
    *mut *mut c_void,
    *const StreamParameters,
    *const StreamParameters,
    c_double,
    c_ulong,
    c_ulong,
    StreamCallback,
    *mut c_void,
) -> c_int;

#[repr(C)]
struct DeviceInfo {
    version: c_int,
    name: *const c_char,
    host_api: c_int,
    max_input_channels: c_int,
    max_output_channels: c_int,
    low_input_latency: c_double,
    low_output_latency: c_double,
    high_input_latency: c_double,
    high_output_latency: c_double,
    sample_rate: c_double,
}

#[repr(C)]
struct StreamParameters {
    device: c_int,
    channels: c_int,
    format: c_ulong,
    latency: c_double,
    host_info: *mut c_void,
}

struct PortAudio {
    library: Option<Library>,
    open_default_stream: OpenDefaultStream,
    start_stream: StreamOperation,
    is_stream_active: StreamOperation,
    close_stream: StreamOperation,
    error_text: ErrorText,
}

impl PortAudio {
    unsafe fn load(path: &Path) -> Result<Self, String> {
        // SAFETY: The caller supplies the initialized PortAudio library. Keep
        // the handle alive for every stream and every use of its symbols.
        let library = unsafe { Library::new(path) }.map_err(|err| err.to_string())?;
        unsafe {
            Ok(Self {
                open_default_stream: *library.get(b"Pa_OpenDefaultStream\0").map_err(load_error)?,
                start_stream: *library.get(b"Pa_StartStream\0").map_err(load_error)?,
                is_stream_active: *library.get(b"Pa_IsStreamActive\0").map_err(load_error)?,
                close_stream: *library.get(b"Pa_CloseStream\0").map_err(load_error)?,
                error_text: *library.get(b"Pa_GetErrorText\0").map_err(load_error)?,
                library: Some(library),
            })
        }
    }

    fn check(&self, code: c_int) -> Result<(), String> {
        if code >= 0 {
            return Ok(());
        }
        // SAFETY: Pa_GetErrorText returns a static, NUL-terminated string.
        let message = unsafe { CStr::from_ptr((self.error_text)(code)) };
        Err(format!("{} [PortAudio {code}]", message.to_string_lossy()))
    }

    // Called under CONTROL. Use the driver's own interactive buffering
    // recommendation on the requested device. In particular, avoid
    // leaving a large final input block on the device when dictation stops.
    fn try_open_interactive(
        &self,
        stream: &mut *mut c_void,
        (input, output): (c_int, c_int),
        input_device: Option<c_int>,
        rate: u32,
        callback: StreamCallback,
        context: *mut c_void,
    ) -> Option<c_int> {
        let library = self.library.as_ref()?;
        // SAFETY: The open PortAudio library and callback context are retained
        // by the stream. These symbols and layouts are defined by portaudio.h.
        unsafe {
            let device = match (input_device, input, output) {
                (Some(index), 1.., 0) => index,
                (None, 1.., 0) => library
                    .get::<GetDefaultDevice>(b"Pa_GetDefaultInputDevice\0")
                    .ok()?(),
                (None, 0, 1..) => library
                    .get::<GetDefaultDevice>(b"Pa_GetDefaultOutputDevice\0")
                    .ok()?(),
                _ => return None,
            };
            let get_info = library.get::<GetDeviceInfo>(b"Pa_GetDeviceInfo\0").ok()?;
            let open = library.get::<OpenStream>(b"Pa_OpenStream\0").ok()?;
            if device < 0 {
                return None;
            }
            let info = get_info(device).as_ref()?;
            let (latency, high) = if input > 0 {
                (info.low_input_latency, info.high_input_latency)
            } else {
                (info.low_output_latency, info.high_output_latency)
            };
            if !latency.is_finite() || latency < 0.0 || (input_device.is_none() && latency >= high)
            {
                return None;
            }
            let parameters = StreamParameters {
                device,
                channels: input.max(output),
                format: PA_FLOAT32,
                latency,
                host_info: ptr::null_mut(),
            };
            let code = open(
                stream,
                if input > 0 { &parameters } else { ptr::null() },
                if output > 0 { &parameters } else { ptr::null() },
                f64::from(rate),
                0,
                0,
                callback,
                context,
            );
            (code == 0 || input_device.is_some()).then_some(code)
        }
    }
}

fn load_error(error: libloading::Error) -> String {
    error.to_string()
}

pub(crate) struct Stream<T> {
    api: PortAudio,
    stream: Option<NonNull<c_void>>,
    data: Option<NonNull<T>>,
}

// SAFETY: Only the stream owner controls the handle. All PortAudio control
// calls are serialized, and the callback context itself can cross threads.
unsafe impl<T: Send> Send for Stream<T> {}

impl<T> Stream<T> {
    /// `callback` may use its context while the stream is open and must access
    /// it as a `T`. `path` must identify the initialized PortAudio library.
    pub(crate) unsafe fn open(
        path: &Path,
        sample_rate: u32,
        input_channels: c_int,
        output_channels: c_int,
        input_device: Option<c_int>,
        callback: StreamCallback,
        data: T,
    ) -> Result<Self, String> {
        let api = unsafe { PortAudio::load(path) }?;
        let mut result = Self {
            api,
            stream: None,
            data: Some(NonNull::from(Box::leak(Box::new(data)))),
        };
        let mut stream = ptr::null_mut();
        // SAFETY: The boxed callback state stays alive until the stream closes.
        let code = {
            let _control = CONTROL.lock().unwrap();
            let context = result.data.unwrap().as_ptr().cast();
            let interactive = result.api.try_open_interactive(
                &mut stream,
                (input_channels, output_channels),
                input_device,
                sample_rate,
                callback,
                context,
            );
            if input_device.is_some() {
                // Never fall through to a different mic if an explicit open fails.
                interactive.ok_or("无法打开所选麦克风，请刷新录音设备列表")?
            } else {
                interactive.unwrap_or_else(|| {
                    stream = ptr::null_mut();
                    unsafe {
                        (result.api.open_default_stream)(
                            &mut stream,
                            input_channels,
                            output_channels,
                            PA_FLOAT32,
                            f64::from(sample_rate),
                            0,
                            callback,
                            context,
                        )
                    }
                })
            }
        };
        result.api.check(code)?;
        result.stream = Some(NonNull::new(stream).ok_or("PortAudio returned no stream")?);
        Ok(result)
    }

    pub(crate) fn start(&mut self) -> Result<(), String> {
        let stream = self.stream.ok_or("PortAudio stream already closed")?;
        let _control = CONTROL.lock().unwrap();
        // SAFETY: Only successfully opened streams reach this point.
        self.api
            .check(unsafe { (self.api.start_stream)(stream.as_ptr()) })
    }

    pub(crate) fn is_active(&self) -> Result<bool, String> {
        let stream = self.stream.ok_or("PortAudio stream already closed")?;
        let _control = CONTROL.lock().unwrap();
        // SAFETY: Only the stream owner manages the open handle.
        let active = unsafe { (self.api.is_stream_active)(stream.as_ptr()) };
        self.api.check(active)?;
        Ok(active != 0)
    }

    pub(crate) fn into_context(mut self) -> Result<Box<T>, String> {
        self.close()?;
        // SAFETY: Pa_CloseStream has stopped all callbacks; take back the box.
        Ok(unsafe { Box::from_raw(self.data.take().unwrap().as_ptr()) })
    }

    fn close(&mut self) -> Result<(), String> {
        let Some(stream) = self.stream.take() else {
            return Ok(());
        };
        let _control = CONTROL.lock().unwrap();
        // SAFETY: This owns the valid stream and closes it exactly once.
        let result = self
            .api
            .check(unsafe { (self.api.close_stream)(stream.as_ptr()) });
        if result.is_err() {
            // The host may still use the callback state if it failed to close.
            self.data = None;
            std::mem::forget(self.api.library.take());
        }
        result
    }
}

impl<T> Drop for Stream<T> {
    fn drop(&mut self) {
        let _ = self.close();
        if let Some(data) = self.data.take() {
            // SAFETY: No stream was opened, or it has finished all callbacks.
            drop(unsafe { Box::from_raw(data.as_ptr()) });
        }
    }
}
