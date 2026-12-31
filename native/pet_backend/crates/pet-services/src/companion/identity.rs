//! The Qt pairing page and the listener share a single SPKI-pinned identity.
//! Never replace an existing private key on read, format, or permission errors.
use super::{Endpoint, Result};
use crate::context::regular;
use base64::{engine::general_purpose::STANDARD, Engine};
use mdns_sd::{ServiceDaemon, ServiceInfo};
use rcgen::PublicKeyData;
use rcgen::{CertificateParams, DistinguishedName, DnType, IsCa, KeyPair, PKCS_ECDSA_P256_SHA256};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{self, Write},
    path::Path,
    sync::Arc,
};
use time::{Duration, OffsetDateTime};
use tokio_rustls::{
    rustls::{
        self,
        pki_types::{pem::PemObject, CertificateDer, PrivateKeyDer},
    },
    TlsAcceptor,
};

const INVALID: &str = "invalid companion TLS identity";

fn open_private(path: &Path) -> io::Result<fs::File> {
    let mut opts = fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    opts.open(path)
}

/// The pairing dialog can be generating the same identity concurrently.
/// Install a fully written inode without replacing a peer's winning file.
fn publish(path: &Path, bytes: &[u8]) -> Result<Vec<u8>> {
    let staged = path.with_extension(uuid::Uuid::new_v4().simple().to_string());
    let mut file = open_private(&staged).map_err(|_| INVALID)?;
    let prepared = file.write_all(bytes).and_then(|_| file.sync_all());
    drop(file);
    let installed = prepared.and_then(|()| match fs::hard_link(&staged, path) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
        Err(_) => {
            // Some removable filesystems have no hard links. Preserve
            // no-clobber semantics there, and fail closed on incomplete data.
            match open_private(path) {
                Ok(mut out) => out.write_all(bytes).and_then(|_| out.sync_all()),
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
                Err(e) => Err(e),
            }
        }
    });
    fs::remove_file(staged).map_err(|_| INVALID)?;
    installed.map_err(|_| INVALID)?;
    read(path)?.ok_or(INVALID)
}

fn read(path: &Path) -> Result<Option<Vec<u8>>> {
    let info = match fs::symlink_metadata(path) {
        Ok(info) => info,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err(INVALID),
    };
    if !info.is_file() || !regular(&info) || info.len() > 64 * 1024 {
        return Err(INVALID);
    }
    fs::read(path).map(Some).map_err(|_| INVALID)
}

pub(super) fn load(root: &Path, endpoint: &Endpoint) -> Result<TlsAcceptor> {
    with_pin(root, endpoint).map(|(tls, _)| tls)
}

pub(super) fn with_pin(root: &Path, endpoint: &Endpoint) -> Result<(TlsAcceptor, String)> {
    let dir = root.join("companion");
    fs::create_dir_all(&dir).map_err(|_| INVALID)?;
    if !dir
        .symlink_metadata()
        .is_ok_and(|meta| meta.is_dir() && regular(&meta))
    {
        return Err(INVALID);
    }
    let key_path = dir.join("identity-key.pem");
    let cert_path = dir.join("identity-cert.pem");
    let cert = read(&cert_path)?;
    let key = match read(&key_path)? {
        Some(key) => key,
        None if cert.is_some() => return Err(INVALID),
        None => {
            let pair = KeyPair::generate_for(&PKCS_ECDSA_P256_SHA256).map_err(|_| INVALID)?;
            let pem = pair.serialize_pem().into_bytes();
            publish(&key_path, &pem)?
        }
    };
    let pair =
        KeyPair::from_pem(std::str::from_utf8(&key).map_err(|_| INVALID)?).map_err(|_| INVALID)?;
    if !pair.is_compatible(&PKCS_ECDSA_P256_SHA256) {
        return Err(INVALID);
    }
    let cert = match cert {
        Some(cert) => cert,
        None => {
            let mut params =
                CertificateParams::new(vec![endpoint.hostname()]).map_err(|_| INVALID)?;
            let mut name = DistinguishedName::new();
            name.push(
                DnType::CommonName,
                format!("BandoriPet-{}", endpoint.short_id()),
            );
            params.distinguished_name = name;
            let now = OffsetDateTime::now_utc();
            params.not_before = now - Duration::minutes(5);
            params.not_after = now + Duration::days(3650);
            params.is_ca = IsCa::ExplicitNoCa;
            let cert = params
                .self_signed(&pair)
                .map_err(|_| INVALID)?
                .pem()
                .into_bytes();
            publish(&cert_path, &cert)?
        }
    };
    let key = PrivateKeyDer::from_pem_slice(&key).map_err(|_| INVALID)?;
    let cert = CertificateDer::from_pem_slice(&cert).map_err(|_| INVALID)?;
    let config = rustls::ServerConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .map_err(|_| INVALID)?
        .with_no_client_auth()
        .with_single_cert(vec![cert], key)
        .map_err(|_| INVALID)?;
    // rustls validated that this exact key matches the loaded certificate.
    let pin = STANDARD.encode(Sha256::digest(pair.subject_public_key_info()));
    Ok((TlsAcceptor::from(Arc::new(config)), pin))
}

pub(crate) fn provider() -> Arc<rustls::crypto::CryptoProvider> {
    // Keep the provider selected by the host. ring is already used by both
    // workspaces and covers TLS 1.2 and 1.3 on the supported targets.
    #[allow(
        deprecated,
        reason = "retain the workspace TLS provider without adding a second backend"
    )]
    rustls::crypto::CryptoProvider::get_default()
        .cloned()
        .unwrap_or_else(|| Arc::new(rustls::crypto::ring::default_provider()))
}

/// Registration and shutdown are scoped to the listener. mDNS is optional
/// (the QR code also carries addresses), authentication is always required.
pub(super) struct Advertisement {
    daemon: ServiceDaemon,
    name: String,
}
impl Advertisement {
    pub(super) fn info(endpoint: &Endpoint) -> Result<ServiceInfo> {
        let name = endpoint.name.replace('.', "-");
        let local = &name[..name.floor_char_boundary(name.len().min(48))];
        let fullname = format!("{}-{}", local, endpoint.short_id());
        let properties = [
            ("instance", endpoint.id.as_str()),
            ("name", &endpoint.name[..]),
            ("v", "1"),
        ];
        ServiceInfo::new(
            "_bandoripet._tcp.local.",
            &fullname,
            &format!("{}.", endpoint.hostname()),
            "",
            endpoint.port,
            &properties[..],
        )
        .map_err(|_| "invalid companion advertisement")
        .map(ServiceInfo::enable_addr_auto)
    }
    pub fn start(endpoint: &Endpoint) -> Result<Self> {
        let info = Self::info(endpoint)?;
        let daemon = ServiceDaemon::new().map_err(|_| "mDNS unavailable")?;
        let registration = Self {
            daemon,
            name: info.get_fullname().to_owned(),
        };
        registration
            .daemon
            .register(info)
            .map_err(|_| "mDNS registration failed")?;
        Ok(registration)
    }
}
impl Drop for Advertisement {
    fn drop(&mut self) {
        let _ = self.daemon.unregister(&self.name);
        let _ = self.daemon.shutdown();
    }
}
