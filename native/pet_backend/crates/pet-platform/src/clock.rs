//! Compare imported operation IDs with Python time.perf_counter_ns() on this
//! machine. The Unix epoch changes on clock adjustment and cannot be used.
#[cfg(windows)]
pub fn monotonic_ns() -> Option<u64> {
    use windows_sys::Win32::System::Performance::{
        QueryPerformanceCounter, QueryPerformanceFrequency,
    };
    let (mut ticks, mut frequency) = (0, 0);
    // SAFETY: both functions write a single signed 64-bit output.
    if unsafe {
        QueryPerformanceFrequency(&mut frequency) == 0 || QueryPerformanceCounter(&mut ticks) == 0
    } || frequency <= 0
        || ticks < 0
    {
        return None;
    }
    u64::try_from(ticks as u128 * 1_000_000_000 / frequency as u128).ok()
}

#[cfg(any(target_os = "linux", target_os = "macos"))]
pub fn monotonic_ns() -> Option<u64> {
    let mut now = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    #[cfg(target_os = "linux")]
    let clock = libc::CLOCK_MONOTONIC;
    // Darwin's uptime clock uses the same timebase as mach_absolute_time.
    #[cfg(target_os = "macos")]
    let clock = libc::CLOCK_UPTIME_RAW;
    // SAFETY: the output is an initialized writable timespec.
    if unsafe { libc::clock_gettime(clock, &mut now) } != 0 {
        return None;
    }
    u64::try_from(now.tv_sec)
        .ok()?
        .checked_mul(1_000_000_000)?
        .checked_add(now.tv_nsec as u64)
}

#[cfg(test)]
#[test]
fn clock_ticks_forward() {
    let a = monotonic_ns();
    std::thread::sleep(std::time::Duration::from_millis(2));
    assert!(a.is_some() && monotonic_ns() > a);
}
