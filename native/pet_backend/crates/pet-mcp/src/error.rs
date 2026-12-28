pub type Result<T> = std::result::Result<T, Error>;

#[derive(Debug, Clone, thiserror::Error)]
pub enum Error {
    #[error("{0}")]
    Protocol(&'static str),
    #[error("MCP JSON-RPC error")]
    Rpc(serde_json::Value),
    #[error("MCP request cancelled")]
    Cancelled,
    #[error("MCP request timed out: {0}")]
    Timeout(&'static str),
    #[error("MCP client closed")]
    Closed,
    #[error("MCP server process could not be started ({0})")]
    Spawn(std::io::ErrorKind),
    #[error("Too many pending MCP requests")]
    Busy,
    #[error("MCP HTTP status {0}")]
    Http(u16),
    #[error("MCP network request failed")]
    Network,
}
