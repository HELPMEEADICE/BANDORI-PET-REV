use crate::{transport::http_error, Result};
use http_body_util::{BodyExt, Full};
use hyper::{body::Bytes, client::conn::http1, Request, Uri};
use hyper_util::{client::proxy::matcher::Matcher, rt::TokioIo};
use serde_json::Value;
use std::{
    io,
    pin::Pin,
    sync::{Arc, OnceLock},
    task::{Context, Poll},
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf},
    net::{lookup_host, TcpStream},
};
use tokio_rustls::{
    rustls::{crypto::CryptoProvider, pki_types::ServerName, ClientConfig, RootCertStore},
    TlsConnector,
};

type Guard<'a> = dyn Fn() -> Result<()> + Send + Sync + 'a;
trait Socket: AsyncRead + AsyncWrite + Send + Unpin {}
impl<T: AsyncRead + AsyncWrite + Send + Unpin> Socket for T {}
type Stream<'a> = Box<dyn Socket + 'a>;

struct Guarded<'a, T> {
    stream: T,
    check: &'a Guard<'a>,
    reason: &'a OnceLock<String>,
}
impl<T: AsyncRead + Unpin> AsyncRead for Guarded<'_, T> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_read(cx, buf)
    }
}
impl<T: AsyncWrite + Unpin> AsyncWrite for Guarded<'_, T> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        if let Err(reason) = (self.check)() {
            let _ = self.reason.set(reason);
        }
        if self.reason.get().is_some() {
            return Poll::Ready(Err(io::ErrorKind::PermissionDenied.into()));
        }
        Pin::new(&mut self.stream).poll_write(cx, buf)
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_flush(cx)
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_shutdown(cx)
    }
}

fn tls_connector() -> Result<&'static TlsConnector> {
    static TLS: OnceLock<Result<TlsConnector>> = OnceLock::new();
    TLS.get_or_init(|| {
        let mut roots = RootCertStore::empty();
        roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        roots.add_parsable_certificates(rustls_native_certs::load_native_certs().certs);
        // Reuse the host provider if installed. The two existing workspaces
        // select ring for reqwest, tungstenite and rustls on every platform.
        #[allow(deprecated, reason = "match the existing rustls 0.23 provider without introducing a second TLS backend")]
        let provider = CryptoProvider::get_default().cloned().unwrap_or_else(||
            Arc::new(tokio_rustls::rustls::crypto::ring::default_provider()));
        let config = ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .map_err(|_| "TLS initialization failed")?
            .with_root_certificates(roots)
            .with_no_client_auth();
        Ok(TlsConnector::from(Arc::new(config)))
    })
    .as_ref()
    .map_err(Clone::clone)
}
fn host(uri: &Uri) -> Result<&str> {
    let name = uri.host().ok_or("Invalid authority")?;
    if name.is_empty() {
        return Err("Invalid authority".into());
    }
    Ok(name.trim_start_matches('[').trim_end_matches(']'))
}
fn port(uri: &Uri) -> Result<u16> {
    let default = match uri.scheme_str() {
        Some("http") => 80,
        Some("https") => 443,
        _ => return Err("Unsupported screen transport".into()),
    };
    Ok(uri.port_u16().unwrap_or(default))
}
async fn tls<'a>(stream: Stream<'a>, uri: &Uri) -> Result<Stream<'a>> {
    let name =
        ServerName::try_from(host(uri)?.to_owned()).map_err(|_| "Invalid TLS server name")?;
    let tls = tls_connector()?
        .connect(name, stream)
        .await
        .map_err(|_| "TLS connection failed")?;
    Ok(Box::new(tls))
}

async fn tunnel(
    stream: &mut Stream<'_>,
    target: &Uri,
    auth: Option<&hyper::header::HeaderValue>,
) -> Result<()> {
    let authority = format!(
        "{}:{}",
        target.host().ok_or("Invalid authority")?,
        port(target)?
    );
    let mut request = format!("CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n");
    if let Some(auth) = auth {
        request.push_str("Proxy-Authorization: ");
        request.push_str(auth.to_str().map_err(|_| "Invalid proxy header")?);
        request.push_str("\r\n");
    }
    request.push_str("\r\n");
    stream
        .write_all(request.as_bytes())
        .await
        .map_err(|_| "Proxy write failed")?;
    stream.flush().await.map_err(|_| "Proxy write failed")?;
    let mut bytes = Vec::with_capacity(1024);
    while !bytes.ends_with(b"\r\n\r\n") {
        if bytes.len() >= 16384 {
            return Err("Proxy response too large".into());
        }
        bytes.push(
            stream
                .read_u8()
                .await
                .map_err(|_| "Proxy response failed")?,
        );
    }
    let mut headers = [httparse::EMPTY_HEADER; 64];
    let mut response = httparse::Response::new(&mut headers);
    if !response.parse(&bytes).is_ok_and(|s| s.is_complete()) || response.code != Some(200) {
        return Err("Proxy tunnel rejected".into());
    }
    Ok(())
}

enum Response {
    Complete(Value),
    Redirect { status: u16, location: String },
}

async fn execute(
    req: &pet_llm::Request,
    follow: bool,
    check: &Guard<'_>,
    dispatch: &Guard<'_>,
    reason: &OnceLock<String>,
) -> Result<Response> {
    check()?;
    let target: Uri = req
        .url
        .as_str()
        .parse()
        .map_err(|_| "Invalid screen endpoint")?;
    let local = host(&target)?.eq_ignore_ascii_case("localhost")
        || host(&target)?
            .parse::<std::net::IpAddr>()
            .is_ok_and(|ip| ip.is_loopback());
    let proxy = if local {
        None
    } else {
        Matcher::from_system().intercept(&target)
    };
    let connect = proxy.as_ref().map_or(&target, |p| p.uri());
    let addresses = lookup_host((host(connect)?, port(connect)?))
        .await
        .map_err(|_| "DNS resolution failed")?;
    let mut connection = None;
    for address in addresses {
        check()?;
        if let Ok(stream) = TcpStream::connect(address).await {
            connection = Some(stream);
            break;
        }
    }
    check()?;
    let mut stream: Stream<'_> = Box::new(Guarded {
        stream: connection.ok_or("Connection failed")?,
        check,
        reason,
    });
    if connect.scheme_str() == Some("https") {
        stream = tls(stream, connect).await?;
    }
    let path = target
        .path_and_query()
        .ok_or("Invalid request path")?
        .as_str();
    let mut builder = if follow {
        Request::get(path)
    } else {
        Request::post(path).header("Content-Type", "application/json")
    }
    .header("Host", target.authority().ok_or("Invalid host")?.as_str())
    .header("Connection", "close");
    if let Some(proxy) = proxy {
        if target.scheme_str() == Some("https") {
            tunnel(&mut stream, &target, proxy.basic_auth()).await?;
            stream = tls(stream, &target).await?;
        } else {
            builder = builder.uri(target);
            if let Some(auth) = proxy.basic_auth() {
                builder = builder.header("Proxy-Authorization", auth);
            }
        }
    }
    check()?;
    for (name, value) in &req.headers {
        if !matches!(name.as_str(), "Authorization" | "User-Agent") {
            return Err("Unexpected screen header".into());
        }
        builder = builder.header(name, value);
    }
    let data = if follow {
        Vec::new()
    } else {
        serde_json::to_vec(req.body.as_ref().ok_or("Missing model input")?)
            .map_err(|_| "Invalid model body")?
    };
    if data.len() > pet_llm::LIMIT {
        return Err("Screen input too large".into());
    }
    let request = builder
        .body(Full::new(Bytes::from(data)))
        .map_err(|_| "Invalid screen request")?;
    // This outer layer sees HTTP application bytes only. DNS, CONNECT and
    // TLS negotiation can fail without starting a paid model request. The
    // lower layer still checks every partial write on the physical socket.
    let started = std::sync::atomic::AtomicBool::new(false);
    let before_send = || {
        check()?;
        if !follow && !started.swap(true, std::sync::atomic::Ordering::Relaxed) {
            dispatch()?;
        }
        Ok(())
    };
    let stream = Guarded {
        stream,
        check: &before_send,
        reason,
    };
    let (mut sender, connection) = http1::handshake(TokioIo::new(stream))
        .await
        .map_err(|_| "HTTP setup failed")?;
    let response = async move {
        let response = sender
            .send_request(request)
            .await
            .map_err(|_| "HTTP request failed")?;
        let status = response.status().as_u16();
        if matches!(status, 301..=303) || (follow && matches!(status, 307 | 308)) {
            let location = response
                .headers()
                .get(hyper::header::LOCATION)
                .and_then(|v| v.to_str().ok())
                .filter(|v| !v.trim().is_empty() && !v.contains('\\'))
                .ok_or_else(|| http_error(status))?;
            return Ok(Response::Redirect {
                status,
                location: location.to_owned(),
            });
        }
        if !response.status().is_success() {
            return Err(http_error(status));
        }
        let mut body = response.into_body();
        let mut buf = vec![];
        while let Some(frame) = body.frame().await {
            if let Ok(bytes) = frame.map_err(|_| "HTTP read failed")?.into_data() {
                if buf.len().saturating_add(bytes.len()) > pet_llm::LIMIT {
                    return Err("Response too large".into());
                }
                buf.extend_from_slice(&bytes);
            }
        }
        serde_json::from_slice(&buf)
            .map(Response::Complete)
            .map_err(|_| "Invalid JSON response".into())
    };
    tokio::pin!(response);
    tokio::select! {
        r=&mut response=>r,
        r=connection=>{
            r.map_err(|_|"HTTP connection failed")?;
            response.await
        }
    }
}

pub(super) async fn post(
    mut req: pet_llm::Request,
    check: &Guard<'_>,
    dispatch: &Guard<'_>,
) -> Result<Value> {
    if !matches!(req.url.scheme(), "http" | "https")
        || req.url.host().is_none()
        || !req.url.username().is_empty()
        || req.url.password().is_some()
    {
        return Err("Invalid screen origin".into());
    }
    let origin = req.url.origin();
    let mut seen = Vec::new();
    loop {
        req.url.set_fragment(None);
        let reason = OnceLock::new();
        let result = execute(&req, !seen.is_empty(), check, dispatch, &reason).await;
        if let Some(reason) = reason.into_inner() {
            return Err(reason);
        }
        match result? {
            Response::Complete(data) => return Ok(data),
            Response::Redirect { status, location } => {
                check()?;
                let mut next = req.url.join(&location).map_err(|_| http_error(status))?;
                next.set_fragment(None);
                // Keep the original authority, budget and authorization guard.
                // Redirects can only fetch a result, never replay a screenshot.
                if next.scheme() != req.url.scheme()
                    || next.origin() != origin
                    || !next.username().is_empty()
                    || next.password().is_some()
                    || seen.len() >= 10
                    || seen.iter().filter(|url| **url == next).count() >= 4
                {
                    return Err(http_error(status));
                }
                seen.push(next.clone());
                req.url = next;
                req.body = None;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};

    #[tokio::test]
    async fn revoked_authorization_prevents_remainder_of_a_partial_write() {
        let (stream, mut reader) = tokio::io::duplex(1);
        let allowed = AtomicBool::new(true);
        let check = || {
            if allowed.load(Ordering::Acquire) {
                Ok(())
            } else {
                Err("revoked".into())
            }
        };
        let reason = OnceLock::new();
        let mut socket = Guarded {
            stream,
            check: &check,
            reason: &reason,
        };
        assert_eq!(socket.write(b"ab").await.unwrap(), 1);
        allowed.store(false, Ordering::Release);
        assert_eq!(reader.read_u8().await.unwrap(), b'a');
        assert!(socket.write_all(b"b").await.is_err());
        allowed.store(true, Ordering::Release);
        assert!(socket.write_all(b"c").await.is_err());
        drop(socket);
        assert_eq!(reason.get().unwrap(), "revoked");
        assert!(reader.read_u8().await.is_err());
    }
}
