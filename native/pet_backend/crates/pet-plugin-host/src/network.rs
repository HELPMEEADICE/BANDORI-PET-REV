//! Public network access only. Re-check the grant and pin DNS for every hop,
//! including redirects. The caller never controls Host, proxy or framing headers.
use crate::{Error, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use pet_plugin_core::network_allowed;
use reqwest::{
    header::{HeaderMap, HeaderName, HeaderValue},
    redirect::Policy,
    Client, Method,
};
use serde_json::{json, Value};
use std::{
    net::{IpAddr, SocketAddr},
    time::Duration,
};
use tokio::{net::lookup_host, time::timeout};
use url::{Host, Url};

fn public(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => {
            let [a, b, c, _] = ip.octets();
            !(ip.is_private()
                || ip.is_loopback()
                || ip.is_link_local()
                || ip.is_multicast()
                || ip.is_documentation()
                || a == 0
                || a >= 240
                || (a == 100 && (64..=127).contains(&b))
                || (a == 192 && b == 0 && c == 0)
                || (a == 192 && b == 88 && c == 99)
                || (a == 198 && matches!(b, 18 | 19)))
        }
        IpAddr::V6(ip) => {
            let [a, b, ..] = ip.segments();
            (0x2000..=0x3fff).contains(&a)
                && !(a == 0x2001 && (b <= 0x1ff || b == 0xdb8))
                && a != 0x2002
                && !(a == 0x3fff && b < 0x1000)
        }
    }
}

fn invalid_address() -> Error {
    Error::remote("permission_denied", "A public HTTP(S) endpoint is required")
}
fn failed(_: reqwest::Error) -> Error {
    Error::remote("network_error", "Remote request failed")
}

async fn endpoint(url: &Url) -> Result<Client> {
    let port = url.port_or_known_default().ok_or_else(invalid_address)?;
    let host = url.host().ok_or_else(invalid_address)?;
    let addresses: Vec<SocketAddr> = match host {
        Host::Domain(name) => lookup_host((name, port)).await?.collect(),
        Host::Ipv4(ip) => vec![(ip, port).into()],
        Host::Ipv6(ip) => vec![(ip, port).into()],
    };
    if addresses.is_empty() || !addresses.iter().all(|addr| public(addr.ip())) {
        return Err(invalid_address());
    }
    let mut builder = Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(20))
        .redirect(Policy::none());
    if let Host::Domain(name) = host {
        builder = builder.resolve_to_addrs(name, &addresses);
    }
    builder.build().map_err(failed)
}

fn headers(data: &Value) -> Result<HeaderMap> {
    let mut headers = HeaderMap::new();
    if let Some(fields) = data.as_object() {
        for (key, value) in fields {
            let key = HeaderName::from_bytes(key.trim().as_bytes())
                .map_err(|_| Error::invalid("Invalid header name"))?;
            if matches!(
                key.as_str(),
                "host"
                    | "connection"
                    | "transfer-encoding"
                    | "content-length"
                    | "proxy-connection"
                    | "proxy-authorization"
                    | "te"
                    | "trailer"
                    | "upgrade"
            ) {
                return Err(Error::invalid("Forbidden request header"));
            }
            let value = HeaderValue::from_str(
                value
                    .as_str()
                    .ok_or_else(|| Error::invalid("Expected a header string"))?,
            )
            .map_err(|_| Error::invalid("Invalid request header"))?;
            headers.insert(key, value);
        }
    }
    Ok(headers)
}

struct Request<'a> {
    url: &'a str,
    grants: &'a Value,
    method: Method,
    headers: HeaderMap,
    body: Option<Vec<u8>>,
    limit: usize,
    package: bool,
}
impl Request<'_> {
    async fn fetch(mut self) -> Result<(Value, Vec<u8>)> {
        if !network_allowed(self.grants, self.url) {
            return Err(invalid_address());
        }
        let mut url = Url::parse(self.url).map_err(|_| invalid_address())?;
        for _ in 0..=5 {
            if !network_allowed(self.grants, url.as_str()) {
                return Err(invalid_address());
            }
            let client = endpoint(&url).await?;
            let mut request = client
                .request(self.method.clone(), url.clone())
                .headers(self.headers.clone());
            if let Some(body) = &self.body {
                request = request.body(body.clone());
            }
            let mut response = request.send().await.map_err(failed)?;
            let status = response.status().as_u16();
            if matches!(status, 301 | 302 | 303 | 307 | 308) {
                let target = response
                    .headers()
                    .get("location")
                    .and_then(|v| v.to_str().ok())
                    .ok_or_else(invalid_address)?;
                if target.contains('\\') || target.chars().any(char::is_control) {
                    return Err(invalid_address());
                }
                let next = url.join(target).map_err(|_| invalid_address())?;
                if self.package && url.scheme() == "https" && next.scheme() != "https" {
                    return Err(invalid_address());
                }
                if url.origin() != next.origin() {
                    for sensitive in ["authorization", "cookie", "proxy-authorization"] {
                        self.headers.remove(sensitive);
                    }
                }
                if status == 303
                    || (matches!(status, 301 | 302)
                        && !matches!(self.method, Method::GET | Method::HEAD))
                {
                    self.method = Method::GET;
                    self.body = None;
                    self.headers.remove("content-type");
                }
                url = next;
                continue;
            }
            if self.package && !response.status().is_success() {
                return Err(Error::remote("network_error", "Plugin download failed"));
            }
            let mut fields = serde_json::Map::new();
            for (name, value) in response.headers() {
                fields.insert(name.to_string(), json!(value.to_str().unwrap_or_default()));
            }
            let too_large = || Error::remote("response_limit", "Response exceeds its byte limit");
            if response
                .content_length()
                .is_some_and(|v| v > self.limit as u64)
            {
                return Err(too_large());
            }
            let mut bytes = Vec::new();
            while let Some(chunk) = response.chunk().await.map_err(failed)? {
                if chunk.len() > self.limit - bytes.len() {
                    return Err(too_large());
                }
                bytes.extend_from_slice(&chunk);
            }
            return Ok((
                json!({"status":status,"url":url.as_str(),"headers":fields}),
                bytes,
            ));
        }
        Err(Error::remote("redirect_limit", "Too many redirects"))
    }
}

pub async fn plugin_request(data: &Value, grants: &Value) -> Result<(Value, Vec<u8>)> {
    let name = data["method"]
        .as_str()
        .unwrap_or("GET")
        .to_ascii_uppercase();
    if !matches!(
        name.as_str(),
        "GET" | "HEAD" | "POST" | "PUT" | "PATCH" | "DELETE"
    ) {
        return Err(Error::remote(
            "unsupported_method",
            "Unsupported HTTP method",
        ));
    }
    let method =
        Method::from_bytes(name.as_bytes()).map_err(|_| Error::invalid("Invalid method"))?;
    let body = if let Some(text) = data["body_base64"].as_str() {
        Some(
            STANDARD
                .decode(text)
                .map_err(|_| Error::invalid("Invalid base64 request body"))?,
        )
    } else {
        data["body"].as_str().map(|v| v.as_bytes().to_vec())
    };
    if body.as_ref().is_some_and(|v| v.len() > 1 << 20) {
        return Err(Error::remote("request_limit", "Request exceeds 1 MiB"));
    }
    let request = Request {
        url: data["url"].as_str().ok_or_else(invalid_address)?,
        grants,
        method,
        headers: headers(&data["headers"])?,
        body,
        limit: 16 << 20,
        package: false,
    };
    timeout(Duration::from_secs(25), request.fetch())
        .await
        .map_err(|_| Error::Timeout)?
}

pub async fn download(url: &str, allow_http: bool, descriptor: bool) -> Result<Vec<u8>> {
    if !allow_http && !url.to_ascii_lowercase().starts_with("https://") {
        return Err(invalid_address());
    }
    let headers = headers(
        &json!({"accept-encoding":"identity","accept":if descriptor{"application/json"}else{"application/zip, application/octet-stream;q=0.9"}}),
    )?;
    let grants = json!({"network":true});
    let request = Request {
        url,
        grants: &grants,
        method: Method::GET,
        headers,
        body: None,
        limit: if descriptor { 256 << 10 } else { 256 << 20 },
        package: true,
    };
    Ok(timeout(
        Duration::from_secs(if descriptor { 15 } else { 25 }),
        request.fetch(),
    )
    .await
    .map_err(|_| Error::Timeout)??
    .1)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_non_global_destinations_and_ambiguous_framing() {
        for s in [
            "127.0.0.1",
            "192.168.1.2",
            "100.64.0.1",
            "169.254.169.254",
            "0.0.0.0",
            "224.1.2.3",
            "::1",
            "::ffff:127.0.0.1",
            "fd00::1",
            "fe80::2",
            "2001:db8::1",
            "2002:7f00:1::",
        ] {
            assert!(!public(s.parse().unwrap()), "{s}");
        }
        for s in ["1.1.1.1", "2606:4700:4700::1111"] {
            assert!(public(s.parse().unwrap()));
        }
        assert!(headers(&json!({"Host":"test"})).is_err());
        assert!(headers(&json!({"X-Test":"text\r\nbad"})).is_err());
        assert!(headers(&json!({"Accept":"application/json"})).is_ok());
    }
}
