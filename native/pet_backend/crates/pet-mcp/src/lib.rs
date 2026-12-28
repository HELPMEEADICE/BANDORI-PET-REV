//! Bounded MCP client for the desktop and Python hosts.
pub mod codec;
pub mod protocol;
pub mod sse;
mod error;
pub use error::{Error, Result};
