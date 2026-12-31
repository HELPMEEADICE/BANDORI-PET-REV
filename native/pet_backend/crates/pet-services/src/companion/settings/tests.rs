use super::*;
use crate::{test_support::Host, Event};
use uuid::Uuid;

fn host() -> Host {
    Host::new(
        json!({
            "companion_enabled":true,"companion_port":38474,
            "companion_instance_id":Uuid::new_v4().to_string(),"companion_device_name":"桌面端",
            "active_user_profile":"alpha","user_profiles":[{"key":"alpha"},{"key":"beta"}],
            "companion_paired_devices":[],
        }),
        Value::Null,
    )
}

fn params() -> Value {
    json!({"profile_key":"alpha", "port":38474})
}
fn synthetic() -> Vec<String> {
    vec!["192.0.2.32".into(), "2001:db8::10".into()]
}

async fn commit(host: &mut Host) {
    let Event::Patch {
        expected,
        changes,
        reply,
        permit,
    } = host.event().await
    else {
        panic!("expected a private write")
    };
    assert!(!changes.to_string().contains("bandoripet://"));
    assert!(permit.valid() && host.patch(&expected, &changes));
    reply.send(true).unwrap();
}

#[test]
fn only_usable_unique_addresses_are_included() {
    let inputs = [
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "::",
        "ff02::1",
        "224.0.0.1",
        "192.0.2.32",
        "2001:db8::10",
        "192.0.2.32",
    ];
    assert_eq!(
        candidates(inputs.map(|ip| ip.parse().unwrap())),
        synthetic()
    );
    assert_eq!(candidates([]), vec!["127.0.0.1"]);
}

#[tokio::test]
async fn pairing_uri_is_private_spki_pinned_and_issued_after_commit() {
    use base64::engine::general_purpose::STANDARD;
    use sha2::{Digest, Sha256};
    use tokio_rustls::rustls::pki_types::{pem::PemObject, PrivateKeyDer};
    let mut host = host();
    let owner = CompanionSettings::new(host.ctx.clone());
    let now = chrono::Utc::now().timestamp_millis();
    let (issued, ()) = tokio::join!(owner.issue(params(), synthetic), commit(&mut host));
    let issued = issued.unwrap();
    assert_eq!(issued.as_object().unwrap().len(), 2);
    let encoded = issued["uri"]
        .as_str()
        .unwrap()
        .strip_prefix("bandoripet://pair?data=")
        .unwrap();
    let wire: Value = serde_json::from_slice(&URL_SAFE_NO_PAD.decode(encoded).unwrap()).unwrap();
    let cfg = host.ctx.cfg();
    assert_eq!(wire["v"], 1);
    assert_eq!(wire["hosts"], json!(synthetic()));
    assert_eq!(wire["port"], 38474);
    assert_eq!(wire["instanceId"], cfg["companion_instance_id"]);
    assert_eq!(wire["name"], "桌面端");
    assert_eq!(wire["expiresAt"], issued["expiresAt"]);
    assert!(wire["expiresAt"].as_i64().unwrap() >= now + TTL_MS);
    assert_eq!(wire["expiresAt"], cfg["companion_pairing_expires_at"]);
    assert_eq!(cfg["companion_pairing_profile_key"], "alpha");
    let token = wire["token"].as_str().unwrap();
    assert_eq!(URL_SAFE_NO_PAD.decode(token).unwrap().len(), 32);
    assert!(!cfg.to_string().contains(token));
    assert!(cfg["companion_pairing_token_hash"] == auth::hash(token));
    let key =
        PrivateKeyDer::from_pem_file(host.ctx.data.join("companion/identity-key.pem")).unwrap();
    let key = identity::provider()
        .key_provider
        .load_private_key(key)
        .unwrap();
    assert!(
        wire["pinSha256"] == STANDARD.encode(Sha256::digest(key.public_key().unwrap().as_ref()))
    );
    let mobile = json!({"token":token, "deviceId":Uuid::new_v4().to_string(),"credential":"synthetic-credential-for-this-test-only"});
    let ctx = host.ctx.clone();
    let (accepted, ()) = tokio::join!(auth::pair(&ctx, &mobile), commit(&mut host));
    assert_eq!(accepted.unwrap()["profileKey"], "alpha");
    assert!(auth::pair(&ctx, &mobile).await.is_err());
    let request = json!({"device_id":mobile["deviceId"]});
    let (result, ()) = tokio::join!(owner.revoke(request.clone()), commit(&mut host));
    assert_eq!(result.unwrap(), true);
    assert_eq!(ctx.cfg()["companion_paired_devices"], json!([]));
    assert_eq!(owner.revoke(request).await.unwrap(), false);
}

#[tokio::test]
async fn existing_users_without_an_explicit_profile_keep_their_original_identity() {
    for (legacy, profile) in [("", "__default__"), ("原用户名", "原用户名")] {
        let mut host = host();
        assert!(host.patch(
            &json!({}),
            &json!({
                "user_name":legacy,"active_user_profile":"","user_profiles":[]
            })
        ));
        let owner = CompanionSettings::new(host.ctx.clone());
        let args = json!({"profile_key":profile, "port":38474});
        let (issued, ()) = tokio::join!(owner.issue(args, synthetic), commit(&mut host));
        assert!(issued.is_ok());
        assert_eq!(host.ctx.cfg()["companion_pairing_profile_key"], profile);
    }
}

#[tokio::test]
async fn another_profile_or_a_stale_port_never_creates_an_identity() {
    let host = host();
    let owner = CompanionSettings::new(host.ctx.clone());
    for request in [
        json!({"profile_key":"beta","port":38474}),
        json!({"profile_key":"alpha","port":38475}),
        json!({"profile_key":"alpha","port":38474,"hosts":["192.0.2.5"]}),
        json!({"profile_key":"alpha","port":-1}),
    ] {
        assert!(owner.issue(request, synthetic).await.is_err());
    }
    assert!(host.patch(&json!({}), &json!({"companion_enabled":false})));
    assert!(owner.issue(params(), synthetic).await.is_err());
    assert!(!host.ctx.data.join("companion").exists());
}

#[tokio::test]
async fn cancellation_and_conflicts_never_release_an_uncommitted_uri() {
    let mut host = host();
    let owner = CompanionSettings::new(host.ctx.clone());
    let admin = owner.clone();
    let task = tokio::spawn(async move { admin.issue(params(), synthetic).await });
    let Event::Patch { reply, permit, .. } = host.event().await else {
        panic!("missing write")
    };
    assert!(!task.is_finished());
    assert!(matches!(
        owner.issue(params(), synthetic).await,
        Err("busy")
    ));
    task.abort();
    assert!(task.await.is_err());
    assert!(reply.is_closed());
    assert!(host.patch(&json!({}), &json!({"companion_enabled":false})));
    assert!(host.patch(&json!({}), &json!({"companion_enabled":true})));
    assert!(!permit.valid());
    let (failed, ()) = tokio::join!(owner.issue(params(), synthetic), async {
        let Event::Patch {
            reply,
            expected,
            permit,
            ..
        } = host.event().await
        else {
            panic!("missing write")
        };
        assert!(expected.get("active_user_profile").is_some());
        assert!(host.patch(&json!({}), &json!({"active_user_profile":"beta"})));
        assert!(host.patch(&json!({}), &json!({"active_user_profile":"alpha"})));
        assert!(!permit.valid());
        reply.send(false).unwrap();
    });
    assert!(matches!(failed, Err("conflict")));
    assert!(host.ctx.cfg()["companion_pairing_token_hash"].is_null());
}
