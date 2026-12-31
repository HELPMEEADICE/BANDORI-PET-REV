use pet_agent_cli::{filesystem::Filesystem, mcp::Server};
use std::path::PathBuf;

fn main() -> Result<(), String> {
    let roots = std::env::args_os().skip(1).map(PathBuf::from);
    Server::Files(Filesystem::new(roots)?).run(std::io::stdin().lock(), std::io::stdout().lock())
}
