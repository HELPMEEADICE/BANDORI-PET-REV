use std::ffi::{c_char, c_int, c_void, CStr};
use std::ptr::{self, NonNull};

type Count = i64;

#[derive(Default)]
#[repr(C)]
struct FileInfo {
    frames: Count,
    sample_rate: c_int,
    channels: c_int,
    format: c_int,
    sections: c_int,
    seekable: c_int,
}

#[repr(C)]
struct VirtualIo {
    len: unsafe extern "C" fn(*mut c_void) -> Count,
    seek: unsafe extern "C" fn(Count, c_int, *mut c_void) -> Count,
    read: unsafe extern "C" fn(*mut c_void, Count, *mut c_void) -> Count,
    write: unsafe extern "C" fn(*const c_void, Count, *mut c_void) -> Count,
    tell: unsafe extern "C" fn(*mut c_void) -> Count,
}

type OpenVirtual =
    unsafe extern "C" fn(*mut VirtualIo, c_int, *mut FileInfo, *mut c_void) -> *mut c_void;
type ReadFrames = unsafe extern "C" fn(*mut c_void, *mut f32, Count) -> Count;
type FileOperation = unsafe extern "C" fn(*mut c_void) -> c_int;
type ErrorText = unsafe extern "C" fn(*mut c_void) -> *const c_char;

pub struct SndFileApi {
    open_virtual: OpenVirtual,
    read_frames: ReadFrames,
    close: FileOperation,
    error: FileOperation,
    error_text: ErrorText,
}

pub struct DecodedAudio {
    pub sample_rate: u32,
    pub channels: usize,
    pub samples: Vec<f32>,
}

impl SndFileApi {
    /// # Safety
    /// The addresses must be the five libsndfile functions in the declared
    /// order. The caller must keep that library loaded for this object's life.
    pub unsafe fn from_addresses(addresses: [usize; 5]) -> Self {
        let [open_virtual, read_frames, close, error, error_text] = addresses;
        unsafe {
            Self {
                open_virtual: std::mem::transmute::<usize, OpenVirtual>(open_virtual),
                read_frames: std::mem::transmute::<usize, ReadFrames>(read_frames),
                close: std::mem::transmute::<usize, FileOperation>(close),
                error: std::mem::transmute::<usize, FileOperation>(error),
                error_text: std::mem::transmute::<usize, ErrorText>(error_text),
            }
        }
    }

    pub fn decode(&self, bytes: &[u8]) -> Result<DecodedAudio, String> {
        let mut input = Input { bytes, offset: 0 };
        let mut io = VirtualIo {
            len,
            seek,
            read,
            write,
            tell,
        };
        let mut info = FileInfo::default();
        // SAFETY: The borrowed byte input and virtual-I/O table outlive the
        // file. C calls are synchronous, and the handle is opened read-only.
        let file = unsafe {
            (self.open_virtual)(&mut io, 0x10, &mut info, ptr::from_mut(&mut input).cast())
        };
        let Some(file) = NonNull::new(file) else {
            return Err("Invalid or unsupported audio data".into());
        };
        let file = OpenFile { api: self, file };
        let channels = usize::try_from(info.channels).map_err(|_| "Invalid audio channels")?;
        let sample_rate =
            u32::try_from(info.sample_rate).map_err(|_| "Invalid audio sample rate")?;
        if channels == 0 || sample_rate == 0 || info.frames < 0 {
            return Err("Invalid decoded audio layout".into());
        }

        let mut frames_left = info.frames;
        let mut samples: Vec<f32> = Vec::new();
        while frames_left > 0 {
            let frames = frames_left.min(8192);
            let capacity = (frames as usize)
                .checked_mul(channels)
                .ok_or("Invalid audio size")?;
            samples
                .try_reserve(capacity)
                .map_err(|_| "Cannot allocate decoded audio")?;
            // SAFETY: The spare capacity can hold the requested interleaved
            // float samples, and libsndfile initializes only the frames read.
            let frames_read = unsafe {
                (self.read_frames)(
                    file.file.as_ptr(),
                    samples.spare_capacity_mut().as_mut_ptr().cast(),
                    frames,
                )
            };
            let error = unsafe { (self.error)(file.file.as_ptr()) };
            if error != 0 {
                // SAFETY: The live handle owns this NUL-terminated error text.
                let message = unsafe { CStr::from_ptr((self.error_text)(file.file.as_ptr())) };
                return Err(message.to_string_lossy().into_owned());
            }
            if !(0..=frames).contains(&frames_read) {
                return Err("Invalid audio frame count".into());
            }
            unsafe { samples.set_len(samples.len() + frames_read as usize * channels) };
            if frames_read < frames {
                break;
            }
            frames_left -= frames_read;
        }
        Ok(DecodedAudio {
            sample_rate,
            channels,
            samples,
        })
    }
}

struct OpenFile<'a> {
    api: &'a SndFileApi,
    file: NonNull<c_void>,
}

impl Drop for OpenFile<'_> {
    fn drop(&mut self) {
        // SAFETY: This owns the open handle and closes it exactly once.
        unsafe { (self.api.close)(self.file.as_ptr()) };
    }
}

struct Input<'a> {
    bytes: &'a [u8],
    offset: usize,
}

unsafe extern "C" fn len(user: *mut c_void) -> Count {
    let input = unsafe { &*user.cast::<Input<'_>>() };
    input.bytes.len() as Count
}

unsafe extern "C" fn tell(user: *mut c_void) -> Count {
    unsafe { (*user.cast::<Input<'_>>()).offset as Count }
}

unsafe extern "C" fn seek(offset: Count, whence: c_int, user: *mut c_void) -> Count {
    let input = unsafe { &mut *user.cast::<Input<'_>>() };
    let base = match whence {
        0 => 0,
        1 => input.offset,
        2 => input.bytes.len(),
        _ => return -1,
    };
    let Some(next) = (base as Count)
        .checked_add(offset)
        .filter(|&offset| offset >= 0)
    else {
        return -1;
    };
    let Ok(next_offset) = usize::try_from(next) else {
        return -1;
    };
    input.offset = next_offset;
    next
}

unsafe extern "C" fn read(dest: *mut c_void, count: Count, user: *mut c_void) -> Count {
    let input = unsafe { &mut *user.cast::<Input<'_>>() };
    let Some(remaining) = input.bytes.get(input.offset..) else {
        return 0;
    };
    let count = remaining.len().min(usize::try_from(count).unwrap_or(0));
    if count > 0 {
        // SAFETY: libsndfile supplies writable storage of at least count bytes.
        unsafe { ptr::copy_nonoverlapping(remaining.as_ptr(), dest.cast(), count) };
        input.offset += count;
    }
    count as Count
}

unsafe extern "C" fn write(_source: *const c_void, _count: Count, _user: *mut c_void) -> Count {
    0
}
