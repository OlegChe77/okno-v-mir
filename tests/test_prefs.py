"""Избранное и настройки на сервере: перенос из браузера, смена порта, удаление, 18+ без входа, чужие сайты."""
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from common import REPO, server, tv

import prefs
from test_page import block

A, B, C, X = "http://a", "http://b", "http://c", "http://x18"


def card(n, *alts, **kw):
    return dict({"n": n, "c": "RU", "k": "tv"}, **kw, a=list(alts))


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.p = self.store(self.dir)
        self.adult = {X}

    @staticmethod
    def store(folder):
        return prefs.Prefs(os.path.join(folder, "cache", "prefs.json"))

    def sync(self, favs=(), add=(), dele=(), info=None, set_=None, first=False, user=False, p=None, plain=None):
        """plain — ссылки обычных каналов каталога; не заданы — все, кроме 18+."""
        p = p or self.p
        req = {"id": p.d["id"] if p.d else "", "first": first, "favs": list(favs), "add": list(add), "del": list(dele),
               "info": info or {}, "set": set_ or {}}
        return p.sync(json.loads(json.dumps(req)), user, self.adult.__contains__,
                      (lambda u: u not in self.adult) if plain is None else set(plain).__contains__)


class Store(Base):
    def test_import_and_order(self):
        d = self.sync([A, B], [A, B], first=True, set_={"okno.vol": 0.5, "okno.evil": 1, "okno.mode": {"x": 1}})
        self.assertEqual((d["favs"], d["set"]), ([A, B], {"okno.vol": 0.5}))
        d = self.sync([C, B], [C, B], first=True, set_={"okno.vol": 1, "okno.muted": True})  # другой порт со своими звёздочками
        self.assertEqual((d["favs"], d["set"]), ([A, B, C], {"okno.vol": 0.5, "okno.muted": True}))
        self.assertEqual(self.sync(["http://a2", B, C], ["http://a2"], [A])["favs"], ["http://a2", B, C])  # ссылка сменилась: место то же
        self.assertEqual(self.store(self.dir).sync({"first": True}, True, set().__contains__, set().__contains__)["favs"], ["http://a2", B, C])

    def test_deleted_does_not_return(self):
        self.sync([A, B], [A, B], first=True, info={A: card("A", "http://a-alt")})
        self.sync([B], dele=[A])
        self.assertEqual(self.sync([A, "http://a-alt", C], [A, "http://a-alt", C], first=True)["favs"], [B, C])
        self.assertEqual(self.sync([B, C, A], [A])["favs"], [B, C, A])  # поставили заново — это уже новая звёздочка
        self.assertEqual(self.sync([A], [A], first=True)["favs"], [B, C, A])

    def test_unknown_id(self):
        self.sync([A], [A], first=True)
        d = self.p.sync({"id": "чужой", "favs": [], "del": [A]}, False, self.adult.__contains__, bool)
        self.assertEqual(d, {"id": self.p.d["id"], "again": True})
        self.assertEqual(self.p.d["favs"], [A])

    def test_copied_folder_gets_its_own_id(self):
        self.sync([A], [A], first=True)
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        shutil.copytree(os.path.join(self.dir, "cache"), os.path.join(other, "cache"))
        copy = self.store(other)
        d = self.sync(first=True, p=copy)
        self.assertEqual(d["favs"], [A])
        self.assertNotEqual(d["id"], self.p.d["id"])
        self.assertEqual(self.sync(first=True, p=self.store(other))["id"], d["id"])  # и он записан

    def test_adult_is_hidden_without_login(self):
        old, odd = "http://old", "http://odd"  # odd: 18+ стоит только в сведениях, в каталоге канала уже нет
        self.sync([X, odd, old, A], [X, odd, old, A], first=True, user=True,
                  info={X: card("Секрет"), odd: card("Тайна", ad=1), A: card("A")}, set_={"okno.last": X})
        d = self.sync(plain=[])
        self.assertEqual((d["favs"], list(d["info"]), d["more"]), ([A], [A], True))
        for word in ("Секрет", "Тайна", X, odd, old, "last"):
            self.assertNotIn(word, json.dumps(d, ensure_ascii=False))
        self.assertEqual(self.sync(plain=[old])["favs"], [old, A])
        d = self.sync([X, A], info={X: card("Подмена")}, plain=[])  # свою ссылку страница не теряет, но сведений не получает
        self.assertEqual((d["favs"], list(d["info"])), ([X, A], [A]))
        d = self.sync(user=True)
        self.assertEqual((d["favs"], d["info"][X]["n"], d["info"][X]["ad"], d["set"]["okno.last"]), ([X, odd, old, A], "Секрет", 1, X))
        self.adult.add("http://a-alt")  # запасная ссылка стала каналом 18+
        self.sync([A], info={A: card("A", "http://a-alt")}, user=True)
        self.assertEqual(self.sync(plain=[])["favs"], [])

    def test_broken_file(self):
        self.sync([A], [A], first=True)
        with open(self.p.path, "w") as f:
            f.write("{обрыв")
        p = self.store(self.dir)
        self.assertEqual(p.sync({"id": self.p.d["id"], "favs": [A]}, False, self.adult.__contains__, bool).get("again"), True)
        self.assertTrue(os.path.exists(self.p.path + ".bad"))
        self.assertEqual(self.sync([A], [A], first=True, p=p)["favs"], [A])

    def test_two_programs_share_the_file(self):
        self.sync([A], [A], first=True)
        two = self.store(self.dir)
        self.sync(first=True, p=two)
        self.sync([A, B], [B], p=two)
        self.assertEqual(self.sync([A])["favs"], [A, B])

    def test_garbage(self):
        d = self.p.sync({"first": True, "favs": 1, "add": [1, None, "", A, A, "u" * 5000], "del": {}, "info": {A: 5, B: card("B")}, "set": []},
                        False, self.adult.__contains__, bool)
        self.assertEqual((d["favs"], d["info"]), ([A], {}))


class HttpBase(Base):
    def setUp(self):
        super().setUp()
        cat = server.Catalog()
        for p in (mock.patch.object(server, "PREFS", self.p), mock.patch.object(server, "CATALOG", cat),
                  mock.patch.object(server, "ADULT_URLS", frozenset())):
            p.start()
            self.addCleanup(p.stop)
        items = [tv("A", A), tv("B", B), tv("C", C), dict(tv("Секрет", X), ad=1)]
        cat.publish(server.Snapshot([dict(it, id=i) for i, it in enumerate(items)]))
        self.ports = [self.listen(), self.listen()]

    def listen(self):
        s = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return s.server_port

    def post(self, body, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.ports[0], timeout=10)
        h = {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        c.request("POST", "/api/prefs", json.dumps(body), h)
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data


class Http(HttpBase):
    def test_other_sites_are_rejected(self):
        body = {"first": True, "favs": [A], "add": [A]}
        for h in ({"Origin": "http://evil.com"}, {"Origin": f"http://127.0.0.1:{self.ports[1]}"}, {"Sec_Fetch_Site": "cross-site"},
                  {"Sec_Fetch_Site": "same-site"}, {"Host": "evil.com"}, {"Content_Type": "text/plain"}):
            self.assertEqual(self.post(body, **h)[0], 403, h)
        self.assertFalse(os.path.exists(self.p.path))
        c = http.client.HTTPConnection("127.0.0.1", self.ports[0], timeout=10)
        c.request("GET", "/api/prefs")
        self.assertEqual(c.getresponse().status, 404)
        c.close()

    def test_login(self):
        body = {"first": True, "favs": [A, X], "add": [A, X], "info": {X: card("Секрет")}}
        self.assertEqual(self.post(body)[1]["info"], {})
        self.assertEqual(self.post({"first": True})[1]["favs"], [A])  # A без сведений, но она есть в каталоге
        with mock.patch.object(server.ACCOUNTS, "user", lambda t: "я" if t == "key" else None):
            self.assertEqual(self.post({"first": True}, Cookie="okno_s=no")[1]["favs"], [A])
            self.assertEqual(self.post({"first": True}, Cookie="okno_s=key")[1]["info"][X]["n"], "Секрет")

    def test_disk_error_and_limit(self):
        with mock.patch.object(prefs.Prefs, "_save", side_effect=PermissionError("нет прав")):
            self.assertEqual(self.post({"first": True, "add": [A]})[0], 500)
        with mock.patch.object(prefs, "MAX_BODY", 100):
            self.assertEqual(self.post({"first": True, "add": ["u" * 200]})[0], 413)
        self.assertEqual(self.post([1])[0], 400)


PAGE = r"""
const assert = require("assert"), { execFileSync } = require("child_process");
const [P1, P2] = process.argv.slice(2), sleep = ms => new Promise(r => setTimeout(r, ms));
const local = { [P1]: {}, [P2]: {} };                       // localStorage у каждого порта свой
const norm = s => String(s || "").toLowerCase();
const tv = (n, u, alt = []) => ({ k: "tv", n, c: "RU", u, x: "hls", alt: alt.map(u => ({ u })) });
const real = fetch;
// страница на порту port: те же куски index.html, браузерное вокруг них — подменное
function open(port, items = []) {
  const ls = local[port], localStorage = { getItem: k => k in ls ? ls[k] : null, setItem: (k, v) => { ls[k] = String(v); } };
  const on = {}, addEventListener = (n, f) => { on[n] = f; }, api = p => `http://127.0.0.1:${port}${p}`;
  const fetch = (p, o) => real(api(p), o);
  class XMLHttpRequest {
    open(m, p) { this.p = p; } setRequestHeader() {}
    send(b) {
      const js = `fetch(process.argv[1],{method:"POST",headers:{"Content-Type":"application/json"},body:process.argv[2]}).then(async r=>console.log(JSON.stringify([r.status,await r.text()])))`;
      [this.status, this.responseText] = JSON.parse(execFileSync(process.execPath, ["-e", js, api(this.p), b]));
    }
  }
  let ITEMS = items, shown = 0; const showFavs = () => shown++;
  PAGE_CODE
  return { store, favs, resolveFavs, close: () => on.pagehide(), more: () => moreFavs, push: pushPrefs, shown: () => shown, info: () => favInfo,
    star(it) { favs.add(it.u); favInfo[it.u] = favCard(it); saveFavs(); }, unstar(u) { favs.delete(u); saveFavs(); }, list: () => [...favs] };
}
const a = tv("A", "http://a", ["http://a2"]), b = tv("B", "http://b"), c = tv("C", "http://c");
(async () => {
CODE
})().catch(e => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "нет node")
class Browser(HttpBase):
    """Страница и сервер вместе: два порта — два разных localStorage."""

    def run_page(self, code):
        with open(os.path.join(REPO, "index.html"), encoding="utf-8") as f:
            html = f.read()
        page = block(html, "const store = {", "const esc = ") + block(html, "const favs = new Set(", "const isFav =")
        js = os.path.join(self.dir, "page.js")
        with open(js, "w", encoding="utf-8") as f:
            f.write(PAGE.replace("PAGE_CODE", page).replace("CODE", code))
        r = subprocess.run(["node", js] + [str(p) for p in self.ports], capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-2500:])

    def test_old_stars_move_to_another_port(self):
        self.run_page(r"""
        local[P1]["okno.favs"] = '["http://a","http://b"]'; local[P1]["okno.vol"] = "0.3";   // так оставила версия 1.7
        let p = open(P1, [a, b, c]); assert.deepEqual(p.list(), ["http://a", "http://b"]);
        p.resolveFavs(); await p.push();
        p = open(P2, [a, b, c]);                                                           // порт сменился
        assert.deepEqual(p.list(), ["http://a", "http://b"]); assert.equal(p.info()["http://a"].n, "A"); assert.equal(p.store.get("okno.vol", 1), 0.3);
        p.unstar("http://a"); p.star(c); p.store.set("okno.vol", 0.8); p.close(); await sleep(400);
        p = open(P1, [a, b, c]);                                                           // старый порт помнит удалённую
        assert.deepEqual(p.list(), ["http://b", "http://c"]); assert.equal(p.store.get("okno.vol", 1), 0.8);
        assert.deepEqual(JSON.parse(local[P1]["okno.favs"]), ["http://b", "http://c"]);""")

    def test_late_import_does_not_revive(self):
        self.run_page(r"""
        let p = open(P2, [a, b]); p.star(a); p.star(b); await p.push(); p.unstar("http://a"); await p.push();
        local[P1]["okno.favs"] = '["http://a","http://a2","http://c"]';                    // 8765 впервые виден новой версии только сейчас
        assert.deepEqual(open(P1).list(), ["http://b", "http://c"]);""")

    def test_changes_made_by_old_version_or_without_server(self):
        self.run_page(r"""
        let p = open(P1, [a, b, c]); p.star(a); p.star(b); await p.push();
        local[P1]["okno.favs"] = '["http://b","http://c"]';                                // вернулись на 1.7: сняли A, добавили C
        assert.deepEqual(open(P1).list(), ["http://b", "http://c"]); assert.deepEqual(open(P2).list(), ["http://b", "http://c"]);
        delete local[P1]["okno.favs"]; assert.deepEqual(open(P1).list(), ["http://b", "http://c"]);   // список пропал — это не «удалили всё»
        local[P1] = {}; assert.deepEqual(open(P1).list(), ["http://b", "http://c"]);""")

    def test_two_tabs(self):
        self.run_page(r"""
        const p = open(P1, [a, b, c]), q = open(P1, [a, b, c]);
        p.star(a); await p.push(); q.star(b); await q.push();
        assert.deepEqual(q.list().sort(), ["http://a", "http://b"]); assert.equal(q.shown(), 1);
        p.unstar("http://a"); await p.push(); assert.deepEqual(p.list(), ["http://b"]);
        q.star(c); await q.push(); assert.deepEqual(q.list(), ["http://b", "http://c"]);       // вкладка q узнала об удалении
        q.star(a); const sent = q.push(); q.unstar("http://b"); await sent; await sleep(20); await q.push();     // нажали, пока шёл запрос
        assert.deepEqual(q.list(), ["http://c", "http://a"]); assert.deepEqual(open(P2).list(), ["http://c", "http://a"]);""")

    def test_new_folder_on_the_same_port(self):
        """Скачали новую версию в другую папку: её prefs.json пуст, звёздочки приносит браузер. Потом вернулись к прежней."""
        self.run_page(r"""let p = open(P1, [a, b]); p.star(a); p.star(b); await p.push();
        require("fs").writeFileSync(__dirname + "/ls.json", JSON.stringify(local[P1]));""")
        other = self.store(os.path.join(self.dir, "new"))
        load = 'local[P1] = JSON.parse(require("fs").readFileSync(__dirname + "/ls.json"));'
        with mock.patch.object(server, "PREFS", other):
            self.run_page(load + r"""let p = open(P1, [a, b]); assert.deepEqual(p.list(), ["http://a", "http://b"]);
            p.unstar("http://a"); await p.push(); require("fs").writeFileSync(__dirname + "/ls.json", JSON.stringify(local[P1]));""")
            self.assertEqual(other.d["favs"], [B])
        self.run_page(load + r"""assert.deepEqual(open(P1).list(), ["http://b"]);""")

    def test_adult_star_stays_in_browser(self):
        self.p.sync({"first": True, "add": [X], "info": {X: card("Секрет")}}, True, server.is_adult_url, server.is_plain_url)
        self.run_page(r"""
        assert.deepEqual(open(P2).list(), []); assert.ok(!JSON.stringify(local[P2]).includes("Секрет"));
        local[P1]["okno.favs"] = '["http://x18","http://a"]'; let p = open(P1, [a]); p.resolveFavs(); await p.push();
        p = open(P1, [a]); assert.deepEqual(p.list().sort(), ["http://a", "http://x18"]); assert.ok(!p.info()["http://x18"]);""")
        self.assertEqual((sorted(self.p.d["favs"]), self.p.d["info"][X]["n"]), ([A, X], "Секрет"))

    def test_old_server(self):
        with mock.patch.object(server.Handler, "prefs_post", lambda h: h.send_json({}, 404)):
            self.run_page(r"""local[P1]["okno.favs"] = '["http://a"]'; let p = open(P1, [a, b]); p.star(b); await sleep(400);
            assert.deepEqual(JSON.parse(local[P1]["okno.favs"]), ["http://a", "http://b"]);""")
        self.assertIsNone(self.p.d)


if __name__ == "__main__":
    unittest.main()
