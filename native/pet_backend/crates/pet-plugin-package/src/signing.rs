use crate::{invalid, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use ed25519_dalek::{pkcs8::DecodePublicKey, Signature, VerifyingKey};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

const FILES: &str = "META-INF/files.json";
const PUBLIC: &str = "META-INF/public_key.ed25519";
const SIGNATURE: &str = "META-INF/signature.ed25519";
pub(crate) const META: [&str; 3] = [FILES, PUBLIC, SIGNATURE];

/// Lowercase SHA-256 hex used for both file digests and publisher identities.
pub fn fingerprint(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

/// Canonical payload for the publisher; verification always uses the exact archived bytes.
pub fn signed_document(files: BTreeMap<String, Vec<u8>>, publisher: &str) -> Result<Vec<u8>> {
    let hashes: BTreeMap<_, _> = files
        .into_iter()
        .filter(|(k, _)| !META.contains(&k.as_str()))
        .map(|(k, v)| (k, fingerprint(&v)))
        .collect();
    serde_json::to_vec(&json!({"algorithm":"sha256","files":hashes,"publisher":publisher.trim()}))
        .map_err(|_| invalid("Cannot encode plugin signature document"))
}

fn raw<const N: usize>(bytes: &[u8]) -> Result<[u8; N]> {
    // Binary key and signature bytes may legitimately start or end with whitespace.
    if let Ok(raw) = bytes.try_into() {
        return Ok(raw);
    }
    let bytes = bytes.trim_ascii();
    if let Ok(raw) = bytes.try_into() {
        return Ok(raw);
    }
    STANDARD
        .decode(bytes)
        .ok()
        .and_then(|v| v.try_into().ok())
        .ok_or_else(|| invalid("Ed25519 key or signature has an invalid length"))
}

#[derive(Default)]
pub(crate) struct Signatures {
    pub hashes: BTreeMap<String, String>,
    pub meta: BTreeMap<String, Vec<u8>>,
}

impl Signatures {
    pub fn verify(&self, trusted: &[String]) -> Result<Value> {
        if self.meta.is_empty() {
            return Ok(json!({"status":"unsigned","message":"Plugin package is unsigned"}));
        }
        let (Some(payload), Some(public), Some(signature)) = (
            self.meta.get(FILES),
            self.meta.get(PUBLIC),
            self.meta.get(SIGNATURE),
        ) else {
            return Err(invalid("Plugin signature metadata is incomplete"));
        };
        let document: Value =
            serde_json::from_slice(payload).map_err(|_| invalid("Invalid files.json"))?;
        let files = document
            .get("files")
            .and_then(Value::as_object)
            .filter(|_| document["algorithm"] == "sha256")
            .ok_or_else(|| invalid("files.json must declare a sha256 file map"))?;
        if files.len() != self.hashes.len() {
            return Err(invalid("signed file list mismatch"));
        }
        for (name, actual) in &self.hashes {
            let expected = files
                .get(name)
                .and_then(Value::as_str)
                .ok_or_else(|| invalid("signed file list mismatch"))?;
            if !actual.eq_ignore_ascii_case(expected) {
                return Err(invalid(format!("file hash does not match: {name}")));
            }
        }
        let key = if public.trim_ascii().starts_with(b"-----BEGIN") {
            std::str::from_utf8(public.trim_ascii())
                .ok()
                .and_then(|pem| VerifyingKey::from_public_key_pem(pem).ok())
        } else {
            VerifyingKey::from_bytes(&raw(public)?).ok()
        }
        .ok_or_else(|| invalid("Invalid Ed25519 key"))?;
        key.verify_strict(payload, &Signature::from_bytes(&raw(signature)?))
            .map_err(|_| invalid("Invalid Ed25519 signature"))?;
        let id = fingerprint(key.as_bytes());
        let trusted = trusted.contains(&id);
        Ok(json!({
            "fingerprint":id,
            "publisher":document["publisher"].as_str().unwrap_or_default().trim(),
            "trusted":trusted,
            "status":if trusted{"valid_trusted"}else{"valid_untrusted"},
            "message":if trusted{"Signature is valid and the publisher is trusted"}else{"Signature is valid but the publisher is not trusted yet"}
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signer, SigningKey};

    #[test]
    fn canonical_payload_and_trust() {
        let bytes = signed_document(
            BTreeMap::from([("main.py".into(), vec![]), (FILES.into(), vec![])]),
            " 印章 ",
        )
        .unwrap();
        assert_eq!(
            String::from_utf8_lossy(&bytes),
            r#"{"algorithm":"sha256","files":{"main.py":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"},"publisher":"印章"}"#
        );
        let secret = SigningKey::from_bytes(&[5; 32]);
        let public = secret.verifying_key().to_bytes();
        let mut signatures = Signatures::default();
        signatures.hashes.insert("main.py".into(), fingerprint(b""));
        signatures.meta.insert(PUBLIC.into(), public.to_vec());
        assert!(signatures.verify(&[]).is_err());
        signatures
            .meta
            .insert(SIGNATURE.into(), secret.sign(&bytes).to_bytes().to_vec());
        signatures.meta.insert(FILES.into(), bytes);
        assert_eq!(signatures.verify(&[]).unwrap()["status"], "valid_untrusted");
        assert_eq!(
            signatures.verify(&[fingerprint(&public)]).unwrap()["status"],
            "valid_trusted"
        );
        signatures
            .hashes
            .insert("main.py".into(), fingerprint(b"tampered"));
        assert!(signatures.verify(&[fingerprint(&public)]).is_err());
    }
}
