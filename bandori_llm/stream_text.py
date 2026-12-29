"""Collect streamed text without concatenating the entire reply per batch."""
import json
import re
from io import StringIO


class StreamText:
    """Keep the two UI channels and the original order used for token estimates."""

    def __init__(self):
        self.content = StringIO()
        self.reasoning = StringIO()
        self._combined: StringIO | None = None

    def append(self, value: str, *, reasoning: bool) -> None:
        target, other = (self.reasoning, self.content) if reasoning else (self.content, self.reasoning)
        # Most responses have only a single channel. Materialize the combined
        # stream only on the first switch to the other channel.
        if self._combined is None and other.tell():
            self._combined = StringIO()
            self._combined.write(other.getvalue())
        if self._combined is not None:
            self._combined.write(value)
        target.write(value)

    def output(self, tool_calls: list[dict]) -> str:
        if self._combined is None:
            buffer = self.content if self.content.tell() else self.reasoning
        else:
            buffer = self._combined
        if not tool_calls:
            return buffer.getvalue()
        parts = [buffer.getvalue()]
        for call in tool_calls:
            parts.extend((call["function"]["name"], call["function"]["arguments"]))
        return "".join(parts)


def add_sources(by_url: dict[str, dict], sources: list[dict]) -> None:
    """Keep the title and display order of the first occurrence."""
    for source in sources or ():
        if not isinstance(source, dict):
            continue
        url = str(source.get("url", "") or "").strip()
        if url and url not in by_url:
            title = str(source.get("title", "") or "").strip() or url
            by_url[url] = {"title": title, "url": url}


def extract_search_sources(text: str) -> list[dict]:
    sources = []
    current_title = ""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        title_match = re.match(r"^\d+\.\s+(.+)$", stripped)
        if title_match:
            current_title = title_match.group(1).strip()
            continue
        if stripped.startswith("URL:"):
            url = stripped[4:].strip()
            if url:
                sources.append({"title": current_title or url, "url": url})
            current_title = ""
    return sources


def extract_inline_search_sources(content: str) -> tuple[str, list[dict]]:
    text = str(content or "")
    sources = {}

    def collect(value):
        if not isinstance(value, dict):
            return
        raw_sources = value.get("web_search_sources") or value.get("search_sources") or value.get("sources")
        if not isinstance(raw_sources, list):
            return
        add_sources(sources, raw_sources)

    def replace_json(match):
        try:
            collect(json.loads(match.group(0)))
            return ""
        except (TypeError, ValueError):
            return match.group(0)

    pattern = re.compile(r"\{\s*\"(?:web_search_sources|search_sources|sources)\"\s*:\s*\[.*?\]\s*\}", re.DOTALL)
    cleaned = pattern.sub(replace_json, text)
    return cleaned.rstrip(), list(sources.values())
