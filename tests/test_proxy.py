"""Прокси /p и /warm: чужим сайтам закрыто, своим страницам и потокам с неверным типом — открыто."""
import http.client
import threading
import unittest
import unittest.mock
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from common import server, sources, tv

M3U = b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-ENDLIST\n#EXTINF:6,\nseg.ts\n"
FILES = {   # путь: (тип, тело)
    "/page": ("text/html", b"<script>alert(1)</script>"), "/xhtml": ("application/xhtml+xml", b"<html/>"),
    "/none": ("", b"<html><script>1</script>"), "/odd": ("*/*", b"<html>"),
    "/logo.svg": ("image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
    "/list-html": ("text/html; charset=UTF-8", M3U), "/list-plain": ("text/plain", M3U), "/list": ("application/x-mpegURL", M3U),
    "/seg-html": ("text/html", b"G" + b"\0" * 187), "/seg": ("video/MP2T", b"G" + b"\0" * 187),
    "/a.jpg": ("image/jpeg", b"\xff\xd8jpg"), "/mjpeg": ("multipart/x-mixed-replace; boundary=--x", b"--x\r\n"),
    "/v.mp4": ("video/mp4", b"0123456789"), "/bin": ("binary/octet-stream", b"zz"),
}


class Source(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        ctype, data = FILES[self.path]
        rng = self.headers.get("Range")
        self.send_response(206 if rng else 200)
        if rng:
            data = data[2:5]
            self.send_header("Content-Range", "bytes 2-4/10")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def serve(handler):
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, s.server_address[1]


class Proxy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src, cls.sport = serve(Source)
        cls.app, cls.port = serve(server.Handler)
        items = sources.merge([tv("A", cls.u("/list")), tv("X", cls.u("/seg"), ad=1, t=["adult"])])
        server.CATALOG.publish(server.Snapshot(items))
        server.CATALOG.ready.set()

    @classmethod
    def tearDownClass(cls):
        for s in (cls.src, cls.app):
            s.shutdown()
            s.server_close()

    @classmethod
    def u(cls, path):
        return f"http://127.0.0.1:{cls.sport}{path}"

    def get(self, path, host=None, **hd):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hd = {k.replace("_", "-"): v for k, v in hd.items()}
        c.request("GET", path, headers=dict({"Host": host or f"127.0.0.1:{self.port}"}, **hd))
        r = c.getresponse()
        out = r.status, r.getheader("Content-Type"), r.read(), r
        c.close()
        return out

    def p(self, path, **kw):
        return self.get("/p?u=" + urllib.parse.quote(self.u(path), safe=""), **kw)

    def test_foreign_host(self):
        for path in ("/", "/api/catalog", "/api/health", "/p?u=http://x", "/warm?u=http://x"):
            for host in ("evil.example", "evil.example:8765", "127.0.0.1.evil.example"):
                self.assertEqual(self.get(path, host=host)[0], 403, (path, host))

    def test_foreign_page(self):
        for hd in ({"Origin": "http://evil.example"}, {"Origin": "null"}, {"Origin": "http://127.0.0.1:1"},
                   {"Sec_Fetch_Site": "cross-site"}, {"Sec_Fetch_Site": "same-site"}, {"Referer": "https://evil.example/x"}):
            self.assertEqual(self.p("/seg-html", **hd)[0], 403, hd)
            self.assertEqual(self.get("/warm?u=http://x", **hd)[0], 403, hd)

    def test_own_page(self):
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", "localhost:9999", "LOCALHOST"):
            own = "http://" + host
            for hd in ({}, {"Sec_Fetch_Site": "same-origin"}, {"Sec_Fetch_Site": "none"}, {"Origin": own}, {"Referer": own + "/"},
                       {"Sec_Fetch_Site": "same-origin", "Referer": own + "/"}):
                self.assertEqual(self.p("/a.jpg", host=host, **hd)[0], 200, (host, hd))

    def test_nothing_active(self):
        for path in ("/page", "/xhtml", "/none", "/odd"):
            st, ctype, data, r = self.p(path)
            self.assertEqual((st, ctype, data), (200, "application/octet-stream", FILES[path][1]))
            self.assertEqual(r.getheader("Content-Security-Policy"), "sandbox")
        _, ctype, _, r = self.p("/logo.svg")        # логотип виден в <img>, но скриптов у него нет
        self.assertEqual((ctype, r.getheader("Content-Security-Policy")), ("image/svg+xml", "sandbox"))

    def test_playlist_with_wrong_type(self):
        for path in ("/list", "/list-html", "/list-plain"):
            st, ctype, data, _ = self.p(path)
            self.assertEqual((st, ctype), (200, "application/vnd.apple.mpegurl"))
            self.assertIn(b"/p?u=" + urllib.parse.quote(self.u("/seg.ts"), safe="").encode(), data)

    def test_segment_with_wrong_type(self):
        self.assertEqual(self.p("/seg-html")[2], FILES["/seg-html"][1])
        self.assertEqual(self.p("/bin")[1:3], ("application/octet-stream", b"zz"))

    def test_media_types_kept(self):
        for path in ("/a.jpg", "/mjpeg", "/v.mp4"):
            self.assertEqual(self.p(path)[1], FILES[path][0])

    def test_range(self):
        st, _, data, r = self.p("/v.mp4", Range="bytes=2-4")
        self.assertEqual((st, data, r.getheader("Content-Range")), (206, b"234", "bytes 2-4/10"))

    def test_warm_answer_is_safe_too(self):
        key = (self.u("/page"), "", "")
        server.WARM.put(key, FILES["/page"])
        self.assertEqual(self.p("/page")[1], "application/octet-stream")

    def test_adult_needs_login(self):
        self.assertEqual(self.p("/seg")[0], 403)
        self.assertEqual(self.get("/warm?u=" + urllib.parse.quote(self.u("/seg"), safe=""))[0], 403)
        self.assertEqual(self.get("/p?a=1&u=" + urllib.parse.quote(self.u("/a.jpg"), safe=""))[0], 403)
        res, _ = server.ACCOUNTS.register("тест", "пароль1")
        self.assertEqual(self.p("/seg", Cookie="okno_s=" + res[1])[0], 200)

    def test_health_versions(self):
        import json
        ver = server.CATALOG.snap.ver
        j = lambda q: json.loads(self.get("/api/health" + q)[2])
        full = j(f"?v={ver}&h=&c=RU&f=0")
        self.assertEqual((full["v"], "ok" in full), (ver, True))
        self.assertEqual(server.HEALTH.focus, (frozenset([self.u("/list")]), "RU"))
        self.assertEqual(j(f"?v={ver}&h={full['h']}&c=&f=")["same"], True)
        self.assertEqual(j("?v=old&h=1"), {"stale": True, "v": ver})
        self.assertIn("ok", j(""))      # страница прежней версии программы
        self.assertEqual(self.get(f"/api/health?v={ver}&f=99999,x,-1&c=")[0], 200)

    def test_players_from_package(self):
        for path in ("/hls.min.js", "/mpegts.min.js"):
            with unittest.mock.patch.object(server, "cached", side_effect=AssertionError("пошёл в сеть")):
                self.assertGreater(len(self.get(path)[2]), 100_000)
        with unittest.mock.patch.object(server, "VENDOR", "нет"), unittest.mock.patch.object(server, "cached", return_value=b"cdn"):
            self.assertEqual(self.get("/hls.min.js")[2], b"cdn")


if __name__ == "__main__":
    unittest.main()
