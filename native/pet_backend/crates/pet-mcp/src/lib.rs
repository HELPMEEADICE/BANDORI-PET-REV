//! Bounded MCP client for the desktop and Python hosts.
pub mod codec;
mod error;
pub mod protocol;
pub mod sse;
pub use error::{Error, Result};
mod client;
mod pool;
pub mod runtime;
pub use pool::Pool;
pub mod http;
mod stdio;
pub use client::{Client, Config};
pub use tokio_util::sync::CancellationToken;
mod bundled;
pub use bundled::bundled_server;
mod scope;
pub use scope::tool_scope;
