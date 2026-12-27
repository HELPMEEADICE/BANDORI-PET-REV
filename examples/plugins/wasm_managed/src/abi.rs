//! The worker owns the lifetime of both JSON buffers and releases each via bandori_free.
use serde_json::{json, Value};
use std::{ptr, slice};

#[link(wasm_import_module = "bandori")]
unsafe extern "C" {
    #[link_name = "call"]
    fn host_call(request: *const u8, len: usize, output: *mut u8, capacity: usize) -> usize;
}

pub fn call(method: &str, params: Value) -> Result<Value, String> {
    let request = json!({"method": method, "params": params}).to_string();
    let mut output = vec![0; 2 * 1024 * 1024];
    // The host reads the request and writes at most output.len() bytes synchronously.
    let len = unsafe {
        host_call(
            request.as_ptr(),
            request.len(),
            output.as_mut_ptr(),
            output.len(),
        )
    };
    let mut response: Value = serde_json::from_slice(&output[..len]).map_err(|e| e.to_string())?;
    if let Some(error) = response.get("error") {
        return Err(format!("{method} failed: {error}"));
    }
    response
        .get_mut("result")
        .map(Value::take)
        .ok_or_else(|| format!("Invalid response from {method}"))
}

#[unsafe(no_mangle)]
pub extern "C" fn bandori_alloc(len: usize) -> *mut u8 {
    Box::into_raw(vec![0u8; len].into_boxed_slice()).cast()
}

/// # Safety
/// The worker passes an unreleased allocation returned by this module and its original length.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bandori_free(ptr: *mut u8, len: usize) {
    drop(unsafe { Box::from_raw(ptr::slice_from_raw_parts_mut(ptr, len)) });
}

/// # Safety
/// The worker keeps the input from bandori_alloc valid and immutable for this call.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bandori_handle(ptr: *const u8, len: usize) -> u64 {
    let input = unsafe { slice::from_raw_parts(ptr, len) };
    let message = serde_json::from_slice(input).expect("invalid worker JSON");
    let output = super::handle(message)
        .to_string()
        .into_bytes()
        .into_boxed_slice();
    let len = output.len() as u64;
    let ptr = Box::into_raw(output) as *mut u8;
    ((ptr as u64) << 32) | len
}
