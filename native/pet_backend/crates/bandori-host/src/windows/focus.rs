//! Keep at most the most recent unpresented focus. Never replay RPCs or let
//! an old process clear a request belonging to its replacement.
use crate::children::{Child, Token};
use anyhow::{Context, Result};
use serde_json::{json, Value};
use std::time::{Duration, Instant};

#[derive(Default)]
pub(super) struct Focus {
    sequence: u64,
    capable: Option<bool>,
    pending: Option<Request>,
}
pub(super) struct Request {
    child: Token,
    seq: u64,
    pub(super) character: Option<String>,
    sent: Instant,
}

impl Focus {
    pub(super) fn ready(&mut self, supported: bool) {
        self.capable = Some(supported);
        // An older client will never emit a receipt. Its normal close must
        // not be interpreted as a failed focus request.
        if !supported {
            self.pending = None;
        }
    }

    pub(super) fn request(
        &mut self,
        id: Token,
        child: &Child,
        character: Option<&str>,
    ) -> Result<()> {
        let seq = self
            .sequence
            .checked_add(1)
            .context("focus sequence exhausted")?;
        self.sequence = seq;
        let frame = json!({"kind":"focus","character":character.unwrap_or_default(),"seq":seq});
        let mut closing = !child.active();
        if !closing {
            if let Err(error) = child.send(frame.to_string()) {
                if !child.pipe_closed() {
                    return Err(error);
                }
                closing = true;
            }
        }
        if closing || self.capable != Some(false) {
            self.pending = Some(Request {
                child: id,
                seq,
                character: character.map(str::to_owned),
                sent: Instant::now(),
            });
        }
        Ok(())
    }

    pub(super) fn acknowledge(&mut self, id: Token, message: &Value) {
        if self
            .pending
            .as_ref()
            .is_some_and(|p| p.child == id && Some(p.seq) == message["seq"].as_u64())
        {
            self.pending = None;
        }
    }

    pub(super) fn reissue_if_hidden(&mut self, id: Token, child: &Child) -> Result<()> {
        if let Some(request) = self.take_for(id) {
            self.request(id, child, request.character.as_deref())?;
        }
        Ok(())
    }

    fn take_for(&mut self, id: Token) -> Option<Request> {
        // Keep the no-character focus distinct from no request. Do not bring
        // back a window that remained minimized past its startup allowance.
        self.pending
            .take_if(|p| p.child == id)
            .filter(|p| p.sent.elapsed() < Duration::from_secs(20))
    }

    pub(super) fn exited(&mut self, id: Token) -> Option<Request> {
        self.capable = None;
        self.take_for(id)
    }
}
