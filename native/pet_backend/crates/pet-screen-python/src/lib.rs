//! Only owned native frames and small geometry objects cross the boundary.
//! The only API accepting RGB bytes is for offline fixtures and benchmarks.
use pet_screen::{Backend, Bounds, Error, Frame, Layout, Scope, Snapshot};
use pyo3::{
    exceptions::{PyPermissionError, PyRuntimeError, PyValueError},
    prelude::*,
};
use std::time::Instant;

type Rect = (i32, i32, u32, u32);
type Point = (i32, i32);

fn exception(error: Error) -> PyErr {
    match error {
        Error::PermissionDenied => PyPermissionError::new_err(error.to_string()),
        Error::InvalidDimensions | Error::InvalidCoordinates => {
            PyValueError::new_err(error.to_string())
        }
        _ => PyRuntimeError::new_err(error.to_string()),
    }
}

fn rect(b: Bounds) -> Rect {
    (b.left, b.top, b.width, b.height)
}

#[pyclass(frozen, name = "Snapshot")]
struct Metadata(Snapshot);

#[pymethods]
impl Metadata {
    #[getter]
    fn output(&self) -> (u32, u32) {
        self.0.output()
    }
    #[getter]
    fn original(&self) -> (u32, u32) {
        self.0.original()
    }
    #[getter]
    fn desktop(&self) -> Rect {
        rect(self.0.desktop())
    }

    /// Offline geometry only. Real actions use resolve_point to check the live layout.
    fn map(&self, x: i32, y: i32) -> PyResult<Point> {
        let saved = self
            .0
            .layout()
            .ok_or_else(|| exception(Error::UnsupportedPlatform))?;
        self.0.map(x, y, saved).map_err(exception)
    }
}

#[pyclass(name = "Frame")]
struct Pixels(Option<Frame>);

#[pymethods]
impl Pixels {
    fn encode(&mut self, py: Python<'_>) -> PyResult<(String, Metadata)> {
        let frame = self.take()?;
        py.detach(move || {
            let result = frame.encode()?;
            Ok((result.data_url(), Metadata(result.snapshot)))
        })
        .map_err(exception)
    }

    /// Report stage durations for synthetic inputs without exposing the pixels.
    fn _measure(&mut self, py: Python<'_>) -> PyResult<(String, Metadata, [u64; 3])> {
        let frame = self.take()?;
        py.detach(move || {
            let start = Instant::now();
            let scaled = frame.resize()?;
            let resize = Instant::now();
            let result = scaled.png()?;
            let png = Instant::now();
            let url = result.data_url();
            let durations =
                [resize - start, png - resize, png.elapsed()].map(|d| d.as_nanos() as u64);
            Ok((url, Metadata(result.snapshot), durations))
        })
        .map_err(exception)
    }
}

impl Pixels {
    fn take(&mut self) -> PyResult<Frame> {
        self.0
            .take()
            .ok_or_else(|| PyRuntimeError::new_err("Screen frame already consumed"))
    }
}

#[pyfunction]
fn grab(py: Python<'_>, limit: u32) -> PyResult<Pixels> {
    py.detach(|| Frame::capture(&Scope::Python, limit))
        .map(|f| Pixels(Some(f)))
        .map_err(exception)
}

#[pyfunction]
fn _from_rgb(
    py: Python<'_>,
    w: u32,
    h: u32,
    rgb: &[u8],
    desktop: Rect,
    limit: u32,
) -> PyResult<Pixels> {
    py.detach(|| {
        Bounds::pixels(w, h)?.raster()?;
        if rgb.len() != (w * h) as usize * 3 {
            return Err(Error::InvalidDimensions);
        }
        let (left, top, width, height) = desktop;
        let bounds = Bounds {
            left,
            top,
            width,
            height,
        }
        .checked()?;
        let layout = Layout {
            bounds,
            monitors: Vec::new(),
        };
        let pixels =
            image::RgbImage::from_raw(w, h, rgb.to_vec()).ok_or(Error::InvalidDimensions)?;
        Frame::from_rgb(Some(layout), pixels, limit).map(|f| Pixels(Some(f)))
    })
    .map_err(exception)
}

#[pyfunction(signature = (fallback=None))]
fn desktop_bounds(py: Python<'_>, fallback: Option<(i32, i32)>) -> PyResult<Rect> {
    py.detach(|| Scope::Python.display_bounds(fallback).map(rect))
        .map_err(exception)
}

#[pyfunction]
fn output_size(w: u32, h: u32, limit: u32) -> PyResult<(u32, u32)> {
    pet_screen::output_size(w, h, limit).map_err(exception)
}

#[pyfunction]
fn resolve_point(py: Python<'_>, x: i32, y: i32, snapshot: Option<&Metadata>) -> PyResult<Point> {
    py.detach(|| {
        let current = Scope::Python.current()?;
        match snapshot {
            Some(saved) => saved.0.map(x, y, &current),
            None => current.point(x, y),
        }
    })
    .map_err(exception)
}

#[cfg(windows)]
#[pyfunction]
fn with_physical_pixels(callback: &Bound<'_, PyAny>) -> PyResult<()> {
    pet_screen::with_physical_pixels(|| callback.call0().map(|_| ())).map_err(exception)?
}

#[pymodule]
fn _pet_screen(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("BACKEND", "rust-pet-screen")?;
    module.add_class::<Metadata>()?;
    module.add_class::<Pixels>()?;
    module.add_function(wrap_pyfunction!(grab, module)?)?;
    module.add_function(wrap_pyfunction!(_from_rgb, module)?)?;
    module.add_function(wrap_pyfunction!(desktop_bounds, module)?)?;
    module.add_function(wrap_pyfunction!(output_size, module)?)?;
    module.add_function(wrap_pyfunction!(resolve_point, module)?)?;
    #[cfg(windows)]
    module.add_function(wrap_pyfunction!(with_physical_pixels, module)?)?;
    Ok(())
}
