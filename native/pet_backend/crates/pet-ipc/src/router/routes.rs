use super::{Session, MAX_FIELD, MAX_PEERS, TTL};
use crate::message::{split, PetUpdate};
use crate::Envelope;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::time::Instant;

// serde also accepts positional arrays for structs. The wire contract
// requires a JSON object, especially before dispatching payloads to Qt.
fn envelope(raw: &str) -> Option<Envelope> {
    if !raw.trim_start().starts_with('{') {
        return None;
    }
    serde_json::from_str(raw).ok()
}

fn history(data: &str) -> bool {
    serde_json::from_str::<Value>(data).is_ok_and(|v| {
        v.as_object().is_some_and(|o| o.len() == 3)
            && v["user_key"].is_string()
            && v["character"].is_string()
            && (v["conv_id"].is_i64() || v["conv_id"].is_u64())
    })
}

fn lip(data: &str) -> Option<&str> {
    let mut fields = data.split('\t');
    let character = fields.next()?;
    let valid = |s: &str| s.parse::<f32>().is_ok_and(f32::is_finite);
    (!character.is_empty()
        && character.len() <= MAX_FIELD
        && valid(fields.next()?)
        && fields.next().is_none_or(valid)
        && fields.next().is_none())
    .then_some(character)
}

impl Session {
    pub(super) fn route_batch(&mut self, batch: Vec<String>, now: Instant, transient: bool) {
        // Validate identity before discarding older samples. Keep retained
        // entries at their original position, including unrelated actions.
        if !transient || batch.len() < 2 {
            for raw in batch {
                self.decode(&raw, now);
            }
            return;
        }
        let mut seen = HashSet::new();
        let mut retained = Vec::with_capacity(batch.len());
        for raw in batch.into_iter().rev() {
            let Some(frame) = envelope(&raw) else {
                self.stats.rejected += 1;
                continue;
            };
            let (topic, data) = split(&frame.line);
            let key = match topic {
                "LIP" => lip(data).map(|c| (0, frame.sender.clone(), c.to_owned())),
                "PEER_POS" | "PEER_DRAG" => self
                    .pet_update(&frame.sender, data)
                    .and_then(|v| v.stream(topic, &frame.sender)),
                _ => None,
            };
            if key.is_some_and(|k| !seen.insert(k)) {
                self.stats.coalesced += 1;
            } else {
                retained.push(frame);
            }
        }
        for frame in retained.into_iter().rev() {
            self.dispatch(frame, now);
        }
    }

    fn decode(&mut self, raw: &str, now: Instant) {
        match envelope(raw) {
            Some(frame) => self.dispatch(frame, now),
            None => self.stats.rejected += 1,
        }
    }

    fn dispatch(&mut self, mut frame: Envelope, now: Instant) {
        let sender = frame.sender.as_str();
        frame
            .line
            .truncate(frame.line.trim_end_matches(['\r', '\n']).len());
        if sender.is_empty()
            || sender.len() > MAX_FIELD
            || sender == self.id
            || self.retired.contains_key(sender)
            || frame.line.is_empty()
            || !self.route(sender, &frame.line, now)
        {
            self.stats.rejected += 1;
        }
    }

    fn route(&mut self, sender: &str, line: &str, now: Instant) -> bool {
        let (topic, data) = split(line);
        let peer = self.peers.get_mut(sender);
        if let Some(peer) = peer {
            peer.seen = Some(now);
        }
        let kind = self.peers.get(sender).map_or("", |p| p.kind.as_str());
        let tab = line.contains('\t');
        match topic {
            "REGISTER" if tab => return self.register(sender, data, now),
            "UNREGISTER" if tab && !kind.is_empty() => {
                self.remove(sender, true);
                return true;
            }
            "CHAT_INTERACTION" if kind == "CHAT" => return self.interaction(sender, line, data),
            "SCREEN_HISTORY" if matches!(kind, "CHAT" | "COMPACT") && history(data) => {
                self.publish(line, sender);
            }
            "POKE_USER"
                if kind == "CHAT"
                    && serde_json::from_str::<Value>(data).is_ok_and(|v| {
                        v["direction"] == "to_user" && v["source"] == "llm_tool"
                    }) =>
            {
                // Desktop already applied the local poke animation.
                self.publish(line, sender);
            }
            "NATIVE_EVENT" => {
                let Some(update) = self.pet_update(sender, data) else {
                    return false;
                };
                // The pet repeats presentation on every heartbeat for loss
                // recovery. Only wake the GUI on changes. Compare the entire
                // wire object, including costume and any future state fields.
                if self.owned.contains_key(sender) && self.subscriptions.contains(topic) {
                    if let Some(peer) = self.peers.get_mut(sender) {
                        match update.event.as_deref() {
                            Some("ready") => peer.presentation = None,
                            Some("presentation") => {
                                if peer.presentation.as_deref() == Some(data) {
                                    self.stats.coalesced += 1;
                                    return true;
                                }
                                data.clone_into(peer.presentation.get_or_insert_default());
                            }
                            _ => {}
                        }
                    }
                }
                if update.event.as_deref() == Some("double_click") {
                    // This action used to require both the owned QProcess and
                    // its current costume before publishing a second envelope.
                    let Some((character, costume)) = self.owned.get(sender) else {
                        return false;
                    };
                    if character != &update.character
                        || (!costume.is_empty()
                            && !serde_json::from_str::<Value>(data)
                                .is_ok_and(|v| v["costume"] == *costume))
                    {
                        return false;
                    }
                    let poke = format!(
                        "POKE_USER\t{}",
                        json!({"character":character,"source":"live2d"})
                    );
                    self.publish(&poke, "");
                    self.event(sender, &poke);
                    return true;
                }
            }
            "PEER_POS" | "PEER_DRAG" | "PEER_DRAG_END" => {
                return self.move_pet(sender, topic, data, line);
            }
            "LIP" => {
                // A reliable unregister can overtake the last lossy poses.
                if (sender.starts_with("chat-") || sender.starts_with("compact-"))
                    && !matches!(kind, "CHAT" | "COMPACT")
                {
                    return false;
                }
                let Some(target) = lip(data) else {
                    return false;
                };
                if data.split('\t').skip(1).all(|n| n.parse::<f32>() == Ok(0.)) {
                    if self.mouths.get(target).is_some_and(|(id, _)| id != sender) {
                        return true;
                    }
                    self.mouths.remove(target);
                } else if let Some((owner, time)) = self.mouths.get_mut(target) {
                    sender.clone_into(owner);
                    *time = now;
                } else if self.mouths.len() < MAX_PEERS {
                    self.mouths.insert(target.into(), (sender.into(), now));
                }
                self.publish(line, "");
            }
            "ACTION" | "EMOTION" | "NATIVE_CONTROL" | "POKE_USER" | "AI_EVENT" | "CHAT_EVENT"
            | "REMINDER_EVENT" | "PREVIEW_MOTION"
                if tab =>
            {
                self.publish(line, "");
            }
            "FOCUS_SETTINGS" if !tab => {
                self.publish(line, sender);
            }
            // Only the owner can publish shutdown, music source, status,
            // receipts or an accepted settings document to the control ring.
            "SETTINGS" | "MODEL" | "SCREEN_SETTINGS_QUERY" | "OUTFIT_DESCRIPTION" if tab => {}
            "LAUNCH" | "EXIT" if !tab => {}
            "OPEN_SETTINGS" => {}
            _ => return false,
        }
        self.event(sender, line);
        true
    }

    fn pet_update(&self, sender: &str, data: &str) -> Option<PetUpdate> {
        if !data.trim_start().starts_with('{') {
            return None;
        }
        let peer = self.peers.get(sender).filter(|p| p.kind == "PET")?;
        serde_json::from_str::<PetUpdate>(data)
            .ok()
            .filter(|v| v.matches(sender, &peer.character))
    }

    fn move_pet(&mut self, sender: &str, topic: &str, data: &str, line: &str) -> bool {
        let Some(update) = self.pet_update(sender, data) else {
            return false;
        };
        let Some(peer) = self.peers.get_mut(sender) else {
            return false;
        };
        // Only legacy producers omit the instance. Do not reserialize the
        // normal position payload (DPI, output and coordinate space included).
        let patched;
        let (line, data) = if update.instance.is_none() {
            let Ok(mut obj) = serde_json::from_str::<Value>(data) else {
                return false;
            };
            if !obj.is_object() {
                return false;
            }
            obj["instance"] = Value::String(sender.into());
            patched = format!("{topic}\t{obj}");
            (patched.as_str(), split(&patched).1)
        } else {
            (line, data)
        };
        let mut availability = false;
        if topic == "PEER_POS" {
            let ready = update.w.is_some_and(|w| w > 0.) && update.h.is_some_and(|h| h > 0.);
            availability = peer.position.is_none() || peer.ready != ready;
            peer.ready = ready;
            data.clone_into(peer.position.get_or_insert_default());
        } else {
            let Some(id) = update.drag_id.filter(|s| !s.is_empty()) else {
                return false;
            };
            if peer.ended_drag.as_ref() == Some(&id) {
                // The reliable cumulative end may overtake its last sample.
                self.stats.coalesced += 1;
                return true;
            }
            if topic == "PEER_DRAG_END" {
                self.stats.coalesced += self.outputs[0].forget(sender, Some(&id));
                peer.ended_drag = Some(id);
            }
        }
        self.publish(line, sender);
        if topic == "PEER_POS"
            && self.subscriptions.contains("POSITION_READY")
            && !self.subscriptions.contains(topic)
        {
            if availability && self.positions_ready.insert(sender.into()) {
                self.stats.events += 1;
            }
        } else {
            self.event(sender, line);
        }
        true
    }

    fn interaction(&mut self, sender: &str, line: &str, data: &str) -> bool {
        let Ok(state) = serde_json::from_str::<Vec<Value>>(data) else {
            return false;
        };
        if state.len() != 4
            || !state[0].is_boolean()
            || !state[1].is_string()
            || !state[2].is_string()
            || !(state[3].is_i64() || state[3].is_null())
        {
            return false;
        }
        let Some(peer) = self.peers.get_mut(sender) else {
            return false;
        };
        if let Some(old) = peer.interaction.replace(state.clone()) {
            if old == state {
                return true;
            }
            if old[1..] != state[1..] {
                self.event(sender, &format!("CONVERSATION_LEFT\t{}", json!(&old[1..])));
            }
        }
        self.event(sender, line);
        true
    }

    fn register(&mut self, sender: &str, data: &str, now: Instant) -> bool {
        let mut fields = data.split('\t');
        let kind = fields
            .next()
            .unwrap_or_default()
            .trim()
            .to_ascii_uppercase();
        let character = fields.next().unwrap_or_default().trim();
        if !matches!(kind.as_str(), "PET" | "CHAT" | "COMPACT" | "SETTINGS")
            || character.len() > MAX_FIELD
            || (kind == "PET" && character.is_empty())
            || self
                .owned
                .get(sender)
                .is_some_and(|(c, _)| kind != "PET" || c != character)
        {
            return false;
        }
        let new = !self.peers.contains_key(sender);
        if new && self.peers.len() >= MAX_PEERS {
            return false;
        }
        let peer = self.peers.entry(sender.into()).or_default();
        if !new && (peer.kind != kind || (kind == "PET" && peer.character != character)) {
            return false;
        }
        peer.kind.clone_from(&kind);
        character.clone_into(&mut peer.character);
        peer.seen = Some(now);
        if self.stopping {
            if !peer.announced && self.publish("SHUTDOWN", "") {
                self.stats.shutdown_replies += 1;
                if let Some(p) = self.peers.get_mut(sender) {
                    p.announced = true;
                }
            }
        } else if new {
            if let Some(line) = self.settings.clone() {
                self.publish(&line, "");
            }
            if kind == "SETTINGS" {
                if let Some(line) = self.status.clone() {
                    self.publish(&line, "");
                }
            }
        }
        if new {
            self.event(sender, &format!("REGISTER\t{data}"));
        }
        true
    }

    pub(super) fn remove(&mut self, id: &str, notify: bool) {
        let Some(peer) = self.peers.remove(id) else {
            return;
        };
        self.event(
            id,
            &format!("UNREGISTER\t{}\t{}", peer.kind, peer.character),
        );
        let mut resets = Vec::new();
        self.mouths.retain(|ch, (source, _)| {
            if source == id {
                resets.push(format!("LIP\t{ch}\t0.000\t0.000"));
                false
            } else {
                true
            }
        });
        for line in resets {
            self.publish(&line, "");
        }
        if peer.kind != "PET" {
            return;
        }
        self.positions_ready.remove(id);
        self.stats.coalesced += self.outputs[0].forget(id, None);
        if !notify {
            return;
        }
        let other = self
            .peers
            .values()
            .any(|p| p.kind == "PET" && p.character == peer.character);
        let mut payload = json!({"character":peer.character});
        if other {
            payload["instance"] = json!(id);
        }
        let line = format!("PEER_OFFLINE\t{payload}");
        self.publish(&line, id);
        if !other {
            self.event(id, &line);
        }
    }

    pub(super) fn expire(&mut self, now: Instant) {
        let stale: Vec<_> = self
            .peers
            .iter()
            .filter(|(_, p)| p.seen.is_some_and(|t| now.duration_since(t) > TTL))
            .map(|(id, _)| id.clone())
            .collect();
        for id in stale {
            self.remove(&id, true);
        }
        self.retired.retain(|_, t| now.duration_since(*t) < TTL);
        self.mouths.retain(|_, (_, t)| now.duration_since(*t) < TTL);
    }
}
