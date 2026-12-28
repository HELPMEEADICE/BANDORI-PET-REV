from __future__ import annotations

import copy
import threading
from dataclasses import dataclass
from typing import Any, Callable


def permission_allowed(permissions: dict[str, Any], permission: str) -> bool:
    if not permission:
        return True
    if not isinstance(permissions, dict):
        return False
    parts = [part for part in str(permission).split(".") if part]
    current: Any = permissions
    for index, part in enumerate(parts):
        if current is True:
            return True
        if isinstance(current, list):
            remainder = ".".join(parts[index:])
            return part in current or remainder in current or "*" in current
        if not isinstance(current, dict):
            return False
        if "*" in current and current["*"] is True:
            return True
        if part not in current:
            return False
        current = current[part]
    return current is True or (isinstance(current, (list, dict)) and bool(current))


from bandori_core._pet_plugin import (
    ContributionRegistry as ContributionRegistry, EventRouter, ServiceRegistry,
    merge_patch as merge_patch,
)


@dataclass(frozen=True)
class EventSubscription:
    plugin_id: str
    subscription_id: str
    event: str
    priority: int
    invoke: Callable[[dict[str, Any]], Any]


class PluginEventBus:
    def __init__(self):
        self._lock = threading.RLock()
        self._router = EventRouter()
        self._callbacks: dict[int, EventSubscription] = {}

    def subscribe(
        self,
        plugin_id: str,
        subscription_id: str,
        event: str,
        priority: int,
        invoke: Callable[[dict[str, Any]], Any],
    ) -> None:
        subscription = EventSubscription(
            str(plugin_id), str(subscription_id), str(event), int(priority), invoke
        )
        with self._lock:
            old = self._router.subscribe(subscription.plugin_id, subscription.subscription_id,
                                         subscription.event, subscription.priority, id(subscription))
            self._callbacks[id(subscription)] = subscription
            self._callbacks.pop(old, None)

    def unsubscribe(self, plugin_id: str, subscription_id: str) -> None:
        with self._lock:
            self._callbacks.pop(self._router.unsubscribe(str(plugin_id), str(subscription_id)), None)

    def remove_plugin(self, plugin_id: str) -> None:
        with self._lock:
            for handle in self._router.remove_plugin(str(plugin_id)):
                self._callbacks.pop(handle, None)

    def subscriptions(self, event: str) -> list[EventSubscription]:
        with self._lock:
            return [self._callbacks[k] for k in self._router.subscriptions(event)]

    def dispatch(self, event: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        current = copy.deepcopy(payload or {})
        cancelled = False
        reason = ""
        errors: list[dict[str, str]] = []
        for subscription in self.subscriptions(str(event)):
            try:
                result = subscription.invoke(copy.deepcopy(current))
            except Exception as exc:
                errors.append({"plugin_id": subscription.plugin_id, "error": str(exc)})
                continue
            if result is None:
                continue
            if not isinstance(result, dict):
                errors.append({
                    "plugin_id": subscription.plugin_id,
                    "error": "event callback result must be an object or null",
                })
                continue
            action = str(result.get("action", "continue") or "continue").lower()
            patch = result.get("patch")
            if isinstance(patch, dict):
                current = merge_patch(current, patch)
            if action == "cancel":
                cancelled = True
                reason = str(result.get("reason", "") or "")
                break
        return {
            "event": str(event),
            "payload": current,
            "cancelled": cancelled,
            "reason": reason,
            "errors": errors,
        }


@dataclass
class ServiceRegistration:
    name: str
    handler: Callable[[Any], Any]
    permission: str = ""
    owner: str = "core"
    priority: int = 0


class PluginServiceRegistry:
    def __init__(self):
        self._lock = threading.RLock()
        self._services = ServiceRegistry()
        self._handlers: dict[int, ServiceRegistration] = {}

    def register(
        self,
        name: str,
        handler: Callable[[Any], Any],
        *,
        permission: str = "",
        owner: str = "core",
        priority: int = 0,
    ) -> None:
        registration = ServiceRegistration(str(name), handler, str(permission), str(owner), int(priority))
        with self._lock:
            old = self._services.register(registration.name, registration.permission, registration.owner,
                                          registration.priority, id(registration))
            self._handlers[id(registration)] = registration
            self._handlers.pop(old, None)

    def unregister_owner(self, owner: str) -> None:
        with self._lock:
            for handle in self._services.unregister_owner(owner):
                self._handlers.pop(handle, None)

    def unregister(self, name: str, owner: str) -> None:
        with self._lock:
            self._handlers.pop(self._services.unregister(str(name), str(owner)), None)

    def resolve(self, name: str) -> ServiceRegistration | None:
        with self._lock:
            return self._handlers.get(self._services.resolve(str(name), None))

    def resolve_after(self, name: str, owner: str) -> ServiceRegistration | None:
        with self._lock:
            return self._handlers.get(self._services.resolve(str(name), str(owner)))

    def required_permissions(self, name: str) -> tuple[str, ...]:
        return tuple(self._services.required_permissions(str(name)))

    def names(self) -> list[str]:
        return self._services.names()
