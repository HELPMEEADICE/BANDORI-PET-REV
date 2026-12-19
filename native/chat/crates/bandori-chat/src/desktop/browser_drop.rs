//! Interpret the browser's alternative representations of a single drag.
//! Input is UTF-8. Platform adapters strip Mozilla titles from the URL list.

use percent_encoding::percent_decode_str;
use quick_xml::{
    escape::unescape,
    events::{BytesStart, Event},
    Reader,
};
use std::ops::Range;
use url::Url;

const MAX_FIELD: usize = 1024 * 1024;
const MAX_URL: usize = 8192;
const MAX_IMAGES: usize = 10;
const MAX_CANDIDATES: usize = 256;

#[derive(Default, Debug)]
pub(super) struct BrowserDrop {
    pub html: String,
    pub urls: String,
    pub text: String,
}

impl BrowserDrop {
    pub(super) fn image_urls(&self) -> Vec<String> {
        let mut images = Vec::new();
        let mut links = Vec::new();
        if self.html.len() <= MAX_FIELD {
            html_images(&self.html, &mut images);
        }
        // A drag of <a href=...><img src=...></a> can also provide the
        // navigation target in both URL and plain-text formats.
        if !images.is_empty() {
            return images;
        }
        for (field, uri_list) in [(&self.urls, true), (&self.text, false)] {
            if field.len() > MAX_FIELD {
                continue;
            }
            for line in field
                .trim_start_matches('\u{feff}')
                .split(['\r', '\n', '\0'])
                .map(str::trim)
                .filter(|s| !s.is_empty() && !s.starts_with('#'))
                .take(MAX_CANDIDATES)
            {
                if line.starts_with("//") || line.chars().any(char::is_whitespace) {
                    continue;
                }
                let Some(url) = http_url(line, None) else {
                    continue;
                };
                if image_path(&url) {
                    insert(&mut images, url);
                    if images.len() == MAX_IMAGES {
                        return images;
                    }
                } else if uri_list {
                    // An explicit browser URL may point to a CDN endpoint
                    // without a suffix. The downloader verifies its response.
                    insert(&mut links, url);
                }
            }
        }
        if images.is_empty() {
            links
        } else {
            images
        }
    }
}

fn insert(out: &mut Vec<String>, url: Url) {
    if out.len() < MAX_IMAGES && !out.iter().any(|seen| seen == url.as_str()) {
        out.push(url.into());
    }
}

fn http_url(raw: &str, base: Option<&Url>) -> Option<Url> {
    let raw = raw.trim();
    if raw.is_empty()
        || raw.len() > MAX_URL
        || raw.starts_with('#')
        || raw.starts_with("///")
        || raw.contains('\\')
        || raw.chars().any(char::is_control)
    {
        return None;
    }
    let mut url = if let Some(base) = base {
        base.join(raw).ok()?
    } else if raw.starts_with("//") {
        Url::parse(&format!("https:{raw}")).ok()?
    } else {
        let (scheme, _) = raw.split_once("://")?;
        if !scheme.eq_ignore_ascii_case("https") && !scheme.eq_ignore_ascii_case("http") {
            return None;
        }
        Url::parse(raw).ok()?
    };
    if !matches!(url.scheme(), "https" | "http")
        || !url.has_host()
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return None;
    }
    // Fragments are never sent to the image server. Preserve the query
    // verbatim, including the order and encoding of signed CDN parameters.
    url.set_fragment(None);
    (url.as_str().len() <= MAX_URL).then_some(url)
}

fn image_path(url: &Url) -> bool {
    let decoded = percent_decode_str(url.path()).decode_utf8_lossy();
    let file = decoded.rsplit('/').next().unwrap_or_default();
    file.rsplit_once('.').is_some_and(|(name, ext)| {
        !name.is_empty()
            && ["png", "jpg", "jpeg", "gif", "webp"]
                .iter()
                .any(|s| ext.eq_ignore_ascii_case(s))
    })
}

fn attribute(tag: &BytesStart<'_>, name: &[u8]) -> Option<String> {
    let attr = tag
        .html_attributes()
        .with_checks(false)
        .flatten()
        .find(|a| a.key.as_ref().eq_ignore_ascii_case(name))?;
    if attr.value.len() > MAX_URL {
        return None;
    }
    let value = std::str::from_utf8(&attr.value).ok()?;
    // Real browser fragments can mix bare query separators and HTML
    // entities. Decode each reference once, leaving other ampersands alone.
    let mut result = String::with_capacity(value.len());
    for part in value.split_inclusive(';') {
        if let Some(i) = part.rfind('&') {
            if let Ok(decoded) = unescape(&part[i..]) {
                result.push_str(&part[..i]);
                result.push_str(&decoded);
                continue;
            }
        }
        result.push_str(part);
    }
    Some(result)
}

fn html_images(raw: &str, out: &mut Vec<String>) {
    let raw = raw.split('\0').next().unwrap_or_default();
    let Some(first) = raw.find('<') else { return };
    let header = &raw[..first];
    let field = |key: &str| {
        header
            .trim_start_matches('\u{feff}')
            .split(['\r', '\n'])
            .take(64)
            .find_map(|line| {
                let (name, value) = line.split_once(':')?;
                name.trim().eq_ignore_ascii_case(key).then(|| value.trim())
            })
    };
    // CF_HTML offsets count bytes from the very start of the payload,
    // including its header. Never index into the middle of a UTF-8 character.
    let bounds = |start: &str, end: &str| -> Option<Range<usize>> {
        let range = field(start)?.parse::<usize>().ok()?..field(end)?.parse::<usize>().ok()?;
        (range.start >= first && !raw.get(range.clone())?.is_empty()).then_some(range)
    };
    let context = bounds("StartHTML", "EndHTML").unwrap_or(first..raw.len());
    let fragment = bounds("StartFragment", "EndFragment")
        .filter(|r| r.start >= context.start && r.end <= context.end);
    let mut base = field("SourceURL").and_then(|s| http_url(s, None));
    let mut base_seen = false;
    let mut reader = Reader::from_str(&raw[context.clone()]);
    // HTML void elements need no matching end tag.
    reader.config_mut().check_end_names = false;
    reader.config_mut().allow_unmatched_ends = true;
    reader.config_mut().allow_dangling_amp = true;
    let mut ignored: Option<Vec<u8>> = None;
    let mut candidates = 0;
    let mut marked = false;
    loop {
        let position = context.start + reader.buffer_position() as usize;
        let event = match reader.read_event() {
            Ok(Event::Eof) | Err(_) => break,
            Ok(event) => event,
        };
        if let Some(name) = ignored.as_ref() {
            if matches!(&event, Event::End(end) if end.name().as_ref().eq_ignore_ascii_case(name)) {
                ignored = None;
            }
            continue;
        }
        let tag = match event {
            Event::Comment(c) if fragment.is_none() => {
                // Producers without usable offsets normally supply markers.
                if !marked && c.trim_ascii().eq_ignore_ascii_case(b"StartFragment") {
                    marked = true;
                    out.clear();
                    candidates = 0;
                } else if c.trim_ascii().eq_ignore_ascii_case(b"EndFragment") {
                    break;
                }
                continue;
            }
            Event::Start(tag)
                if [
                    b"script".as_slice(),
                    b"style",
                    b"textarea",
                    b"title",
                    b"template",
                ]
                .iter()
                .any(|n| tag.name().as_ref().eq_ignore_ascii_case(n)) =>
            {
                ignored = Some(tag.name().as_ref().to_vec());
                continue;
            }
            Event::Start(tag) | Event::Empty(tag) => tag,
            _ => continue,
        };
        if !base_seen && tag.name().as_ref().eq_ignore_ascii_case(b"base") {
            if let Some(href) = attribute(&tag, b"href") {
                base_seen = true;
                if let Some(url) = http_url(&href, base.as_ref()) {
                    base = Some(url);
                }
            }
        }
        if !tag.name().as_ref().eq_ignore_ascii_case(b"img")
            || fragment.as_ref().is_some_and(|r| !r.contains(&position))
            || out.len() >= MAX_IMAGES
            || candidates >= MAX_CANDIDATES
        {
            continue;
        }
        candidates += 1;
        if let Some(url) = attribute(&tag, b"src").and_then(|src| http_url(&src, base.as_ref())) {
            insert(out, url);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn html(fragment: &str) -> BrowserDrop {
        BrowserDrop {
            html: fragment.into(),
            ..Default::default()
        }
    }

    #[test]
    fn embedded_images_outrank_the_wrapping_link_and_plain_text() {
        let drop = BrowserDrop {
            html: r#"<a href="https://shop.example/detail">
                <IMG data-src="https://cdn.example/lazy.jpg" ALT="a > b" SrC = 'https://CDN.example:443/show?id=42&amp;size=2#preview'>
                <img src=https://cdn.example/cover.webp>
                <img src="https://cdn.example/show?id=42&size=2">
                </a>"#.into(),
            urls: "https://shop.example/detail\r\nhttps://cdn.example/cover.webp".into(),
            text: "https://shop.example/thumbnail.png".into(),
        };
        assert_eq!(
            drop.image_urls(),
            [
                "https://cdn.example/show?id=42&size=2",
                "https://cdn.example/cover.webp"
            ]
        );
    }

    #[test]
    fn byte_offsets_exclude_context_images_and_resolve_relative_urls() {
        let before = "<html><head><base href='../assets/'></head><body>中文<img src='before.jpg'>";
        let chosen = "<img src='images/a b.png'><img src='//files.example/id/2'>";
        let after = "<img src='after.jpg'></body></html>";
        let header = |start, end, a, b| {
            format!(
            "Version:1.0\r\nStartHTML:{start:010}\r\nEndHTML:{end:010}\r\nStartFragment:{a:010}\r\nEndFragment:{b:010}\r\nSourceURL:http://site.example/path/page\r\n"
        )
        };
        let start = header(0, 0, 0, 0).len();
        let a = start + before.len();
        let b = a + chosen.len();
        let head = header(start, b + after.len(), a, b);
        let payload = format!("{head}{before}{chosen}{after}\0");
        assert_eq!(
            html(&payload).image_urls(),
            [
                "http://site.example/assets/images/a%20b.png",
                "http://files.example/id/2"
            ]
        );
    }

    #[test]
    fn missing_or_invalid_offsets_fall_back_to_fragment_comments() {
        let document = "SourceURL:https://site.example/articles/post\r\
            <img src='outer.gif'><!-- StartFragment --><img src='../image.png'><!--EndFragment--><img src='outer2.gif'>";
        for prefix in [
            "",
            "StartHTML:-1\rEndHTML:-1\r",
            "StartFragment:20\nEndFragment:99999999999999999999999\n",
        ] {
            assert_eq!(
                html(&format!("{prefix}{document}")).image_urls(),
                ["https://site.example/image.png"]
            );
        }
    }

    #[test]
    fn html_decodes_mixed_entities_once_without_rewriting_signed_queries() {
        let fragment = "<img src='//cdn.example/a&#x2f;b&#46;png?size=2&raw=a%2Bb&amp;sig=Y%3d&equals;Q&amp;amp;end'>";
        assert_eq!(
            html(fragment).image_urls(),
            ["https://cdn.example/a/b.png?size=2&raw=a%2Bb&sig=Y%3d=Q&amp;end"]
        );
    }

    #[test]
    fn markup_like_strings_metadata_and_non_network_sources_are_not_images() {
        let fragment = r#"
            <!-- <img src='https://site.example/comment.png'> -->
            <script>let x = "<img src='https://site.example/fake'>" </script>
            <textarea><img src='https://site.example/hidden'></textarea>
            <a href="https://site.example/document">Title</a>
            <img data-src='https://site.example/lazy'><img srcset='https://site.example/other'>
            <img src='file:///C:/tmp/x.png'><img src='blob:https://site.example/id'>
            <img src='data:image/png;base64,QQ=='><img src='javascript:foo()'>
            <img src='C:\test.png'><img src='relative.png'>
            <img src='https://user:pass@site.example/private.png'>
        "#;
        assert!(html(fragment).image_urls().is_empty());
    }

    #[test]
    fn uri_lists_accept_extensionless_images_and_ignore_comments_and_titles() {
        let drop = BrowserDrop {
            urls: "\u{feff}# resource\r\nhttps://img.example/render?q=1#view\r\nImage title\nhttps://img.example/render?q=1\nhttps://img.example/id/2\0".into(),
            ..Default::default()
        };
        assert_eq!(
            drop.image_urls(),
            ["https://img.example/render?q=1", "https://img.example/id/2"]
        );
    }

    #[test]
    fn ordinary_text_does_not_trigger_a_network_request() {
        let drop = BrowserDrop {
            text: "https://site.example/article?name=file.jpg\nhttps://site.example/#cover.png\nhttps://site.example/post\nfile:///C:/a.jpg\n//server/share.png\nsee https://site.example/a.jpg\nFTP://site.example/b.png".into(),
            ..Default::default()
        };
        assert!(drop.image_urls().is_empty());
    }

    #[test]
    fn plain_text_needs_an_image_path_even_with_query_or_fragment() {
        let drop = BrowserDrop {
            text: "https://img.example/cover%2EJpEg?key=1#top\nHTTP://img.example/thumb.GIF\rhttps://img.example/banner.WeBp".into(),
            ..Default::default()
        };
        assert_eq!(
            drop.image_urls(),
            [
                "https://img.example/cover%2EJpEg?key=1",
                "http://img.example/thumb.GIF",
                "https://img.example/banner.WeBp"
            ]
        );
    }

    #[test]
    fn uri_and_text_deduplicate_actual_images_in_input_order() {
        let drop = BrowserDrop {
            urls: "https://site.example/page\r\nhttps://img.example/a.jpg\nfile:///c:/a.png".into(),
            text: "https://IMG.example/a.jpg#fragment\nhttps://img.example/b.png".into(),
            ..Default::default()
        };
        assert_eq!(
            drop.image_urls(),
            ["https://img.example/a.jpg", "https://img.example/b.png"]
        );
    }

    #[test]
    fn oversized_inputs_are_skipped_without_truncating_or_exceeding_ten_images() {
        let many = (0..15)
            .map(|i| format!("https://img.example/{i}.jpg\n"))
            .collect::<String>();
        let drop = BrowserDrop {
            html: format!(
                "<img src='https://site.example/extra'>{}",
                " ".repeat(MAX_FIELD)
            ),
            urls: format!("https://site.example/{}.jpg\n{many}", "x".repeat(MAX_URL)),
            text: many,
        };
        let images = drop.image_urls();
        assert_eq!(images.len(), MAX_IMAGES);
        assert_eq!(images[0], "https://img.example/0.jpg");
        assert_eq!(images[9], "https://img.example/9.jpg");
        let tags = (0..12)
            .map(|i| format!("<img src='https://img.example/{i}'>"))
            .collect::<String>();
        assert_eq!(html(&tags).image_urls().len(), MAX_IMAGES);
    }
}
