"""Link previews fetched by the server (#246), so the sites a bot links to never see the iPhone.

``plugin.cedric.link.preview {url}`` reads a page's title, description, site name and preview image
here, on the Hermes host, and gives the app a small inline copy of the image. The app shows a
text-only link card when the plugin is missing or the result has ``ok: false``.

Any client the gateway signed in can call this, so the fetcher is built for untrusted URLs (SSRF):

- ``http``/``https`` only, ports 80 and 443 only, no ``user:pass@`` part, 2,048 characters at most.
- The host is resolved once and **every** address it gives must be public: no loopback, private,
  link-local (cloud metadata), shared/tailnet (100.64.0.0/10), multicast or reserved address, and
  the same for an IPv4 address inside an IPv6 one. The connection then goes to the checked
  address (the name is used only for the ``Host`` header and TLS), so a second DNS answer can't
  swap in a private address (DNS rebinding).
- Redirects are followed by hand, at most ``MAX_REDIRECTS``, and each hop is checked the same way.
- One deadline covers the whole call (page and image), bytes are counted as they arrive, the
  page is cut at ``PAGE_CAP`` and an image over ``IMAGE_CAP`` is dropped. No compression
  (``Accept-Encoding: identity``), no cookies, no credentials, a generic User-Agent.
- Pages must be ``text/html`` (or XHTML); images ``png``/``jpeg``/``gif``/``webp`` (no SVG).
- Failures are answers, not errors: ``{"ok": false, "reason": "..."}`` with a coarse reason. The
  addresses a host resolved to are never sent back, so the RPC can't be used to map a network.

Results (failures too, for less time) are cached in memory, bounded by entries and bytes, so a
chat that redraws doesn't fetch again. Two calls for the same link at once share one fetch.
"""
from __future__ import annotations

import base64
import codecs
import http.client
import io
import ipaddress
import logging
import os
import re
import socket
import ssl
import threading
import time
import unicodedata
from collections import OrderedDict
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

#: The whole call, page and image together, in seconds.
DEADLINE_S = 8.0
MAX_REDIRECTS = 4
MAX_URL = 2048
ALLOWED_PORTS = (80, 443)
#: Bytes of HTML read; the rest of a longer page is never downloaded (the tags are in the head).
PAGE_CAP = 512 * 1024
#: Bytes of image downloaded before it's shrunk; a bigger one is dropped.
IMAGE_CAP = 3 * 1024 * 1024
#: The image sent to the app: longest side, and the most bytes after shrinking.
IMAGE_SIDE = 600
IMAGE_OUT_CAP = 200 * 1024
#: Bigger pictures aren't decoded at all (a small file can claim a huge size).
IMAGE_MAX_PIXELS = 12_000_000
#: Without Pillow an image is passed through only when it's already this small.
IMAGE_PASSTHROUGH_CAP = 150 * 1024
USER_AGENT = "Mozilla/5.0 (compatible; link-preview)"

CACHE_ENTRIES = 256
CACHE_BYTES = 16 * 1024 * 1024
TTL_OK_S = 6 * 3600
TTL_FAILED_S = 10 * 60

PAGE_TYPES = ("text/html", "application/xhtml+xml")
IMAGE_TYPES = {"image/png": b"\x89PNG", "image/jpeg": b"\xff\xd8\xff", "image/gif": b"GIF8", "image/webp": b"RIFF"}
REDIRECTS = (301, 302, 303, 307, 308)

TITLE_MAX = 200
DESCRIPTION_MAX = 500
SITE_MAX = 100

#: Not reachable from the internet, or a tailnet: ``is_global`` covers most; these make it explicit.
_REFUSED_NETS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.168.0.0/16", "224.0.0.0/4", "240.0.0.0/4", "::/128", "::1/128", "fc00::/7", "fe80::/10",
    "ff00::/8")]
#: NAT64: an IPv6-only host reaching an IPv4 site, which sits in the last 32 bits.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
#: Local-use NAT64, where the IPv4 bits aren't at the end: refused outright.
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


class Refused(Exception):
    """A fetch that stopped. ``reason`` is what the app gets; the message stays in the log."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason


# MARK: Addresses


def _embedded_v4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public(address: str) -> bool:
    """Whether a page at this address may be fetched: a global unicast address on the internet."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64_LOCAL:
            return False
        if ip in _NAT64:  # judge the IPv4 site behind it
            return is_public(str(_embedded_v4(ip)))
        inner = _embedded_v4(ip)
        if inner is not None and not is_public(str(inner)):
            return False
    if any(ip in net for net in _REFUSED_NETS):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def resolve(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to (an address literal resolves to itself)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as e:
        raise Refused("unreachable", f"no address for {host}: {e}") from e
    return list(dict.fromkeys(info[4][0] for info in infos))


def connect(address: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((address, port), timeout=timeout)


# MARK: URLs


def normalize(url) -> str:
    """The URL a fetch starts from: checked, lower-case scheme and host, no fragment. A bad URL
    raises ``Refused("blocked")``."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise Refused("blocked", "url must be a string of at most 2048 characters")
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in url):
        raise Refused("blocked", "url has spaces or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise Refused("blocked", f"bad url: {e}") from e
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise Refused("blocked", "only http and https links are fetched")
    if parts.username is not None or parts.password is not None:
        raise Refused("blocked", "links with a user name or password aren't fetched")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise Refused("blocked", "url has no host")
    if port is None:
        port = 443 if scheme == "https" else 80
    if port not in ALLOWED_PORTS:
        raise Refused("blocked", "only ports 80 and 443 are fetched")
    try:
        ascii_host = host if _is_ip(host) else host.encode("idna").decode("ascii").lower()
    except UnicodeError as e:
        raise Refused("blocked", f"bad host: {e}") from e
    netloc = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    if parts.port is not None and parts.port != (443 if scheme == "https" else 80):
        netloc += f":{port}"
    # Percent-encode what isn't ASCII (or is a space); what's already encoded stays as it is.
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    return urlunsplit((scheme, netloc, path, query, ""))


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


# MARK: Page parsing


class _Head(HTMLParser):
    """Collects ``<title>`` and the Open Graph, Twitter and description ``<meta>`` tags."""

    WANTED = {"og:title", "og:description", "og:site_name", "og:image", "og:image:url",
              "og:image:secure_url", "twitter:title", "twitter:description", "twitter:image",
              "twitter:image:src", "description", "application-name"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title: str | None = None
        self._in_title = False
        self._title_parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "title" and self.title is None:
            self._in_title = True
        elif tag == "meta":
            a = {k.lower(): (v or "") for k, v in attrs if k}
            key = (a.get("property") or a.get("name") or "").strip().lower()
            if key in self.WANTED and key not in self.meta and a.get("content", "").strip():
                self.meta[key] = a["content"]

    def handle_data(self, data):
        if self._in_title:
            self._title_parts.append(data)

    def handle_endtag(self, tag):
        if tag == "title" and self._in_title:
            self._in_title = False
            self.title = "".join(self._title_parts)


_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([a-zA-Z0-9_\-]+)""", re.I)


def _charset(content_type: str, body: bytes) -> str:
    for part in content_type.split(";")[1:]:
        name, _, value = part.partition("=")
        if name.strip().lower() == "charset" and value.strip():
            return _known_codec(value.strip().strip("'\""))
    found = _META_CHARSET.search(body[:4096])
    return _known_codec(found.group(1).decode("ascii")) if found else "utf-8"


def _known_codec(name: str) -> str:
    try:
        return codecs.lookup(name).name
    except LookupError:
        return "utf-8"


def clean(text, limit: int) -> str | None:
    """One line of plain text: whitespace collapsed, control and format characters gone, cut to
    ``limit`` characters with an ellipsis."""
    if not isinstance(text, str):
        return None
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c
                   for c in text if unicodedata.category(c) not in ("Cf", "Cs", "Co"))
    text = " ".join(text.split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse_page(body: bytes, content_type: str, base_url: str) -> dict:
    head = _Head()
    try:
        head.feed(body.decode(_charset(content_type, body), errors="replace"))
        head.close()
    except Exception:
        pass  # a broken page keeps whatever was read before the break
    m = head.meta
    image = m.get("og:image") or m.get("og:image:url") or m.get("og:image:secure_url") \
        or m.get("twitter:image") or m.get("twitter:image:src")
    image_url = None
    if image:
        try:
            image_url = normalize(urljoin(base_url, image.strip()))
        except (Refused, ValueError):
            image_url = None
    return {
        "title": clean(m.get("og:title") or m.get("twitter:title") or head.title, TITLE_MAX),
        "description": clean(m.get("og:description") or m.get("twitter:description") or m.get("description"),
                             DESCRIPTION_MAX),
        "site_name": clean(m.get("og:site_name") or m.get("application-name"), SITE_MAX),
        "image_url": image_url,
    }


# MARK: Images


def shrink_image(data: bytes, mime: str) -> dict | None:
    """The image the app gets: at most ``IMAGE_SIDE`` on its longest side, re-encoded, so the
    phone never decodes the site's own file. Without Pillow only a small file of a known type
    passes through as it is."""
    if not data.startswith(IMAGE_TYPES.get(mime, b"\x00\x01")):
        return None
    if mime == "image/webp" and data[8:12] != b"WEBP":
        return None
    try:
        from PIL import Image  # Hermes's own dependency (vision tools); not plugin API, so guarded
    except Exception:
        Image = None
    if Image is None:
        if len(data) > IMAGE_PASSTHROUGH_CAP:
            return None
        return {"mime": mime, "data": base64.b64encode(data).decode("ascii"), "width": None, "height": None}
    try:
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "GIF", "WEBP"]) as im:
            width, height = im.size
            if width < 1 or height < 1 or width * height > IMAGE_MAX_PIXELS:
                return None
            if im.format == "JPEG":
                im.draft("RGB", (IMAGE_SIDE, IMAGE_SIDE))
            im.seek(0)
            im.thumbnail((IMAGE_SIDE, IMAGE_SIDE))  # shrink first, so only the small copy is converted
            frame = im.convert("RGBA")
        out = io.BytesIO()
        if frame.getextrema()[3][0] < 255:  # some transparency: keep it
            frame.save(out, format="PNG", optimize=True)
            out_mime = "image/png"
        else:
            frame.convert("RGB").save(out, format="JPEG", quality=80, optimize=True)
            out_mime = "image/jpeg"
    except Exception:
        return None
    encoded = out.getvalue()
    if len(encoded) > IMAGE_OUT_CAP:
        return None
    return {"mime": out_mime, "data": base64.b64encode(encoded).decode("ascii"),
            "width": frame.width, "height": frame.height}


# MARK: Fetching


class _Deadline:
    def __init__(self, seconds: float, clock=time.monotonic):
        self.clock = clock
        self.end = clock() + seconds

    def left(self) -> float:
        left = self.end - self.clock()
        if left <= 0:
            raise Refused("timeout", "the link took too long")
        return left


class _Watchdog:
    """Shuts the socket at the deadline, so a server that drips one byte at a time (each read
    within its own timeout) still can't hold the call past it."""

    def __init__(self, sock: socket.socket, seconds: float):
        self.fired = False
        self._sock = sock
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self):
        self.fired = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def cancel(self):
        self._timer.cancel()


def _within(deadline: _Deadline, work):
    """``work()`` (a DNS lookup, which has no timeout of its own) bounded by the deadline. A lookup
    still running then is left to finish in its own thread; its answer is ignored."""
    box: dict = {}

    def run():
        try:
            box["value"] = work()
        except BaseException as e:  # handed back to the caller below
            box["error"] = e

    thread = threading.Thread(target=run, daemon=True, name="cedric-link-preview-dns")
    thread.start()
    thread.join(deadline.left())
    if thread.is_alive():
        raise Refused("timeout", "the name took too long to look up")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _iso_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Previewer:
    """Fetches and caches previews. ``resolve`` and ``connect`` are the only network edges; the
    address check sits between them and can't be turned off."""

    def __init__(self, *, resolve=resolve, connect=connect, ssl_context: ssl.SSLContext | None = None,
                 deadline_s: float = DEADLINE_S, clock=time.monotonic):
        self._resolve = resolve
        self._connect = connect
        self._ssl = ssl_context or ssl.create_default_context()
        self.deadline_s = deadline_s
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, tuple[float, int, dict]] = OrderedDict()
        self._cache_bytes = 0
        self._inflight: dict[str, threading.Event] = {}

    # Cache

    def _cached(self, key: str) -> dict | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires, _, result = entry
        if expires <= self._clock():
            self._drop(key)
            return None
        self._cache.move_to_end(key)
        return result

    def _drop(self, key: str):
        _, size, _ = self._cache.pop(key)
        self._cache_bytes -= size

    def _store(self, key: str, result: dict):
        if key in self._cache:
            self._drop(key)
        size = 512 + len((result.get("image") or {}).get("data") or "")
        ttl = TTL_OK_S if result.get("ok") else TTL_FAILED_S
        self._cache[key] = (self._clock() + ttl, size, result)
        self._cache_bytes += size
        while len(self._cache) > CACHE_ENTRIES or self._cache_bytes > CACHE_BYTES:
            self._drop(next(iter(self._cache)))

    # Public

    def preview(self, url) -> dict:
        """``{ok: true, url, final_url, title, description, site_name, image_url, image, fetched_at}``
        or ``{ok: false, url, reason, fetched_at}``. Raises ``ValueError`` only for a ``url`` that
        isn't a string."""
        if not isinstance(url, str):
            raise ValueError("url must be a string")
        try:
            key = normalize(url)
        except Refused as e:
            return {"ok": False, "url": url, "reason": e.reason, "fetched_at": _iso_now()}
        while True:
            with self._lock:
                found = self._cached(key)
                if found is not None:
                    return {**found, "url": url}
                waiting = self._inflight.get(key)
                if waiting is None:
                    done = self._inflight[key] = threading.Event()
                    break
            waiting.wait(self.deadline_s + 1)
        try:
            try:
                result = self._fetch_preview(key)
            except Exception as e:  # a page shape nobody planned for: still an answer, never a traceback
                logger.debug("cedric: link preview of %s failed: %r", key, e)
                result = {"ok": False, "url": key, "reason": "unreachable", "fetched_at": _iso_now()}
            with self._lock:
                self._store(key, result)
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            done.set()
        return {**result, "url": url}

    def _fetch_preview(self, url: str) -> dict:
        deadline = _Deadline(self.deadline_s, self._clock)
        try:
            final_url, content_type, body = self._get(url, deadline, PAGE_TYPES, PAGE_CAP, cut=True)
        except Refused as e:
            return {"ok": False, "url": url, "reason": e.reason, "fetched_at": _iso_now()}
        found = parse_page(body, content_type, final_url)
        image = None
        if found["image_url"]:
            try:
                _, image_type, data = self._get(found["image_url"], deadline, tuple(IMAGE_TYPES), IMAGE_CAP,
                                                cut=False)
                image = shrink_image(data, image_type)
            except Refused:
                image = None  # the page's preview still stands without its picture
        if not (found["title"] or found["description"] or image):
            return {"ok": False, "url": url, "reason": "no_preview", "fetched_at": _iso_now()}
        return {"ok": True, "url": url, "final_url": final_url, **found, "image": image,
                "fetched_at": _iso_now()}

    def _get(self, url: str, deadline: _Deadline, types: tuple[str, ...], cap: int, *, cut: bool):
        """GET ``url`` following checked redirects. Returns ``(final_url, content_type, body)``.
        ``cut``: keep the first ``cap`` bytes of a longer body; otherwise a longer body is refused."""
        for _ in range(MAX_REDIRECTS + 1):
            url = normalize(url)
            status, headers, body = self._request(url, deadline, types, cap, cut)
            if status in REDIRECTS:
                location = headers.get("location")
                if not location:
                    raise Refused("http_error", "redirect without a location")
                try:
                    url = urljoin(url, location.strip())
                except ValueError as e:
                    raise Refused("http_error", f"bad redirect: {e}") from e
                continue
            if status != 200:
                raise Refused("http_error", f"status {status}")
            return url, headers.get("content-type", ""), body
        raise Refused("redirects", "too many redirects")

    def _request(self, url: str, deadline: _Deadline, types, cap: int, cut: bool):
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
        addresses = _within(deadline, lambda: self._resolve(host, port))
        if not addresses or not all(is_public(a) for a in addresses):
            raise Refused("blocked", f"{host} isn't a public address")
        last_error: Exception | None = None
        sock = None
        for address in addresses:
            try:
                sock = self._connect(address, port, min(deadline.left(), 4.0))
                break
            except OSError as e:
                last_error = e
        if sock is None:
            raise Refused("unreachable", f"couldn't connect to {host}: {last_error}")
        watchdog = _Watchdog(sock, deadline.left())
        try:
            if parts.scheme == "https":
                sock.settimeout(deadline.left())
                try:
                    sock = self._ssl.wrap_socket(sock, server_hostname=host)
                except (ssl.SSLError, ssl.CertificateError) as e:
                    raise Refused("unreachable", f"TLS failed for {host}: {e}") from e
            return self._exchange(sock, host, port, parts, deadline, watchdog, types, cap, cut)
        except OSError as e:
            if watchdog.fired:
                raise Refused("timeout", "the link took too long") from e
            if isinstance(e, TimeoutError | socket.timeout):
                raise Refused("timeout", "the link took too long") from e
            raise Refused("unreachable", f"{host}: {e}") from e
        except http.client.HTTPException as e:
            if watchdog.fired:
                raise Refused("timeout", "the link took too long") from e
            raise Refused("unreachable", f"{host}: bad response: {e}") from e
        finally:
            watchdog.cancel()
            try:
                sock.close()
            except OSError:
                pass

    def _exchange(self, sock, host, port, parts, deadline, watchdog, types, cap, cut):
        conn = http.client.HTTPConnection(host, port, timeout=deadline.left())
        conn.sock = sock  # already connected to the checked address; http.client won't dial again
        sock.settimeout(deadline.left())
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
        default = 443 if parts.scheme == "https" else 80
        conn.putheader("Host", (f"[{host}]" if ":" in host else host) + ("" if port == default else f":{port}"))
        conn.putheader("User-Agent", USER_AGENT)
        conn.putheader("Accept", ", ".join(types) + ", */*;q=0.1")
        conn.putheader("Accept-Encoding", "identity")
        conn.putheader("Accept-Language", "en")
        conn.putheader("Connection", "close")
        conn.endheaders()
        response = conn.getresponse()
        headers = {k.lower(): v for k, v in response.getheaders()}
        if response.status in REDIRECTS or response.status != 200:
            return response.status, headers, b""
        encoding = headers.get("content-encoding", "identity").strip().lower()
        if encoding not in ("", "identity"):
            raise Refused("not_html" if cut else "http_error", f"compressed body ({encoding})")
        mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if mime not in types:
            raise Refused("not_html" if cut else "http_error", f"content type {mime or 'missing'}")
        headers["content-type"] = headers.get("content-type", mime) if cut else mime
        body = bytearray()
        while len(body) <= cap:
            sock.settimeout(deadline.left())
            chunk = response.read1(min(64 * 1024, cap + 1 - len(body)))
            if not chunk:
                if watchdog.fired:  # shut at the deadline, not the end of the page
                    raise Refused("timeout", "the link took too long")
                deadline.left()
                break
            body += chunk
        if len(body) > cap:
            if not cut:
                raise Refused("too_large", f"more than {cap} bytes")
            del body[cap:]
        return response.status, headers, bytes(body)


# MARK: The end-to-end rig


#: Tools/e2e only (#246): ``<name>.test:<port>``. The rig's model server stands in for one web
#: page, but it listens on 127.0.0.1, which the address check rightly refuses. With this set,
#: that one name (it must end in ``.test``, a suffix the internet never resolves, RFC 6761)
#: resolves to ``RIG_ADDRESS``, a public address the check passes, and a connection to that
#: address goes to 127.0.0.1:<port>. Everything else (the check, redirects, the deadline, the
#: parse, the image) runs as it does for a real site. Read once, from the gateway's
#: environment, which only someone with a shell on the Hermes host can set; never from a plugin
#: setting, because the dashboard and the gateway can write those.
RIG_ENV = "CEDRIC_E2E_LINK_PREVIEW"
RIG_ADDRESS = "93.184.216.34"


def rig_seams(value: str | None) -> dict:
    """``resolve``/``connect`` for ``Previewer`` from ``RIG_ENV``; empty (the real network) when
    it's unset or malformed."""
    match = re.fullmatch(r"([a-z0-9-]+(?:\.[a-z0-9-]+)*\.test):(\d{1,5})", (value or "").strip().lower())
    if not match or not 0 < int(match.group(2)) < 65536:
        if value:
            logger.warning("cedric: ignoring %s=%r (want <name>.test:<port>)", RIG_ENV, value)
        return {}
    name, port = match.group(1), int(match.group(2))
    logger.warning("cedric: link previews of %s go to 127.0.0.1:%d (%s, the e2e rig)", name, port, RIG_ENV)

    def rig_resolve(host: str, at: int) -> list[str]:
        return [RIG_ADDRESS] if host.rstrip(".").lower() == name else resolve(host, at)

    def rig_connect(address: str, at: int, timeout: float) -> socket.socket:
        if address == RIG_ADDRESS:
            return connect("127.0.0.1", port, timeout)
        return connect(address, at, timeout)

    return {"resolve": rig_resolve, "connect": rig_connect}


#: The plugin's one previewer: its cache lives as long as the gateway.
PREVIEWER = Previewer(**rig_seams(os.environ.get(RIG_ENV)))
