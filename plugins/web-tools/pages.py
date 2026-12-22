"""Read public text pages and publication metadata without running page scripts."""

import codecs
import json
import re
from collections import Counter
from datetime import date, datetime
from email.message import Message
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from clytie.sdk import AssetQuotaExceeded
from clytie.sdk.types import Material

from .images import PageImage, download_images, media_type

PREVIEW_SHORT_CHARS = 80
VERIFICATION_SHORT_CHARS = 240

LOGIN_PROMPT = re.compile(
    r"请(?:先)?登录(?:后|以|继续)|sign in to (?:continue|view)|log in to (?:continue|view)", re.I
)
VERIFICATION_PROMPT = re.compile(
    r"请(?:先)?(?:完成|通过|进行)(?:下[列方述]的?)?(?:人机|安全|访客|身份)?验证"
    r"|(?:^|\n)(?:当前)?环境异常(?:[。，！\s]|$)|(?:^|\n)(?:人机验证|访客验证)(?:[：:\s]|$)"
    r"|verify (?:that )?you(?: are|'re) (?:a )?human|checking your browser"
    r"|complete (?:the |a )?(?:captcha|security check)",
    re.I,
)


class WebError(Exception):
    def __init__(self, code, message=None):
        super().__init__(code)
        self.code = code
        self.message = message or code


def valid_url(url):
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme in {"https", "http"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and parsed.port in {None, 80, 443}
        )
    except ValueError:
        return False


def publication(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None


def structured_date(raw):
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    pending = [obj]
    while pending:
        value = pending.pop()
        if isinstance(value, list):
            pending.extend(reversed(value))
        elif isinstance(value, dict):
            published = publication(value.get("datePublished"))
            if published:
                return published
            if "@graph" in value:
                pending.append(value["@graph"])
            if "mainEntity" in value:
                pending.append(value["mainEntity"])
    return None


class PageParser(HTMLParser):
    COMMENT_MARKERS = {
        "comment",
        "comment-body",
        "comments",
        "comment-list",
        "comments-list",
        "comment-thread",
        "comments-section",
    }
    BLOCKS = {
        "article",
        "main",
        "p",
        "div",
        "li",
        "section",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "pre",
        "tr",
    }
    HIDDEN = {
        "head",
        "nav",
        "header",
        "footer",
        "aside",
        "script",
        "style",
        "noscript",
        "template",
        "svg",
    }
    VOID = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.opened = Counter()
        self.title_parts = []
        self.body = []
        self.article = []
        self.comments = []
        self.comment_depth = None
        self.published = self.time_date = self.structured = None
        self.ld = None
        self.login = False
        self.captcha_input = False
        self.base = None
        self.has_video = False
        self.preview = {}
        self.preview_images = {"og": [], "twitter": []}
        self.body_images = []
        self.article_images = []

    def read_meta(self, attrs):
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        content = " ".join((attrs.get("content") or "").split())
        if not content:
            return
        if key in {"og:video", "og:video:url", "og:video:secure_url", "twitter:player"} or (
            key == "og:type" and content.lower().startswith("video")
        ):
            self.has_video = True
        if key == "article:published_time":
            self.published = self.published or publication(content)
        family, _, field = key.partition(":")
        if family not in self.preview_images:
            return
        if field in {"title", "description"}:
            self.preview.setdefault(key, content)
        images = self.preview_images[family]
        if field in {"image", "image:url", "image:src"}:
            images.append(PageImage(content))
        elif images and field in {"image:width", "image:height", "image:type"}:
            attribute = {"image:width": "width", "image:height": "height", "image:type": "mime"}
            setattr(images[-1], attribute[field], content)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag not in self.VOID and self.comment_depth is None:
            markers = set((attrs.get("class") or "").lower().split())
            markers.add((attrs.get("id") or "").lower())
            if (
                markers & self.COMMENT_MARKERS
                or "comment" in (attrs.get("itemprop") or "").lower().split()
                or (attrs.get("itemtype") or "").lower().rstrip("/").endswith("schema.org/comment")
            ):
                self.comment_depth = len(self.stack) + 1
        if tag == "meta":
            self.read_meta(attrs)
        if tag == "base" and self.base is None and attrs.get("href"):
            self.base = attrs["href"]
        if (
            tag == "img"
            and self.comment_depth is None
            and not any(self.opened[t] for t in self.HIDDEN)
        ):
            image = PageImage(
                attrs.get("src") or "",
                attrs.get("width") or "",
                attrs.get("height") or "",
                attrs.get("type") or "",
            )
            self.body_images.append(image)
            if self.opened["main"] or self.opened["article"]:
                self.article_images.append(image)
        if tag == "time":
            self.time_date = self.time_date or publication(attrs.get("datetime"))
        if tag == "input":
            if (attrs.get("type") or "").lower() == "password":
                self.login = True
            if any((attrs.get(key) or "").lower() == "captcha" for key in ("name", "id")):
                self.captcha_input = True
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self.ld = []
        if tag in self.BLOCKS or tag == "br":
            self.body.append("\n")
            self.article.append("\n")
            if self.comment_depth is not None:
                self.comments.append("\n")
        if tag not in self.VOID:
            self.stack.append(tag)
            self.opened[tag] += 1

    def handle_endtag(self, tag):
        if self.comment_depth is not None and tag in self.BLOCKS:
            self.comments.append("\n")
        if tag == "script" and self.ld is not None:
            self.structured = self.structured or structured_date("".join(self.ld))
            self.ld = None
        if self.opened[tag]:
            while self.stack:
                closed = self.stack.pop()
                self.opened[closed] -= 1
                if not self.opened[closed]:
                    del self.opened[closed]
                if closed == tag:
                    break
            if self.comment_depth is not None and len(self.stack) < self.comment_depth:
                self.comment_depth = None
        if tag in self.BLOCKS:
            self.body.append("\n")
            self.article.append("\n")

    def handle_data(self, data):
        if self.ld is not None:
            self.ld.append(data)
        if self.opened["title"]:
            self.title_parts.append(data)
        elif not any(self.opened[tag] for tag in self.HIDDEN):
            if self.comment_depth is not None:
                self.comments.append(data)
                return
            self.body.append(data)
            if self.opened["main"] or self.opened["article"]:
                self.article.append(data)
            if self.opened["time"] and not self.time_date:
                self.time_date = publication(data)

    @property
    def date(self):
        return self.published or self.structured or self.time_date

    @staticmethod
    def text(chunks):
        return "\n".join(
            v for line in "".join(chunks).splitlines() if (v := " ".join(line.split()))
        )

    def image_urls(self, url):
        try:
            base = urljoin(url, self.base or "")
        except ValueError:
            base = url
        preview = self.preview_images["og"] or self.preview_images["twitter"]
        in_article = bool(self.article_images) or any(s.strip() for s in self.article)
        candidates = preview + (self.article_images if in_article else self.body_images)
        return list(dict.fromkeys(address for img in candidates if (address := img.address(base))))

    def content(self):
        title = " ".join("".join(self.title_parts).split())
        text = self.text(self.article) or self.text(self.body)
        body_length = len(" ".join(text.split()))
        short = body_length < VERIFICATION_SHORT_CHARS
        signals = f"{title}\n{text}"
        login_form = self.login and (short or not any(s.strip() for s in self.article))
        if login_form or (short and LOGIN_PROMPT.search(signals)):
            raise WebError("needs_login")
        if short and (self.captcha_input or VERIFICATION_PROMPT.search(signals)):
            raise WebError("needs_verification")
        preview_title = self.preview.get("og:title") or self.preview.get("twitter:title")
        description = self.preview.get("og:description") or self.preview.get("twitter:description")
        if body_length < PREVIEW_SHORT_CHARS and (description or preview_title):
            parts = dict.fromkeys(s for s in (preview_title, description) if s)
            if text and not any(" ".join(text.split()) in part for part in parts):
                parts[text] = None
            title = preview_title or title
            text = "只读到了链接预览\n" + "\n".join(parts)
        elif description and description not in " ".join(text.split()):
            text += "\n" + description
        comments = self.text(self.comments)
        if comments:
            text += "\n页面中的评论：\n" + comments
        if self.has_video:
            text = "这个网页里有视频\n" + text
        return title or preview_title, text


def decode(body, charset, html):
    candidates = [charset]
    if html:
        meta = re.search(rb"""<meta\b[^>]*?charset\s*=\s*['"]?\s*([\w.-]+)""", body[:4096], re.I)
        xml = re.match(rb"""\s*<\?xml\b[^>]*encoding=['"]([\w.-]+)""", body[:512], re.I)
        candidates += [m[1].decode("ascii") for m in (xml, meta) if m]
    for encoding in candidates:
        if encoding:
            try:
                return body.decode(encoding, "replace")
            except (LookupError, ValueError):
                pass
    if body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return body.decode("utf-16", "replace")
    return body.decode("utf-8-sig", "replace")


async def get_page(ctx, url, maximum, timeout):
    # Preserve the final page URL for relative image sources after a redirect.
    started = ctx.clock.monotonic()
    for hop in range(4):
        if not valid_url(url):
            raise WebError("blocked_address")
        remaining = timeout if not hop else timeout - (ctx.clock.monotonic() - started)
        if remaining <= 0:
            raise WebError("timeout")
        response = await ctx.http.request(
            "GET",
            url,
            headers={"User-Agent": "Clytie"},
            max_bytes=maximum,
            timeout_s=remaining,
            follow_redirects=False,
        )
        location = next((v for k, v in response.headers.items() if k.lower() == "location"), None)
        if response.status not in {301, 302, 303, 307, 308} or location is None:
            return response, url
        try:
            target = urljoin(url, location)
            downgrade = urlsplit(url).scheme == "https" and urlsplit(target).scheme == "http"
        except ValueError as exc:
            raise WebError("redirect_failed") from exc
        if hop == 3 or downgrade:
            raise WebError("redirect_failed")
        url = target


async def fetch(ctx, url, *, metadata=False):
    read_deadline = ctx.clock.monotonic() + 30
    if not valid_url(url):
        raise WebError("blocked_address")
    maximum = 512 * 1024 if metadata else 3 * 1024 * 1024
    try:
        response, final_url = await get_page(ctx, url, maximum, 5 if metadata else 20)
    except TimeoutError as exc:
        raise WebError("timeout") from exc
    except ValueError as exc:
        if "max_bytes" in str(exc):
            raise WebError("too_large") from exc
        if str(exc) == "blocked_address":
            raise WebError("blocked_address") from exc
        if str(exc) in {"HTTP redirect limit exceeded", "HTTP redirect scheme downgrade forbidden"}:
            raise WebError("redirect_failed") from exc
        raise WebError("fetch_failed") from exc
    except OSError as exc:
        code = str(exc)
        if code not in {
            "dns_failed",
            "tls_failed",
            "connection_refused",
            "connection_reset",
            "invalid_payload",
        }:
            code = "fetch_failed"
        raise WebError(code) from exc
    if response.status in {401, 403}:
        raise WebError("needs_login")
    if not 200 <= response.status < 300:
        raise WebError(f"http_{response.status}")
    if len(response.body) > maximum:
        raise WebError("too_large")
    source = urlsplit(final_url)._replace(fragment="").geturl()
    if mime := media_type(response.body):
        if metadata:
            return None
        images = []
        if ctx.config.get("read_url", {}).get("max_images", 4):
            try:
                images.append(await ctx.asset_writer.put(response.body, mime, "web-tools"))
            except AssetQuotaExceeded:
                raise WebError("image_quota", "网页图片缓存额度不足，本次无法保存图片。") from None
        return (
            Material(title=urlsplit(source).hostname, url=source, text="图片直链。", images=images),
            1,
            len(images),
        )
    header = next((v for k, v in response.headers.items() if k.lower() == "content-type"), "")
    msg = Message()
    msg["content-type"] = header
    mime = msg.get_content_type()
    if not header or mime not in {"text/plain", "text/html", "application/xhtml+xml"}:
        raise WebError("not_text")
    text = decode(response.body, msg.get_content_charset(), mime != "text/plain")
    title = urlsplit(final_url).hostname
    published = None
    urls = []
    if mime != "text/plain":
        page = PageParser()
        page.feed(text)
        page.close()
        if metadata:
            return page.date
        page_title, text = page.content()
        title, published = page_title or title, page.date
        urls = page.image_urls(final_url)
    if metadata:
        return None
    if not text.strip() and not urls:
        raise WebError("empty")
    maximum = ctx.config.get("read_url", {}).get("max_images", 4)
    candidates = urls[:maximum]
    images = await download_images(ctx, candidates, read_deadline)
    return (
        Material(
            title=title,
            url=source,
            text=text.strip() or "网页中只有图片。",
            published_at=published,
            images=images,
        ),
        len(urls),
        len(candidates),
    )
