//! Sync host entry point. Async hosts use Client on their existing runtime.
use crate::{Error, Pool, Result};
use std::{sync::OnceLock, time::Duration};
use tokio::runtime::Runtime;

pub struct Host {
    pub pool: Pool,
    pub runtime: Runtime,
}

static HOST: OnceLock<Result<Host>> = OnceLock::new();

pub fn host() -> Result<&'static Host> {
    HOST.get_or_init(|| {
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .thread_name("pet-mcp")
            .enable_all()
            .build()
            .map_err(|_| Error::Protocol("MCP runtime unavailable"))?;
        runtime.spawn(async {
            loop {
                tokio::time::sleep(Duration::from_secs(30)).await;
                if let Some(Ok(host)) = HOST.get() {
                    host.pool.reap(Duration::from_secs(300));
                }
            }
        });
        Ok(Host {
            pool: Pool::default(),
            runtime,
        })
    })
    .as_ref()
    .map_err(Clone::clone)
}

pub fn close_all() {
    if let Some(Ok(host)) = HOST.get() {
        host.runtime.block_on(host.pool.close_all());
    }
}
