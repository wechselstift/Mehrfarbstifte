"""
Creates sitemap.xml from the HTML files of a website.

- every .html file next to this script  -> normal entry
- every .html file in /videos (and its subfolders) -> entry with video data

The video data is read from the page itself: first from the VideoObject
JSON-LD block, then from the <video> tag, <title> and meta description.

Needs Python 3.9+, no extra packages. Run: python make_sitemap.py
"""

import json
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

# ---------------- SETTINGS ----------------
BASE_URL = "https://vierfarbkuli.de/"   # address of the folder this script is in
VIDEO_DIR = "videos"                # subfolder with the watch pages
OUTPUT = "sitemap.xml"
STRIP_HTML = False                  # True: /artikel instead of /artikel.html
SKIP_FILES = {"404.html"}           # files that should not be listed
# ------------------------------------------

ROOT = Path(__file__).resolve().parent
NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
NS_VIDEO = "http://www.google.com/schemas/sitemap-video/1.1"


class PageParser(HTMLParser):
    """Collects the few things we need from a page."""

    def __init__(self):
        super().__init__()
        self.title = ""
        self.description = ""
        self.canonical = ""
        self.noindex = False
        self.poster = ""
        self.video_src = ""
        self.json_ld = []
        self._capture = None
        self._buffer = []
        self._in_video = False

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "").strip() for k, v in attrs}
        if tag == "title" and not self.title:
            self._capture, self._buffer = "title", []
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._capture, self._buffer = "script", []
        elif tag == "meta":
            name = a.get("name", "").lower()
            content = a.get("content", "")
            if name == "description":
                self.description = content
            elif name in ("robots", "googlebot"):
                if re.search(r"\b(noindex|none)\b", content.lower()):
                    self.noindex = True
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonical = a.get("href", "")
        elif tag == "video":
            self._in_video = True
            self.poster = self.poster or a.get("poster", "")
            self.video_src = self.video_src or a.get("src", "")
        elif tag == "source" and self._in_video:
            self.video_src = self.video_src or a.get("src", "")

    def handle_data(self, data):
        if self._capture:
            self._buffer.append(data)

    def handle_endtag(self, tag):
        if tag == "video":
            self._in_video = False
        if tag == self._capture:
            text = "".join(self._buffer).strip()
            if tag == "title":
                self.title = " ".join(text.split())
            else:
                self.json_ld.append(text)
            self._capture = None


def read_page(path):
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    parser = PageParser()
    parser.feed(text)
    parser.close()
    return parser


def page_url(path, page, warnings):
    """Public address of a file. A canonical on the same domain wins."""
    rel = path.relative_to(ROOT).as_posix()
    if path.name.lower() == "index.html":
        rel = rel[: -len(path.name)]
    elif STRIP_HTML:
        rel = rel[: -len(path.suffix)]
    url = urljoin(BASE_URL, quote(rel))

    if page.canonical:
        canonical = urljoin(url, page.canonical)
        if re.search(r"\.(mp4|m4v|webm|mov|ogv|mkv)$", urlsplit(canonical).path.lower()):
            warnings.append(f"{path.relative_to(ROOT)}: canonical zeigt auf die "
                            "Videodatei statt auf die Seite, wurde ignoriert")
            return url
        if urlsplit(canonical).netloc.lower() == urlsplit(BASE_URL).netloc.lower():
            return canonical
        warnings.append(f"{path.relative_to(ROOT)}: canonical zeigt auf eine "
                        f"andere Domain ({canonical}), wurde ignoriert")
    return url


def find_video_object(data):
    """Searches a JSON-LD structure for the first VideoObject."""
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        types = data.get("@type", [])
        if "VideoObject" in (types if isinstance(types, list) else [types]):
            return data
        items = data.values()
    else:
        return None
    for item in items:
        found = find_video_object(item)
        if found:
            return found
    return None


def first(value):
    """First plain text value of a JSON-LD property."""
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, dict):
        value = value.get("url") or value.get("contentUrl") or ""
    return str(value or "").strip()


def to_seconds(duration):
    """PT2M30S -> 150"""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)(?:\.\d+)?S)?)?",
                     duration)
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    total = d * 86400 + h * 3600 + mi * 60 + s
    return total if 1 <= total <= 28800 else None  # range allowed by Google


def same_page(a, b):
    """True if both addresses lead to the same page."""
    def norm(u):
        parts = urlsplit(u)
        path = re.sub(r"(/index)?(\.html?)?/?$", "", parts.path.lower())
        return parts.netloc.lower().removeprefix("www."), path, parts.query
    return norm(a) == norm(b)


def is_html_page(u):
    return urlsplit(u).path.lower().endswith((".html", ".htm", "/"))


def video_data(path, page, url, warnings):
    """Returns the video tags as a list, or None if something is missing."""
    name = path.relative_to(ROOT)
    obj = {}
    for block in page.json_ld:
        try:
            obj = find_video_object(json.loads(block)) or {}
        except json.JSONDecodeError as err:
            warnings.append(f"{name}: Fehler im JSON-LD, Zeile {err.lineno}: {err.msg}")
        if obj:
            break

    thumb = first(obj.get("thumbnailUrl")) or page.poster

    # The video file must be a real file, never the watch page itself
    content = ""
    for label, value in (("contentUrl", first(obj.get("contentUrl"))),
                         ("<video>/<source> src", page.video_src)):
        if not value:
            continue
        full = urljoin(url, value)
        if same_page(full, url) or is_html_page(full):
            warnings.append(f"{name}: {label} zeigt auf eine Seite statt auf "
                            f"die Videodatei ({full}), wurde ignoriert")
            continue
        content = full
        break

    player = first(obj.get("embedUrl"))
    if player and same_page(urljoin(url, player), url):
        warnings.append(f"{name}: embedUrl zeigt auf die Seite selbst, wurde "
                        "ignoriert (Zeile im JSON-LD bitte löschen)")
        player = ""

    title = first(obj.get("name")) or page.title
    description = first(obj.get("description")) or page.description

    missing = [label for label, value in (
        ("Vorschaubild", thumb), ("Titel", title),
        ("Beschreibung", description), ("Videodatei", content or player),
    ) if not value]
    if missing:
        warnings.append(f"{name}: {', '.join(missing)} fehlt, "
                        "nur als normale Seite eingetragen")
        return None

    tags = [
        ("thumbnail_loc", urljoin(url, thumb)),
        ("title", title),
        ("description", description[:2048]),
    ]
    if content:
        tags.append(("content_loc", content))
    if player:
        tags.append(("player_loc", urljoin(url, player)))
    seconds = to_seconds(first(obj.get("duration")))
    if seconds:
        tags.append(("duration", str(seconds)))
    if first(obj.get("uploadDate")):
        tags.append(("publication_date", first(obj.get("uploadDate"))))
    return tags


def html_files(folder, recursive):
    files = folder.rglob("*") if recursive else folder.glob("*")
    return sorted(
        (f for f in files
         if f.is_file() and f.suffix.lower() == ".html"
         and f.name.lower() not in SKIP_FILES
         # Search Console verification file
         and not re.fullmatch(r"google[0-9a-f]{16}\.html", f.name.lower())),
        key=lambda f: (f.name.lower() != "index.html", f.as_posix().lower()),
    )


def main():
    global BASE_URL
    if "deinblog.de" in BASE_URL:
        sys.exit("Bitte zuerst oben im Skript BASE_URL auf deine Adresse setzen.")
    BASE_URL = BASE_URL.rstrip("/") + "/"

    ET.register_namespace("", NS)
    ET.register_namespace("video", NS_VIDEO)
    urlset = ET.Element(f"{{{NS}}}urlset")

    warnings, seen = [], set()
    pages = videos = 0
    jobs = [(f, False) for f in html_files(ROOT, recursive=False)]
    if (ROOT / VIDEO_DIR).is_dir():
        jobs += [(f, True) for f in html_files(ROOT / VIDEO_DIR, recursive=True)]
    else:
        warnings.append(f"Ordner '{VIDEO_DIR}' nicht gefunden")

    for path, is_video in jobs:
        page = read_page(path)
        if page.noindex:
            warnings.append(f"{path.relative_to(ROOT)}: noindex, übersprungen")
            continue
        url = page_url(path, page, warnings)
        if url in seen:
            warnings.append(f"{path.relative_to(ROOT)}: {url} ist schon "
                            "eingetragen, übersprungen")
            continue
        seen.add(url)

        entry = ET.SubElement(urlset, f"{{{NS}}}url")
        ET.SubElement(entry, f"{{{NS}}}loc").text = url
        tags = video_data(path, page, url, warnings) if is_video else None
        if tags:
            video = ET.SubElement(entry, f"{{{NS_VIDEO}}}video")
            for tag, value in tags:
                ET.SubElement(video, f"{{{NS_VIDEO}}}{tag}").text = value
            videos += 1
        else:
            pages += 1

    if not seen:
        sys.exit("Keine HTML-Dateien gefunden, nichts geschrieben.")

    out = ROOT / OUTPUT
    if out.exists():
        shutil.copy2(out, out.with_name(out.name + ".bak"))
    ET.indent(urlset)
    ET.ElementTree(urlset).write(out, encoding="UTF-8", xml_declaration=True)

    print(f"{OUTPUT} geschrieben: {pages} Seiten, {videos} Videos")
    if warnings:
        print("\nHinweise:")
        for w in warnings:
            print(" -", w)


if __name__ == "__main__":
    main()
