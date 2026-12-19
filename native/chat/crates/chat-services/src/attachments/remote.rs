//! Browser drops are untrusted. Resolve and check each HTTP hop, then verify
//! the actual bytes before creating a managed copy. No URL goes into history.
use crate::{storage::unique_suffix, web, CancelToken, ChatService, Result};
use chrono::Local;
use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader, Limits};
use percent_encoding::percent_decode_str;
use reqwest::{header, Response, Url};
use serde_json::{json, Value};
use std::{
    fs::{self, File, OpenOptions},
    future::Future,
    io::{Cursor, Write},
    path::PathBuf,
    sync::{
        mpsc::{self, Receiver, Sender, SyncSender},
        OnceLock,
    },
    time::Duration,
};

const MAX_BYTES: usize = 16 * 1024 * 1024;
const MAX_PIXELS: u64 = 25_000_000;
const MAX_EDGE: u32 = 16_384;
const MAX_REDIRECTS: usize = 5;
const TIMEOUT: Duration = Duration::from_secs(12);
const TOO_LARGE: &str = "网页图片超过 16 MiB";
const UNREADABLE: &str = "无法读取网页图片";
const SAVE_FAILED: &str = "保存网页图片失败";
const UNAVAILABLE: &str = "网页图片导入任务暂时不可用";

/// The UI takes ownership only after checking the original draft identity.
/// Dropping the receiver also drops all of its unclaimed copies.
#[derive(Debug)]
pub struct PendingImage {
    item: Value,
    path: PathBuf,
    file: Option<File>,
}

impl PendingImage {
    pub fn accept(mut self) -> Value {
        drop(self.file.take());
        self.item.take()
    }
}

impl Drop for PendingImage {
    fn drop(&mut self) {
        let Some(file) = self.file.take() else { return };
        // Never follow a substituted directory or file. Windows denies other
        // writers and deletion until we close the handle below.
        if self.path.canonicalize().as_ref().ok() != Some(&self.path) {
            return;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            let (Ok(original), Ok(current)) = (file.metadata(), self.path.symlink_metadata())
            else {
                return;
            };
            if (original.dev(), original.ino()) != (current.dev(), current.ino()) {
                return;
            }
        }
        drop(file);
        let _ = fs::remove_file(&self.path);
    }
}

fn image_type(bytes: &[u8]) -> Result<(&'static str, &'static str)> {
    if bytes.len() > MAX_BYTES {
        return Err(TOO_LARGE.into());
    }
    let format = image::guess_format(bytes).map_err(|_| UNREADABLE)?;
    let kind = match format {
        ImageFormat::Png => ("png", "image/png"),
        ImageFormat::Jpeg => ("jpg", "image/jpeg"),
        ImageFormat::WebP => ("webp", "image/webp"),
        ImageFormat::Gif => ("gif", "image/gif"),
        _ => return Err("仅支持 PNG、JPEG、WebP 或 GIF 图片".into()),
    };
    let mut limits = Limits::default();
    limits.max_image_width = Some(MAX_EDGE);
    limits.max_image_height = Some(MAX_EDGE);
    limits.max_alloc = Some(256 * 1024 * 1024);
    let mut reader = ImageReader::with_format(Cursor::new(bytes), format);
    reader.limits(limits.clone());
    let mut decoder = reader.into_decoder().map_err(|_| UNREADABLE)?;
    let (w, h) = decoder.dimensions();
    if !(1..=MAX_EDGE).contains(&w)
        || !(1..=MAX_EDGE).contains(&h)
        || u64::from(w) * u64::from(h) > MAX_PIXELS
    {
        return Err("网页图片尺寸过大或无效".into());
    }
    limits
        .reserve(decoder.total_bytes())
        .map_err(|_| UNREADABLE)?;
    decoder.set_limits(limits).map_err(|_| UNREADABLE)?;
    // Decode the first frame before keeping any bytes, including animations.
    DynamicImage::from_decoder(decoder).map_err(|_| UNREADABLE)?;
    Ok(kind)
}

fn display_name(name: &str, ext: &str) -> String {
    let file = name.rsplit(['/', '\\']).next().unwrap_or("");
    let stem = file.rsplit_once('.').map_or(file, |(stem, _)| stem);
    let clean: String = stem
        .chars()
        .filter(|c| {
            !c.is_control()
                && !matches!(c, '<' | '>' | ':' | '"' | '|' | '?' | '*')
                && !matches!(c, '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
        })
        .take(220)
        .collect();
    let stem = clean.trim().trim_matches('.');
    format!("{}.{ext}", if stem.is_empty() { "web-image" } else { stem })
}

impl ChatService {
    /// Verify downloaded data and stage one managed attachment. The supplied
    /// name is for display only and never participates in filesystem access.
    pub fn stage_image(&self, name: &str, bytes: &[u8]) -> Result<PendingImage> {
        let (ext, mime) = image_type(bytes)?;
        fs::create_dir_all(&self.inner.attachments).map_err(|_| SAVE_FAILED)?;
        let base = self.attachment_dir().ok_or(SAVE_FAILED)?;
        let now = Local::now();
        let filename = format!("{}-{}.{ext}", now.format("%Y%m%d%H%M%S"), unique_suffix());
        let path = base.join(&filename);
        let mut options = OpenOptions::new();
        options.create_new(true).write(true);
        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            options.share_mode(1); // FILE_SHARE_READ
        }
        let file = options.open(&path).map_err(|_| SAVE_FAILED)?;
        let mut pending = PendingImage {
            item: json!({
                "type": "image", "name": display_name(name, ext),
                "path": self.inner.attachments.join(filename), "size": bytes.len(), "mime": mime,
                "uploaded_at": now.format("%Y-%m-%d %H:%M:%S").to_string(),
            }),
            path,
            file: Some(file),
        };
        pending
            .file
            .as_mut()
            .unwrap()
            .write_all(bytes)
            .map_err(|_| SAVE_FAILED)?;
        Ok(pending)
    }

    /// One bounded import queue for the process, with sequential delivery per
    /// drop. The owner cancels its token before replacing or dropping a batch.
    pub fn import_remote_images(
        &self,
        urls: Vec<String>,
    ) -> (CancelToken, Receiver<Result<PendingImage>>) {
        let (tx, rx) = mpsc::channel();
        let cancel = CancelToken::new();
        if !urls.is_empty() {
            let batch = Batch {
                service: self.clone(),
                urls,
                cancel: cancel.clone(),
                tx: tx.clone(),
            };
            if !worker().is_some_and(|sender| sender.try_send(batch).is_ok()) {
                let _ = tx.send(Err(UNAVAILABLE.into()));
            }
        }
        (cancel, rx)
    }
}

struct Batch {
    service: ChatService,
    urls: Vec<String>,
    cancel: CancelToken,
    tx: Sender<Result<PendingImage>>,
}

fn worker() -> Option<&'static SyncSender<Batch>> {
    static QUEUE: OnceLock<Option<SyncSender<Batch>>> = OnceLock::new();
    QUEUE
        .get_or_init(|| {
            // Reuse a current-thread runtime across all drops. Bound blocking DNS
            // work even when an OS lookup outlives its cancellation or deadline.
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .max_blocking_threads(2)
                .build()
                .ok()?;
            let (tx, rx) = mpsc::sync_channel::<Batch>(8);
            std::thread::Builder::new()
                .name("chat-images".into())
                .spawn(move || {
                    for batch in rx {
                        runtime.block_on(batch.run(|url| web::public_get(url, "image/*")));
                    }
                })
                .ok()?;
            Some(tx)
        })
        .as_ref()
}

impl Batch {
    async fn run<F, Fut>(self, get: F)
    where
        F: Fn(Url) -> Fut,
        Fut: Future<Output = Result<Response>>,
    {
        for raw in self.urls {
            let result = tokio::select! {
                biased;
                _ = self.cancel.cancelled() => return,
                result = tokio::time::timeout(TIMEOUT, download(&raw, &get)) => {
                    result.unwrap_or_else(|_| Err("网页图片下载超时".into()))
                }
            };
            if self.cancel.is_cancelled() {
                return;
            }
            let item = result.and_then(|(name, bytes)| self.service.stage_image(&name, &bytes));
            if self.cancel.is_cancelled() || self.tx.send(item).is_err() {
                return;
            }
        }
    }
}

async fn download<F, Fut>(raw: &str, get: F) -> Result<(String, Vec<u8>)>
where
    F: Fn(Url) -> Fut,
    Fut: Future<Output = Result<Response>>,
{
    if raw.len() > 16_384 || raw.chars().any(char::is_control) {
        return Err("网页图片地址无效".into());
    }
    let mut url = Url::parse(raw.trim()).map_err(|_| "网页图片地址无效")?;
    for hop in 0..=MAX_REDIRECTS {
        url.set_fragment(None);
        let mut response = get(url.clone()).await.map_err(|_| "无法下载网页图片")?;
        if matches!(response.status().as_u16(), 301 | 302 | 303 | 307 | 308) {
            if hop == MAX_REDIRECTS {
                return Err("网页图片重定向过多".into());
            }
            let location = response
                .headers()
                .get(header::LOCATION)
                .and_then(|v| v.to_str().ok())
                .filter(|v| !v.is_empty() && v.len() <= 16_384 && !v.chars().any(char::is_control))
                .ok_or("网页图片重定向无效")?;
            url = url.join(location).map_err(|_| "网页图片重定向无效")?;
            continue;
        }
        if !response.status().is_success() {
            return Err("无法下载网页图片".into());
        }
        if let Some(value) = response.headers().get(header::CONTENT_TYPE) {
            let mime = value
                .to_str()
                .map_err(|_| UNREADABLE)?
                .split(';')
                .next()
                .unwrap_or("")
                .trim();
            if !mime.is_empty() && !mime.to_ascii_lowercase().starts_with("image/") {
                return Err("网址返回的内容不是图片".into());
            }
        }
        if response
            .headers()
            .get(header::CONTENT_ENCODING)
            .is_some_and(|v| !v.as_bytes().eq_ignore_ascii_case(b"identity"))
        {
            return Err(UNREADABLE.into());
        }
        for header in response.headers().get_all(header::CONTENT_LENGTH) {
            let size = header
                .to_str()
                .ok()
                .and_then(|s| s.parse::<u64>().ok())
                .ok_or(UNREADABLE)?;
            if size > MAX_BYTES as u64 {
                return Err(TOO_LARGE.into());
            }
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(|_| "网页图片下载中断")? {
            if chunk.len() > MAX_BYTES - bytes.len() {
                return Err(TOO_LARGE.into());
            }
            bytes.extend_from_slice(&chunk);
        }
        let leaf = url
            .path_segments()
            .and_then(|mut s| s.next_back())
            .unwrap_or("");
        return Ok((
            percent_decode_str(leaf).decode_utf8_lossy().into_owned(),
            bytes,
        ));
    }
    Err("网页图片重定向过多".into())
}

#[cfg(test)]
mod tests;
