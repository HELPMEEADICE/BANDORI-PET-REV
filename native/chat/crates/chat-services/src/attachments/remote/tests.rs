use super::*;
use crate::model::runtime;
use std::cell::Cell;
use tempfile::{tempdir, TempDir};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    task::JoinHandle,
    time::timeout,
};

fn setup() -> (TempDir, ChatService) {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::write(root.join("config.json"), "{}").unwrap();
    let svc = ChatService::open(&root.join("config.json"), &root.join("chat.db"), root).unwrap();
    (dir, svc)
}

fn image_bytes(format: ImageFormat) -> Vec<u8> {
    let mut data = Cursor::new(Vec::new());
    DynamicImage::new_rgb8(2, 1)
        .write_to(&mut data, format)
        .unwrap();
    data.into_inner()
}

#[test]
fn verified_bytes_choose_the_extension_and_only_accepted_files_survive() {
    let (_dir, svc) = setup();
    for (format, ext, mime) in [
        (ImageFormat::Png, "png", "image/png"),
        (ImageFormat::Jpeg, "jpg", "image/jpeg"),
        (ImageFormat::WebP, "webp", "image/webp"),
        (ImageFormat::Gif, "gif", "image/gif"),
    ] {
        let data = image_bytes(format);
        let pending = svc.stage_image("../画面\u{202e}.wrong", &data).unwrap();
        let path = pending.path.clone();
        assert_eq!(path.extension().unwrap(), ext);
        assert_eq!(pending.item["mime"], mime);
        assert_eq!(pending.item["name"], format!("画面.{ext}"));
        assert_eq!(pending.item["size"], data.len());
        let keep = svc.stage_image("", &data).unwrap().accept();
        assert_eq!(keep["name"], format!("web-image.{ext}"));
        assert!(path.is_file());
        drop(pending);
        assert!(!path.exists());
        let accepted = svc.safe_attachment(&keep).unwrap();
        assert_eq!(fs::read(accepted).unwrap(), data);
    }
}

#[test]
fn malformed_and_oversized_images_never_reach_disk() {
    let (_dir, svc) = setup();
    let bad = |data: &[u8]| assert!(svc.stage_image("looks-valid.jpg", data).is_err());
    bad(b"not really an image");
    bad(b"<svg/>");
    bad(&image_bytes(ImageFormat::Png)[..33]);
    bad(&vec![0; MAX_BYTES + 1]);
    let mut gif = image_bytes(ImageFormat::Gif);
    for (w, h) in [(5001u16, 5000u16), (16385, 1), (1, 16385), (0, 1)] {
        gif[6..8].copy_from_slice(&w.to_le_bytes());
        gif[8..10].copy_from_slice(&h.to_le_bytes());
        bad(&gif);
    }
    assert!(!svc.inner.attachments.exists());
}

#[cfg(unix)]
#[test]
fn replaced_paths_and_linked_directories_are_never_deleted() {
    let (dir, svc) = setup();
    let data = image_bytes(ImageFormat::Png);
    let pending = svc.stage_image("a", &data).unwrap();
    let path = pending.path.clone();
    fs::remove_file(&path).unwrap();
    fs::write(&path, b"replacement").unwrap();
    drop(pending);
    assert_eq!(fs::read(&path).unwrap(), b"replacement");
    fs::rename(&svc.inner.attachments, dir.path().join("other")).unwrap();
    std::os::unix::fs::symlink(dir.path().join("other"), &svc.inner.attachments).unwrap();
    assert!(svc.stage_image("a", &data).is_err());
    assert_eq!(fs::read_dir(dir.path().join("other")).unwrap().count(), 1);
}

#[test]
fn unsafe_urls_never_connect_or_echo_the_private_url() {
    let (_dir, svc) = setup();
    let urls = [
        "file:///secret.png",
        "http://127.1/secret",
        "http://[::1]/secret",
        "https://secret:password@images.invalid/path",
        "http://images.invalid:0/secret",
        "http://127.0.0.1/secret\n",
        "http://[::ffff:127.0.0.1]/secret",
    ];
    let (_cancel, results) = svc.import_remote_images(urls.iter().map(|s| s.to_string()).collect());
    for _ in urls {
        let error = results
            .recv_timeout(Duration::from_secs(3))
            .unwrap()
            .unwrap_err();
        assert!(!error.contains("secret") && !error.contains("images.invalid"));
    }
    assert!(matches!(
        results.recv_timeout(Duration::from_secs(1)),
        Err(mpsc::RecvTimeoutError::Disconnected)
    ));
    assert!(!svc.inner.attachments.exists());
}

async fn request(socket: &mut TcpStream) -> String {
    let mut buf = Vec::new();
    while !buf.ends_with(b"\r\n\r\n") {
        buf.push(socket.read_u8().await.unwrap());
        assert!(buf.len() < 8192);
    }
    String::from_utf8(buf).unwrap().to_lowercase()
}

async fn serve(responses: Vec<Vec<u8>>) -> (String, JoinHandle<Vec<String>>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!(
        "http://images.invalid:{}",
        listener.local_addr().unwrap().port()
    );
    let task = tokio::spawn(async move {
        let mut requests = Vec::new();
        for response in responses {
            let (mut socket, _) = timeout(Duration::from_secs(3), listener.accept())
                .await
                .unwrap()
                .unwrap();
            requests.push(request(&mut socket).await);
            let _ = socket.write_all(&response).await;
        }
        requests
    });
    (url, task)
}

fn redirect(location: &str) -> Vec<u8> {
    format!("HTTP/1.1 302 Found\r\nLocation: {location}\r\nContent-Length: 0\r\n\r\n").into_bytes()
}

fn response(data: &[u8]) -> Vec<u8> {
    let mut out = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: {}\r\n\r\n",
        data.len()
    )
    .into_bytes();
    out.extend_from_slice(data);
    out
}

#[test]
fn pinned_redirect_preserves_host_without_cookies_and_failed_items_do_not_end_batch() {
    let (_dir, service) = setup();
    runtime().unwrap().block_on(async {
        let data = image_bytes(ImageFormat::Png);
        let (base, server) = serve(vec![
            response(b"<html>"),
            redirect("/%E7%8C%AB.jpg?token=secret"),
            response(&data),
        ])
        .await;
        let (tx, rx) = mpsc::channel();
        let batch = Batch {
            service,
            tx,
            cancel: CancelToken::new(),
            urls: vec![format!("{base}/invalid"), format!("{base}/start#fragment")],
        };
        batch.run(web::fixture_image).await;
        let requests = server.await.unwrap();
        assert!(requests[0].starts_with("get /invalid "));
        assert!(requests[1].starts_with("get /start "));
        assert!(requests[2].starts_with("get /%e7%8c%ab.jpg?token=secret "));
        for req in requests {
            assert!(req.contains(&format!("host: {}\r\n", &base[7..])));
            assert!(req.contains("accept: image/*"));
            assert!(
                !req.contains("authorization:")
                    && !req.contains("cookie:")
                    && !req.contains("referer:")
            );
        }
        assert!(rx.try_recv().unwrap().is_err());
        let item = rx.try_recv().unwrap().unwrap().accept();
        assert_eq!(item["name"], "猫.png");
        assert_eq!(item["mime"], "image/png");
        assert!(!item.to_string().contains("secret"));
        assert_eq!(fs::read(item["path"].as_str().unwrap()).unwrap(), data);
    });
}

#[test]
fn revalidates_redirects_and_bounds_redirect_count_and_body_size() {
    runtime().unwrap().block_on(async {
        let private = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let private_url = format!("http://{}/secret", private.local_addr().unwrap());
        let (base, task) = serve(vec![redirect(&private_url)]).await;
        let denied = timeout(Duration::from_secs(3), download(&base, web::fixture_image))
            .await
            .unwrap();
        assert!(denied.is_err());
        assert!(timeout(Duration::from_millis(50), private.accept())
            .await
            .is_err());
        task.await.unwrap();
        for reply in [
            redirect("http://127.0.0.1:0/secret"),
            redirect("file:///secret"),
            redirect("http://secret@images.invalid:80/image"),
            redirect("http://[::1]/secret"),
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 0\r\n\r\n".to_vec(),
            b"HTTP/1.1 200 OK\r\nContent-Length: 16777217\r\n\r\n".to_vec(),
        ] {
            let (base, task) = serve(vec![reply]).await;
            let err = download(&base, web::fixture_image).await.unwrap_err();
            assert!(!err.contains("secret") && !err.contains("images.invalid"));
            assert_eq!(task.await.unwrap().len(), 1);
        }
        let (base, task) = serve(vec![redirect("/loop"); MAX_REDIRECTS + 1]).await;
        assert!(download(&base, web::fixture_image)
            .await
            .unwrap_err()
            .contains("重定向过多"));
        assert_eq!(task.await.unwrap().len(), MAX_REDIRECTS + 1);
        let mut large =
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1000001\r\n".to_vec();
        large.resize(large.len() + MAX_BYTES + 1, 0);
        large.extend_from_slice(b"\r\n0\r\n\r\n");
        let (base, task) = serve(vec![large]).await;
        assert_eq!(
            download(&base, web::fixture_image).await.unwrap_err(),
            TOO_LARGE
        );
        task.await.unwrap();
    });
}

#[test]
fn cancellation_interrupts_a_stalled_response_and_never_starts_the_next_item() {
    let (_dir, service) = setup();
    runtime().unwrap().block_on(async {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!(
            "http://images.invalid:{}/image",
            listener.local_addr().unwrap().port()
        );
        let (tx, rx) = mpsc::channel();
        let cancel = CancelToken::new();
        let batch = Batch {
            service: service.clone(),
            urls: vec![url.clone(), url],
            cancel: cancel.clone(),
            tx,
        };
        let timeout_test = async {
            let server = async {
                let (mut socket, _) = listener.accept().await.unwrap();
                request(&mut socket).await;
                socket
                    .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npartial")
                    .await
                    .unwrap();
                tokio::task::yield_now().await;
                cancel.cancel();
            };
            tokio::join!(batch.run(web::fixture_image), server);
        };
        timeout(Duration::from_secs(3), timeout_test).await.unwrap();
        assert!(matches!(
            rx.try_recv(),
            Err(mpsc::TryRecvError::Disconnected)
        ));
        assert!(!service.inner.attachments.exists());
    });
}

#[test]
fn dropped_receiver_discards_its_own_unclaimed_file_and_stops_batch() {
    let (_dir, service) = setup();
    runtime().unwrap().block_on(async {
        let (base, task) = serve(vec![response(&image_bytes(ImageFormat::Png))]).await;
        let (tx, rx) = mpsc::channel();
        let batch = Batch {
            service: service.clone(),
            urls: vec![base.clone(), base],
            cancel: CancelToken::new(),
            tx,
        };
        drop(rx);
        let count = Cell::new(0);
        batch
            .run(|url| {
                count.set(count.get() + 1);
                web::fixture_image(url)
            })
            .await;
        assert_eq!(count.get(), 1);
        assert_eq!(task.await.unwrap().len(), 1);
        assert_eq!(fs::read_dir(&service.inner.attachments).unwrap().count(), 0);
    });
}
