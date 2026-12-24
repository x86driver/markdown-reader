"""Recognise local HTML images without enabling arbitrary document HTML."""

from html import escape
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.common.html_re import open_tag
from markdown_it.rules_inline import StateInline


_START = re.compile(r"<(?:img|picture|a)(?=[\s/>])", re.I)
_OPEN = re.compile(open_tag)
_SPACE = re.compile(r"\s*")
_END_PICTURE = re.compile(r"</picture\s*>", re.I)
_END_LINK = re.compile(r"</a\s*>", re.I)
_IMAGE_PATH = re.compile(r".+\.(?:avif|bmp|gif|ico|jpe?g|png|svg|webp)$", re.I)
_SCHEME = re.compile(r"\(\s*prefers-color-scheme\s*:\s*(dark|light)\s*\)", re.I)


class _Tag(HTMLParser):
    """Read decoded attributes from one complete CommonMark opening tag."""

    name = ""

    def handle_starttag(self, tag, attrs):
        self.name = tag
        self.attrs = dict(attrs)


def _local_image(value: str | None) -> str:
    if not value or re.search(r"[\x00-\x1f\\]", value):
        return ""
    value = value.strip()
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    if url.scheme not in ("", "file") or url.netloc or url.path.startswith("//"):
        return ""
    if not _IMAGE_PATH.fullmatch(url.path):
        return ""
    return escape(value, quote=True)


def _source(attrs):
    # Only one candidate per source. Never forward a free-form srcset list.
    srcset = (attrs.get("srcset") or "").strip()
    if "," in srcset:
        return ""
    path = _local_image(srcset)
    if not path:
        return ""
    media = (attrs.get("media") or "").strip()
    if media:
        match = _SCHEME.fullmatch(media)
        if not match:
            return ""
        media = f' media="(prefers-color-scheme: {match[1].lower()})"'
    # Spaces separate descriptors in srcset, even inside quoted attributes.
    return f'<source{media} srcset="{path.replace(" ", "%20")}">'


def _image_inline(state: StateInline, silent: bool) -> bool:
    """Consume one img, optionally within picture and/or a local image link."""
    text, pos, end = state.src, state.pos, state.posMax
    if not _START.match(text, pos, end):
        return False

    def take(name):
        nonlocal pos
        start = _SPACE.match(text, pos, end).end()
        match = _OPEN.match(text, start, end)
        if not match or match[0][1:1 + len(name)].lower() != name:
            return None
        tag = _Tag()
        tag.feed(match[0])
        if tag.name != name:
            return None
        pos = match.end()
        return tag.attrs

    def close(pattern):
        nonlocal pos
        match = pattern.match(text, _SPACE.match(text, pos, end).end(), end)
        if not match:
            return False
        pos = match.end()
        return True

    link = take("a")
    href = _local_image(link.get("href")) if link is not None else ""
    if link is not None and (not href or state.linkLevel):
        return False
    picture = take("picture") is not None
    sources = []
    if picture:
        while (source := take("source")) is not None:
            sources.append(_source(source))
    attrs = take("img")
    if attrs is None or not (src := _local_image(attrs.get("src"))):
        return False
    if picture and not close(_END_PICTURE):
        return False
    if link is not None and not close(_END_LINK):
        return False

    if not silent:
        alt = attrs.get("alt") or ""
        html = f'<img src="{src}" alt="{escape(alt)}"'
        if title := attrs.get("title"):
            html += f' title="{escape(title)}"'
        width = attrs.get("width") or ""
        if re.fullmatch(r"[0-9]{1,5}%?", width):
            html += f' width="{width}"'
        html += ">"
        if picture:
            html = f'<picture>{"".join(sources)}{html}</picture>'
        if href:
            html = f'<a href="{href}">{html}</a>'
        token = state.push("html_inline", "", 0)
        token.content = html
        token.meta["image_alt"] = alt
    state.pos = pos
    return True


def images_plugin(parser: MarkdownIt) -> None:
    parser.inline.ruler.before("html_inline", "local_image", _image_inline)
