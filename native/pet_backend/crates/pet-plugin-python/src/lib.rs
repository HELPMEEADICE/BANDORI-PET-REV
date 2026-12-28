use pyo3::prelude::*;

#[pymodule]
fn _pet_plugin(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("BACKEND", "rust-pet-plugin")
}
