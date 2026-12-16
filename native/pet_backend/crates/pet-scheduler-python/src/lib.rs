use pyo3::prelude::*;

#[pyfunction]
fn alarm_day(
    weekday: u8,
    minute: u16,
    target: u16,
    days: Vec<u8>,
    date_offset: Option<i32>,
) -> Option<i32> {
    pet_scheduler::alarm_day(weekday, minute, target, &days, date_offset)
}

#[pyfunction]
fn proactive_delay(minute: u16, second: u8, interval: u16, start: u16, end: u16) -> u32 {
    pet_scheduler::proactive_delay(minute, second, interval, start, end)
}

#[pyfunction]
fn in_window(now: u16, start: u16, end: u16) -> bool {
    pet_scheduler::in_window(now, start, end)
}

#[pyfunction]
fn advance(focusing: bool, completed: u8, repeats: u8) -> (&'static str, u16) {
    pet_scheduler::advance(focusing, completed, repeats)
}

#[pymodule]
fn _pet_scheduler(module: &Bound<'_, PyModule>) -> PyResult<()> {
    care::register(module)?;
    module.add("BACKEND", "rust-pet-scheduler")?;
    module.add_function(wrap_pyfunction!(alarm_day, module)?)?;
    module.add_function(wrap_pyfunction!(proactive_delay, module)?)?;
    module.add_function(wrap_pyfunction!(in_window, module)?)?;
    module.add_function(wrap_pyfunction!(advance, module)?)
}

mod care;
