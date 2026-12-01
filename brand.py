"""Guess a company's brand colour from its domain.

Order: manual override -> cache -> website theme-color / manifest -> logo (inline SVG,
logo images) -> CSS brand variables -> favicons. If none of these yields a vivid colour
(monochrome brands, blocked sites), the answer is None and the caller uses a neutral
"unknown company" colour instead of inventing one.

  python brand.py spotify.com google.com      # look up (uses cache)
  python brand.py --refresh softwareone.com   # ignore the cache
"""
import colorsys
import datetime as dt
import fnmatch
import io
import json
import pathlib
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter

from PIL import Image

CACHE = pathlib.Path(__file__).with_name("brand_cache.json")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130 Safari/537.36"}
RETRY_NOT_FOUND = dt.timedelta(days=14)   # site loaded but no vivid colour anywhere
RETRY_UNREACHABLE = dt.timedelta(days=1)  # site down, rate-limited, or no website

SVG_COLOUR = re.compile(r'(?:fill|stroke|stop-color)\s*[:=]\s*["\']?\s*(#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b|rgba?\([^)]*\))')
CSS_BRAND_VAR = re.compile(r'--[\w-]*(?:brand|primary|accent)[\w-]*\s*:\s*(#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b|rgba?\([^)]*\))')


def fetch(url, limit=600_000):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=8) as r:
        return r.geturl(), r.read(limit)


def to_hex(rgb):
    return "#%02x%02x%02x" % tuple(int(c) for c in rgb)


def parse_hex(value):
    value = value.strip().lower()
    if re.fullmatch(r"#[0-9a-f]{3}", value):
        value = "#" + "".join(c * 2 for c in value[1:])
    if re.fullmatch(r"#[0-9a-f]{6}", value):
        return value
    m = re.fullmatch(r"rgba?\((\d+)[ ,]+(\d+)[ ,]+(\d+).*\)", value)
    return to_hex(map(int, m.groups())) if m else None


def vivid(hex_value, min_sat=0.3, min_val=0.25):
    r, g, b = (int(hex_value[i:i + 2], 16) / 255 for i in (1, 3, 5))
    _, s, v = colorsys.rgb_to_hsv(r, g, b)
    return s >= min_sat and v >= min_val


def most_vivid_common(colours):
    """Pick the colour that appears most, weighting each occurrence by how vivid it is."""
    scores = Counter()
    for c in colours:
        c = parse_hex(c)
        if c and vivid(c):
            r, g, b = (int(c[i:i + 2], 16) / 255 for i in (1, 3, 5))
            _, s, v = colorsys.rgb_to_hsv(r, g, b)
            scores[c] += (s * v) ** 2
    return scores.most_common(1)[0][0] if scores else None


def svg_colour(text):
    return most_vivid_common(m.group(1) for m in SVG_COLOUR.finditer(text))


def image_colour(data):
    """Most prominent vivid colour in a raster image (or an SVG file).

    Pixels are grouped into hue/saturation/value buckets; each bucket scores its pixel count
    weighted by vividness, so a small bright accent beats a large dull background.
    """
    head = data[:400].lstrip().lower()
    if head.startswith(b"<svg") or head.startswith(b"<?xml"):
        return svg_colour(data.decode("utf-8", "ignore"))
    img = Image.open(io.BytesIO(data)).convert("RGBA")
    img.thumbnail((96, 96))
    pixels = img.get_flattened_data() if hasattr(img, "get_flattened_data") else img.getdata()
    buckets = {}
    for r, g, b, a in pixels:
        if a < 200:
            continue
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        if s < 0.3 or v < 0.35:
            continue
        key = (round(h * 24) % 24, round(s * 3), round(v * 3))
        bucket = buckets.setdefault(key, [0, 0.0, 0, 0, 0])
        bucket[0] += 1
        bucket[1] += (s * v) ** 2
        bucket[2] += r
        bucket[3] += g
        bucket[4] += b
    if not buckets:
        return None
    n, _, r, g, b = max(buckets.values(), key=lambda x: x[1])
    return to_hex((r / n, g / n, b / n))


def header_regions(html):
    """Parts of the page where a site's own logo lives: <header> and <nav> blocks."""
    return [m.group(0) for m in re.finditer(r"<(header|nav)\b.*?</\1>", html, re.I | re.S)][:3]


def own_logo(tag_or_block, label, in_header):
    """True for a logo of the company itself, not a customer/partner logo further down the page."""
    text = tag_or_block[:600].lower()
    return (label in text and "logo" in text) or (in_header and "logo" in text)


def logo_svgs(html, label):
    regions = header_regions(html)
    blocks = [(m.group(0), True) for r in regions for m in re.finditer(r"<a\b.*?</a>|<svg\b.*?</svg>", r, re.I | re.S)]
    blocks += [(m.group(0), False) for m in re.finditer(r"<a\b[^>]*>\s*<svg\b.*?</svg>", html, re.I | re.S)]
    return [b for b, in_header in blocks if "<svg" in b.lower() and own_logo(b, label, in_header)][:3]


def logo_images(html, label):
    regions = "".join(header_regions(html))
    found = []
    for tag in re.findall(r"<img\b[^>]*>", regions, re.I):
        if own_logo(tag, label, True):
            found.append(attr(tag, "src"))
    for tag in re.findall(r"<img\b[^>]*>", html, re.I):
        if own_logo(tag, label, False):
            found.append(attr(tag, "src"))
    return [s for s in dict.fromkeys(found) if s and not s.startswith("data:")][:4]


def attr(tag, name):
    m = re.search(rf'{name}=["\']([^"\']+)', tag, re.I)
    return m.group(1).replace("&amp;", "&") if m else None


def from_website(domain):
    """Return (colour, source); colour None with source 'unreachable' or 'not-found'."""
    label = domain.split(".")[0]
    html, base = None, f"https://{domain}"
    for url in (f"https://{domain}", f"https://www.{domain}"):
        try:
            base, raw = fetch(url)
            html = raw.decode("utf-8", "ignore")
            break
        except Exception:
            continue

    if html:
        for pattern in (
            r'<meta[^>]+name=["\']theme-color["\'][^>]*content=["\']([^"\']+)',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*name=["\']theme-color',
            r'<meta[^>]+name=["\']msapplication-TileColor["\'][^>]*content=["\']([^"\']+)',
        ):
            for m in re.finditer(pattern, html, re.I):
                colour = parse_hex(m.group(1))
                if colour and vivid(colour):
                    return colour, "theme-color"

        manifest = re.search(r'<link[^>]+rel=["\']manifest["\'][^>]*>', html, re.I)
        if manifest and attr(manifest.group(0), "href"):
            try:
                data = json.loads(fetch(urllib.parse.urljoin(base, attr(manifest.group(0), "href")))[1])
                colour = parse_hex(data.get("theme_color", ""))
                if colour and vivid(colour):
                    return colour, "manifest"
            except Exception:
                pass

        colour = most_vivid_common(filter(None, (svg_colour(svg) for svg in logo_svgs(html, label))))
        if colour:
            return colour, "logo-svg"

        for src in logo_images(html, label):
            try:
                colour = image_colour(fetch(urllib.parse.urljoin(base, src))[1])
                if colour:
                    return colour, "logo-image"
            except Exception:
                continue

        colour = most_vivid_common(m.group(1) for m in CSS_BRAND_VAR.finditer(html))
        if colour:
            return colour, "css-variable"

    icons = re.findall(r'<link[^>]+rel=["\'][^"\']*(?:apple-touch-icon|icon)[^"\']*["\'][^>]*>', html or "", re.I)
    hrefs = sorted(filter(None, (attr(tag, "href") for tag in icons)), key=lambda h: "apple-touch" not in h)
    candidates = [urllib.parse.urljoin(base, h) for h in hrefs]
    candidates.append(f"https://www.google.com/s2/favicons?domain={urllib.parse.urlparse(base).netloc or domain}&sz=128")
    for url in candidates:
        try:
            colour = image_colour(fetch(url)[1])
            if colour:
                return colour, "favicon"
        except Exception:
            continue
    return None, "not-found" if html else "unreachable"


def override_for(domain, overrides):
    """Exact match first, then patterns like "amazon.*" or "*.aws".

    A value of "unknown" marks a brand without a signature colour (monochrome logo): the light
    then uses the neutral unknown-company colour instead of whatever the guesser would pick.
    """
    if not overrides:
        return None
    if domain in overrides:
        return overrides[domain]
    for pattern, colour in overrides.items():
        if any(ch in pattern for ch in "*?[") and fnmatch.fnmatch(domain, pattern):
            return colour
    return None


def load_cache():
    return json.loads(CACHE.read_text()) if CACHE.exists() else {}


def lookup(domain, overrides=None, refresh=False):
    """Return (colour or None, source). Results are cached; failures are retried later."""
    domain = domain.lower()
    colour = override_for(domain, overrides)
    if colour:
        return (None if colour == "unknown" else colour), "override"
    cache = load_cache()
    entry = cache.get(domain)
    now = dt.datetime.now()
    if entry and not refresh and entry.get("source") != "hash":  # "hash" = guess from older versions
        if entry["colour"]:
            return entry["colour"], entry["source"]
        checked = dt.datetime.fromisoformat(entry.get("checked", "2000-01-01"))
        wait = RETRY_UNREACHABLE if entry["source"] == "unreachable" else RETRY_NOT_FOUND
        if now - checked < wait:
            return None, entry["source"]
    colour, source = from_website(domain)
    cache[domain] = {"colour": colour, "source": source, "checked": now.isoformat(timespec="seconds")}
    CACHE.write_text(json.dumps(cache, indent=2, sort_keys=True))
    return colour, source


def peek(domain, overrides=None):
    """(colour, source) from overrides or cache only, never touching the network."""
    domain = domain.lower()
    colour = override_for(domain, overrides)
    if colour:
        return (None if colour == "unknown" else colour), "override"
    entry = load_cache().get(domain)
    if not entry or entry.get("source") == "hash":
        return None, "not looked up yet"
    return entry["colour"], entry["source"]


def brand_colour(domain, overrides=None):
    return lookup(domain, overrides)[0]


if __name__ == "__main__":
    args = sys.argv[1:]
    refresh = "--refresh" in args
    for d in [a for a in args if a != "--refresh"]:
        colour, source = lookup(d, refresh=refresh)
        print(f"{d:28} {colour or '(unknown)':10} {source}")
