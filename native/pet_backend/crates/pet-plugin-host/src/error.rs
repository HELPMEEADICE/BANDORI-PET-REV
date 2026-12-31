use serde_json::{json, Value};
use std::io;
use thiserror::Error;

pub type Result<T> = std::result::Result<T, Error>;

#[derive(Debug, Error)]
pub enum Error {
    #[error("{0}")]
    Internal(&'static str),
    #[error("{code}: {message}")]
    Remote { code: String, message: String },
    #[error("Plugin host disconnected")]
    Disconnected,
    #[error("Plugin operation timed out")]
    Timeout,
    #[error("Plugin host is busy")]
    Busy,
    #[error(transparent)]
    Core(#[from] pet_plugin_core::CoreError),
    #[error(transparent)]
    Package(#[from] pet_plugin_package::PackageError),
    #[error(transparent)]
    Protocol(#[from] pet_plugin_rpc::Error),
    #[error("Plugin I/O failed: {0}")]
    Io(#[from] io::Error),
}

impl Error {
    pub(crate) fn remote(code: &str, message: impl Into<String>) -> Self {
        Self::Remote {
            code: code.into(),
            message: message.into(),
        }
    }
    pub(crate) fn invalid(message: impl Into<String>) -> Self {
        Self::remote("invalid_params", message)
    }
    pub fn code(&self) -> &str {
        match self {
            Self::Internal(_) => "handler_error",
            Self::Remote { code, .. } => code,
            Self::Disconnected => "disconnected",
            Self::Timeout => "timeout",
            Self::Busy => "plugin_busy",
            Self::Core(e) => e.code,
            Self::Package(_) => "package_error",
            Self::Protocol(_) => "protocol_error",
            Self::Io(_) => "io_error",
        }
    }
    pub(crate) fn wire(&self) -> Value {
        let data = match self {
            Self::Core(e) => e.errno.map(|v| json!({"errno":v})),
            _ => None,
        };
        let message = match self {
            Self::Remote { message, .. } => message.clone(),
            _ => self.to_string(),
        };
        json!({"code":self.code(),"message":message,"data":data})
    }
}

pub(crate) fn required<'a>(data: &'a Value, key: &str) -> Result<&'a str> {
    data[key]
        .as_str()
        .filter(|s| !s.is_empty() && s.len() <= 512)
        .ok_or_else(|| Error::invalid(format!("Missing or oversized {key}")))
}

pub(crate) fn object<'a>(data: &'a Value, key: &str) -> Result<&'a Value> {
    data.get(key)
        .filter(|v| v.is_object())
        .ok_or_else(|| Error::invalid(format!("{key} must be an object")))
}

pub(crate) fn method_unknown() -> Error {
    Error::remote("method_not_found", "Unknown plugin method")
}
pub(crate) fn denied() -> Error {
    Error::remote(
        "unauthorized",
        "Plugin identity is not authorized for this operation",
    )
}
pub(crate) fn failed_job(_: tokio::task::JoinError) -> Error {
    Error::Internal("Plugin background operation did not finish")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserve_storage_errno_without_file_contents_or_paths() {
        for (code, errno) in [("storage_read_error", 13), ("storage_write_error", 5)] {
            let error = Error::Core(pet_plugin_core::CoreError {
                code,
                errno: Some(errno),
                message: "Storage failed".into(),
            });
            assert_eq!(
                error.wire(),
                json!({"code":code,"message":"Storage failed","data":{"errno":errno}})
            );
        }
    }
}
