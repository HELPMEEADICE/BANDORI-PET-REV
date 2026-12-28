//! Package staging, static inspection and version transactions independent of the host.
#[derive(Debug, thiserror::Error)]
pub enum PackageError {
    #[error("{0}")]
    Invalid(String),
    #[error(transparent)]
    Io(#[from] std::io::Error),
    #[error("Plugin package is not a valid ZIP archive: {0}")]
    Archive(#[from] zip::result::ZipError),
    #[error(transparent)]
    Manifest(#[from] pet_plugin_core::CoreError),
}

pub type Result<T> = std::result::Result<T, PackageError>;

fn invalid(message: impl Into<String>) -> PackageError {
    PackageError::Invalid(message.into())
}

mod signing;
pub use signing::{fingerprint, signed_document};
mod paths;
pub use paths::{safe_relative_name, sha256_directory, sha256_file};

mod archive;
pub use archive::{stage, verify_archive};

mod install;
pub use install::{
    install_record, list_installed, permission_changes, rollback, update_descriptor, Transaction,
};

mod scanner;
pub use scanner::{discover, report, scan};
mod state;
pub use state::{edit_record, Action, Store};

mod ast;
pub use ast::{python_findings, Fact};
