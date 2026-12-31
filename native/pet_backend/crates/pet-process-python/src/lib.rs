use pyo3::prelude::*;

#[cfg(windows)]
#[pyclass]
struct ParentHandle(std::os::windows::io::OwnedHandle);

#[cfg(windows)]
#[pymethods]
impl ParentHandle {
    #[new]
    fn new(pid: u32) -> PyResult<Self> {
        Ok(Self(pet_process::windows::open(pid)?))
    }
    fn wait(&self, py: Python<'_>) -> bool {
        py.detach(|| pet_process::windows::wait(&self.0))
    }
}

#[pymodule]
fn _pet_process(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("BACKEND", "rust-pet-process")?;
    #[cfg(windows)]
    module.add_class::<ParentHandle>()?;
    Ok(())
}
