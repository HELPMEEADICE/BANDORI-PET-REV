//! Bounded MCP client for the desktop and Python hosts.
pub mod codec;
mod error;
pub mod protocol;
pub mod sse;
pub use error::{Error, Result};
mod client;
pub mod http;
mod stdio;
pub use client::{Client, Config};
pub use tokio_util::sync::CancellationToken;
