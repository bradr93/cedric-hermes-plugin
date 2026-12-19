"""Link previews (#246): the fetcher against a local test server. No internet.

The server listens on 127.0.0.1, which the fetcher must refuse, so the tests give it two seams
and nothing else: a resolver that says ``site.test`` is a public address, and a dialer that
connects that public address to the local server. The address check sits between the two and
runs as in production. Tests near the end use the real resolver and dialer and show loopback
is refused without any seam.
"""
from __future__ import annotations

import base64
import datetime as dt
import io
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import hermes_available, plugin_module

lp = plugin_module("link_preview")

PUBLIC = {"site.test": ["93.184.216.34"], "other.test": ["93.184.216.35"],
          "inside.test": ["10.0.0.5"], "metadata.test": ["169.254.169.254"],
          "tailnet.test": ["100.101.102.103"], "rebind.test": ["93.184.216.36", "127.0.0.1"],
          "v6.test": ["2606:4700::1111"]}


def png(size=(40, 20), color=(200, 30, 30)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return out.getvalue()


class Site:
    """A local web server whose pages each test sets: ``routes[path] = handler(request)``."""

    def __init__(self, tls: ssl.SSLContext | None = None):
        self.routes: dict = {}
        self.hits: list[tuple[str, dict]] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                site.hits.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                route = site.routes.get(self.path.split("?")[0])
                if route is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                try:
                    route(self)
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        if tls is not None:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def page(self, path, body: bytes | str, content_type="text/html; charset=utf-8", status=200, headers=()):
        data = body.encode() if isinstance(body, str) else body

        def route(req):
            req.send_response(status)
            req.send_header("Content-Type", content_type)
            req.send_header("Content-Length", str(len(data)))
            for k, v in headers:
                req.send_header(k, v)
            req.end_headers()
            req.wfile.write(data)

        self.routes[path] = route

    def redirect(self, path, location, status=302):
        self.page(path, b"", status=status, headers=[("Location", location), ("Set-Cookie", "session=secret")])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site():
    s = Site()
    yield s
    s.close()


class Net:
    """The two seams. ``dialed`` lists every address the fetcher really connected to."""

    def __init__(self, port: int):
        self.port = port
        self.dialed: list[tuple[str, int]] = []

    def resolve(self, host, port):
        if host in PUBLIC:
            return list(PUBLIC[host])
        return lp.resolve(host, port)  # address literals and anything else: the real resolver

    def connect(self, address, port, timeout):
        self.dialed.append((address, port))
        if address in ("93.184.216.34", "93.184.216.35", "93.184.216.36", "2606:4700::1111"):
            return socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        raise AssertionError(f"dialed {address}, which the check should have refused")


def previewer(site, **kwargs):
    net = Net(site.port)
    p = lp.Previewer(resolve=net.resolve, connect=net.connect, **kwargs)
    p.net = net
    return p


OG_PAGE = """<!doctype html><html><head>
<meta charset="utf-8">
<title>Plain title (not used)</title>
<meta property="og:title" content="Leeds &amp; back for £34">
<meta property="og:description" content="  LNER's Friday fares,
  from King's Cross. ">
<meta property="og:site_name" content="LNER">
<meta property="og:image" content="/img/card.png">
</head><body>hi</body></html>"""


# MARK: Pages


def test_open_graph_tags_make_the_preview(site):
    site.page("/", OG_PAGE)
    site.page("/img/card.png", png((1200, 630)), content_type="image/png")
    p = previewer(site)
    got = p.preview("http://site.test/")
    assert got["ok"] is True
    assert got["title"] == "Leeds & back for £34"
    assert got["description"] == "LNER's Friday fares, from King's Cross."
    assert got["site_name"] == "LNER"
    assert got["image_url"] == "http://site.test/img/card.png"
    assert got["final_url"] == "http://site.test/"
    assert got["fetched_at"].endswith("Z")
    image = got["image"]
    assert image["mime"] == "image/jpeg" and (image["width"], image["height"]) == (600, 315)
    assert base64.b64decode(image["data"]).startswith(b"\xff\xd8\xff")
    # Only the checked public address was dialled, and the requests say nothing about anyone.
    assert {a for a, _ in p.net.dialed} == {"93.184.216.34"}
    for _, headers in site.hits:
        assert headers["user-agent"] == "Mozilla/5.0 (compatible; link-preview)"
        assert headers["accept-encoding"] == "identity"
        assert headers["host"] == "site.test"
        assert "cookie" not in headers and "authorization" not in headers


def test_a_plain_title_is_enough(site):
    body = "<html><head><title>\n  Caf\xe9 &mdash; menu\n</title></head></html>".encode("latin-1")
    site.page("/p", body, content_type="text/html; charset=iso-8859-1")
    got = previewer(site).preview("http://site.test/p")
    assert got["ok"] is True
    assert got["title"] == "Café — menu"
    assert got["description"] is None and got["site_name"] is None
    assert got["image"] is None and got["image_url"] is None


def test_twitter_and_description_tags_fill_in(site):
    site.page("/", '<meta name="twitter:title" content="T"><meta name="description" content="D">'
                   '<meta name="twitter:image" content="http://other.test/i.png">')
    got = previewer(site).preview("http://site.test/")
    assert (got["title"], got["description"], got["image_url"]) == ("T", "D", "http://other.test/i.png")


def test_text_is_one_clean_line_with_a_cap(site):
    long = "word " * 200
    site.page("/", f'<title>a\u0000b‮c​d\nnext</title><meta name="description" content="{long}">')
    got = previewer(site).preview("http://site.test/")
    assert got["title"] == "a bcd next"  # a control character is a space; invisible ones go
    assert len(got["description"]) == lp.DESCRIPTION_MAX and got["description"].endswith("…")


def test_a_page_with_nothing_to_show_is_no_preview(site):
    site.page("/", "<html><body>just text</body></html>")
    assert previewer(site).preview("http://site.test/")["reason"] == "no_preview"


# MARK: Redirects and addresses


def test_a_redirect_to_a_public_page_is_followed(site):
    site.redirect("/old", "/new")
    site.redirect("/new", "http://other.test/final", status=301)
    site.page("/final", "<title>Final</title>")
    p = previewer(site)
    got = p.preview("http://site.test/old")
    assert got["title"] == "Final" and got["final_url"] == "http://other.test/final"
    assert got["url"] == "http://site.test/old"
    assert "cookie" not in site.hits[-1][1]  # the redirect's Set-Cookie isn't sent back


@pytest.mark.parametrize("target", [
    "http://inside.test/admin",          # resolves to 10.0.0.5
    "http://metadata.test/latest",       # 169.254.169.254, cloud metadata
    "http://tailnet.test/",              # 100.64.0.0/10, a tailnet
    "http://rebind.test/",               # one public and one loopback answer
    "http://127.0.0.1/",
    "http://[::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://169.254.169.254/latest/meta-data/",
    "http://2130706433/",                # 127.0.0.1 as one number
    "http://localhost/",
    "file:///etc/passwd",
    "ftp://site.test/",
    "http://site.test:8080/",            # only ports 80 and 443
    "http://user:pass@site.test/",
])
def test_redirects_to_private_or_odd_places_are_refused(site, target):
    site.redirect("/go", target)
    p = previewer(site)
    got = p.preview("http://site.test/go")
    assert got == {"ok": False, "url": "http://site.test/go", "reason": "blocked", "fetched_at": got["fetched_at"]}
    assert {a for a, _ in p.net.dialed} == {"93.184.216.34"}  # never dialled anything else


@pytest.mark.parametrize("url", ["http://inside.test/", "http://rebind.test/", "http://127.0.0.1/",
                                 "javascript:alert(1)", "data:text/html,hi", "https://site.test:22/",
                                 "http://site.test/ x", "", "http://" + "a" * 2100 + ".test/"])
def test_bad_starting_links_are_refused_without_a_connection(site, url):
    p = previewer(site)
    assert p.preview(url)["reason"] == "blocked"
    assert p.net.dialed == []


def test_too_many_redirects_stop(site):
    for i in range(10):
        site.redirect(f"/r{i}", f"/r{i + 1}")
    got = previewer(site).preview("http://site.test/r0")
    assert got["reason"] == "redirects"
    assert len(site.hits) == lp.MAX_REDIRECTS + 1


def test_an_image_on_a_private_address_is_left_out(site):
    site.page("/", '<title>T</title><meta property="og:image" content="http://inside.test/i.png">')
    p = previewer(site)
    got = p.preview("http://site.test/")
    assert got["ok"] is True and got["image"] is None
    assert {a for a, _ in p.net.dialed} == {"93.184.216.34"}


@pytest.mark.parametrize("address,public", [
    ("127.0.0.1", False), ("10.1.2.3", False), ("172.16.0.1", False), ("192.168.1.20", False),
    ("100.64.0.1", False), ("100.101.102.103", False), ("169.254.169.254", False), ("0.0.0.0", False),
    ("224.0.0.1", False), ("255.255.255.255", False), ("::1", False), ("fe80::1", False),
    ("fd7a:115c:a1e0::1", False), ("::ffff:10.0.0.1", False), ("64:ff9b::7f00:1", False),
    ("2002:7f00:1::1", False), ("::", False), ("not an address", False),
    ("93.184.216.34", True), ("2606:4700::1111", True), ("64:ff9b::808:808", True),
])
def test_only_public_addresses_pass(address, public):
    assert lp.is_public(address) is public


# MARK: Sizes, types and time


def test_an_endless_page_is_cut_at_the_cap(site):
    def endless(req):
        req.send_response(200)
        req.send_header("Content-Type", "text/html")
        req.end_headers()  # no length: the body runs until the connection closes
        req.wfile.write(b"<html><head><title>Big</title></head><body>")
        while True:
            req.wfile.write(b"x" * 65536)

    site.routes["/"] = endless
    started = time.monotonic()
    got = previewer(site).preview("http://site.test/")
    assert got["title"] == "Big"
    assert time.monotonic() - started < 3


def test_a_title_past_the_cap_is_never_read(site):
    site.page("/", b"<html><head>" + b" " * (lp.PAGE_CAP + 10) + b"<title>Late</title>")
    assert previewer(site).preview("http://site.test/")["reason"] == "no_preview"


def test_an_oversize_image_is_dropped(site):
    site.page("/", '<title>T</title><meta property="og:image" content="/big.png">')
    site.page("/big.png", b"\x89PNG" + b"\x00" * (lp.IMAGE_CAP + 1), content_type="image/png")
    got = previewer(site).preview("http://site.test/")
    assert got["ok"] is True and got["image"] is None


def test_an_image_that_claims_a_huge_size_isn_t_decoded(site):
    from PIL import Image

    out = io.BytesIO()
    Image.new("1", (8000, 8000)).save(out, format="PNG")  # 64 megapixels in a few KB
    site.page("/", '<title>T</title><meta property="og:image" content="/bomb.png">')
    site.page("/bomb.png", out.getvalue(), content_type="image/png")
    assert previewer(site).preview("http://site.test/")["image"] is None


@pytest.mark.parametrize("content_type,body", [
    ("application/json", b'{"title": "x"}'),
    ("image/png", png()),
    ("text/plain", b"<title>x</title>"),
    ("", b"<title>x</title>"),
], ids=["json", "png", "plain", "none"])
def test_pages_that_aren_t_html_are_refused(site, content_type, body):
    site.page("/", body, content_type=content_type)
    assert previewer(site).preview("http://site.test/")["reason"] == "not_html"


def test_a_compressed_page_is_refused(site):
    site.page("/", b"\x1f\x8b junk", headers=[("Content-Encoding", "gzip")])
    assert previewer(site).preview("http://site.test/")["reason"] == "not_html"


def test_an_svg_image_is_left_out(site):
    site.page("/", '<title>T</title><meta property="og:image" content="/i.svg">')
    site.page("/i.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>x</script></svg>",
              content_type="image/svg+xml")
    assert previewer(site).preview("http://site.test/")["image"] is None


def test_an_error_status_is_a_failure(site):
    assert previewer(site).preview("http://site.test/missing")["reason"] == "http_error"


def test_a_slow_server_times_out(site):
    def slow(req):
        time.sleep(3)

    site.routes["/"] = slow
    started = time.monotonic()
    assert previewer(site, deadline_s=0.5).preview("http://site.test/")["reason"] == "timeout"
    assert time.monotonic() - started < 1.5


def test_a_server_that_drips_bytes_still_times_out(site):
    def drip(req):
        req.send_response(200)
        req.send_header("Content-Type", "text/html")
        req.end_headers()
        while True:
            req.wfile.write(b" ")
            req.wfile.flush()
            time.sleep(0.05)

    site.routes["/"] = drip
    started = time.monotonic()
    assert previewer(site, deadline_s=0.6).preview("http://site.test/")["reason"] == "timeout"
    assert time.monotonic() - started < 1.5


def test_a_closed_port_is_unreachable(site):
    p = previewer(site)
    site.close()
    assert p.preview("http://site.test/")["reason"] == "unreachable"


# MARK: Cache


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_results_are_cached_until_they_expire(site):
    site.page("/", "<title>Once</title>")
    clock = Clock()
    p = previewer(site, clock=clock)
    assert p.preview("http://site.test/")["title"] == "Once"
    assert p.preview("HTTP://SITE.TEST/#part")["title"] == "Once"  # same link, other spelling
    assert len(site.hits) == 1
    clock.now += lp.TTL_OK_S + 1
    p.preview("http://site.test/")
    assert len(site.hits) == 2


def test_failures_are_cached_for_less_time(site):
    clock = Clock()
    p = previewer(site, clock=clock)
    p.preview("http://site.test/gone")
    p.preview("http://site.test/gone")
    assert len(site.hits) == 1
    clock.now += lp.TTL_FAILED_S + 1
    p.preview("http://site.test/gone")
    assert len(site.hits) == 2


def test_the_cache_is_bounded(site, monkeypatch):
    monkeypatch.setattr(lp, "CACHE_ENTRIES", 3)
    for i in range(5):
        site.page(f"/{i}", f"<title>{i}</title>")
    p = previewer(site)
    for i in range(5):
        p.preview(f"http://site.test/{i}")
    p.preview("http://site.test/0")  # evicted, so fetched again
    assert len(site.hits) == 6


def test_two_renders_at_once_share_one_fetch(site):
    def slowish(req):
        time.sleep(0.3)
        data = b"<title>Shared</title>"
        req.send_response(200)
        req.send_header("Content-Type", "text/html")
        req.send_header("Content-Length", str(len(data)))
        req.end_headers()
        req.wfile.write(data)

    site.routes["/"] = slowish
    p = previewer(site)
    results = []
    threads = [threading.Thread(target=lambda: results.append(p.preview("http://site.test/"))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [r["title"] for r in results] == ["Shared"] * 4
    assert len(site.hits) == 1


# MARK: TLS


@pytest.fixture
def tls_site():
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(1).not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                       content_commitment=False, key_encipherment=False, data_encipherment=False,
                                       key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "site.test")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(2)
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("site.test")]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))

    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        cert_path, key_path = f"{folder}/cert.pem", f"{folder}/key.pem"
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        with open(key_path, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(cert_path, key_path)
    names: list = []
    server_ctx.sni_callback = lambda sock, name, ctx: names.append(name)
    client_ctx = ssl.create_default_context(cadata=ca.public_bytes(serialization.Encoding.PEM).decode())
    s = Site(tls=server_ctx)
    s.client_ctx = client_ctx
    s.sni = names
    yield s
    s.close()


def test_https_checks_the_certificate_for_the_link_s_name(tls_site):
    tls_site.page("/", "<title>Secure</title>")
    p = previewer(tls_site, ssl_context=tls_site.client_ctx)
    got = p.preview("https://site.test/")
    assert got["title"] == "Secure"
    assert tls_site.sni == ["site.test"]  # the name went to TLS, the checked address to the socket
    assert tls_site.hits[0][1]["host"] == "site.test"


def test_https_with_a_certificate_for_another_name_fails(tls_site):
    tls_site.page("/", "<title>Secure</title>")
    p = previewer(tls_site, ssl_context=tls_site.client_ctx)
    assert p.preview("https://other.test/")["reason"] == "unreachable"
    assert tls_site.hits == []


def test_https_with_an_unknown_certificate_fails(tls_site):
    tls_site.page("/", "<title>Secure</title>")
    assert previewer(tls_site).preview("https://site.test/")["reason"] == "unreachable"  # system trust only


# MARK: No seams


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "http://[::1]/",
                                 "http://2130706433/", "http://10.0.0.1/",
                                 "http://169.254.169.254/latest/meta-data/"])
def test_the_real_resolver_refuses_loopback_and_private(url, monkeypatch):
    dialed = []
    monkeypatch.setattr(lp.socket, "create_connection", lambda *a, **k: dialed.append(a) or pytest.fail("dialed"))
    got = lp.Previewer().preview(url)
    assert got["reason"] == "blocked" and dialed == []


# MARK: Through Hermes


@pytest.fixture
def hermes(hermes_home):
    if not hermes_available():
        pytest.skip("needs Hermes on PYTHONPATH (Tools/plugin-tests.sh)")
    import importlib
    import json

    from hermes_cli.plugins import _reset_plugin_managers_for_tests, discover_plugins, get_plugin_manager

    _reset_plugin_managers_for_tests()
    discover_plugins(force=True)
    manager = get_plugin_manager()

    class H:
        @staticmethod
        def rpc(name, params=None):
            result = manager._plugin_rpc_methods[f"plugin.cedric.{name}"](params or {}, session_id=None)
            return json.loads(json.dumps(result, allow_nan=False))  # what the gateway sends

        @staticmethod
        def module():
            """The copy Hermes loaded from <home>/plugins/cedric, not this checkout's."""
            handler = manager._plugin_rpc_methods["plugin.cedric.link.preview"]
            return importlib.import_module(handler.__module__ + ".link_preview")

    yield H
    _reset_plugin_managers_for_tests()


def test_status_advertises_link_previews(hermes):
    assert "link-preview" in hermes.rpc("status")["features"]


def test_the_rpc_refuses_loopback_with_no_seams(hermes, site):
    module = hermes.module()
    assert module is not lp and module.__file__ != lp.__file__
    site.page("/", "<title>Should never be read</title>")
    got = hermes.rpc("link.preview", {"url": f"http://127.0.0.1:{site.port}/"})
    assert got["ok"] is False and got["reason"] == "blocked"  # its port, and its address
    got = hermes.rpc("link.preview", {"url": "http://localhost/"})
    assert got["ok"] is False and got["reason"] == "blocked"
    assert site.hits == []


def test_the_rpc_needs_a_url(hermes):
    with pytest.raises(ValueError):
        hermes.rpc("link.preview", {})


def test_the_rpc_returns_a_preview(hermes, site, monkeypatch):
    module = hermes.module()
    net = Net(site.port)
    monkeypatch.setattr(module, "PREVIEWER", module.Previewer(resolve=net.resolve, connect=net.connect))
    site.page("/", OG_PAGE)
    site.page("/img/card.png", png((300, 300)), content_type="image/png")
    got = hermes.rpc("link.preview", {"url": "http://site.test/"})
    assert got["ok"] is True and got["title"] == "Leeds & back for £34" and got["site_name"] == "LNER"
    assert got["image"]["mime"] == "image/jpeg" and got["image"]["width"] == 300
    assert hermes.rpc("link.preview", {"url": "http://site.test/"}) == got  # from the cache
    assert len(site.hits) == 2  # the page and its image, once


# MARK: Odd input from pages


def test_a_link_with_non_ascii_path_is_fetched(site):
    site.page("/caf%C3%A9", "<title>Café</title>")
    got = previewer(site).preview("http://site.test/café?q=crème")
    assert got["ok"] is True and got["title"] == "Café"
    assert site.hits[0][0] == "/caf%C3%A9?q=cr%C3%A8me"


def test_a_broken_redirect_is_a_failure_not_an_error(site):
    site.redirect("/", "http://[::1")
    got = previewer(site).preview("http://site.test/")
    assert got["ok"] is False and got["reason"] in ("blocked", "http_error")


def test_a_broken_image_link_leaves_the_image_out(site):
    site.page("/", '<title>T</title><meta property="og:image" content="http://[::1">')
    got = previewer(site).preview("http://site.test/")
    assert got["ok"] is True and got["image"] is None and got["image_url"] is None


def test_slow_dns_counts_against_the_deadline(site):
    net = Net(site.port)

    def slow_resolve(host, port):
        time.sleep(3)
        return net.resolve(host, port)

    started = time.monotonic()
    got = lp.Previewer(resolve=slow_resolve, connect=net.connect, deadline_s=0.5).preview("http://site.test/")
    assert got["reason"] == "timeout"
    assert time.monotonic() - started < 1.5


def test_a_page_cut_off_by_the_deadline_isn_t_a_preview(site):
    def drip_title(req):
        req.send_response(200)
        req.send_header("Content-Type", "text/html")
        req.end_headers()
        req.wfile.write(b"<title>Half</title>")
        req.wfile.flush()
        while True:
            req.wfile.write(b" ")
            req.wfile.flush()
            time.sleep(0.05)

    site.routes["/"] = drip_title
    assert previewer(site, deadline_s=0.5).preview("http://site.test/")["reason"] == "timeout"


def test_without_pillow_a_small_image_passes_through(site, monkeypatch):
    import sys

    small = png((10, 10))
    monkeypatch.setitem(sys.modules, "PIL", None)
    site.page("/", '<title>T</title><meta property="og:image" content="/s.png">')
    site.page("/s.png", small, content_type="image/png")
    site.page("/b", '<title>T</title><meta property="og:image" content="/big.png">')
    site.page("/big.png", small + b"\x00" * lp.IMAGE_PASSTHROUGH_CAP, content_type="image/png")
    site.page("/fake", '<title>T</title><meta property="og:image" content="/fake.png">')
    site.page("/fake.png", b"<html>not a png</html>", content_type="image/png")
    p = previewer(site)
    assert p.preview("http://site.test/")["image"] == {"mime": "image/png", "data": base64.b64encode(small).decode(),
                                                       "width": None, "height": None}
    assert p.preview("http://site.test/b")["image"] is None
    assert p.preview("http://site.test/fake")["image"] is None


def test_nat64_wide_prefix_is_refused():
    assert lp.is_public("64:ff9b:1::808:808") is False


# MARK: The end-to-end rig (CEDRIC_E2E_LINK_PREVIEW)


def test_the_rig_setting_is_off_unless_set_and_well_formed():
    assert lp.rig_seams(None) == {} and lp.rig_seams("") == {}
    for bad in ("example.com:8080", "preview.e2e.test", "preview.e2e.test:0", "preview.e2e.test:99999",
                "127.0.0.1:8080", "localhost:80", "*.test:80", "preview.e2e.test:80,other.test:81"):
        assert lp.rig_seams(bad) == {}, bad


def test_the_rig_maps_one_test_name_to_its_port_and_the_check_still_runs(site, monkeypatch):
    site.page("/page", OG_PAGE)
    site.page("/img/card.png", png((300, 300)), content_type="image/png")
    p = lp.Previewer(**lp.rig_seams(f"preview.e2e.test:{site.port}"))
    got = p.preview("http://preview.e2e.test/page")
    assert got["ok"] is True and got["title"] == "Leeds & back for £34" and got["image"]["width"] == 300
    # The page's own address, any other name and a port other than 80/443 are still refused.
    for url in (f"http://127.0.0.1:{site.port}/page", "http://127.0.0.1/page", "http://localhost/page",
                f"http://preview.e2e.test:{site.port}/page"):
        assert p.preview(url)["reason"] == "blocked", url
    assert [path for path, _ in site.hits] == ["/page", "/img/card.png"]


@pytest.fixture
def rig_env(site, monkeypatch):
    monkeypatch.setenv(lp.RIG_ENV, f"preview.e2e.test:{site.port}")


@pytest.fixture
def rig_hermes(rig_env, hermes):
    return hermes


def test_the_rig_reaches_its_page_through_hermes(rig_hermes, site):
    """What the e2e rig does: the env var set before the gateway loads the plugin."""
    site.page("/page", OG_PAGE)
    site.page("/img/card.png", png((300, 300)), content_type="image/png")
    got = rig_hermes.rpc("link.preview", {"url": "http://preview.e2e.test/page"})
    assert got["ok"] is True and got["site_name"] == "LNER" and got["image"]["mime"] == "image/jpeg"
    assert rig_hermes.rpc("link.preview", {"url": f"http://127.0.0.1:{site.port}/page"})["reason"] == "blocked"
