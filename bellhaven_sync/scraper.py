"""Website scraper.

Crawls the whole operator site from the home page (same host, HTML only) and
parses every community detail page. It deliberately does NOT trust the
directory listing alone: a community can be live on the site without being in
the paginated directory (it happens right after an acquisition), so discovery
follows every internal link.

The parser is strict. A community page that cannot be parsed aborts the run:
silently skipping it would make the matcher think the community was removed.
"""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from typing import Callable

USER_AGENT = "ownership-sync/1.0"
_SKIP_PREFIXES = ("/api", "/crm", "/welcome", "/static")
_SKIP_EXTENSIONS = (".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf", ".xml", ".json", ".txt")
_COMMUNITY_PATH = re.compile(r"^/communities/([^/?#]+)$")
_CITY_LINE = re.compile(r"^(?P<city>.+?),\s*(?P<state>[A-Za-z]{2})\s+(?P<zip>\d{5})(?:-\d{4})?$")


class ScrapeError(RuntimeError):
    """The site could not be read reliably. The run must stop."""


@dataclass
class Location:
    slug: str
    url: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care_offerings: list[str] = field(default_factory=list)
    administrator: str = ""
    phone: str = ""
    found_via: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Location":
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


@dataclass
class SiteSnapshot:
    locations: list[Location]
    pages_crawled: int
    directory_claimed: int | None = None   # "34 communities listed"
    homepage_claimed: int | None = None    # "we proudly serve 35 communities"
    directory_slugs: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- parsing

class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.text: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.text.append(data)


class _DetailParser(HTMLParser):
    """Collects the <h1> and every <dt>/<dd> pair of a community page.

    A <dd> is kept as text segments split on <br> plus the text of any
    <span class="badge"> children (the care offerings).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h1: list[str] = []
        self.fields: dict[str, dict] = {}
        self._h1_open = False
        self._h1_done = False
        self._mode: str | None = None
        self._label: list[str] = []
        self._segments: list[list[str]] = [[]]
        self._badges: list[str] = []
        self._badge: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "h1" and not self._h1_done:
            self._h1_open = True
        elif tag == "dt":
            self._mode, self._label = "dt", []
        elif tag == "dd":
            self._mode, self._segments, self._badges, self._badge = "dd", [[]], [], None
        elif tag == "br" and self._mode == "dd":
            self._segments.append([])
        elif tag == "span" and self._mode == "dd" and "badge" in (attrs.get("class") or "").split():
            self._badge = []

    def handle_endtag(self, tag):
        if tag == "h1" and self._h1_open:
            self._h1_open, self._h1_done = False, True
        elif tag == "dt":
            self._mode = None
        elif tag == "span" and self._badge is not None:
            text = _clean("".join(self._badge))
            if text:
                self._badges.append(text)
            self._badge = None
        elif tag == "dd" and self._mode == "dd":
            label = _clean("".join(self._label)).lower()
            segments = [s for s in (_clean("".join(seg)) for seg in self._segments) if s]
            if label:
                self.fields[label] = {"segments": segments, "badges": list(self._badges)}
            self._mode = None

    def handle_data(self, data):
        if self._h1_open:
            self.h1.append(data)
        elif self._mode == "dt":
            self._label.append(data)
        elif self._mode == "dd":
            (self._badge if self._badge is not None else self._segments[-1]).append(data)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def parse_links(html: str) -> tuple[list[str], str]:
    parser = _LinkParser()
    parser.feed(html)
    return parser.links, _clean(" ".join(parser.text))


def parse_community(html: str, url: str, slug: str) -> Location:
    """Parse one community detail page. Raises ScrapeError if a required field is missing."""
    parser = _DetailParser()
    parser.feed(html)
    name = _clean("".join(parser.h1))
    address = parser.fields.get("address", {}).get("segments", [])
    if not name or len(address) < 2:
        raise ScrapeError(f"{url}: could not find a name and a two-line address (page layout changed?)")
    match = _CITY_LINE.match(address[-1])
    if not match:
        raise ScrapeError(f"{url}: could not read city/state/zip from {address[-1]!r}")
    care = parser.fields.get("care offerings", {})
    offerings = care.get("badges") or [s.strip() for seg in care.get("segments", []) for s in seg.split(",") if s.strip()]
    return Location(
        slug=slug,
        url=url,
        name=name,
        street=", ".join(address[:-1]),
        city=match["city"].strip(),
        state=match["state"].upper(),
        zip=match["zip"],
        care_offerings=offerings,
        administrator=" ".join(parser.fields.get("administrator", {}).get("segments", [])),
        phone=" ".join(parser.fields.get("phone", {}).get("segments", [])),
    )


# --------------------------------------------------------------------------- fetching

def fetch(url: str, *, timeout: float = 30, retries: int = 3, sleep: Callable[[float], None] = time.sleep) -> str | None:
    """GET a page. Returns None for a 404 or a non-HTML response; raises ScrapeError otherwise."""
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if "html" not in (response.headers.get_content_type() or ""):
                    return None
                charset = response.headers.get_content_charset() or "utf-8"
                return response.read().decode(charset, "replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            last = exc
            if exc.code not in (429, 500, 502, 503, 504):
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        if attempt < retries:
            sleep(1.5 ** attempt)
    raise ScrapeError(f"GET {url} failed: {last}")


def _normalise_link(href: str, current_url: str, host: str) -> str | None:
    """Resolve a link to a same-site path (keeping ?page=N), or None if it should not be crawled."""
    parsed = urllib.parse.urlparse(urllib.parse.urljoin(current_url, href.strip()))
    if parsed.scheme not in ("http", "https") or parsed.netloc != host:
        return None
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    lowered = path.lower()
    if lowered.startswith(_SKIP_PREFIXES) or lowered.endswith(_SKIP_EXTENSIONS):
        return None
    return path + ("?" + parsed.query if parsed.query else "")


def crawl(
    base_url: str,
    *,
    fetcher: Callable[[str], str | None] = fetch,
    delay: float = 0.1,
    max_pages: int = 500,
    sleep: Callable[[float], None] = time.sleep,
) -> SiteSnapshot:
    base_url = base_url.rstrip("/")
    host = urllib.parse.urlparse(base_url).netloc
    queue: deque[str] = deque(["/"])
    seen: set[str] = set()
    found_via: dict[str, list[str]] = {}
    locations: dict[str, Location] = {}
    snapshot = SiteSnapshot(locations=[], pages_crawled=0)

    while queue:
        path = queue.popleft()
        if path in seen:
            continue
        if len(seen) >= max_pages:
            raise ScrapeError(f"crawl stopped after {max_pages} pages; the site may have a link loop")
        seen.add(path)
        url = base_url + path
        html = fetcher(url)
        community = _COMMUNITY_PATH.match(path)
        if html is None:
            if community:
                raise ScrapeError(f"{url} is linked from {found_via.get(path)} but could not be loaded")
            if path == "/":
                raise ScrapeError(f"{url} did not return an HTML page")
            snapshot.warnings.append(f"skipped {path} (not found or not HTML)")
            continue
        snapshot.pages_crawled += 1
        links, text = parse_links(html)

        if community:
            locations[path] = parse_community(html, url, community.group(1))
        elif path.split("?")[0] == "/communities":
            claimed = re.search(r"(\d+)\s+communities\s+listed", text, re.I)
            if claimed:
                snapshot.directory_claimed = int(claimed.group(1))
        elif path == "/":
            claimed = re.search(r"serve\s+(\d+)\s+communities", text, re.I)
            if claimed:
                snapshot.homepage_claimed = int(claimed.group(1))

        for href in links:
            target = _normalise_link(href, url, host)
            if target is None:
                continue
            if _COMMUNITY_PATH.match(target):
                sources = found_via.setdefault(target, [])
                if path not in sources:
                    sources.append(path)
                if path.split("?")[0] == "/communities":
                    slug = _COMMUNITY_PATH.match(target).group(1)
                    if slug not in snapshot.directory_slugs:
                        snapshot.directory_slugs.append(slug)
            if target not in seen:
                queue.append(target)
        if delay:
            sleep(delay)

    for path, location in locations.items():
        location.found_via = found_via.get(path, [])
    snapshot.locations = sorted(locations.values(), key=lambda loc: loc.name.lower())

    slugs = [loc.slug for loc in snapshot.locations]
    if len(set(slugs)) != len(slugs):
        raise ScrapeError("two community pages share a slug")
    if snapshot.directory_claimed is not None and len(snapshot.directory_slugs) < snapshot.directory_claimed:
        raise ScrapeError(
            f"directory says {snapshot.directory_claimed} communities are listed but only "
            f"{len(snapshot.directory_slugs)} were found; pagination may have changed"
        )
    hidden = [loc.name for loc in snapshot.locations if loc.slug not in snapshot.directory_slugs]
    if hidden:
        snapshot.warnings.append(
            "not in the paginated directory, found through other links: " + ", ".join(hidden)
        )
    if snapshot.homepage_claimed is not None and snapshot.homepage_claimed != len(snapshot.locations):
        snapshot.warnings.append(
            f"home page says {snapshot.homepage_claimed} communities, scraper found {len(snapshot.locations)}"
        )
    return snapshot
