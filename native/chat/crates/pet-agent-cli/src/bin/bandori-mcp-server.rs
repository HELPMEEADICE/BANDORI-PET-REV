use pet_agent_cli::mcp::Server;

fn main() -> Result<(), String> {
    Server::Pet.run(std::io::stdin().lock(), std::io::stdout().lock())
}
