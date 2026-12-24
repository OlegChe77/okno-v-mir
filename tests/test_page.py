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
    "избранное: тёзка из своего списка не мешает узнать канал": r"""
        favs.add("http://a"); favInfo["http://a"] = { n: "A", c: "RU", k: "tv", a: [] };
        ITEMS = cat(tv("A", "http://new"), tv("A", "http://my", [], { own: 1, my: ["x"] })); resolveFavs();
        assert.deepEqual([...favs], ["http://new"]);
        favs.clear(); favs.add("http://my"); favInfo = {}; resolveFavs(); assert.equal(favInfo["http://my"].own, 1);""",
    "свой список добавлен и удалён: каналы каталога те же, играющий свой канал доигрывает": r"""
        const [a] = ITEMS = cat(tv("A", "http://a")); ITEMS = mergeCatalog(ITEMS, cat(tv("A", "http://a"), tv("A", "http://my", [], { own: 1 })));
        const m = ITEMS[1]; curV = vlist(m)[0]; assert.ok(ITEMS[0] === a && m.own);
        ITEMS = mergeCatalog(ITEMS, cat(tv("A", "http://a"))); assert.ok(ITEMS[0] === a && a.u === "http://a" && curV._it === m && m.id < 0);""",
    "подписи качества": r"""
        const L = (height, bitrate, x = {}) => ({ height, bitrate, videoCodec: "avc1", ...x });
        assert.deepEqual(levelNames([L(360, 8e5), L(720, 2e6), L(1080, 4e6), L(1080, 6.5e6)]), ["360p", "720p", "1080p · 4 Мбит/с", "1080p · 6,5 Мбит/с"]);
        assert.deepEqual(levelNames([L(0, 1.5e6), L(0, 0), L(0, 64e3, { videoCodec: "", audioCodec: "mp4a" })]), ["1,5 Мбит/с", "Уровень 2", "Только звук"]);""",
    "подписи дорожек": r"""
        assert.deepEqual(trackNames([{ lang: "ru", name: "Русский" }, { lang: "en", name: "Original" }, { name: "" }, { lang: "und", name: "X" }, { lang: "ru", name: "ru" }]),
          ["Русский 1", "Английский (Original)", "Дорожка 3", "X", "Русский 5"]);""",
    "таймер сна останавливает всё и ничего не включает сам": r"""
        const log = [], bt = { lastElementChild: { textContent: "" }, classList: { toggle() {} } }, wk = {};
        const $ = s => s === "#wake" ? wk : bt, sessionStorage = { setItem() {}, removeItem() {} }, setInterval = () => 1, clearInterval = () => {};
        let current = { n: "A" }, playToken = 5, skipChain = 1, mode = "all"; curV = {};
        const closeMenu = () => {}, closePip = () => log.push("pip"), destroyWall = () => log.push("wall"), stopPlayback = () => log.push("stop"),
          syncControls = () => {}, msg = () => {}, allowed = () => true, play = it => log.push("play " + it.n), buildWall = () => log.push("build"), randomPick = () => log.push("random");
        SLEEP_CODE
        setSleep(Date.now() + 30 * 60000); assert.equal(bt.lastElementChild.textContent, "Сон через 30 мин"); assert.deepEqual(log, []);
        setSleep(Date.now() + 59000); assert.match(bt.lastElementChild.textContent, /^Сон через 5\d с$/);
        setSleep(0); assert.equal(bt.lastElementChild.textContent, "Таймер сна"); assert.equal(asleep, false);
        sleepAt = Date.now() - 1; sleepTick();
        assert.deepEqual(log, ["pip", "wall", "stop"]); assert.ok(asleep && playToken === 6 && curV === null && sleepAt === 0 && wk.hidden === false);
        sleepTick(); assert.equal(log.length, 3); wakeUp(); assert.equal(log[3], "play A"); assert.equal(asleep, false);
        mode = "wall"; wakeUp(); assert.equal(log[4], "build");""",
    "номер версии и плашка обновления": r"""
        const els = {}, el = () => ({ hidden: true, textContent: "", innerHTML: "", classList: { toggle(c, on) { this.err = on; } }, style: {}, getBoundingClientRect: () => ({ left: 0, top: 0, bottom: 0 }) });
        const window = {}, location = { reload() { throw Error("лишняя перезагрузка"); } };
        const $ = s => els[s] ||= el(), esc = s => String(s), setTimeout = () => 1, clearTimeout = () => {};
        let get = {}, ans = {}, sent = [];
        const fetch = async () => ({ json: async () => get }), post = async p => { sent.push(p); if (ans instanceof Error) throw ans; return { ok: true, d: ans }; };
        UPDATE_CODE
        const no = { current: "1.8", latest: null, available: false }, yes = { current: "1.8", latest: "1.9", available: true, news: [] };
        const bar = $("#upd"), m = $("#verMsg");
        get = no; await checkUpdate(); assert.equal($("#ver").textContent, "версия 1.8"); assert.ok(bar.hidden);
        get = yes; await checkUpdate(); assert.ok(!bar.hidden); assert.match($("#updText").innerHTML, /1\.9/);
        $("#updLater").onclick(); await checkUpdate(); assert.ok(bar.hidden);                    // «Позже» помним
        ans = { ...yes, error: null }; await askUpdate(); assert.ok(!bar.hidden && m.textContent === "");  // а по нажатию показываем
        get = no; await checkUpdate(); assert.ok(bar.hidden);
        ans = { ...no, error: null }; const p = askUpdate(); assert.equal(m.textContent, "Проверяю…"); await askUpdate(); await p;
        assert.equal(m.textContent, "У вас последняя версия"); assert.equal(sent.length, 2);      // второе нажатие, пока идёт проверка, лишнего запроса не шлёт
        ans = { ...no, error: "нет связи с GitHub" }; await askUpdate(); assert.match(m.textContent, /нет связи/); assert.ok(m.classList.err);
        ans = new Error("x"); await askUpdate(); assert.match(m.textContent, /не отвечает/);
        ans = { ...no, error: null }; await askUpdate(); assert.ok(!m.classList.err);""",
    "ход обновления: полоска, повторное нажатие, ошибка, перезагрузка": r"""
        const el = () => ({ hidden: true, textContent: "", innerHTML: "", at: {}, cls: {}, classList: { toggle(c, on) { this.o[c] = on; } }, style: {},
          setAttribute(k, v) { this.at[k] = v; }, removeAttribute(k) { delete this.at[k]; }, getBoundingClientRect: () => ({ left: 0, top: 0, bottom: 0 }) });
        const els = {}, $ = s => { if (!els[s]) { const e = els[s] = el(); e.classList.o = e.cls; e.firstElementChild = el(); } return els[s]; }, esc = s => String(s);
        const sess = {}, sessionStorage = { getItem: k => sess[k] ?? null, setItem(k, v) { sess[k] = v; } };
        let queue = [], sent = 0, reloads = 0, seen = [], told = 0, chan = null, apply = { ok: true, d: { run: "a" } };
        const window = { BroadcastChannel: 1 }, location = { reload() { reloads++; } };
        class BroadcastChannel { constructor() { chan = this; } postMessage() { told++; } }
        const look = () => [$("#updText").innerHTML.replace(/<[^>]+>/g, ""), $("#updProg").hidden ? "" : $("#updNum").textContent, $("#updBar").at["aria-valuenow"], $("#updGo").hidden];
        const setTimeout = (f, ms) => { if (ms <= 3000) { seen.push(look()); setImmediate(f); } return 1; }, clearTimeout = () => {};
        const fetch = async () => { const u = queue.length > 1 ? queue.shift() : queue[0]; if (!u) throw new TypeError("x"); return { json: async () => u }; };
        const post = async () => { sent++; return apply; };
        UPDATE_CODE
        const idle = { current: "1.9", latest: "2.0", available: true, news: ["Раз"], run: "a", applying: false }, MB = 1048576;
        const at = (stage, got = 0, size = 0) => ({ ...idle, applying: true, progress: { stage, got, size, version: "2.0" } });
        const settle = async () => { for (let i = 0; i < 60; i++) await new Promise(setImmediate); };
        queue = [idle]; await checkUpdate(); assert.deepEqual([look()[3], $("#updProg").hidden, $("#updNews").hidden], [false, true, false]);
        // обрыв: полоска с процентами, потом причина и снова «Обновить»; двойное нажатие шлёт один запрос
        queue = [at("download"), at("download", 5 * MB, 10 * MB), at("download", 3 * MB), { ...idle, fail: "связь оборвалась" }];
        const p1 = $("#updGo").onclick(), p2 = $("#updGo").onclick(); await checkUpdate(); await p1; await p2; await settle();
        assert.equal(sent, 1); assert.equal(told, 1);
        assert.deepEqual(seen, [["Скачиваю версию 2.0…", "", undefined, true], ["Скачиваю версию 2.0…", "43% · 5,0 из 10,0 МБ", 43, true], ["Скачиваю версию 2.0…", "3,0 МБ", undefined, true]]);
        assert.deepEqual(look(), ["Не удалось обновить: связь оборвалась.", "", undefined, false]);
        await checkUpdate(); assert.match(look()[0], /оборвалась/);                       // очередная проверка причину не стирает
        // удачно: сервер пропал, ответил новый запуск — одна перезагрузка
        seen = []; queue = [at("check"), at("files", 1, 2), at("restart"), null, { ...idle, current: "2.0", run: "b", available: false }];
        await $("#updGo").onclick(); await settle();
        assert.deepEqual(seen.map(x => x[0]), ["Проверяю архив…", "Заменяю файлы…", "Перезапускаю программу…", "Перезапускаю программу…"]);
        assert.deepEqual(seen.map(x => x[2]), [87, 93, undefined, undefined]); assert.equal(reloads, 1); assert.equal(look()[2], 100);
        // программа не приняла запрос
        updBusy = false; apply = { ok: false, d: {} }; queue = [idle]; await $("#updGo").onclick(); assert.match(look()[0], /не приняла/); assert.equal(updBusy, false);
        // вторая вкладка: узнала от первой, показывает тот же ход и перезагружается сама
        seen = []; queue = [at("files", 1, 2), at("files", 1, 2), { ...idle, run: "b" }]; chan.onmessage(); await settle();
        assert.equal(seen[0][0], "Заменяю файлы…"); assert.equal(reloads, 2);
        // вкладка всё проспала: перезагрузка только при другой версии
        updBusy = false; queue = [{ ...idle, run: "c" }]; await checkUpdate(); assert.equal(reloads, 2);
        queue = [{ ...idle, run: "d", current: "2.0", available: false }]; await checkUpdate(); assert.equal(reloads, 3);
        // новая страница: «Обновлено» один раз, и плашку не прячет проверка; потом версия не удержалась
        updRun = ""; const fresh = { current: "2.0", latest: null, available: false, run: "d", updated: "1.9", pending: true };
        queue = [fresh, null, { ...fresh, run: "e", current: "1.9" }]; await checkUpdate(); assert.equal(look()[0], "Обновлено до версии 2.0"); assert.ok(!$("#upd").hidden && look()[3]);
        await settle(); assert.equal(reloads, 4);
        queue = [{ ...fresh, pending: false }]; await checkUpdate(); assert.ok(!$("#upd").hidden);
        updRun = ""; updNote = 0; await checkUpdate(); assert.ok($("#upd").hidden);
        // после отката — прежняя версия, и «Позже» этому не мешает
        updRun = ""; store.set("okno.updSkip", "2.0"); const back = { ...idle, run: "f", returned: "2.0", failed: true };
        queue = [{ ...back, available: false, latest: null }]; await checkUpdate(); assert.equal(look()[0], "Версия 2.0 не запустилась, вернулась прежняя — 1.9");
        queue = [back]; await checkUpdate(); assert.match(look()[0], /не запустилась, возвращена 1.9/); assert.equal(look()[3], false);""",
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
                 block(html, "let goneId = 0;", "async function swapCatalog()"),
                 block(html, "const mbit = ", "const hlsLevels = ")]
        sleep = block(html, "const SLEEP_MIN", '$("#wake").onclick')
        update = block(html, "const UPD_POLL", "/* ---------------- старт")
        body = "".join("{ favs.clear(); favInfo = {}; tiles = []; curV = null;\n try {%s\n} catch (e) { console.error(%r); throw e; } }\n"
                       % (code.replace("SLEEP_CODE", sleep).replace("UPDATE_CODE", update), name) for name, code in TESTS.items())
        self.run_js(SETUP + "\n".join(parts) + "(async () => {" + body + "})().catch(e => { console.error(e); process.exit(1); });")

    def test_syntax(self):
        for name in ("index.html", "help.html"):
            with open(os.path.join(REPO, name), encoding="utf-8") as f:
                for js in re.findall(r"<script>(.*?)</script>", f.read(), re.S):
                    self.run_js("new (require('vm').Script)(%s)" % __import__("json").dumps(js))


if __name__ == "__main__":
    unittest.main()
