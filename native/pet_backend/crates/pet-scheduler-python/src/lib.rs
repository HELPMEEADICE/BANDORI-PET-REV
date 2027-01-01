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

#[pymodule]
fn _pet_scheduler(module: &Bound<'_, PyModule>) -> PyResult<()> {
    care::register(module)?;
    module.add("BACKEND", "rust-pet-scheduler")?;
    module.add_function(wrap_pyfunction!(alarm_day, module)?)?;
    module.add_function(wrap_pyfunction!(proactive_delay, module)?)
}

mod care;
