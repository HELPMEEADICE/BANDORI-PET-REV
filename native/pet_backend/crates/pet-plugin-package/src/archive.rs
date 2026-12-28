use crate::{
    fingerprint, invalid,
    paths::{files, real_directory, Budget, COUNT_LIMIT, FILE_LIMIT},
    signing::{Signatures, META},
    Result,
};
use pet_plugin_core::Manifest;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{Cursor, Read, Write},
    path::Path,
};
use zip::ZipArchive;

const MANIFEST_LIMIT: u64 = 2 << 20;

// zip 6 indexes central records by name, so .len() alone cannot identify duplicates.
// Require a conventional, single-disk directory within package limits before allocating it.
fn directory(data: &[u8]) -> Result<(usize, u64)> {
    let bad = || invalid("Plugin package is not a valid bounded ZIP archive");
    if data.len() as u64 > FILE_LIMIT {
        return Err(invalid(
            "Plugin package exceeds the 256 MiB compressed limit",
        ));
    }
    let pos = data
        .windows(4)
        .rposition(|w| w == b"PK\x05\x06")
        .ok_or_else(bad)?;
    // The reader can retry an earlier end record after a malformed header.
    // Bound every ZIP64 candidate before it can supply a 64-bit entry count.
    if data
        .windows(24)
        .any(|s| &s[..4] == b"PK\x06\x07" && &s[20..] == b"PK\x05\x06")
    {
        return Err(bad());
    }
    let end = data.get(pos..).filter(|s| s.len() >= 22).ok_or_else(bad)?;
    let count = u16::from_le_bytes([end[10], end[11]]) as usize;
    if end.len() != 22 + u16::from_le_bytes([end[20], end[21]]) as usize
        || end[4..8] != [0; 4]
        || end[8..10] != end[10..12]
        || count == 0
        || count > 2 * COUNT_LIMIT
    {
        return Err(bad());
    }
    let size = u32::from_le_bytes([end[12], end[13], end[14], end[15]]) as usize;
    Ok((count, pos.checked_sub(size).ok_or_else(bad)? as u64))
}

fn create_output(root: &Path, name: &str) -> Result<File> {
    let out = root.join(name);
    let parent = out
        .parent()
        .ok_or_else(|| invalid("Invalid package path"))?;
    fs::create_dir_all(parent)?;
    if !parent.canonicalize()?.starts_with(root) {
        return Err(invalid("Plugin path escapes staging directory"));
    }
    Ok(File::create_new(out)?)
}

fn archive(data: &[u8], payload: Option<&Path>, trusted: &[String]) -> Result<Value> {
    let (count, start) = directory(data)?;
    let mut zip = ZipArchive::new(Cursor::new(data))?;
    if zip.len() != count || zip.central_directory_start() != start {
        return Err(invalid("Duplicate package entry"));
    }
    let mut budget = Budget::default();
    let mut signatures = Signatures::default();
    let mut buf = vec![0; 64 * 1024];
    for i in 0..zip.len() {
        let mut f = zip.by_index(i)?;
        // Read original headers, not Unicode-extra-field substitutions. ZIP
        // readers must see the same names and links as the signature verifier.
        let bad = || invalid("Invalid ZIP header");
        let local = data
            .get(usize::try_from(f.header_start()).map_err(|_| bad())?..)
            .filter(|s| s.len() >= 30)
            .ok_or_else(bad)?;
        let central = data
            .get(usize::try_from(f.central_header_start()).map_err(|_| bad())?..)
            .filter(|s| s.len() >= 46)
            .ok_or_else(bad)?;
        let l = u16::from_le_bytes([local[26], local[27]]) as usize;
        let c = u16::from_le_bytes([central[28], central[29]]) as usize;
        let original = central.get(46..46 + c).ok_or_else(bad)?;
        if local.get(30..30 + l) != Some(original)
            || local[8..10] != central[10..12]
            || local[6] & 1 != 0
            || (central[9] & 8 != 0 && std::str::from_utf8(original).is_err())
        {
            return Err(invalid("Inconsistent or encrypted ZIP entry"));
        }
        let raw = f.name().to_owned();
        if f.is_symlink() || central[41] & 0xf0 == 0xa0 {
            return Err(invalid("Symbolic links are not allowed in plugin packages"));
        }
        let name = budget.add(
            if f.is_dir() {
                raw.trim_end_matches('/')
            } else {
                &raw
            },
            f.size(),
            f.is_dir(),
        )?;
        if f.is_dir() {
            continue;
        }
        if f.compression() == zip::CompressionMethod::Lzma {
            let start =
                usize::try_from(f.data_start()).map_err(|_| invalid("Invalid LZMA header"))?;
            let header = data
                .get(start..)
                .and_then(|s| s.get(5..9))
                .ok_or_else(|| invalid("Invalid LZMA header"))?;
            if u32::from_le_bytes([header[0], header[1], header[2], header[3]]) > 64 << 20 {
                return Err(invalid("LZMA dictionary exceeds 64 MiB"));
            }
        }
        let meta = META.contains(&raw.as_str());
        if (meta && f.size() > 32 << 20) || (name == "plugin.json" && f.size() > MANIFEST_LIMIT) {
            return Err(invalid("Plugin metadata is too large"));
        }
        let mut hash = Sha256::new();
        let mut output = payload.map(|root| create_output(root, &name)).transpose()?;
        let mut contents = Vec::new();
        let mut remaining = f.size();
        loop {
            let n = f.read(&mut buf)?;
            if n == 0 {
                break;
            }
            remaining = remaining
                .checked_sub(n as u64)
                .ok_or_else(|| invalid("Plugin file expanded past its limit"))?;
            if let Some(out) = &mut output {
                out.write_all(&buf[..n])?;
            }
            if meta {
                contents.extend_from_slice(&buf[..n]);
            } else {
                hash.update(&buf[..n]);
            }
        }
        if remaining != 0 {
            return Err(invalid("Truncated plugin file"));
        }
        if meta {
            signatures.meta.insert(raw, contents);
        } else {
            signatures
                .hashes
                .insert(raw, format!("{:x}", hash.finalize()));
        }
    }
    if payload.is_some() && !signatures.hashes.contains_key("plugin.json") {
        return Err(invalid(
            "Plugin package does not contain plugin.json at its root",
        ));
    }
    signatures.verify(trusted)
}

/// Signature-only inspection for SDK callers, including archives without plugin.json.
pub fn verify_archive(data: &[u8], trusted: &[String]) -> Value {
    archive(data,None,trusted).unwrap_or_else(|err|json!({"status":"invalid","message":format!("Plugin signature verification failed: {err}")}))
}

pub(crate) fn copy_directory(source: &Path, payload: &Path) -> Result<()> {
    if payload.starts_with(source.canonicalize()?) {
        return Err(invalid("Plugin directory contains the staging area"));
    }
    for entry in files(source)? {
        let file = File::open(&entry.path)?;
        let meta = file.metadata()?;
        let mut target = create_output(payload, &entry.name)?;
        if std::io::copy(&mut file.take(entry.size + 1), &mut target)? != entry.size {
            return Err(invalid("Plugin file size changed during staging"));
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            target.set_permissions(fs::Permissions::from_mode(
                meta.permissions().mode() & 0o777,
            ))?;
        }
        #[cfg(not(unix))]
        let _ = meta;
    }
    Ok(())
}

/// Stage into a new directory. A failed scan or parse never replaces an installed version.
pub fn stage(
    source: &Path,
    payload: &Path,
    trusted: &[String],
    app: &str,
    platform: &str,
    arch: &str,
) -> Result<Value> {
    let parent = payload
        .parent()
        .ok_or_else(|| invalid("Invalid plugin staging directory"))?;
    real_directory(parent)?;
    fs::create_dir(payload)?;
    let result = stage_inner(source, payload, trusted, app, platform, arch);
    if result.is_err() {
        let _ = fs::remove_dir_all(payload);
    }
    result
}

fn stage_inner(
    source: &Path,
    payload: &Path,
    trusted: &[String],
    app: &str,
    platform: &str,
    arch: &str,
) -> Result<Value> {
    let payload = payload.canonicalize()?;
    let directory = source.is_dir();
    let (hash, signature) = if directory {
        copy_directory(source, &payload)?;
        (
            None,
            json!({"status":"unsigned","message":"Local plugin directory is unsigned"}),
        )
    } else {
        if !source.is_file() {
            return Err(invalid(format!(
                "Plugin package does not exist: {}",
                source.display()
            )));
        }
        if source.metadata()?.len() > FILE_LIMIT {
            return Err(invalid(
                "Plugin package exceeds the 256 MiB compressed limit",
            ));
        }
        let mut data = Vec::new();
        File::open(source)?
            .take(FILE_LIMIT + 1)
            .read_to_end(&mut data)?;
        let signature = archive(&data, Some(&payload), trusted)?;
        (Some(fingerprint(&data)), signature)
    };
    let path = payload.join("plugin.json");
    if !path.is_file() {
        return Err(invalid("Plugin directory does not contain plugin.json"));
    }
    let mut bytes = Vec::new();
    File::open(path)?
        .take(MANIFEST_LIMIT + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MANIFEST_LIMIT {
        return Err(invalid("plugin.json exceeds 2 MiB"));
    }
    let manifest = Manifest::from_bytes(&bytes, app, platform, arch)?;
    let (legacy, seal) = crate::paths::hashes(&payload)?;
    Ok(
        json!({"manifest":manifest,"signature":signature,"package_sha256":hash.unwrap_or(legacy),"payload_sha256":seal}),
    )
}
