use crate::CoreError;
use serde_json::{json, Value};
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet, HashMap};

pub fn merge_patch(mut target: Value, patch: Value) -> Value {
    if let (Some(obj), Value::Object(fields)) = (target.as_object_mut(), patch) {
        for (key, value) in fields {
            if value.is_null() {
                obj.shift_remove(&key);
            } else if value.is_object() && obj.get(&key).is_some_and(Value::is_object) {
                if let Some(entry) = obj.get_mut(&key) {
                    *entry = merge_patch(entry.take(), value);
                }
            } else {
                obj.insert(key, value);
            }
        }
    }
    target
}

type Key = (String, String);
type Order = (Reverse<i64>, String, String);
/// Index by both owner and event so dispatch does not walk unrelated subscriptions.
#[derive(Default)]
pub struct EventRouter {
    by_owner: HashMap<Key, (String, i64)>,
    events: HashMap<String, BTreeMap<Order, u64>>,
}

impl EventRouter {
    pub fn subscribe(
        &mut self,
        plugin: &str,
        id: &str,
        event: &str,
        priority: i64,
        handle: u64,
    ) -> Option<u64> {
        let old = self.unsubscribe(plugin, id);
        self.by_owner
            .insert((plugin.into(), id.into()), (event.into(), priority));
        self.events
            .entry(event.into())
            .or_default()
            .insert((Reverse(priority), plugin.into(), id.into()), handle);
        old
    }
    pub fn unsubscribe(&mut self, plugin: &str, id: &str) -> Option<u64> {
        let (event, priority) = self.by_owner.remove(&(plugin.into(), id.into()))?;
        let items = self.events.get_mut(&event)?;
        let old = items.remove(&(Reverse(priority), plugin.into(), id.into()));
        if items.is_empty() {
            self.events.remove(&event);
        }
        old
    }
    pub fn remove_plugin(&mut self, plugin: &str) -> Vec<u64> {
        let ids: Vec<_> = self
            .by_owner
            .keys()
            .filter(|(p, _)| p == plugin)
            .map(|(_, id)| id.clone())
            .collect();
        ids.into_iter()
            .filter_map(|id| self.unsubscribe(plugin, &id))
            .collect()
    }
    /// Snapshot the ordered handles before invoking a callback that can mutate the registry.
    pub fn subscriptions(&self, event: &str) -> Vec<u64> {
        self.events
            .get(event)
            .map(|entries| entries.values().copied().collect())
            .unwrap_or_default()
    }
}

struct Service {
    permission: String,
    owner: String,
    priority: i64,
    handle: u64,
}

#[derive(Default)]
pub struct ServiceRegistry {
    services: BTreeMap<String, Vec<Service>>,
}

impl ServiceRegistry {
    pub fn register(
        &mut self,
        name: &str,
        permission: &str,
        owner: &str,
        priority: i64,
        handle: u64,
    ) -> Option<u64> {
        let old = self.unregister(name, owner);
        let items = self.services.entry(name.to_owned()).or_default();
        let idx = items.partition_point(|item| {
            (Reverse(item.priority), item.owner.as_str()) < (Reverse(priority), owner)
        });
        items.insert(
            idx,
            Service {
                permission: permission.into(),
                owner: owner.into(),
                priority,
                handle,
            },
        );
        old
    }
    pub fn unregister_owner(&mut self, owner: &str) -> Vec<u64> {
        let mut removed = vec![];
        self.services.retain(|_, items| {
            items.retain(|item| {
                if item.owner == owner {
                    removed.push(item.handle);
                    false
                } else {
                    true
                }
            });
            !items.is_empty()
        });
        removed
    }
    pub fn unregister(&mut self, name: &str, owner: &str) -> Option<u64> {
        let items = self.services.get_mut(name)?;
        let index = items.iter().position(|item| item.owner == owner)?;
        let old = items.remove(index);
        if items.is_empty() {
            self.services.remove(name);
        }
        Some(old.handle)
    }
    pub fn resolve(&self, name: &str, after: Option<&str>) -> Option<u64> {
        let items = self.services.get(name)?;
        let idx = match after {
            None => 0,
            Some(owner) => items.iter().position(|item| item.owner == owner)? + 1,
        };
        items.get(idx).map(|item| item.handle)
    }
    /// Include the entire chain so an override cannot erase a built-in requirement.
    pub fn required_permissions(&self, name: &str) -> Vec<String> {
        self.services
            .get(name)
            .into_iter()
            .flatten()
            .filter(|item| !item.permission.is_empty())
            .map(|item| item.permission.clone())
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect()
    }
    pub fn names(&self) -> Vec<String> {
        self.services.keys().cloned().collect()
    }
}

#[derive(Default)]
pub struct ContributionRegistry {
    kinds: HashMap<String, BTreeMap<Key, Value>>,
}

fn contribution(key: &Key, spec: &Value) -> Value {
    json!({"plugin_id":key.0,"id":key.1,"spec":spec})
}

impl ContributionRegistry {
    pub fn register(&mut self, kind: &str, plugin: &str, id: &str, spec: Value) {
        self.kinds
            .entry(kind.into())
            .or_default()
            .insert((plugin.into(), id.into()), spec);
    }
    pub fn update(
        &mut self,
        kind: &str,
        plugin: &str,
        id: &str,
        patch: Value,
    ) -> Result<(), CoreError> {
        let spec = self
            .kinds
            .get_mut(kind)
            .and_then(|items| items.get_mut(&(plugin.into(), id.into())))
            .ok_or_else(|| {
                CoreError::new("not_found", format!("Unknown {kind} contribution: {id}"))
            })?;
        *spec = merge_patch(spec.take(), patch);
        Ok(())
    }
    pub fn unregister(&mut self, kind: &str, plugin: &str, id: &str) {
        if let Some(items) = self.kinds.get_mut(kind) {
            items.remove(&(plugin.into(), id.into()));
        }
    }
    pub fn remove_plugin(&mut self, plugin: &str) {
        for items in self.kinds.values_mut() {
            items.retain(|(owner, _), _| owner != plugin);
        }
    }
    pub fn list(&self, kind: &str, location: &str) -> Vec<Value> {
        let mut result: Vec<_> = self
            .kinds
            .get(kind)
            .into_iter()
            .flatten()
            .filter(|(_, spec)| location.is_empty() || spec["location"] == location)
            .map(|(key, spec)| contribution(key, spec))
            .collect();
        // Stable sort preserves the owner/id order of BTreeMap for ties.
        result.sort_by_key(|entry| {
            let value = &entry["spec"]["order"];
            value
                .as_i64()
                .or_else(|| value.as_str()?.parse().ok())
                .unwrap_or(0)
        });
        result
    }
    pub fn get(&self, kind: &str, id: &str, plugin: Option<&str>) -> Option<Value> {
        let items = self.kinds.get(kind)?;
        if let Some(owner) = plugin {
            let key = (owner.into(), id.into());
            return items.get(&key).map(|spec| contribution(&key, spec));
        }
        let mut matches = items.iter().filter(|((_, item_id), _)| item_id == id);
        let (key, spec) = matches.next()?;
        matches.next().is_none().then(|| contribution(key, spec))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn replacement_and_dispatch_order() {
        let mut events = EventRouter::default();
        events.subscribe("z", "id", "tick", 1, 1);
        events.subscribe("a", "2", "tick", 1, 2);
        events.subscribe("a", "1", "tick", 1, 3);
        events.subscribe("z", "top", "tick", i64::MAX, 4);
        assert_eq!(events.subscriptions("tick"), [4, 3, 2, 1]);
        assert_eq!(events.subscribe("z", "top", "draw", 1, 5), Some(4));
        assert_eq!(events.subscriptions("tick"), [3, 2, 1]);
        events.remove_plugin("z");
        assert_eq!(events.subscriptions("tick"), [3, 2]);
        assert!(events.subscriptions("draw").is_empty());
    }
    #[test]
    fn service_permissions_follow_entire_chain() {
        let mut services = ServiceRegistry::default();
        services.register("model", "llm.use", "core", 0, 1);
        services.register("model", "", "custom", 100, 2);
        assert_eq!(services.resolve("model", None), Some(2));
        assert_eq!(services.required_permissions("model"), ["llm.use"]);
        assert_eq!(services.resolve("model", Some("custom")), Some(1));
        assert_eq!(services.resolve("model", Some("ghost")), None);
        assert_eq!(services.unregister_owner("custom"), [2]);
        assert_eq!(services.resolve("model", None), Some(1));
    }
    #[test]
    fn contributions_are_owner_scoped() {
        let mut items = ContributionRegistry::default();
        items.register("ui", "x", "btn", json!({"a":{"b":true}}));
        items.register("ui", "y", "btn", json!({"order":-1}));
        assert_eq!(items.list("ui", "")[0]["plugin_id"], "y");
        assert!(items.get("ui", "btn", None).is_none());
        items
            .update("ui", "x", "btn", json!({"a":{"b":null,"x":2}}))
            .unwrap();
        items.remove_plugin("y");
        assert_eq!(
            items.get("ui", "btn", None).unwrap()["spec"],
            json!({"a":{"x":2}})
        );
    }
}
