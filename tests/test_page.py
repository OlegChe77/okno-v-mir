"""Логика страницы (index.html): избранное и перенос каналов при обновлении каталога. Нужен node; без него пропускается."""
import os
import re
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SETUP = r"""
const assert = require("assert");
const mem = {}; const store = { get: (k, d) => k in mem ? JSON.parse(mem[k]) : d, set: (k, v) => { mem[k] = JSON.stringify(v); } };
const norm = s => String(s || "").toLowerCase().replace(/ё/g, "е");
let ITEMS = [], curV = null, tiles = [];
const tv = (n, u, alt = [], x = {}) => ({ k: "tv", n, c: "RU", u, x: "hls", s: [], alt: alt.map(u => ({ u, x: "hls", s: [] })), ...x });
const cat = (...a) => a.map((it, id) => ({ ...it, id }));
"""

TESTS = {
    "старый формат: звёздочки сохраняются и дополняются сведениями": r"""
        favs.add("http://a"); ITEMS = cat(tv("A", "http://a", ["http://a2"]), tv("B", "http://b")); resolveFavs();
        assert.deepEqual([...favs], ["http://a"]); assert.deepEqual(favInfo["http://a"], { n: "A", c: "RU", k: "tv", a: ["http://a2"] });
        assert.deepEqual(store.get("okno.favs"), ["http://a"]);""",
    "старый формат: основная ссылка стала запасной": r"""
        favs.add("http://a"); ITEMS = cat(tv("A", "http://new", ["http://a"])); resolveFavs();
        assert.deepEqual([...favs], ["http://new"]);""",
    "ссылка сменилась: находим по названию и стране": r"""
        favs.add("http://a"); favInfo["http://a"] = { n: "А Ё", c: "RU", k: "tv", a: [] };
        ITEMS = cat(tv("А Е", "http://us", [], { c: "US" }), tv("А Е", "http://ru")); resolveFavs();
        assert.deepEqual([...favs], ["http://ru"]);""",
    "название тоже сменилось: находим по запасной ссылке": r"""
        favs.add("http://a"); favInfo["http://a"] = { n: "A", c: "RU", k: "tv", a: ["http://a2"] };
        ITEMS = cat(tv("Z", "http://z"), tv("Новое имя", "http://n", ["http://a2"])); resolveFavs();
        assert.deepEqual([...favs], ["http://n"]);""",
    "тёзок несколько: по названию не угадываем": r"""
        favs.add("http://a"); favInfo["http://a"] = { n: "Cam", c: "RU", k: "tv", a: [] };
        ITEMS = cat(tv("Cam", "http://1"), tv("Cam", "http://2")); resolveFavs(); assert.deepEqual([...favs], ["http://a"]);""",
    "канала нет или вход в 18+ не выполнен: звёздочка ждёт": r"""
        favs.add("http://x").add("http://b"); favInfo["http://x"] = { n: "X", c: "", k: "tv", ad: 1, a: [] };
        ITEMS = cat({ k: "tv", ad: 1, n: "", u: "", x: "hls", c: "" }, tv("X", "http://plain", [], { c: "" }), tv("B", "http://b")); resolveFavs();
        assert.deepEqual([...favs], ["http://x", "http://b"]); assert.equal(favInfo["http://x"].n, "X");""",
    "две звёздочки слились в один канал, порядок сохраняется": r"""
        for (const u of ["http://c", "http://a", "http://b"]) favs.add(u);
        ITEMS = cat(tv("A", "http://a", ["http://b"]), tv("C", "http://c")); resolveFavs(); assert.deepEqual([...favs], ["http://c", "http://a"]);""",
    "пересборка: объекты каналов те же, id новые": r"""
        const old = cat(tv("A", "http://a"), tv("B", "http://b"), tv("C", "http://c")); const [a, b, c] = old;
        const now = mergeCatalog(old, cat(tv("N", "http://n"), tv("C", "http://c"), tv("A", "http://a9", ["http://a"])));
        assert.ok(now[1] === c && now[2] === a); assert.deepEqual(now.map(i => i.id), [0, 1, 2]); assert.ok(b.id < 0); assert.equal(a.u, "http://a9");""",
    "пересборка: играющий вариант остаётся собой": r"""
        const [a] = ITEMS = cat(tv("A", "http://a", ["http://a2"])); curV = vlist(a)[1];
        const v = curV; let now = mergeCatalog(ITEMS, cat(tv("N", "http://n"), tv("A", "http://a2", ["http://a3"])));
        assert.ok(vlist(a)[0] === v); assert.deepEqual([v.id, v.vi, v.u], [1, 0, "http://a2"]);
        now = mergeCatalog(now, cat(tv("A", "http://a3")));                       // вариант пропал из списков
        assert.deepEqual([v.id, v.vi, v.u, vlist(a)[1] === v], [0, 1, "http://a2", true]);""",
    "пересборка: 18+ и обычный канал не подменяют друг друга": r"""
        const old = cat(tv("A", "http://a", [], { ad: 1 })); const now = mergeCatalog(old, cat(tv("A", "http://a")));
        assert.ok(now[0] !== old[0]);""",
    "пересборка: устаревшие поля не остаются": r"""
        const old = cat(tv("A", "http://a", [], { ua: "X", kr: 3 })); const now = mergeCatalog(old, cat(tv("A", "http://a")));
        assert.ok(now[0] === old[0] && !now[0].ua && !now[0].kr);""",
}


def block(html, start, end):
    i = html.index(start)
    return html[i:html.index(end, i)]


@unittest.skipUnless(shutil.which("node"), "нет node")
class Page(unittest.TestCase):
    def run_js(self, code):
        r = subprocess.run(["node", "-"], input=code.encode("utf-8"), capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-1500:])

    def test_logic(self):
        with open(os.path.join(REPO, "index.html"), encoding="utf-8") as f:
            html = f.read()
        parts = [block(html, 'const favs = new Set(', "const isFav ="), block(html, "function makeVars(it)", "// Отметка «не ответил»"),
                 block(html, "let goneId = 0;", "async function swapCatalog()")]
        body = "".join("{ favs.clear(); favInfo = {}; tiles = []; curV = null;\n try {%s\n} catch (e) { console.error(%r); throw e; } }\n"
                       % (code, name) for name, code in TESTS.items())
        self.run_js(SETUP + "\n".join(parts) + body)

    def test_syntax(self):
        for name in ("index.html", "help.html"):
            with open(os.path.join(REPO, name), encoding="utf-8") as f:
                for js in re.findall(r"<script>(.*?)</script>", f.read(), re.S):
                    self.run_js("new (require('vm').Script)(%s)" % __import__("json").dumps(js))


if __name__ == "__main__":
    unittest.main()
