//! Discovery shared by the controller, settings and chat processes. Each source
//! contributes loose models first, then archives; only full scans update disk.

use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde::{Deserialize, Serialize};

use crate::manifest::find_manifest;
use crate::resources::{public_path, CatalogEntry, Costume};
use crate::{ArchiveCache, ArchiveRevision};

const INDEX_FILE: &str = ".bandori_model_index.json";
const INDEX_VERSION: u32 = 1;

#[derive(Deserialize)]
pub(crate) struct CatalogRoot {
    path: PathBuf,
    override_folders: bool,
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum CatalogMode {
    Full,
    Keys,
}

#[derive(Deserialize, Serialize)]
struct Record {
    size: u64,
    mtime_ns: u128,
    result: CatalogEntry,
}

#[derive(Deserialize, Serialize)]
struct DiskIndex {
    version: u32,
    archives: BTreeMap<String, Record>,
}

impl DiskIndex {
    fn read(root: &Path) -> BTreeMap<String, Record> {
        let Ok(bytes) = fs::read(root.join(INDEX_FILE)) else {
            return BTreeMap::new();
        };
        if let Ok(index) = serde_json::from_slice::<Self>(&bytes) {
            if index.version == INDEX_VERSION {
                return index.archives;
            }
        } else if let Ok(value) = serde_json::from_slice::<serde_json::Value>(&bytes) {
            // Salvage unrelated records if one entry was damaged.
            if value["version"] == INDEX_VERSION {
                if let Some(entries) = value["archives"].as_object() {
                    return entries
                        .iter()
                        .filter_map(|(name, value)| {
                            Some((name.clone(), serde_json::from_value(value.clone()).ok()?))
                        })
                        .collect();
                }
            }
        }
        BTreeMap::new()
    }

    fn save(&self, root: &Path) {
        static SEQUENCE: AtomicU64 = AtomicU64::new(0);
        let temporary = root.join(format!(
            "{INDEX_FILE}.{}.{}.tmp",
            std::process::id(),
            SEQUENCE.fetch_add(1, Ordering::Relaxed)
        ));
        let Ok(file) = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temporary)
        else {
            return;
        };
        let mut writer = std::io::BufWriter::new(file);
        let written = serde_json::to_writer(&mut writer, self).is_ok() && writer.flush().is_ok();
        drop(writer);
        if !written || fs::rename(&temporary, root.join(INDEX_FILE)).is_err() {
            let _ = fs::remove_file(temporary);
        }
    }
}

impl Record {
    fn valid(&self, key: &str, character: &str, revision: ArchiveRevision) -> bool {
        if self.size != revision.size
            || self.mtime_ns != revision.mtime_ns
            || self.result.character != character
        {
            return false;
        }
        let prefix = format!("{key}::");
        (self.result.image_path.is_empty() || self.result.image_path.starts_with(&prefix))
            && self
                .result
                .costumes
                .iter()
                .all(|item| !item.id.is_empty() && item.path.starts_with(&prefix))
            && self
                .result
                .model_paths
                .iter()
                .all(|(owner, _, path)| owner == character && path.starts_with(&prefix))
    }
}

// Preserve character insertion order across roots, and costume ID order within
// each character. The bridge returns each model path only once.
#[derive(Default, Serialize)]
pub(crate) struct Catalog {
    characters: Vec<(String, BTreeMap<String, Costume>)>,
    images: BTreeMap<String, String>,
    #[serde(skip)]
    positions: BTreeMap<String, usize>,
}

impl Catalog {
    fn merge(
        &mut self,
        character: &str,
        costumes: impl IntoIterator<Item = Costume>,
        replace: bool,
    ) {
        let slot = *self
            .positions
            .entry(character.to_owned())
            .or_insert_with(|| {
                self.characters
                    .push((character.to_owned(), BTreeMap::new()));
                self.characters.len() - 1
            });
        let merged = &mut self.characters[slot].1;
        for costume in costumes {
            if replace {
                merged.insert(costume.id.clone(), costume);
            } else {
                merged.entry(costume.id.clone()).or_insert(costume);
            }
        }
    }

    fn key(&mut self, name: &str) {
        self.merge(
            name,
            [Costume {
                id: "default".into(),
                path: String::new(),
                format: String::new(),
            }],
            false,
        );
    }

    fn directory(&mut self, path: &Path, replace: bool, mode: CatalogMode) {
        let character = file_name(path);
        let mut costumes = Vec::new();
        let mut found = false;
        for dir in sorted_children(path).into_iter().filter(|dir| dir.is_dir()) {
            let Some((manifest, format)) = find_manifest(&dir) else {
                continue;
            };
            found = true;
            if mode == CatalogMode::Keys {
                self.key(&character);
                break;
            }
            if let Ok(absolute) = fs::canonicalize(manifest) {
                costumes.push(Costume {
                    id: file_name(&dir),
                    path: public_path(&absolute),
                    format: format.into(),
                });
            }
        }
        if mode == CatalogMode::Keys && !found {
            return;
        }
        if !costumes.is_empty() {
            self.merge(&character, costumes, replace);
        }
        for name in ["character.png", "character.jpg", "character.webp"] {
            let candidate = path.join(name);
            if candidate.is_file() {
                if let Ok(absolute) = fs::canonicalize(candidate) {
                    self.images.insert(character, public_path(&absolute));
                }
                break;
            }
        }
    }
}

fn file_name(path: &Path) -> String {
    path.file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned()
}

pub(super) fn sorted_children(root: &Path) -> Vec<PathBuf> {
    let mut entries: Vec<_> = fs::read_dir(root)
        .into_iter()
        .flatten()
        .filter_map(|e| e.ok().map(|e| e.path()))
        .collect();
    #[cfg(windows)]
    entries.sort_by_cached_key(|p| file_name(p).to_lowercase());
    #[cfg(not(windows))]
    entries.sort();
    entries
}

impl ArchiveCache {
    pub(crate) fn catalog(&mut self, roots: &[CatalogRoot], mode: CatalogMode) -> Catalog {
        let mut catalog = Catalog::default();
        for root in roots {
            if !root.path.is_dir() {
                continue;
            }
            let mut archives = Vec::new();
            for entry in sorted_children(&root.path) {
                if file_name(&entry).starts_with('_') {
                    continue;
                }
                if entry.is_dir() {
                    catalog.directory(&entry, root.override_folders, mode);
                } else if entry
                    .extension()
                    .is_some_and(|ext| ext.eq_ignore_ascii_case("zst"))
                    && entry.is_file()
                {
                    archives.push(entry);
                }
            }
            let mut cached = DiskIndex::read(&root.path);
            let mut next = DiskIndex {
                version: INDEX_VERSION,
                archives: BTreeMap::new(),
            };
            let mut changed = false;
            for path in archives {
                let character = path.file_stem().unwrap_or_default().to_string_lossy();
                if mode == CatalogMode::Keys {
                    catalog.key(&character);
                }
                let (Ok(absolute), Ok(revision)) =
                    (fs::canonicalize(&path), ArchiveRevision::read(&path))
                else {
                    continue;
                };
                let key = public_path(&absolute);
                let previous = cached.remove(&key);
                let record = match previous {
                    Some(record) if record.valid(&key, &character, revision) => record,
                    old => {
                        changed |= old.is_some();
                        let Ok(Some(result)) = self.scan_model_archive(&path) else {
                            continue;
                        };
                        // A package replaced during discovery must never be stored under a newer stamp.
                        if ArchiveRevision::read(&path).ok() != Some(revision) {
                            continue;
                        }
                        changed = true;
                        Record {
                            size: revision.size,
                            mtime_ns: revision.mtime_ns,
                            result,
                        }
                    }
                };
                let entry = &record.result;
                if !entry.image_path.is_empty() {
                    let owner = if mode == CatalogMode::Keys {
                        &*character
                    } else {
                        &entry.character
                    };
                    catalog
                        .images
                        .insert(owner.to_owned(), entry.image_path.clone());
                }
                if mode == CatalogMode::Full {
                    catalog.merge(&entry.character, entry.costumes.iter().cloned(), true);
                    next.archives.insert(key, record);
                }
            }
            if mode == CatalogMode::Full && (changed || !cached.is_empty()) {
                next.save(&root.path);
            }
        }
        catalog
    }
}
