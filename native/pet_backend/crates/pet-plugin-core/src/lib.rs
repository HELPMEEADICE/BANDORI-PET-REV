//! Host-independent plugin data and policy. This crate owns no interpreter or Qt objects.
mod manifest;
pub use manifest::{valid_plugin_id, Manifest};

#[derive(Debug, thiserror::Error)]
#[error("{message}")]
pub struct CoreError {
    pub code: &'static str,
    pub message: String,
    pub errno: Option<i32>,
}

impl CoreError {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            errno: None,
        }
    }
}
mod registry;
pub use registry::{merge_patch, ContributionRegistry, EventRouter, ServiceRegistry};
mod lifecycle;
pub use lifecycle::{record_fault, Lifecycle, Sessions};
