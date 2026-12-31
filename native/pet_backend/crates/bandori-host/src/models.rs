use anyhow::{ensure, Result};
use pet_assets::{ArchiveCache, CatalogMode, CatalogRoot, Costume};
use serde::Serialize;
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashSet},
    path::Path,
};

#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
pub struct Model {
    pub character: String,
    pub costume: String,
    pub path: String,
}

#[derive(Default)]
pub struct Models {
    cache: ArchiveCache,
    index: BTreeMap<String, BTreeMap<String, Costume>>,
}
impl Models {
    pub fn scan(&mut self, assets: &Path, data: &Path) -> Result<()> {
        let mapping: BTreeMap<String, String> =
            serde_json::from_str(include_str!("../revue.json"))?;
        let mut index = BTreeMap::new();
        for name in ["models", "revue_starlight_models"] {
            let mut roots = vec![CatalogRoot {
                path: assets.join(name),
                override_folders: false,
            }];
            if data != assets {
                roots.push(CatalogRoot {
                    path: data.join(name),
                    override_folders: name == "models",
                });
            }
            for root in &roots {
                if root.path.try_exists()? {
                    std::fs::read_dir(&root.path)?;
                }
            }
            let result = self.cache.catalog(&roots, CatalogMode::Full);
            for (stem, costumes) in result.characters {
                let id = if name == "models" {
                    stem
                } else {
                    let Some((id, _)) = mapping.iter().find(|(id, v)| **v == stem || **id == stem)
                    else {
                        continue;
                    };
                    id.clone()
                };
                index.insert(id, costumes);
            }
        }
        self.index = index;
        Ok(())
    }
    pub fn characters(&self) -> impl Iterator<Item = &String> {
        self.index.keys()
    }
    pub fn list(&self) -> Value {
        Value::Object(
            self.index
                .iter()
                .map(|(id, items)| {
                    (
                        id.clone(),
                        Value::Array(
                            items
                                .values()
                                .map(|c| Value::String(c.id.clone()))
                                .collect(),
                        ),
                    )
                })
                .collect(),
        )
    }
    pub fn resolve(&self, character: &str, costume: &str) -> Option<Model> {
        let character = character.trim();
        let choices = self.index.get(character)?;
        let costume = costume.trim();
        let item = if costume.is_empty() {
            ["live_default", "casual", "school_winter", "school_summer"]
                .iter()
                .find_map(|name| choices.get(*name))
                .or_else(|| choices.values().next())?
        } else {
            choices.get(costume)?
        };
        Some(Model {
            character: character.into(),
            costume: item.id.clone(),
            path: item.path.clone(),
        })
    }
    pub fn validate_selection(&self, cfg: &Value) -> Result<()> {
        let mut seen = HashSet::new();
        let entries = cfg["models"]
            .as_array()
            .ok_or_else(|| anyhow::anyhow!("invalid model list"))?;
        for entry in entries {
            let name = entry["character"].as_str().unwrap_or_default().trim();
            let costume = match entry.get("costume") {
                Some(value) => value
                    .as_str()
                    .ok_or_else(|| anyhow::anyhow!("invalid costume"))?,
                None => "",
            };
            ensure!(seen.insert(name), "duplicate pet character");
            ensure!(
                self.resolve(name, costume).is_some(),
                "model is unavailable"
            );
        }
        if entries.is_empty() {
            let name = cfg["character"].as_str().unwrap_or_default();
            let costume = cfg["costume"].as_str().unwrap_or_default();
            if !name.is_empty() && !costume.is_empty() {
                ensure!(
                    self.resolve(name, costume).is_some(),
                    "model is unavailable"
                );
            }
        }
        Ok(())
    }

    pub fn selected(&self, cfg: &Value) -> Vec<Model> {
        let mut seen = HashSet::new();
        let mut models = cfg["models"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|m| {
                self.resolve(
                    m["character"].as_str()?,
                    m["costume"].as_str().unwrap_or_default(),
                )
            })
            .filter(|m| seen.insert(m.character.clone()))
            .collect::<Vec<_>>();
        if models.is_empty() {
            if let (Some(c), Some(s)) = (cfg["character"].as_str(), cfg["costume"].as_str()) {
                if !s.is_empty() {
                    models.extend(self.resolve(c, s))
                }
            }
        }
        models
    }
    pub fn switch(&self, cfg: &Value, character: &str, costume: &str) -> Result<Value> {
        let model = self
            .resolve(character, costume)
            .ok_or_else(|| anyhow::anyhow!("unknown model"))?;
        let mut entries = cfg["models"].as_array().cloned().unwrap_or_default();
        let next = serde_json::to_value(&model)?;
        if let Some(old) = entries.iter_mut().find(|m| m["character"] == character) {
            old["costume"] = next["costume"].clone();
            old["path"] = next["path"].clone();
        } else {
            entries.retain(|m| m["character"] != cfg["character"]);
            entries.insert(0, next);
        }
        ensure!(!entries.is_empty(), "empty selection");
        Ok(
            serde_json::json!({"character":model.character,"costume":model.costume,"models":entries}),
        )
    }
}
