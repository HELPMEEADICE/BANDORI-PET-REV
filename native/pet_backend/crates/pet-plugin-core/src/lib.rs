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
pub use lifecycle::{record_fault, record_worker_fault, Lifecycle, Sessions};
mod permissions;
pub use permissions::{
    grant_subset, network_allowed, origin_matches, permission_allowed, require_event,
    require_permission, GrantNode,
};
mod paths;
pub use paths::{resolve_path, storage_path};
mod storage;
pub use storage::{load_state, lock_state, read_storage, save_state, storage_call};
mod temporary;
pub use temporary::TemporaryFiles;
mod redaction;
pub use redaction::{is_sensitive_key, redact_secrets, restore_secrets};
mod eligibility;
pub use eligibility::{can_enable, native_enabled};
