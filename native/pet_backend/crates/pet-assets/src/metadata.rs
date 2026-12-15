use crate::{virtual_path::ModelPath, ArchiveCache, ArchiveRevision, CacheError};
use serde_json::Value;
use std::path::PathBuf;

#[derive(Debug, serde::Serialize)]
pub(crate) struct Metadata {
    format: &'static str,
    motions: Vec<String>,
    expressions: Vec<String>,
}

#[derive(Debug)]
pub(crate) struct Entry {
    file: PathBuf,
    member: Option<String>,
    revision: ArchiveRevision,
    sidecar: Option<ArchiveRevision>,
    metadata: Metadata,
}

fn summarize(name: &str, data: &Value) -> Metadata {
    let refs = &data["FileReferences"];
    let format = if name.ends_with(".vrm") {
        "vrm"
    } else if name.ends_with(".model3.json")
        || refs.is_object()
        || data["Version"].as_str().is_some_and(|v| v.starts_with('3'))
        || data["Version"]
            .as_number()
            .is_some_and(|v| v.to_string().starts_with('3'))
    {
        "moc3"
    } else {
        "moc"
    };
    let mut motions: Vec<_> = data["motions"]
        .as_object()
        .filter(|v| !v.is_empty())
        .or_else(|| refs["Motions"].as_object())
        .into_iter()
        .flat_map(|v| v.keys())
        .filter(|s| !s.is_empty())
        .cloned()
        .collect();
    let mut expressions: Vec<_> = data["expressions"]
        .as_array()
        .filter(|v| !v.is_empty())
        .or_else(|| refs["Expressions"].as_array())
        .into_iter()
        .flatten()
        .filter_map(|v| {
            v["name"]
                .as_str()
                .filter(|s| !s.is_empty())
                .or_else(|| v["Name"].as_str())
        })
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect();
    motions.sort();
    expressions.sort();
    Metadata {
        format,
        motions,
        expressions,
    }
}

impl ArchiveCache {
    pub(crate) fn metadata(&mut self, spec: &str) -> Result<&Metadata, CacheError> {
        let (file, member) = if spec.contains(crate::virtual_path::SEP) {
            let path = ModelPath::parse(spec).map_err(|e| CacheError::Path(e.to_string()))?;
            (PathBuf::from(path.archive), Some(path.member))
        } else {
            (PathBuf::from(spec), None)
        };
        let file = std::path::absolute(file).map_err(|e| CacheError::Io(e.to_string()))?;
        let name = spec.to_ascii_lowercase();
        let revision = ArchiveRevision::read(&file)?;
        let vrm = member.is_none() && name.ends_with(".vrm");
        let sidecar = if vrm {
            crate::manifest::vrm_sidecar(&file)
                .as_deref()
                .map(ArchiveRevision::read)
                .transpose()?
        } else {
            None
        };
        if let Some(i) = self
            .metadata
            .iter()
            .position(|x| x.file == file && x.member == member)
        {
            let entry = self.metadata.remove(i).unwrap();
            if entry.revision == revision && entry.sidecar == sidecar {
                self.metadata.push_front(entry);
                return Ok(&self.metadata[0].metadata);
            }
        }
        let data: Value = if let Some(key) = member.as_ref() {
            let batch = self.read_batch(&file, std::slice::from_ref(key), true)?;
            let bytes = batch
                .get(key)
                .ok_or_else(|| CacheError::Path(spec.into()))?;
            serde_json::from_slice(bytes).map_err(|e| CacheError::Path(e.to_string()))?
        } else if vrm {
            crate::manifest::vrm_capabilities(&file).map_err(|e| CacheError::VrmMetadata {
                kind: e.kind(),
                detail: e.to_string(),
            })?
        } else {
            let bytes = std::fs::read(&file).map_err(|e| CacheError::Io(e.to_string()))?;
            serde_json::from_slice(&bytes).map_err(|e| CacheError::Path(e.to_string()))?
        };
        self.metadata.push_front(Entry {
            file,
            member,
            revision,
            sidecar,
            metadata: summarize(&name, &data),
        });
        self.metadata.truncate(32);
        Ok(&self.metadata[0].metadata)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cubism_metadata() {
        let data = serde_json::json!({"FileReferences":{"Motions":{"tap":[],"idle":[]},"Expressions":[{"Name":"z"},{"Name":"a"}]}});
        let info = summarize("model.json", &data);
        assert_eq!(info.format, "moc3");
        assert_eq!(info.motions, ["idle", "tap"]);
        assert_eq!(info.expressions, ["a", "z"]);
    }

    #[test]
    fn bounded_and_revision_aware() {
        let root = tempfile::tempdir().unwrap();
        let mut cache = ArchiveCache::default();
        for n in 0..33 {
            let path = root.path().join(format!("{n}.json"));
            std::fs::write(&path, r#"{"motions":{"tap":[]}}"#).unwrap();
            assert_eq!(
                cache.metadata(path.to_str().unwrap()).unwrap().motions,
                ["tap"]
            );
        }
        assert_eq!(cache.metadata.len(), 32);
        let path = root.path().join("1.json");
        let spec = path.to_str().unwrap();
        cache.metadata(spec).unwrap();
        assert_eq!(cache.metadata[0].file, path);
        std::fs::write(&path, r#"{"motions":{"idle":[]}}"#).unwrap();
        assert_eq!(cache.metadata(spec).unwrap().motions, ["idle"]);
        cache.clear();
        assert!(cache.metadata.is_empty());
    }

    #[test]
    fn archive_members_are_independent() {
        let root = tempfile::tempdir().unwrap();
        let file = root.path().join("models.zst");
        let mut tar = tar::Builder::new(Vec::new());
        for key in ["a", "b"] {
            let contents = serde_json::json!({"expressions":[{"name":key}]}).to_string();
            let mut header = tar::Header::new_gnu();
            header.set_size(contents.len() as u64);
            header.set_mode(0o644);
            header.set_cksum();
            tar.append_data(
                &mut header,
                format!("{key}/model.json"),
                contents.as_bytes(),
            )
            .unwrap();
        }
        let bytes = zstd::encode_all(tar.into_inner().unwrap().as_slice(), 1).unwrap();
        std::fs::write(&file, bytes).unwrap();
        let mut cache = ArchiveCache::default();
        for key in ["a", "b", "a"] {
            let spec = format!("{}::{key}/model.json", file.display());
            assert_eq!(cache.metadata(&spec).unwrap().expressions, [key]);
        }
    }
}
