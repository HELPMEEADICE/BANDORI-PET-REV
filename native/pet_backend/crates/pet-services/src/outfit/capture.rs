use super::{Context, Target};
use crate::context::{read_json, text};
use base64::{engine::general_purpose::STANDARD, Engine};
use image::{ImageFormat, ImageReader, Limits};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{self, Cursor, Read},
    path::{Path, PathBuf},
    time::UNIX_EPOCH,
};
use uuid::Uuid;

pub(super) fn fingerprint(model: &str) -> String {
    let path = model.split_once("::").map_or(model, |(file, _)| file);
    let mut hash = Sha256::new();
    hash.update(model.as_bytes());
    if let Ok(info) = fs::metadata(path) {
        if let Ok(time) = info.modified() {
            let nanos = time
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos() as i128)
                .unwrap_or_else(|e| -(e.duration().as_nanos() as i128));
            hash.update(format!("|{}|{nanos}", info.len()).as_bytes());
        }
    }
    format!("{:x}", hash.finalize())[..24].into()
}

pub(super) fn metadata(ctx: &Context, target: &Target) -> (String, String, String) {
    let character = ctx.display_name(&target.character);
    let costume = &target.costume;
    let name = ["outfit.json", "revue_starlight_outfit.json"]
        .iter()
        .find_map(|file| {
            let catalog = read_json(&ctx.assets.join(file)).ok()?;
            let name = text(&catalog["characters"][&target.character]["costumes"][costume]);
            (!name.is_empty()).then(|| name.chars().take(200).collect::<String>())
        })
        .unwrap_or_else(|| costume.to_owned());
    let prompt=format!("请识别图片中 {character} 当前的服装。服装文件夹/文件标识为“{costume}”，显示名称为“{name}”。结合文件名线索与画面，只描述实际可见或可合理确定的穿着：服装类别、主要颜色、上装与下装/裙装、领口袖型、材质或纹样、鞋袜，以及帽子、发饰、首饰、腰带等配件。不要重复描述角色固定的发色、瞳色、身高和体型；不要猜测被遮挡的细节，不要评价性感程度。输出一段自然、紧凑的简体中文，约60至140字，不要标题、列表、Markdown或角色扮演台词。");
    (fingerprint(&target.path), prompt, name)
}

fn plain(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return false;
        }
    }
    !meta.is_symlink()
}

pub(super) struct Slot(PathBuf);
pub(super) struct File {
    slot: Slot,
}

impl Slot {
    pub fn new(data: &Path) -> Self {
        Self(
            data.join(".cache")
                .join("native-captures")
                .join(Uuid::new_v4().simple().to_string()),
        )
    }
    pub fn path(&self) -> PathBuf {
        self.0.join("model.png")
    }
    pub fn reserve(self) -> io::Result<File> {
        for dir in self
            .0
            .ancestors()
            .skip(1)
            .take(2)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
        {
            match fs::create_dir(dir) {
                Ok(()) => (),
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
                Err(e) => return Err(e),
            }
            let meta = dir.symlink_metadata()?;
            if !meta.is_dir() || !plain(&meta) {
                return Err(io::ErrorKind::PermissionDenied.into());
            }
        }
        let mut options = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            options.mode(0o700);
        }
        options.recursive(false).create(&self.0)?;
        Ok(File { slot: self })
    }
}
impl File {
    pub fn path(&self) -> PathBuf {
        self.slot.path()
    }
    fn owned(&self) -> bool {
        self.slot.0.ancestors().take(3).all(|dir| {
            dir.symlink_metadata()
                .is_ok_and(|m| m.is_dir() && plain(&m))
        })
    }
    pub fn data_url(self) -> io::Result<String> {
        const SIZE: u64 = 8 * 1024 * 1024;
        let bad = io::ErrorKind::InvalidData;
        let path = self.path();
        if !self.owned() {
            return Err(bad.into());
        }
        let meta = path.symlink_metadata()?;
        if !meta.is_file() || !plain(&meta) || meta.len() > SIZE {
            return Err(bad.into());
        }
        let mut data = Vec::with_capacity(meta.len() as usize);
        fs::File::open(path)?
            .take(SIZE + 1)
            .read_to_end(&mut data)?;
        if data.len() as u64 > SIZE {
            return Err(bad.into());
        }
        let mut reader = ImageReader::with_format(Cursor::new(data), ImageFormat::Png);
        let mut limits = Limits::default();
        limits.max_image_width = Some(1024);
        limits.max_image_height = Some(1024);
        limits.max_alloc = Some(32 * 1024 * 1024);
        reader.limits(limits);
        let pixels = reader.decode().map_err(|_| bad)?;
        let mut clean = Cursor::new(Vec::new());
        pixels
            .write_to(&mut clean, ImageFormat::Png)
            .map_err(|_| bad)?;
        Ok(format!(
            "data:image/png;base64,{}",
            STANDARD.encode(clean.into_inner())
        ))
    }
}
impl Drop for File {
    fn drop(&mut self) {
        if !self.owned() {
            return;
        }
        for result in [fs::remove_file(self.path()), fs::remove_dir(&self.slot.0)] {
            if result.is_err_and(|e| e.kind() != io::ErrorKind::NotFound) {
                tracing::warn!("could not release outfit capture");
            }
        }
    }
}
