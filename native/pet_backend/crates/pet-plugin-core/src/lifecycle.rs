use crate::CoreError;
use std::collections::HashMap;

#[derive(Debug, PartialEq, Eq)]
enum Phase {
    Starting,
    Ready,
    Stopping,
}

/// Runtime phases are independent of the persisted "enabled" preference.
/// An absent worker is stopped. Re-registering is possible only after finish.
#[derive(Default)]
pub struct Lifecycle {
    workers: HashMap<String, Phase>,
}

impl Lifecycle {
    pub fn start(&mut self, plugin: &str) -> bool {
        if self.workers.contains_key(plugin) {
            return false;
        }
        self.workers.insert(plugin.into(), Phase::Starting);
        true
    }
    pub fn ready(&mut self, plugin: &str) -> bool {
        if let Some(phase @ Phase::Starting) = self.workers.get_mut(plugin) {
            *phase = Phase::Ready;
            true
        } else {
            false
        }
    }
    pub fn is_ready(&self, plugin: &str) -> bool {
        self.workers.get(plugin) == Some(&Phase::Ready)
    }
    pub fn stop(&mut self, plugin: &str) -> bool {
        if let Some(phase @ (Phase::Starting | Phase::Ready)) = self.workers.get_mut(plugin) {
            *phase = Phase::Stopping;
            true
        } else {
            false
        }
    }
    /// A false result for a live worker means the exit was unexpected.
    pub fn finish(&mut self, plugin: &str) -> bool {
        self.workers.remove(plugin) == Some(Phase::Stopping)
    }
}

/// Deduplicate the usual exception / process exit pair within two seconds.
pub fn record_fault(faults: Vec<f64>, now: f64) -> (Vec<f64>, bool) {
    record_worker_fault(faults, now, false)
}

/// Rapid restarts are independent failures. Within a single process retain
/// the legacy deduplication window for a fault notification followed by exit.
pub fn record_worker_fault(
    mut faults: Vec<f64>,
    now: f64,
    first_in_worker: bool,
) -> (Vec<f64>, bool) {
    faults.retain(|value| value.is_finite() && now - value <= 600.);
    if first_in_worker || faults.last().is_none_or(|last| now - last > 2.) {
        faults.push(now);
    }
    let disabled = faults.len() >= 3;
    (faults, disabled)
}

#[derive(PartialEq, Eq)]
enum Role {
    Plugin,
    Component,
}
struct Session {
    role: Role,
    identity: String,
    retiring: bool,
}

/// The host, never the remote request, supplies the unique transport handle.
#[derive(Default)]
pub struct Sessions {
    peers: HashMap<u64, Session>,
}

impl Sessions {
    /// Register only after the transport has verified the appropriate credential.
    pub fn register(&mut self, peer: u64, role: &str, identity: &str) -> Result<(), CoreError> {
        if self.peers.contains_key(&peer) {
            return Err(CoreError::new(
                "auth_failed",
                "RPC peer is already authenticated or unknown",
            ));
        }
        let role = match role {
            "plugin" => Role::Plugin,
            "component" => Role::Component,
            _ => return Err(CoreError::new("auth_failed", "Unknown RPC peer role")),
        };
        if role == Role::Plugin {
            if !crate::valid_plugin_id(identity)
                || self.peers.values().any(|peer| {
                    peer.role == Role::Plugin && peer.identity == identity && peer.retiring
                })
            {
                return Err(CoreError::new(
                    "auth_failed",
                    "Plugin RPC authentication failed",
                ));
            }
            self.peers
                .retain(|_, entry| entry.role != Role::Plugin || entry.identity != identity);
        }
        self.peers.insert(
            peer,
            Session {
                role,
                identity: identity.into(),
                retiring: false,
            },
        );
        Ok(())
    }
    pub fn authorize(&self, peer: u64, role: &str, method: &str) -> Result<String, CoreError> {
        let entry = self
            .peers
            .get(&peer)
            .filter(|item| match role {
                "" => true,
                "plugin" => item.role == Role::Plugin,
                "component" => item.role == Role::Component,
                _ => false,
            })
            .ok_or_else(|| {
                CoreError::new(
                    "unauthorized",
                    "Plugin RPC peer is not authorized for this method",
                )
            })?;
        if entry.retiring
            && !matches!(
                method,
                "" | "log.write"
                    | "storage.get"
                    | "storage.set"
                    | "storage.keys"
                    | "storage.delete"
                    | "events.unsubscribe"
                    | "services.unregister"
                    | "commands.unregister"
                    | "tools.unregister"
                    | "ui.remove"
                    | "temporary.release"
            )
        {
            return Err(CoreError::new(
                "permission_denied",
                "Plugin version or permissions changed",
            ));
        }
        Ok(entry.identity.clone())
    }
    pub fn retire(&mut self, peer: u64) {
        if let Some(entry) = self.peers.get_mut(&peer) {
            entry.retiring = true;
        }
    }
    pub fn disconnect(&mut self, peer: u64) {
        self.peers.remove(&peer);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn restart_and_unexpected_exit() {
        let mut state = Lifecycle::default();
        assert!(!state.ready("x"));
        assert!(state.start("x"));
        assert!(!state.start("x"));
        assert!(state.ready("x"));
        assert!(!state.ready("x"));
        assert!(state.stop("x"));
        assert!(!state.is_ready("x"));
        assert!(!state.start("x"));
        assert!(state.finish("x"));
        assert!(state.start("x"));
        assert!(!state.finish("x"));
    }
    #[test]
    fn circuit_breaker() {
        assert_eq!(
            record_worker_fault(vec![1., 1.5], 2., true),
            (vec![1., 1.5, 2.], true)
        );
        assert_eq!(
            record_worker_fault(vec![1., 1.5], 2., false),
            (vec![1., 1.5], false)
        );
        assert_eq!(record_fault(vec![1., 601.], 603.), (vec![601.], false));
        assert_eq!(
            record_fault(vec![10., 20.], 23.),
            (vec![10., 20., 23.], true)
        );
    }
    #[test]
    fn replacement_revokes_previous_identity() {
        let mut sessions = Sessions::default();
        sessions.register(1, "plugin", "x").unwrap();
        assert!(sessions.register(1, "component", "x").is_err());
        assert!(sessions.authorize(1, "component", "").is_err());
        sessions.register(2, "plugin", "x").unwrap();
        assert!(sessions.authorize(1, "plugin", "storage.set").is_err());
        sessions.retire(2);
        assert!(sessions.register(3, "plugin", "x").is_err());
        assert_eq!(sessions.authorize(2, "plugin", "storage.set").unwrap(), "x");
        assert!(sessions.authorize(2, "plugin", "services.call").is_err());
        sessions.disconnect(2);
        assert!(sessions.authorize(2, "plugin", "").is_err());
    }
}
