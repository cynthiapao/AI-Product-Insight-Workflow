from __future__ import annotations

import json
import re
import socket
from dataclasses import dataclass
import ipaddress
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.parse import urlencode, urlsplit

from .config import SourceConfig
from .models import EvidenceItem, ProductCandidate


USER_AGENT = "AIProductInsightBot/0.1 (+human-reviewed portfolio research)"
DEFAULT_MAX_RESPONSE_BYTES = 2_000_000


class FetchError(RuntimeError):
    pass


def is_safe_public_url(url: str) -> bool:
    if re.search(r"[\x00-\x20\\]", url):
        return False
    try:
        parts = urlsplit(url)
        _ = parts.port  # Validate malformed ports before attempting a request.
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return False
    hostname = parts.hostname.casefold().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".localhost") or hostname.endswith(".local"):
        return False
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        # inet_aton accepts shortened/hexadecimal numeric hosts (e.g. 127.1).
        try:
            socket.inet_aton(hostname)
        except OSError:
            return True
        return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def _validate_fetch_target(url: str) -> None:
    if not is_safe_public_url(url):
        raise FetchError(f"Refusing non-public URL: {url}")
    parts = urlsplit(url)
    addresses = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise FetchError(f"Refusing URL resolving to a non-public address: {url}")


class SafeRedirectHandler(HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_fetch_target(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True)
class FetchedPage:
    url: str
    text: str


class HttpFetcher:
    def __init__(
        self,
        timeout: int = 25,
        retries: int = 2,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        self.timeout = timeout
        self.retries = retries
        self.max_response_bytes = max_response_bytes

    def fetch_bytes(self, url: str) -> bytes:
        return self._fetch(url)[0]

    def _fetch(self, url: str) -> tuple[bytes, str]:
        _validate_fetch_target(url)
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
                with build_opener(SafeRedirectHandler()).open(request, timeout=self.timeout) as response:
                    body = response.read(self.max_response_bytes + 1)
                    if len(body) > self.max_response_bytes:
                        raise FetchError(f"Response exceeded {self.max_response_bytes} bytes: {url}")
                    return body, response.geturl()
            except (HTTPError, URLError, TimeoutError) as exc:
                last_error = exc
                if isinstance(exc, HTTPError) and 400 <= exc.code < 500 and exc.code not in {408, 429}:
                    break
                if attempt < self.retries:
                    time.sleep(0.4 * (attempt + 1))
        raise FetchError(f"Unable to fetch {url}: {last_error}")

    def fetch_text(self, url: str) -> str:
        return self.fetch_bytes(url).decode("utf-8", errors="replace")

    def fetch_page(self, url: str) -> FetchedPage:
        body, final_url = self._fetch(url)
        return FetchedPage(final_url, body.decode("utf-8", errors="replace"))

    def fetch_json(self, url: str) -> Any:
        return json.loads(self.fetch_text(url))


def _text(node: ET.Element | None, names: tuple[str, ...]) -> str:
    if node is None:
        return ""
    for child in list(node):
        local = child.tag.rsplit("}", 1)[-1].lower()
        if local in names and child.text:
            return " ".join(child.text.split())
    return ""


def _published(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            return parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None


def parse_feed(xml_text: str, source: SourceConfig) -> list[ProductCandidate]:
    root = ET.fromstring(xml_text)
    nodes = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() in {"item", "entry"}]
    candidates: list[ProductCandidate] = []
    for node in nodes[: source.limit]:
        title = _text(node, ("title",))
        summary = unescape(_text(node, ("description", "summary", "content")))
        published = _text(node, ("pubdate", "published", "updated"))
        link = _text(node, ("link",))
        if not link:
            for child in list(node):
                if child.tag.rsplit("}", 1)[-1].lower() == "link" and child.attrib.get("href"):
                    link = child.attrib["href"]
                    break
        if title and link:
            candidates.append(
                ProductCandidate(
                    name=title,
                    url=link,
                    source=source.name,
                    summary=" ".join(summary.split())[:1200],
                    published_at=_published(published),
                )
            )
    return candidates


def fetch_hackernews(source: SourceConfig, fetcher: HttpFetcher) -> list[ProductCandidate]:
    ids = fetcher.fetch_json(str(source.url))[: source.limit]
    candidates: list[ProductCandidate] = []
    for item_id in ids:
        item = fetcher.fetch_json(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json")
        if not item or not item.get("title") or not item.get("url"):
            continue
        candidates.append(
            ProductCandidate(
                name=item["title"],
                url=item["url"],
                source=source.name,
                summary=f"Hacker News discussion score: {item.get('score', 0)}",
                published_at=datetime.fromtimestamp(item["time"]) if item.get("time") else None,
            )
        )
    return candidates


def fetch_hackernews_search(source: SourceConfig, fetcher: HttpFetcher) -> list[ProductCandidate]:
    """Find recent AI Show HN launches with a direct product link and discussion."""
    cutoff = int((datetime.now(timezone.utc) - timedelta(days=source.lookback_days)).timestamp())
    hits: dict[str, dict[str, Any]] = {}
    query_errors: list[str] = []
    for query in ("AI", "agent", "assistant"):
        params = urlencode({
            "query": query,
            "tags": "show_hn",
            "numericFilters": f"created_at_i>{cutoff},num_comments>={source.min_comments},points>={source.min_points}",
            "hitsPerPage": 50,
        })
        try:
            payload = fetcher.fetch_json(f"{source.url}?{params}")
        except (FetchError, OSError, ValueError) as exc:
            query_errors.append(f"{query}: {exc}")
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
            query_errors.append(f"{query}: invalid search response")
            continue
        for hit in payload.get("hits", []):
            if isinstance(hit, dict) and str(hit.get("objectID", "")).isdigit():
                hits[str(hit["objectID"])] = hit
    if len(query_errors) == 3:
        raise FetchError("Hacker News search unavailable: " + "; ".join(query_errors))

    candidates: list[ProductCandidate] = []
    ranked = sorted(hits.values(), key=lambda hit: (hit.get("num_comments") or 0, hit.get("points") or 0), reverse=True)
    for hit in ranked:
        title = str(hit.get("title") or "")
        url = str(hit.get("url") or "")
        if (not title.lower().startswith("show hn:") or not is_safe_public_url(url)
                or classify_source_type(url) != "official"
                or (urlsplit(url).hostname or "").lower() == "hn.algolia.com"):
            continue
        name_and_pitch = re.sub(r"^show hn:\s*", "", title, flags=re.I)
        name = re.split(r"\s+[–—-]\s+|,\s+", name_and_pitch, maxsplit=1)[0].strip()
        if not name or len(name) > 160:
            continue
        pitch = _plain_hn_text(str(hit.get("story_text") or ""))
        summary = f"{name_and_pitch}. {pitch}".strip()[:1200]
        created_at = hit.get("created_at_i")
        candidates.append(ProductCandidate(
            name=name,
            url=url,
            source=source.name,
            summary=summary,
            hn_story_id=int(hit["objectID"]),
            announcement_url=url,
            discussion_points=max(0, hit.get("points") or 0),
            discussion_comments=max(0, hit.get("num_comments") or 0),
            published_at=datetime.fromtimestamp(created_at, timezone.utc) if isinstance(created_at, int) else None,
        ))
        if len(candidates) >= source.limit:
            break
    return candidates


def fetch_product_updates(source: SourceConfig, fetcher: HttpFetcher) -> list[ProductCandidate]:
    """Find dated, product-owned announcements; watchlist membership is not adoption proof."""
    cutoff = int((datetime.now(timezone.utc) - timedelta(days=source.lookback_days)).timestamp())
    candidates: list[ProductCandidate] = []
    errors: list[str] = []
    for product in source.products:
        params = urlencode({"query": product.name, "tags": "story", "hitsPerPage": 30,
                            "numericFilters": f"created_at_i>{cutoff},num_comments>={source.min_comments},points>={source.min_points}"})
        try:
            payload = fetcher.fetch_json(f"{source.url}?{params}")
            if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
                raise FetchError("invalid product update search response")
        except (FetchError, OSError, ValueError) as exc:
            errors.append(f"{product.name}: {exc}")
            continue
        for hit in payload["hits"]:
            if not isinstance(hit, dict):
                continue
            url, title = str(hit.get("url") or ""), str(hit.get("title") or "")
            host = (urlsplit(url).hostname or "").lower()
            created = hit.get("created_at_i")
            if (not is_safe_public_url(url) or not str(hit.get("objectID", "")).isdigit()
                    or not isinstance(created, int) or created <= cutoff
                    or (hit.get("num_comments") or 0) < source.min_comments
                    or (hit.get("points") or 0) < source.min_points
                    or not any(host == d or host.endswith("." + d) for d in product.official_domains)
                    or not re.search(r"(?<!\w)" + re.escape(product.name) + r"(?!\w)", title, re.I)
                    or urlsplit(url).path.rstrip("/") == ""):
                continue
            candidates.append(ProductCandidate(
                name=product.name, url=product.url, source=source.name,
                summary=f"{title}. {_plain_hn_text(str(hit.get('story_text') or ''))}"[:1200],
                published_at=datetime.fromtimestamp(created, timezone.utc),
                hn_story_id=int(hit["objectID"]), announcement_url=url,
                market_segment="established", official_domains=product.official_domains,
                discussion_points=max(0, hit.get("points") or 0),
                discussion_comments=max(0, hit.get("num_comments") or 0),
            ))
    if len(errors) == len(source.products) and errors:
        raise FetchError("Product update queries failed: " + "; ".join(errors))
    if errors:
        import warnings
        warnings.warn("Partial product update search failure: " + "; ".join(errors), RuntimeWarning)
    candidates.sort(key=lambda c: (c.discussion_comments, c.discussion_points), reverse=True)
    # Keep a balanced pool: one announcement per product before second announcements.
    first, rest, seen = [], [], set()
    for candidate in candidates:
        (rest if candidate.name in seen else first).append(candidate)
        seen.add(candidate.name)
    return (first + rest)[:source.limit]


def fetch_product_feed(source: SourceConfig, fetcher: HttpFetcher) -> list[ProductCandidate]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=source.lookback_days)
    candidates = []
    for item in parse_feed(fetcher.fetch_text(str(source.url)), source):
        if not item.published_at or item.published_at.replace(tzinfo=item.published_at.tzinfo or timezone.utc) < cutoff:
            continue
        for product in source.products:
            host = (urlsplit(str(item.url)).hostname or "").lower()
            if (not is_safe_public_url(str(item.url))
                    or not any(host == d or host.endswith("." + d) for d in product.official_domains)
                    or not re.search(r"(?<!\w)" + re.escape(product.name) + r"(?!\w)", item.name, re.I)):
                continue
            candidates.append(ProductCandidate(
                name=product.name, url=product.url, source=source.name,
                summary=f"{item.name}. {item.summary}"[:1200], published_at=item.published_at,
                announcement_url=item.url, official_domains=product.official_domains,
                market_segment="established",
            ))
    return candidates


def _plain_hn_text(value: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", unescape(value)).split())


def fetch_source(source: SourceConfig, fetcher: HttpFetcher) -> list[ProductCandidate]:
    if source.kind == "product_feed":
        return fetch_product_feed(source, fetcher)
    if source.kind == "product_updates":
        return fetch_product_updates(source, fetcher)
    if source.kind == "rss":
        return parse_feed(fetcher.fetch_text(str(source.url)), source)
    if source.kind == "hackernews":
        return fetch_hackernews(source, fetcher)
    if source.kind == "hackernews_search":
        return fetch_hackernews_search(source, fetcher)
    raise ValueError(f"Unsupported source kind: {source.kind}")


class _ReadableHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.title = ""
        self.in_title = False
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "svg", "noscript"}:
            self.skip_depth += 1
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "svg", "noscript"} and self.skip_depth:
            self.skip_depth -= 1
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        value = " ".join(data.split())
        if not value:
            return
        if self.in_title:
            self.title += value
        elif len(value) >= 20:
            self.parts.append(value)


def fetch_evidence(candidate: ProductCandidate, fetcher: HttpFetcher) -> EvidenceItem:
    parser = _ReadableHTML()
    parser.feed(fetcher.fetch_text(str(candidate.url)))
    excerpt = "\n".join(parser.parts)[:5000]
    if len(excerpt) < 20:
        excerpt = candidate.summary or f"Public page for {candidate.name}"
    return EvidenceItem(
        title=parser.title[:240] or candidate.name,
        url=candidate.url,
        excerpt=excerpt,
        source_type=classify_source_type(str(candidate.url)),
    )


def classify_source_type(url: str) -> str:
    hostname = (urlsplit(url).hostname or "").lower()
    if hostname == "producthunt.com" or hostname.endswith(".producthunt.com"):
        return "feed"
    community_hosts = ("wikipedia.org", "reddit.com", "news.ycombinator.com")
    if any(hostname == host or hostname.endswith(f".{host}") for host in community_hosts):
        return "community"
    return "official"
