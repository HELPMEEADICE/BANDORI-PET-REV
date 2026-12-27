//! Browser drops belong to the current editor. Only the UI thread accepts
//! downloaded images into its draft, after draining host and window actions.
use super::*;
use chat_services::PendingImage;
use std::sync::mpsc::TryRecvError;

#[cfg(any(windows, test))]
impl WindowInputs {
    pub(super) fn drop_browser(&self, payload: &browser_drop::BrowserDrop) -> bool {
        let urls = payload.image_urls();
        // Parsed URLs cannot contain raw line breaks. Keep the whole drop
        // together on the same generation-stamped input channel as Enter.
        !urls.is_empty()
            && self
                .send(("drop-images".into(), 0, urls.join("\n")))
                .is_ok()
    }
}

type Download = Job<Result<PendingImage>>;

pub(super) struct ImageImports {
    job: Download,
    queued: Vec<String>,
    completed: usize,
    total: usize,
    failure: Option<String>,
}

impl ImageImports {
    pub(super) fn new(job: Download, total: usize) -> Self {
        Self {
            job,
            queued: Vec::new(),
            completed: 0,
            total,
            failure: None,
        }
    }
}

impl Drop for ImageImports {
    fn drop(&mut self) {
        // Unaccepted items still in the receiver clean up their own copies.
        self.job.0.cancel();
    }
}

impl Desktop {
    pub(super) fn invalidate_editor(&mut self) {
        self.cancel_dictation();
        self.sender.invalidate();
        self.imports = None;
        self.ui.set_import_status("".into());
        self.ui.set_drop_active(false);
    }

    pub(super) fn queue_images(&mut self, urls: Vec<String>) {
        if urls.is_empty() {
            return;
        }
        let count = urls.len();
        if let Some(batch) = &mut self.imports {
            batch.queued.extend(urls);
            batch.total += count;
        } else {
            let job = self.view.svc.import_remote_images(urls);
            self.imports = Some(ImageImports::new(job, count));
        }
        self.import_progress();
    }

    fn import_progress(&self) {
        if let Some(batch) = &self.imports {
            let label = self
                .view
                .tr("attachment_downloading")
                .replace("{current}", &(batch.completed + 1).to_string())
                .replace("{total}", &batch.total.to_string());
            self.ui.set_import_status(label.into());
        }
    }

    pub(super) fn poll_imports(&mut self) {
        let Some(batch) = &mut self.imports else {
            return;
        };
        let before = batch.completed;
        let files = self.files.len();
        // New drops are appended while the current worker finishes, so
        // their downloads never overtake files already in flight.
        let current_end = batch.total - batch.queued.len();
        while batch.completed < current_end {
            match batch.job.1.try_recv() {
                Ok(Ok(pending)) => self.files.push(pending.accept()),
                Ok(Err(error)) => batch.failure = Some(error),
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => {
                    batch
                        .failure
                        .get_or_insert_with(|| self.view.tr("attach_failed_title").to_owned());
                    batch.completed = current_end;
                    break;
                }
            }
            batch.completed += 1;
        }
        if batch.completed == before {
            return;
        }
        if batch.completed == batch.total {
            self.ui.set_import_status("".into());
            if let Some(error) = batch.failure.take() {
                self.ui.set_status(
                    self.view
                        .tr("attach_remote_image_failed")
                        .replace("{error}", &error)
                        .into(),
                );
            } else {
                if self.reply.is_none() && self.speech_input.is_none() {
                    self.ui.set_status(self.view.ready());
                }
                if matches!(self.dialog, Dialog::None) {
                    self.ui.invoke_focus_editor();
                }
            }
            self.imports = None;
        } else {
            if batch.completed == current_end {
                batch.job = self
                    .view
                    .svc
                    .import_remote_images(std::mem::take(&mut batch.queued));
            }
            self.import_progress();
        }
        if self.files.len() != files {
            self.show_files(files);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::super::browser_drop::BrowserDrop;
    use super::*;

    #[test]
    fn a_browser_drop_is_one_editor_action_and_never_an_implicit_submit() {
        let (input, rx) = WindowInputs::channel();
        assert!(!input.drop_browser(&BrowserDrop {
            text: "https://example.com/an-article".into(),
            ..Default::default()
        }));
        let payload = BrowserDrop {
            html: r#"<a href="https://example.com/"><img src="https://example.com/img?id=1&amp;x=2"></a><img src="https://example.com/b.jpg">"#.into(),
            urls: "https://example.com/".into(),
            text: "https://example.com/b.jpg".into(),
        };
        assert!(input.drop_browser(&payload));
        let (generation, (kind, _, data)) = rx.try_recv().unwrap();
        assert_eq!(kind, "drop-images");
        assert_eq!(
            data,
            "https://example.com/img?id=1&x=2\nhttps://example.com/b.jpg"
        );
        assert!(rx.try_recv().is_err());
        input.invalidate();
        assert!(!input.accepts(generation, &kind, true));
        drop(rx);
        assert!(!input.drop_browser(&payload));
    }
}
