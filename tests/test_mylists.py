"""Свои списки из окна «Мои списки»: разбор, хранение, каталог, 18+, запросы, самообновление."""
import base64
import gzip
import http.client
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from common import server, sources, tv, updater

mylists = server.mylists
M3U = "#EXTM3U\n#EXTINF:-1 group-title=\"Новости\" tvg-country=\"RU\",Мой 1\nhttp://my/1.m3u8\n#EXTINF:-1,Мой 2\nhttp://my/2.m3u8\n"


def b64(text):
    return base64.b64encode(text if isinstance(text, bytes) else text.encode("utf-8")).decode()


def ch(name, url, attrs=""):
    return f"#EXTINF:-1 {attrs},{name}\n{url}\n"


class Parse(unittest.TestCase):
    def bad(self, data, part):
        with self.assertRaises(mylists.ListError) as e:
            mylists.parse(data)
        self.assertIn(part, str(e.exception))

    def test_errors_are_clear(self):
        self.bad(b"", "пустой")
        self.bad(b"#EXTM3U\n", "нет ни одного канала")
        self.bad(b"<!doctype html><html>", "страница сайта")
        self.bad(b"hello", "не плейлист")
        self.bad(b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nhttp://a/1.ts\n", "одного канала")
        self.bad(("#EXTM3U\n" + ch("Y", "https://www.youtube.com/watch?v=1")).encode(), "нет каналов")
        self.bad(b"\x1f\x8bbroken", "повреждён")

    def test_limits(self):
        with mock.patch.object(mylists, "MAX_CHANNELS", 1):
            self.bad(M3U.encode(), "слишком большой")
        with mock.patch.object(mylists, "MAX_BYTES", 50):
            self.bad(M3U.encode(), "слишком большой")
        with mock.patch.object(mylists, "MAX_BYTES", 5000):  # маленький архив, который распаковывается в большой файл
            self.bad(gzip.compress(M3U.encode() + b"#" * 100000), "слишком большой")

    def test_encodings(self):
        for data in (M3U.encode(), M3U.encode("utf-8-sig"), M3U.encode("cp1251"), M3U.encode("utf-16"), gzip.compress(M3U.encode())):
            self.assertEqual([r["n"] for r in mylists.parse(data)[1]], ["Мой 1", "Мой 2"])
        broken = M3U.encode().replace("Мой 2".encode(), "Мой ".encode() + b"\xff2")  # один битый символ — всё ещё UTF-8
        self.assertEqual(mylists.parse(broken)[1][0]["n"], "Мой 1")

    def test_urls(self):
        for u in ("", "ftp://a/b", "file:///c:/x", "C:\\a.m3u", "http://", "http://a:x/b"):
            with self.assertRaises(mylists.ListError):
                mylists.clean_url(u)
        self.assertEqual(mylists.clean_url(" http://пример.рф/мой лист.m3u?a=1&b=%20 "),
                         "http://xn--e1afmkfd.xn--p1ai/%D0%BC%D0%BE%D0%B9%20%D0%BB%D0%B8%D1%81%D1%82.m3u?a=1&b=%20")


class Store(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.m = mylists.MyLists(os.path.join(self.dir, "mylists"))

    def test_survives_restart_and_delete(self):
        a = self.m.add("Мой", data=b64(M3U))
        b = self.m.add("Мой", data=b64(M3U), adult=True)
        self.assertEqual((a["name"], b["name"]), ("Мой", "Мой (2)"))
        again = mylists.MyLists(self.m.dir)
        self.assertEqual([r["id"] for r in again.all()], [a["id"], b["id"]])
        self.assertEqual(len(again.raws(a)), 2)
        again.delete(a["id"])
        self.assertFalse(os.path.exists(again.path(a["id"])))
        self.assertEqual(len(mylists.MyLists(self.m.dir).all()), 1)
        with self.assertRaises(mylists.ListError):
            again.delete("../../users")

    def test_name_is_never_a_path(self):
        self.m.add("..\\..\\evil/x\x00\n", data=b64(M3U))
        self.assertEqual(os.listdir(self.dir), ["mylists"])
        self.assertTrue(all(n == "lists.json" or mylists.ID_RE.match(n[:-4]) for n in os.listdir(self.m.dir)))

    def test_broken_index_is_kept_aside(self):
        self.m.add("A", data=b64(M3U))
        with open(self.m.index, "w") as f:
            f.write("{oops")
        self.assertEqual(mylists.MyLists(self.m.dir).all(), [])
        self.assertTrue(os.path.exists(self.m.index + ".bad"))

    def test_limits(self):
        with mock.patch.object(mylists, "MAX_LISTS", 1):
            self.m.add("A", data=b64(M3U))
            with self.assertRaises(mylists.ListError):
                self.m.add("B", data=b64(M3U))
        with mock.patch.object(mylists, "MAX_TOTAL", 3), self.assertRaises(mylists.ListError):
            self.m.add("B", data=b64(M3U))
        with self.assertRaises(mylists.ListError):
            self.m.add("B", data="не base64!")

    def test_refresh(self):
        with mock.patch.object(mylists, "download", lambda u: M3U.encode()):
            r = self.m.add("A", url="http://h/a.m3u")
            with self.assertRaises(mylists.ListError):
                self.m.add("Б", url="http://h/a.m3u")
        old = time.time() - 2 * mylists.REFRESH
        with mock.patch.object(mylists, "download", side_effect=mylists.ListError("нет сети")) as d:
            self.m.refresh()()
            self.assertEqual(d.call_count, 0)  # свежий — не трогаем
            os.utime(self.m.path(r["id"]), (old, old))
            self.m.refresh()()
            self.m.refresh()()
            self.assertEqual(d.call_count, 1)  # не ответил — прежняя копия, повтор не раньше чем через час
        self.assertEqual((len(self.m.raws(r)), self.m.errors[r["id"]]), (2, "нет сети"))
        self.m.tried.clear()
        with mock.patch.object(mylists, "download", lambda u: M3U.encode() + ch("Мой 3", "http://my/3.m3u8").encode()):
            self.m.refresh()()
        self.assertEqual((self.m.all()[0]["n"], self.m.errors), (3, {}))


class InCatalog(unittest.TestCase):
    """Каталог со своими списками: общий каталог не меняется, 18+ закрыты."""

    def setUp(self):
        server.ADULT_URLS = frozenset()
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.my = mylists.MyLists(os.path.join(folder, "mylists"))
        self.cat = server.Catalog()
        for p in (mock.patch.object(server, "MYLISTS", self.my), mock.patch.object(server, "CATALOG", self.cat)):
            p.start()
            self.addCleanup(p.stop)
        self.base = [tv("Первый", "http://a/1", alt=[{"u": "http://a/1b", "x": "hls", "s": []}]), tv("Второй", "http://a/2"),
                     tv("Взрослый", "http://x/1", ad=1, t=["adult"])]
        for name, data in (("countries.json", [{"name": "Russia", "code": "RU"}]),
                           ("iptv_channels.json", [{"id": "Nsfw.us", "is_nsfw": True, "categories": []}, {"id": "Ok.us", "categories": ["news"]}])):
            with open(os.path.join(server.CACHE, name), "w", encoding="utf-8") as f:
                json.dump(data, f)
            self.addCleanup(os.remove, os.path.join(server.CACHE, name))

    def build(self, items=None):
        got = [dict(i) for i in (self.base if items is None else items)]
        with mock.patch.object(self.cat, "collect", lambda: (sources.merge(got), len(got))):
            return self.cat.build()

    def add(self, text, **kw):
        rec = self.my.add(kw.pop("name", "Мой"), data=b64("#EXTM3U\n" + text), **kw)
        self.cat.lists_changed()
        return rec["id"]

    def item(self, url):
        return next((i for i in self.cat.items if i["u"] == url), None)

    def test_add_and_delete_do_not_touch_common_catalog(self):
        self.build()
        before, ver = [dict(i) for i in self.cat.items], self.cat.snap.ver
        lid = self.add(ch("Первый", "http://my/1") + ch("Новый", "http://my/2", 'group-title="Спорт" tvg-country="RU"'))
        self.assertEqual(self.cat.items[:3], before)          # тёзка не слился с каналом каталога
        self.assertEqual([(i["id"], i["n"], i["my"], i["own"]) for i in self.cat.items[3:]],
                         [(3, "Первый", [lid], 1), (4, "Новый", [lid], 1)])
        self.assertEqual((self.item("http://my/2")["c"], self.item("http://my/2")["t"]), ("RU", ["sports"]))
        self.my.delete(lid)
        self.assertTrue(self.cat.lists_changed())
        self.assertEqual((self.cat.items, self.cat.snap.ver), (before, ver))

    def test_same_link_is_marked_not_duplicated(self):
        self.build()
        a, b = self.add(ch("Как-то иначе", "http://a/1b") + ch("М", "http://my/1")), self.add(ch("М", "http://my/1"), name="Б")
        self.assertEqual(len(self.cat.items), 4)
        self.assertEqual((self.item("http://a/1")["n"], self.item("http://a/1")["my"]), ("Первый", [a]))
        self.assertEqual(self.item("http://my/1")["my"], [a, b])

    def test_rebuild_with_lists(self):
        lid = self.add(ch("М", "http://my/1"))                # каталог ещё не собран
        self.assertEqual(self.cat.items, [])
        self.build()
        self.assertEqual(self.item("http://my/1")["my"], [lid])
        self.assertFalse(self.build())                        # ничего не изменилось
        self.assertTrue(self.build(self.base + [tv("Ещё", "http://a/3")]))
        self.assertEqual((self.item("http://a/3")["id"], self.item("http://my/1")["id"]), (3, 4))

    def test_big_list_does_not_mask_or_cause_shrink(self):
        many = [tv(f"K{i}", f"http://k/{i}") for i in range(10)]
        self.build(many)
        lid = self.add("".join(ch(f"M{i}", f"http://my/{i}") for i in range(50)))
        self.assertFalse(self.build(many[:3]))                # сбой источников виден и за большим своим списком
        self.assertEqual(len(self.cat.items), 60)
        self.my.delete(lid)
        self.assertTrue(self.cat.lists_changed())             # а удаление своего списка — не сбой
        self.assertEqual(len(self.cat.items), 10)

    def test_broken_list_does_not_break_the_rest(self):
        a, b = self.add(ch("А", "http://my/a")), self.add(ch("Б", "http://my/b"), name="Б")
        os.remove(self.my.path(a))
        self.assertTrue(self.build())
        self.assertTrue(self.item("http://my/b") and self.item("http://a/1") and not self.item("http://my/a"))
        with mock.patch.object(mylists, "join", side_effect=RuntimeError):
            self.build(self.base + [tv("Ещё", "http://a/3")])
        self.assertTrue(self.item("http://a/3"))

    def test_adult_marks(self):
        self.build()
        self.add(ch("Гр", "http://my/1", 'group-title="Для взрослых"') + ch("Кино (18+)", "http://my/2") + ch("N", "http://my/3", 'tvg-id="Nsfw.us@SD"')
                 + ch("Взрослый HD", "http://my/4") + ch("F", "http://my/5", 'is_nsfw="true"') + ch("O", "http://my/6", 'tvg-id="Ok.us"')
                 + ch("Z", "https://x/1/"))
        self.assertEqual([i["u"] for i in self.cat.items[3:] if not i.get("ad")], ["http://my/6"])
        self.assertTrue({f"http://my/{i}" for i in range(1, 6)} <= server.ADULT_URLS)
        pub = gzip.decompress(self.cat.snap.body_gz_pub).decode()
        for s in ("http://my/1", "Кино (18+)", "http://my/4"):
            self.assertNotIn(s, pub)

    def test_adult_list_closes_its_channels_only(self):
        self.build()
        lid = self.add(ch("Тайный", "http://my/1") + ch("Первый", "http://a/1"), name="Секрет", adult=True)
        self.assertEqual(self.item("http://my/1")["ad"], 1)
        self.assertEqual((self.item("http://a/1").get("ad"), self.item("http://a/1").get("my")), (None, None))
        self.assertNotIn("http://a/1", server.ADULT_URLS)
        out, inside = server.lists_info(None)[0], server.lists_info("имя")[0]
        self.assertEqual((out["name"], out["n"], out["ad"]), ("Список 18+", 1, 1))
        self.assertNotIn("Секрет", json.dumps(out, ensure_ascii=False))
        self.assertEqual((inside["id"], inside["name"]), (lid, "Секрет"))

    def test_lost_adult_mark_stays_closed(self):
        self.build()
        self.add(ch("N", "http://my/3", 'tvg-id="Nsfw.us"'))
        with mock.patch.object(server, "my_lists_context", lambda b: dict(mylists.adult_marks(b), name_to_code={}, code_to_name={}, adult_ids=set())):
            self.build(self.base + [tv("Ещё", "http://a/3")])
        self.assertEqual(self.item("http://my/3").get("ad"), 1)

    def test_ts_and_self_links(self):
        self.build()
        self.add(ch("T", "http://my/live/1.ts") + ch("H", "http://my/live/2") + ch("S", f"http://127.0.0.1:{server.PORT}/p?u=1"))
        self.assertEqual([(i["n"], i["x"]) for i in self.cat.items[3:]], [("T", "ts"), ("H", "hls")])

    def test_manual_file_works_and_is_not_rewritten(self):
        path = os.path.join(sources.ROOT, "extra_sources.json")
        text = '{"m3u": [{"name": "Плохой"}, {"name": "Ручной", "url": "http://h/r.m3u", "country": "RU"}],  "cams": []}'
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        self.addCleanup(os.remove, path)

        def cached(name, url, max_age=0):
            if url == "http://h/r.m3u":
                return M3U.encode()
            raise OSError("нет сети")
        items = sources.merge(sources.load_tv(cached, {}, {"RU": "Russia"}))
        mine = [i for i in items if i.get("my")]
        self.assertEqual([(i["n"], i["my"], i.get("own")) for i in mine],
                         [(n, [sources.manual_id("Ручной")], None) for n in ("Мой 1", "Мой 2")])
        self.build(items)
        lid = self.add(ch("М", "http://my/9"))
        self.my.delete(lid)
        info = {l["name"]: l for l in server.lists_info(None)}
        self.assertEqual((info["Ручной"]["n"], info["Ручной"]["manual"]), (2, True))
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), text)

    def test_new_channels_join_running_check(self):
        self.build()
        h = server.Health()
        h.state = {}
        q = h.queue = server.CheckQueue([(i, i, False) for i in self.cat.items], (frozenset(), ""))
        self.add(ch("М", "http://my/1.m3u8"))
        h.add(self.cat.items)
        self.assertEqual(q.left, 4)
        self.assertEqual(q.pop()[0]["u"], "http://my/1.m3u8")
        self.assertTrue(server.CHECK_NOW.is_set())
        server.CHECK_NOW.clear()


class Site(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        code, body = {"/ok.m3u": (200, M3U.encode()), "/403": (403, b""), "/500": (500, b""), "/big": (200, b"#" * 5000)}.get(self.path, (404, b""))
        self.send_response(code)
        self.end_headers()
        self.wfile.write(body)


class Requests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.site = (ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (server.Handler, Site))
        for s in (cls.srv, cls.site):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        cls.port, cls.up = cls.srv.server_port, f"http://127.0.0.1:{cls.site.server_port}"

    @classmethod
    def tearDownClass(cls):
        for s in (cls.srv, cls.site):
            s.shutdown()
            s.server_close()

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.my = mylists.MyLists(os.path.join(folder, "mylists"))
        for p in (mock.patch.object(server, "MYLISTS", self.my), mock.patch.object(server, "CATALOG", server.Catalog())):
            p.start()
            self.addCleanup(p.stop)

    def req(self, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"} if body is not None else {}
        h.update({k.replace("_", "-"): v for k, v in headers.items()})
        c.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data) if data[:1] == b"{" else data

    def test_add_show_delete(self):
        st, d = self.req("/api/lists/add", {"name": "Мой", "url": self.up + "/ok.m3u"})
        self.assertEqual((st, d["lists"][0]["name"], d["lists"][0]["links"], d["lists"][0]["src"]), (200, "Мой", 2, "127.0.0.1"))
        self.assertEqual(self.req("/api/lists/add", {"name": "Файл", "data": b64(M3U)})[0], 200)
        self.assertEqual(len(self.req("/api/lists")[1]["lists"]), 2)
        st, d = self.req("/api/lists/delete", {"id": d["id"]})
        self.assertEqual((st, [x["name"] for x in d["lists"]]), (200, ["Файл"]))

    def test_errors(self):
        for path, part in (("/none", "404"), ("/403", "403"), ("/500", "500")):
            st, d = self.req("/api/lists/add", {"url": self.up + path})
            self.assertEqual(st, 400)
            self.assertIn(part, d["error"])
        with mock.patch.object(mylists, "MAX_BYTES", 1000):
            self.assertIn("слишком большой", self.req("/api/lists/add", {"url": self.up + "/big"})[1]["error"])
        self.site_down = "http://127.0.0.1:1/x.m3u"
        self.assertIn("Не удалось открыть", self.req("/api/lists/add", {"url": self.site_down})[1]["error"])
        self.assertEqual(self.my.all(), [])

    def test_body_limit(self):
        with mock.patch.object(mylists, "MAX_BODY", 3000):
            st, d = self.req("/api/lists/add", {"data": "A" * 5000})
        self.assertEqual(st, 413)
        self.assertIn("слишком большой", d["error"])
        self.assertEqual(self.req("/api/lists/delete", {"id": "A" * 5000})[0], 413)

    def test_other_sites_are_rejected(self):
        body = {"data": b64(M3U)}
        for h in ({"Origin": "http://evil.com"}, {"Origin": "http://127.0.0.1:1"}, {"Sec_Fetch_Site": "cross-site"},
                  {"Host": "evil.com"}, {"Content_Type": "text/plain"}):
            for path in ("/api/lists/add", "/api/lists/delete"):
                self.assertEqual(self.req(path, body, **h)[0], 403, h)
        self.assertEqual(self.req("/api/lists", Sec_Fetch_Site="cross-site")[0], 403)
        self.assertEqual(self.my.all(), [])


class Update(unittest.TestCase):
    def test_lists_are_kept_by_any_version(self):
        """Обновление ставит прежний код: версии 1.7 и раньше берегут только эти четыре имени."""
        old_keep = {"cache", "python", "keys.json", "extra_sources.json"}
        rel = os.path.relpath(mylists.MyLists().dir, updater.ROOT).replace("\\", "/")
        self.assertIn(rel.split("/")[0], old_keep)
        self.assertTrue(old_keep <= updater.KEEP)


if __name__ == "__main__":
    unittest.main()
