//! Optional public web tools. Resolve once, reject non-public address sets,
//! pin the connection and never follow an unchecked redirect.
use crate::{config::string, model::network_error, Result};
use regex::Regex;
use reqwest::{dns, Client, Response, Url};
use serde_json::{json, Value};
use std::{
    io::{ErrorKind, Read},
    net::{IpAddr, SocketAddr},
    sync::Arc,
    time::Duration,
};

fn public(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            let [a, b, c, _] = v4.octets();
            !(v4.is_private()
                || v4.is_loopback()
                || v4.is_multicast()
                || v4.is_link_local()
                || v4.is_documentation()
                || a == 0
                || a >= 240
                || (a == 100 && (64..=127).contains(&b))
                || (a == 192 && b == 0 && c == 0)
                || (a == 192 && b == 88 && c == 99)
                || (a == 198 && (18..=19).contains(&b)))
        }
        IpAddr::V6(v6) => {
            // Only global unicast. Exclude special-purpose, documentation,
            // transition and mapped ranges.
            let s = v6.segments();
            s[0] & 0xe000 == 0x2000
                && !(s[0] == 0x2001 && (s[1] < 0x200 || s[1] == 0xdb8))
                && s[0] != 0x2002
                && s[0] != 0x3fff
        }
    }
}

fn target(url: &Url) -> Result<(&str, u16)> {
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err("仅支持公开的 HTTP(S) 网页".into());
    }
    let host = url
        .host_str()
        .ok_or("缺少网页域名")?
        .trim_matches(['[', ']']);
    let port = url
        .port_or_known_default()
        .filter(|&p| p != 0)
        .ok_or("无效端口")?;
    Ok((host, port))
}

fn check_addresses(addrs: &[SocketAddr]) -> Result<()> {
    if addrs.is_empty() || addrs.iter().any(|a| !public(a.ip())) {
        return Err("无法访问非公开网络地址".into());
    }
    Ok(())
}

/// A new client serves exactly one hop. No second DNS lookup, even on retry.
struct Pinned(Vec<SocketAddr>);

impl dns::Resolve for Pinned {
    fn resolve(&self, _: dns::Name) -> dns::Resolving {
        let addresses = self.0.clone();
        Box::pin(async move { Ok(Box::new(addresses.into_iter()) as dns::Addrs) })
    }
}

pub(crate) async fn public_get(url: Url, accept: &'static str) -> Result<Response> {
    let (host, port) = target(&url)?;
    let addrs = tokio::net::lookup_host((host, port))
        .await
        .map_err(|_| "无法解析公开网络地址")?
        .collect::<Vec<_>>();
    check_addresses(&addrs)?;
    pinned_get(url, addrs, accept).await
}

async fn pinned_get(url: Url, addrs: Vec<SocketAddr>, accept: &'static str) -> Result<Response> {
    let client = Client::builder()
        .no_proxy()
        .no_gzip()
        .no_brotli()
        .no_deflate()
        .no_zstd()
        .redirect(reqwest::redirect::Policy::none())
        .dns_resolver(Arc::new(Pinned(addrs)))
        .timeout(Duration::from_secs(12))
        .user_agent(concat!(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ",
            "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
        ))
        .build()
        .map_err(network_error)?;
    client
        .get(url)
        .header(reqwest::header::ACCEPT, accept)
        .header(reqwest::header::ACCEPT_ENCODING, "identity")
        .send()
        .await
        .and_then(|r| r.error_for_status())
        .map_err(network_error)
}

#[cfg(test)]
pub(crate) async fn fixture_image(url: Url) -> Result<Response> {
    if url.host_str() == Some("images.invalid") {
        let (_, port) = target(&url)?;
        return pinned_get(
            url,
            vec![SocketAddr::from(([127, 0, 0, 1], port))],
            "image/*",
        )
        .await;
    }
    let (host, _) = target(&url)?;
    assert!(host.parse::<IpAddr>().is_ok_and(|ip| ip.is_loopback()));
    public_get(url, "image/*").await
}

const MAX_PAGE_BYTES: usize = 4 * 1024 * 1024;

// Some servers return gzip even for Accept-Encoding: identity. Keep explicit
// limits on both the network and the inflated body. A truncated footer can
// still leave usable plain text, but never display damaged binary input.
fn gunzip_limited(bytes: &[u8], limit: u64) -> Result<Vec<u8>> {
    let mut output = Vec::new();
    match flate2::read::GzDecoder::new(bytes)
        .take(limit)
        .read_to_end(&mut output)
    {
        Ok(_) => Ok(output),
        Err(e) if e.kind() == ErrorKind::UnexpectedEof && !output.is_empty() => Ok(output),
        Err(_) => Err("网页压缩数据无效".into()),
    }
}

fn decode_page(content_type: &str, encoding: &str, bytes: Vec<u8>) -> Result<String> {
    let mut params = content_type.split(';');
    let mime = params
        .next()
        .unwrap_or_default()
        .trim()
        .to_ascii_lowercase();
    if !mime.is_empty()
        && !mime.starts_with("text/")
        && !matches!(mime.as_str(), "application/json" | "application/xml")
        && !mime.ends_with("+xml")
        && !mime.ends_with("+json")
    {
        return Err("网页内容不是文本".into());
    }
    let charset = params
        .filter_map(|p| p.split_once('='))
        .find(|(key, _)| key.trim().eq_ignore_ascii_case("charset"))
        .and_then(|(_, value)| {
            encoding_rs::Encoding::for_label(value.trim().trim_matches(['"', '\'']).as_bytes())
        })
        .unwrap_or(encoding_rs::UTF_8);
    let bytes = match encoding.trim().to_ascii_lowercase().as_str() {
        "" | "identity" => bytes,
        "gzip" | "x-gzip" => gunzip_limited(&bytes, MAX_PAGE_BYTES as u64)?,
        _ => return Err("网页压缩方式不受支持".into()),
    };
    Ok(charset.decode(&bytes).0.into_owned())
}

async fn read(url: Url) -> Result<String> {
    let mut response = public_get(url, "*/*").await?;
    if response.status().is_redirection() {
        return Err("目标网页发生重定向，请使用最终网址".into());
    }
    let mut bytes = Vec::new();
    while let Some(part) = response.chunk().await.map_err(network_error)? {
        if part.len() > MAX_PAGE_BYTES - bytes.len() {
            return Err("目标网页过大".into());
        }
        bytes.extend_from_slice(&part)
    }
    let header = |name| {
        response
            .headers()
            .get(name)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
    };
    decode_page(
        header(reqwest::header::CONTENT_TYPE),
        header(reqwest::header::CONTENT_ENCODING),
        bytes,
    )
}

fn plain(html: &str) -> String {
    static MARKUP: std::sync::LazyLock<Regex> = std::sync::LazyLock::new(|| {
        Regex::new(r"(?is)<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|<[^>]+>").unwrap()
    });
    MARKUP
        .replace_all(html, " ")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .replace("&quot;", "\"")
        .replace("&#39;", "'")
        .replace("&nbsp;", " ")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&")
}

fn fetch_limit(args: &Value) -> usize {
    args["max_chars"].as_u64().unwrap_or(6000).clamp(500, 12000) as usize
}

pub(crate) async fn fetch(args: &Value) -> Result<String> {
    let url = Url::parse(string(&args["url"])).map_err(|_| "网址无效")?;
    Ok(plain(&read(url).await?)
        .chars()
        .take(fetch_limit(args))
        .collect())
}

fn search_query(cfg: &Value, args: &Value) -> Result<(Url, usize)> {
    let query = string(&args["query"]);
    if query.is_empty() || query.len() > 4096 {
        return Err("搜索关键词为空或过长".into());
    }
    let (base, param) = match string(&cfg["llm_web_search_engine"]) {
        "google" => ("https://www.google.com/search", "q"),
        "duckduckgo" => ("https://html.duckduckgo.com/html/", "q"),
        "baidu" => ("https://www.baidu.com/s", "wd"),
        "bing" => ("https://www.bing.com/search", "q"),
        _ => ("https://cn.bing.com/search", "q"),
    };
    let url = Url::parse_with_params(base, [(param, query)]).map_err(|e| e.to_string())?;
    let max = args["max_results"].as_u64().unwrap_or(5).clamp(1, 8) as usize;
    Ok((url, max))
}

pub(crate) async fn search(cfg: &Value, args: &Value) -> Result<Vec<Value>> {
    let (url, max) = search_query(cfg, args)?;
    let html = read(url.clone()).await?;
    parse_results(&html, &url, max)
}

fn parse_results(html: &str, base: &Url, max: usize) -> Result<Vec<Value>> {
    use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
    let mut hits = Vec::new();
    let re = Regex::new(r#"(?is)<a\b[^>]*?\bhref=["']([^"']+)["'][^>]*>(.*?)</a>"#).unwrap();
    for captures in re.captures_iter(html) {
        let raw = captures[1].replace("&amp;", "&");
        let Ok(mut url) = base.join(&raw) else {
            continue;
        };
        let host = url.host_str().unwrap_or_default();
        let matches = |domain: &str| host == domain || host.ends_with(&format!(".{domain}"));
        let clean = url.query_pairs().find_map(|(k, v)| match k.as_ref() {
            "uddg" if matches("duckduckgo.com") => Some(v.into_owned()),
            "q" | "url" if matches("google.com") && url.path() == "/url" => Some(v.into_owned()),
            "u" if matches("bing.com") && url.path() == "/ck/a" => URL_SAFE_NO_PAD
                .decode(v.strip_prefix("a1")?.trim_end_matches('='))
                .ok()
                .and_then(|bytes| String::from_utf8(bytes).ok()),
            _ => None,
        });
        if let Some(url_text) = clean {
            if let Ok(redirect) = Url::parse(&url_text) {
                url = redirect
            }
        }
        if !matches!(url.scheme(), "http" | "https")
            || !url.username().is_empty()
            || url.password().is_some()
        {
            continue;
        }
        let host = url.host_str().unwrap_or_default();
        if ["bing.com", "google.com", "duckduckgo.com", "microsoft.com"]
            .iter()
            .any(|s| host.ends_with(s))
        {
            continue;
        }
        let title = plain(&captures[2]);
        if title.chars().count() < 4 || hits.iter().any(|hit: &Value| hit["url"] == url.as_str()) {
            continue;
        }
        hits.push(json!({"url":url.as_str(),"title":title.chars().take(220).collect::<String>()}));
        if hits.len() >= max {
            break;
        }
    }
    if hits.is_empty() {
        return Err("未找到可核实的公开搜索结果".into());
    }
    Ok(hits)
}

/// Consume standalone source objects used by older compatible providers.
/// Do not strip unrelated or malformed JSON. Prefer the first source title
/// supplied by a local search over annotations repeated by the model.
pub(crate) fn sources(
    content: &mut String,
    search: &mut Vec<Value>,
    annotations: &mut Vec<Value>,
) -> Vec<Value> {
    use std::sync::LazyLock;
    static INLINE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r#"(?s)\{\s*"(?:web_search_sources|search_sources|sources)"\s*:\s*\[.*?\]\s*\}"#)
            .expect("source metadata pattern")
    });
    let mut seen = std::collections::HashSet::new();
    let mut result = Vec::new();
    let mut add = |source: &Value| {
        let url = string(&source["url"]);
        let title = string(&source["title"]);
        if !url.is_empty() && seen.insert(url.to_owned()) {
            result.push(json!({"url":url,"title":if title.is_empty(){url}else{title}}));
        }
    };
    for item in search.drain(..).chain(annotations.drain(..)) {
        add(&item);
    }
    let mut clean = String::new();
    let mut last = 0;
    for item in INLINE.find_iter(content) {
        let Ok(value) = serde_json::from_str::<Value>(item.as_str()) else {
            continue;
        };
        let Some(list) = ["web_search_sources", "search_sources", "sources"]
            .iter()
            .find_map(|k| value[*k].as_array())
        else {
            continue;
        };
        for source in list {
            add(source);
        }
        clean.push_str(&content[last..item.start()]);
        last = item.end();
    }
    if last != 0 {
        clean.push_str(&content[last..]);
        clean.truncate(clean.trim_end().len());
        *content = clean;
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn explicit_web_queries_use_safe_defaults_and_limits() {
        let args: Value = serde_json::from_str(r#"{"query":"Bandori","max_results":2}"#).unwrap();
        let cfg = json!({});
        let (url, max) = search_query(&cfg, &args).unwrap();
        assert_eq!(url.as_str(), "https://cn.bing.com/search?q=Bandori");
        assert_eq!(max, 2);
        for value in [json!(f64::INFINITY), json!(1e200), json!("Infinity")] {
            let params = json!({"query":"q","max_results":value,"max_chars":value});
            assert_eq!(search_query(&cfg, &params).unwrap().1, 5);
            assert_eq!(fetch_limit(&params), 6000);
        }
        assert_eq!(fetch_limit(&json!({"max_chars":99999})), 12000);
        assert!(search_query(&cfg, &json!({"query":"x".repeat(4097)})).is_err());
    }
    #[test]
    fn gzip_limit_applies_to_decompressed_output() {
        use flate2::{write::GzEncoder, Compression};
        use std::io::Write;
        let mut encoder = GzEncoder::new(Vec::new(), Compression::best());
        for _ in 0..1000 {
            encoder.write_all(&[0; 64_000]).unwrap();
        }
        let bomb = encoder.finish().unwrap();
        assert!(bomb.len() < 250_000);
        assert_eq!(gunzip_limited(&bomb, 1_000_000).unwrap().len(), 1_000_000);
    }

    #[test]
    fn web_pages_respect_declared_charset_and_tolerate_missing_gzip_footer() {
        use flate2::{write::GzEncoder, Compression};
        use std::io::Write;
        let page = "<html>你好，香澄！</html>";
        let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
        encoder.write_all(page.as_bytes()).unwrap();
        let mut bytes = encoder.finish().unwrap();
        assert_eq!(
            decode_page("text/html", "GZIP", bytes.clone()).unwrap(),
            page
        );
        bytes.truncate(bytes.len() - 7);
        assert_eq!(gunzip_limited(&bytes, 1_000_000).unwrap(), page.as_bytes());
        assert!(gunzip_limited(b"not gzip", 1_000_000).is_err());
        let gb = encoding_rs::GBK.encode(page).0.into_owned();
        assert_eq!(
            decode_page("text/html; CHARSET=\"gb2312\"", "identity", gb).unwrap(),
            page
        );
        assert!(decode_page("image/png", "", Vec::new()).is_err());
        assert!(decode_page("text/plain", "br", Vec::new()).is_err());
    }
    #[test]
    fn inline_sources_preserve_provider_order_and_invalid_json() {
        let mut txt =
            r#"reply {"sources":[{"url":"one"},{"url":"two"}]}{"sources":[oops]}"#.to_owned();
        let mut hits = vec![json!({"url":"one","title":"Title"})];
        let mut annotations = vec![json!({"url":"one","title":"Other"})];
        let items = sources(&mut txt, &mut hits, &mut annotations);
        assert_eq!(txt, r#"reply {"sources":[oops]}"#);
        assert_eq!(
            items,
            json!([{"url":"one","title":"Title"},{"url":"two","title":"two"}])
                .as_array()
                .unwrap()
                .clone()
        );
        assert!(hits.is_empty() && annotations.is_empty());
    }
    #[test]
    fn disallows_ambiguous_hosts_and_mixed_public_private_answers() {
        assert!(Url::parse("http://example.com:bad/path").is_err());
        for raw in [
            "ftp://example.org/image",
            "http://a:b@example.org/",
            "http://example.org:0/",
        ] {
            assert!(target(&Url::parse(raw).unwrap()).is_err());
        }
        let public = "93.184.216.34:443".parse().unwrap();
        assert!(check_addresses(&[]).is_err());
        assert!(check_addresses(&[public]).is_ok());
        for blocked in [
            "127.0.0.1:443",
            "192.168.1.5:443",
            "224.0.0.1:443",
            "[::ffff:127.0.0.1]:443",
            "[::1]:443",
        ] {
            assert!(check_addresses(&[public, blocked.parse().unwrap()]).is_err());
        }
    }
    #[test]
    fn resolves_search_anchors_without_following_tracking_urls() {
        let base = Url::parse("https://www.bing.com/search").unwrap();
        let html = r#"<a href="/ck/a?u=a1aHR0cHM6Ly9leGFtcGxlLm9yZy8">Example <b>Site</b></a>
        <a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2F">Repeat</a>
        <a href="https://www.google.com/url?q=https%3A%2F%2Fexample.com%2F">Another</a>"#;
        let rows = parse_results(html, &base, 8).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0]["url"], "https://example.org/");
        assert_eq!(rows[0]["title"], "Example Site");
        assert_eq!(rows[1]["url"], "https://example.com/");
    }
    #[test]
    fn blocks_special_use_and_local_addresses() {
        for address in [
            "127.0.0.1",
            "10.0.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "198.18.0.1",
            "fd00::1",
            "169.254.169.254",
        ] {
            assert!(!public(address.parse().unwrap()), "{address}");
        }
        assert!(public("1.1.1.1".parse().unwrap()));
        assert_eq!(
            plain("<style>x</style><div>hello &amp; bye</div><script>hidden</script>"),
            "hello & bye"
        );
    }
}
