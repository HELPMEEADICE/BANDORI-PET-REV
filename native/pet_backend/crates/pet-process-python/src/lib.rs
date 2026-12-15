use pyo3::prelude::*;

#[pyclass]
struct Lifecycle(pet_process::Lifecycle);

#[pymethods]
impl Lifecycle {
    #[new]
    fn new() -> Self {
        Self(Default::default())
    }
    fn register(&mut self, token: usize) -> bool {
        self.0.register(token)
    }
    fn retire(&mut self, token: usize) -> bool {
        self.0.retire(token)
    }
    fn escalate(&mut self, token: usize) -> bool {
        self.0.escalate(token)
    }
    fn begin_reap(&mut self, token: usize) -> bool {
        self.0.begin_reap(token)
    }
    fn release(&mut self, token: usize) {
        self.0.release(token)
    }
    fn shutdown(&mut self) -> bool {
        self.0.shutdown()
    }
    fn drain(&mut self, busy: bool) -> bool {
        self.0.drain(busy)
    }
    #[getter]
    fn forced(&self) -> bool {
        self.0.forced()
    }
}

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
    module.add_class::<Lifecycle>()
}
