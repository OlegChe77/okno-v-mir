"""Окно в мир — локальный сервер.

Собирает каталог бесплатных ТВ-каналов (iptv-org) и открытых камер
(Live-Environment-Streams), раздаёт страницу плеера, проксирует потоки
(чтобы обойти CORS и подставить User-Agent/Referer) и в фоне проверяет,
какие ссылки живые.

Запуск: python server.py   (или start.bat)
"""
import collections
import datetime
import gzip
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zlib
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mylists
import ports
import prefs
import sources
import updater
import viewcams

PORT = ports.DEFAULT  # настоящий порт: его ставит make_server, когда порт уже занят
ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(ROOT, "cache")

COUNTRIES_URL = "https://iptv-org.github.io/api/countries.json"
CAMS_URL = ("https://raw.githubusercontent.com/william-ricchiuti/"
            "Live-Environment-Streams/HEAD/streams.geojson")
HLS_JS_URL = "https://cdn.jsdelivr.net/npm/hls.js@1.5.20/dist/hls.min.js"
MPEGTS_JS_URL = "https://cdn.jsdelivr.net/npm/mpegts.js@1.7.3/dist/mpegts.js"  # сырой MPEG-TS по HTTP (без m3u8)

DAY = 24 * 3600
RECHECK_AFTER = 12 * 3600
M3U8_RE = re.compile(r"\.m3u8?(\?|$)", re.I)
GZIP_MAGIC = bytes([0x1F, 0x8B])


def gunzip_partial(data):
    """Распаковывает gzip, в том числе обрезанный; при ошибке отдаёт как есть."""
    try:
        return zlib.decompressobj(31).decompress(data)
    except Exception:
        return data


_HOST_GATES, _GATES_LOCK = {}, threading.Lock()


class HostGate:
    """Не больше 6 одновременных проверок на хост. Если хост ответил 429 (mcquack.net пускает ~1 запрос
    в несколько секунд), проверки к нему идут по одной с паузой `interval`."""

    def __init__(self):
        self.lock = threading.Lock()
        self.busy = 0
        self.next = 0.0
        self.interval = 0.0

    def enter(self, calm=False):
        """Занять место для проверки, если хост сейчас свободен (не ждём). calm — хост смотрят: по одной."""
        with self.lock:
            if self.busy >= (1 if calm or self.interval else 6) or time.time() < self.next:
                return False
            self.busy += 1
            return True

    def leave(self, calm=False):
        with self.lock:
            self.busy -= 1
            if calm:
                self.next = max(self.next, time.time() + 1.0)

    def wait(self):
        with self.lock:
            now = time.time()
            t = max(0.0, self.next - now)
            self.next = max(now, self.next) + self.interval
        if t:
            time.sleep(t)


def host_gate(url):
    host = urllib.parse.urlsplit(url).netloc
    with _GATES_LOCK:
        return _HOST_GATES.setdefault(host, HostGate())


BLOCK_RE = re.compile(r"/blocked/|rtk_block|zabava-block", re.I)  # адрес заглушки после редиректа
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# У многих бесплатных потоков просроченные сертификаты — для видео проверку
# отключаем. Каталог качаем с обычной проверкой.
SSL_STRICT = ssl.create_default_context()
SSL_LAX = ssl._create_unverified_context()

os.makedirs(CACHE, exist_ok=True)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def fetch(url, timeout=60, ctx=SSL_STRICT):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.read()


def cached(name, url, max_age=DAY):
    """Файл из кэша, если свежий; иначе скачать. Без сети — старая копия."""
    path = os.path.join(CACHE, name)
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age:
        with open(path, "rb") as f:
            return f.read()
    try:
        data = fetch(url)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return data
    except Exception as e:
        if os.path.exists(path):
            log("нет сети для", name, "- беру старую копию:", e)
            with open(path, "rb") as f:
                return f.read()
        raise


# ---------------------------------------------------------------- каталог

guess_type = sources.guess_type


def parse_cams(geo, code_to_name):
    items = []
    for f in geo.get("features", []):
        p = f.get("properties") or {}
        url = p.get("url")
        if not url or p.get("status") not in (None, "active"):
            continue
        code = (p.get("country_code") or "").upper()
        name = p.get("name") or "Камера"
        # «Germany - Hessen - A3 | Hanau» → «Hessen - A3 | Hanau»
        prefix = (p.get("display_name") or "") + " - "
        if name.startswith(prefix):
            name = name[len(prefix):]
        coords = (f.get("geometry") or {}).get("coordinates") or [None, None]
        items.append({"k": "cam", "cat": "road", "n": name, "c": code,
                      "cn": code_to_name.get(code, code), "u": url,
                      "x": p.get("url_type") or guess_type(url),
                      "g": p.get("environment") or "",
                      "a": p.get("attribution") or "", "s": ["Live-Environment-Streams"],
                      "lon": coords[0], "lat": coords[1]})
    return items


class Snapshot:
    """Готовый каталог целиком. Подменяется одним присваиванием: id канала — индекс в items именно этой
    версии, поэтому страница и сервер сверяют `ver` (см. /api/health)."""

    def __init__(self, items):
        self.items = items
        full = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
        self.ver = hashlib.sha1(full.encode("utf-8")).hexdigest()[:12]
        # публичная версия: каналы 18+ заменены пустышками (индекс в списке = id, сдвигать нельзя)
        pub = json.dumps([{"id": it["id"], "k": "tv", "ad": 1, "n": "", "u": "", "x": "hls", "c": "", "t": [], "s": []}
                          if it.get("ad") else it for it in items], ensure_ascii=False, separators=(",", ":"))
        self.body_gz, self.body_gz_pub = self._pack(full), self._pack(pub)

    def _pack(self, items_json):
        body = '{"items":%s,"built":%d,"ver":"%s"}' % (items_json, time.time(), self.ver)
        return gzip.compress(body.encode("utf-8"), 6)


class Catalog:
    SHRINK = 0.7  # при повторной сборке каналов или камер стало меньше этой доли — считаем сбоем источников

    def __init__(self):
        self.ready = threading.Event()
        self.lock = threading.Lock()  # каталог публикуют сборка (startup) и окно «Мои списки» — по очереди
        self.snap = None
        self.base = None  # общий каталог без своих списков из окна (mylists.py): по нему судим о сбоях источников
        self.error = None

    @property
    def items(self):
        return self.snap.items if self.snap else []

    def collect(self):
        countries = json.loads(cached("countries.json", COUNTRIES_URL))
        name_to_code = {c["name"]: c["code"] for c in countries}
        code_to_name = {c["code"]: c["name"] for c in countries}
        tv = sources.load_tv(cached, name_to_code, code_to_name, log)
        cams = parse_cams(json.loads(cached("cams.geojson", CAMS_URL)),
                          code_to_name)
        views = viewcams.build(name_to_code, code_to_name, log)
        extra = sources.load_extra_cams(name_to_code, code_to_name)
        extra += sources.load_m3u_cams(cached, name_to_code, code_to_name, log)
        raw_n = len(tv) + len(cams) + len(views) + len(extra)
        return sources.merge(tv + cams + extra + views), raw_n

    def build(self):
        """Собирает каталог (первый раз или заново). При любом сбое остаётся прежний. True — версия сменилась."""
        try:
            lists_done = MYLISTS.refresh()  # свои списки по ссылке скачиваются рядом и сборку не задерживают
            items, raw_n = self.collect()
            lists_done()
            with self.lock:
                if self.base is not None:
                    for k, title in (("tv", "каналов"), ("cam", "камер")):
                        was, now = (sum(1 for it in lst if it["k"] == k) for lst in (self.base, items))
                        if now < was * self.SHRINK:
                            log(f"каталог не обновлён: {title} стало {now} вместо {was} — похоже на сбой источников")
                            self.show(self.base)  # свои списки могли обновиться
                            return False
                    items = keep_adult(self.base, items)
                self.base = items
                if not self.show(items):
                    log("каталог проверен: изменений нет")
                    return False
            n_tv = sum(1 for it in items if it["k"] == "tv")
            n_alt = sum(len(it.get("alt", ())) for it in items)
            log(f"каталог: {n_tv} каналов и {len(items) - n_tv} камер "
                f"(из {raw_n} записей после слияния дублей), запасных ссылок {n_alt}")
            return True
        except Exception as e:
            if self.snap:
                log("каталог не обновлён, остаётся прежний:", e)
            else:
                self.error = str(e)
                log("не удалось собрать каталог:", e)
            return False
        finally:
            self.ready.set()

    def show(self, base):
        """Публикует общий каталог вместе со своими списками (вызывать под self.lock). False — ничего не изменилось."""
        snap = Snapshot(add_my_lists(base, self.snap.items if self.snap else ()))
        if self.snap and snap.ver == self.snap.ver:
            return False
        self.publish(snap)
        return True

    def lists_changed(self):
        """Свой список добавлен или удалён: общий каталог не пересобираем, меняются только каналы своих списков.
        Если каталог ещё собирается, новые списки войдут в него сами."""
        with self.lock:
            changed = self.base is not None and self.show(self.base)
        if changed:
            HEALTH.add(self.items)
        return changed

    def publish(self, snap):
        """Сначала закрываем новые ссылки 18+, потом показываем каталог: открытыми они не бывают ни на миг.
        Прежние ссылки 18+ остаются закрытыми (их помнят открытые страницы), кроме ставших обычными."""
        global ADULT_URLS
        adult, plain = split_urls(snap.items)
        before = ADULT_URLS
        ADULT_URLS = before | adult
        self.snap, self.error = snap, None
        ADULT_URLS = (before - plain) | adult


def add_my_lists(base, old_items):
    """Общий каталог + каналы из окна «Мои списки». Сбой в своём списке общий каталог не задевает."""
    recs = MYLISTS.all()
    if not recs:
        return base
    try:
        ctx, own = my_lists_context(base), []
        for rec in recs:
            try:
                own += mylists.make_items(rec, MYLISTS.raws(rec), ctx, PORT)
            except Exception as e:
                log("свой список не прочитан:", e)
        was = {(m, it["u"]) for it in old_items if it.get("ad") and it.get("own") for m in it["my"]}
        return mylists.join(base, own, was)
    except Exception as e:
        log("свои списки не добавлены:", e)
        return base


def my_lists_context(base):
    """Страны и каналы 18+ — из файлов, которые уже скачал общий каталог."""
    def load(name):
        try:
            with open(os.path.join(CACHE, name), encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    countries = load("countries.json")
    return dict(mylists.adult_marks(base),
                name_to_code={c["name"]: c["code"] for c in countries}, code_to_name={c["code"]: c["name"] for c in countries},
                adult_ids={c["id"] for c in load("iptv_channels.json") if c.get("is_nsfw") or "xxx" in (c.get("categories") or ())})


def lists_info(user):
    """Для окна «Мои списки». Без входа название и адрес списка 18+ не показываем."""
    items = CATALOG.items
    n, ad = collections.Counter(), collections.Counter()
    for it in items:
        for m in it.get("my", ()):
            n[m] += 1
            ad[m] += bool(it.get("ad"))
    out = []
    for r in MYLISTS.all():
        hide = bool(r.get("adult")) and not user
        url = r.get("url")
        out.append({"id": r["id"], "name": "Список 18+" if hide else r["name"], "adult": bool(r.get("adult")),
                    "src": "" if hide else urllib.parse.urlsplit(url).hostname if url else "файл с компьютера",
                    "links": r.get("n", 0), "n": n[r["id"]] if items else None, "ad": ad[r["id"]],
                    "err": MYLISTS.errors.get(r["id"], "")})
    for lst in sources.load_extra().get("m3u") or []:
        if isinstance(lst, dict) and lst.get("name"):
            lid, hide = sources.manual_id(lst["name"]), bool(lst.get("adult")) and not user
            out.append({"id": lid, "name": "Список 18+" if hide else str(lst["name"]), "adult": bool(lst.get("adult")), "manual": True,
                        "src": "extra_sources.json", "links": n[lid], "n": n[lid] if items else None, "ad": ad[lid], "err": ""})
    return out


def split_urls(items):
    """(ссылки каналов 18+, ссылки обычных каналов) — основные и запасные."""
    adult, plain = set(), set()
    for it in items:
        (adult if it.get("ad") else plain).update(v["u"] for v in variants(it) if v.get("u"))
    return adult, plain


def keep_adult(old_items, items):
    """Если при пересборке канал потерял пометку 18+ (например, не загрузился список с темами), до перезапуска
    он остаётся закрытым; запасная ссылка 18+ у обычного канала отбрасывается, сам канал не страдает."""
    adult, plain = split_urls(old_items)
    hidden = adult - plain
    for it in items:
        if it.get("ad"):
            continue
        if it["u"] in hidden:
            it["ad"], it["t"] = 1, ["adult"]
        elif any(a["u"] in hidden for a in it.get("alt", ())):
            it["alt"] = [a for a in it["alt"] if a["u"] not in hidden]
            if not it["alt"]:
                del it["alt"]
    return items


MYLISTS = mylists.MyLists()
PREFS = prefs.Prefs()
CATALOG = Catalog()
_plain = (None, set())  # (каталог, ссылки его обычных каналов)


def is_adult_url(u):
    return u in ADULT_URLS


def is_plain_url(u):
    """Ссылка обычного канала каталога. Каталога ещё нет — неизвестно, то есть False."""
    global _plain
    snap = CATALOG.snap
    if _plain[0] is not snap:
        _plain = (snap, split_urls(snap.items)[1] if snap else set())
    return u in _plain[1] and u not in ADULT_URLS


class Accounts:
    """Простая локальная регистрация для вкладки 18+: имя и пароль живут только в cache/users.json
    на этом компьютере (пароль — соль + PBKDF2, сам пароль нигде не хранится и никуда не уходит).
    Вход помнит cookie (год, продлевается при каждом заходе); в cache/sessions.json лежат только хеши токенов.
    Забыл пароль: при регистрации выдаётся код восстановления (хранится только его хеш), по нему
    пароль меняется без старого. Нет кода — удалить оба файла (reset18.bat); сервер сам заметит это без перезапуска."""

    CODE_ABC = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"

    def __init__(self):
        self.lock = threading.Lock()
        self.upath = os.path.join(CACHE, "users.json")
        self.spath = os.path.join(CACHE, "sessions.json")
        self.users, self.sessions, self.seen = {}, {}, None
        self._sync()

    @staticmethod
    def _load(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    @staticmethod
    def _mt(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return None

    def _sync(self):
        """Файлы могли удалить/изменить снаружи (сброс аккаунта): перечитываем по времени изменения."""
        st = (self._mt(self.upath), self._mt(self.spath))
        if st != self.seen:
            self.users, self.sessions = self._load(self.upath), self._load(self.spath)
            self.seen = st

    def _save(self, p, data):
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, p)
        self.seen = (self._mt(self.upath), self._mt(self.spath))

    @staticmethod
    def _hash(pw, salt):
        return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()

    @staticmethod
    def _th(token):
        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def _norm_code(code):
        return "".join(ch for ch in (code or "").upper() if ch.isalnum())

    def _new_session(self, key):
        token = secrets.token_urlsafe(32)
        self.sessions[self._th(token)] = key
        self._save(self.spath, self.sessions)
        return token

    def _new_code(self, u):
        """Новый код восстановления: показывается один раз, в файле только его хеш."""
        raw = "".join(secrets.choice(self.CODE_ABC) for _ in range(12))
        u["rsalt"] = secrets.token_hex(16)
        u["rhash"] = self._hash(raw, u["rsalt"])
        return "-".join(raw[i:i + 4] for i in (0, 4, 8))

    @staticmethod
    def _check_pw(pw):
        if len(pw or "") < 4 or len(pw) > 200:
            return "Пароль — не короче 4 символов"
        return ""

    def register(self, name, pw):
        """-> ((имя, токен, код восстановления), "") или (None, ошибка)"""
        name = (name or "").strip()
        if not 2 <= len(name) <= 30:
            return None, "Имя — от 2 до 30 символов"
        err = self._check_pw(pw)
        if err:
            return None, err
        key = name.casefold()
        with self.lock:
            self._sync()
            if key in self.users:
                return None, "Такое имя уже занято — нажмите «Войти»"
            salt = secrets.token_hex(16)
            u = {"name": name, "salt": salt, "hash": self._hash(pw, salt)}
            code = self._new_code(u)
            self.users[key] = u
            self._save(self.upath, self.users)
            return (name, self._new_session(key), code), ""

    def login(self, name, pw):
        key = (name or "").strip().casefold()
        with self.lock:
            self._sync()
            u = self.users.get(key)
            if u and hmac.compare_digest(u["hash"], self._hash(pw or "", u["salt"])):
                return (u["name"], self._new_session(key), None), ""
        time.sleep(0.7)  # притормаживаем подбор пароля
        return None, "Неверное имя или пароль"

    def reset(self, name, code, pw):
        """Забыл пароль: имя + код восстановления + новый пароль. Старые входы закрываются, выдаётся новый код."""
        key = (name or "").strip().casefold()
        err = self._check_pw(pw)
        if err:
            return None, err
        with self.lock:
            self._sync()
            u = self.users.get(key)
            if u and not u.get("rhash"):
                return None, "У этого аккаунта нет кода восстановления: запустите reset18.bat и зарегистрируйтесь заново"
            if u and hmac.compare_digest(u["rhash"], self._hash(self._norm_code(code), u["rsalt"])):
                u["salt"] = secrets.token_hex(16)
                u["hash"] = self._hash(pw, u["salt"])
                new_code = self._new_code(u)
                self.users[key] = u
                self._save(self.upath, self.users)
                self.sessions = {h: k for h, k in self.sessions.items() if k != key}
                return (u["name"], self._new_session(key), new_code), ""
        time.sleep(0.7)
        return None, "Неверное имя или код восстановления"

    def user(self, token):
        if not token:
            return None
        with self.lock:
            self._sync()
            u = self.users.get(self.sessions.get(self._th(token), ""))
            return u["name"] if u else None

    def logout(self, token):
        with self.lock:
            self._sync()
            if self.sessions.pop(self._th(token or ""), None) is not None:
                self._save(self.spath, self.sessions)


ACCOUNTS = Accounts()


# ---------------------------------------------------------- проверка ссылок

JPEG_MAGIC = bytes([0xFF, 0xD8])
PNG_MAGIC = bytes([0x89, 0x50, 0x4E, 0x47])


def image_is_fresh(resp, head):
    """Настоящий свежий снимок: JPEG/PNG не меньше 2 КБ (заглушки «нет сигнала» меньше)
    и не старше трёх суток по Last-Modified (у многих камер лежит снимок 2021 года)."""
    if not (head.startswith(JPEG_MAGIC) or head.startswith(PNG_MAGIC)):
        return False
    try:
        size = int(resp.headers.get("Content-Length") or 0)
    except ValueError:
        size = 0
    if len(head) < 2000 and size < 2000:
        return False
    lm = resp.headers.get("Last-Modified")
    if lm:
        try:
            age = time.time() - parsedate_to_datetime(lm).timestamp()
            if age > 3 * DAY:
                return False
        except Exception:
            pass
    return True


ADULT_URLS = frozenset()  # ссылки каналов 18+: /p и /warm отдают их только после входа (заполняет Catalog.publish)


def variants(it):
    """Основная ссылка и запасные: [{u, x, ua, r}, …]. Индекс 0 — основная."""
    return [it] + list(it.get("alt", ()))


def is_mpegts(head):
    """Начало сырого транспортного потока MPEG-TS: байт 0x47 каждые 188 байт (начало может быть со сдвигом)."""
    for i in range(188):
        if i + 376 < len(head) and head[i] == head[i + 188] == head[i + 376] == 0x47:
            return True
    return False


def ts_streams(buf):
    """Типы потоков из PMT: {pid: stream_type} или {} (H.264 = 0x1B, MPEG-2 = 0x02, AAC = 0x0F, MP2/MP3 = 0x03/0x04)."""
    o = next((i for i in range(188) if buf[i:i + 1] == b"G" and buf[i + 188:i + 189] == b"G"), None)
    if o is None:
        return {}
    pmt_pids = set()
    for i in range(o, len(buf) - 187, 188):
        p = buf[i:i + 188]
        pid, pusi = ((p[1] & 0x1F) << 8) | p[2], p[1] & 0x40
        off = 5 + p[4] if p[3] & 0x20 else 4
        if not pusi or off + 12 > 188:
            continue
        sec = p[off + 1:]
        try:
            if pid == 0:
                tl, j = ((sec[1] & 0xF) << 8) | sec[2], 8
                while j < 3 + tl - 4:
                    if (sec[j] << 8) | sec[j + 1]:
                        pmt_pids.add(((sec[j + 2] & 0x1F) << 8) | sec[j + 3])
                    j += 4
            elif pid in pmt_pids:
                tl, pil = ((sec[1] & 0xF) << 8) | sec[2], ((sec[10] & 0xF) << 8) | sec[11]
                j, out = 12 + pil, {}
                while j < 3 + tl - 4:
                    out[((sec[j + 1] & 0x1F) << 8) | sec[j + 2]] = sec[j]
                    j += 5 + (((sec[j + 3] & 0xF) << 8) | sec[j + 4])
                return out
        except IndexError:
            continue
    return {}


def ts_playable(resp, head):
    """Сырой MPEG-TS годится для mpegts.js, если видео H.264 (MPEG-2 браузер не показывает), звук AAC/MP2/MP3
    (или без звука) и скорость не ниже ~50 КБ/с — у медленных источников картинка бы стояла."""
    buf, t0 = bytearray(head), time.time()
    while len(buf) < 300_000 and time.time() - t0 < 5:
        chunk = resp.read(32768)
        if not chunk:
            break
        buf += chunk
    types = set(ts_streams(bytes(buf)).values())
    video = types & {0x1B, 0x02, 0x24}
    audio_ok = not (types & {0x03, 0x04, 0x0F, 0x11, 0x06, 0x81, 0x87}) or bool(types & {0x03, 0x04, 0x0F, 0x11})
    elapsed = max(time.time() - t0, 0.5)
    return video == {0x1B} and audio_ok and (len(buf) - len(head)) / elapsed >= 50_000


class Viewers:
    """Что сейчас смотрят: время последнего обращения плеера к каждому хосту (через /p).
    Фоновая проверка по нему уступает дорогу просмотру."""
    ACTIVE, HOST = 15, 30  # секунд

    def __init__(self):
        self.last, self.hosts = 0.0, {}

    def touch(self, url):
        now = time.time()
        self.last = now
        self.hosts[urllib.parse.urlsplit(url).netloc] = now
        if len(self.hosts) > 500:
            self.hosts = {h: t for h, t in list(self.hosts.items()) if now - t < self.HOST}

    def active(self):
        return time.time() - self.last < self.ACTIVE

    def watching(self, host):
        return time.time() - self.hosts.get(host, 0) < self.HOST


VIEWERS = Viewers()


class CheckQueue:
    """Очередь проверки: избранное → выбранная страна → видовые камеры → остальное, внутри группы хосты по кругу.
    Занятый хост не держит потоки: берём ссылку следующего. Хост, который сейчас смотрят, откладываем в самый
    конец: там уже проверявшиеся ссылки пропускаем (проверим через час), а новые — по одной в секунду."""

    def __init__(self, entries, focus):
        self.lock = threading.Lock()
        self.focus = focus
        self.skipped = 0
        self._fill(entries)

    def _fill(self, entries):
        fav, country = self.focus
        self.buckets = [collections.OrderedDict() for _ in range(4)]
        self.left = 0
        for e in entries:
            it, v, _ = e
            urls = {x["u"] for x in variants(it)} if fav else ()
            rank = 0 if fav and not fav.isdisjoint(urls) else 1 if it.get("own") or (country and it.get("c") == country) \
                else 2 if it.get("cat") == "view" else 3
            self.buckets[rank].setdefault(urllib.parse.urlsplit(v["u"]).netloc, collections.deque()).append(e)
            self.left += 1

    def refocus(self, focus):
        with self.lock:
            if focus != self.focus:
                self.focus = focus
                self._fill([e for b in self.buckets for d in b.values() for e in d])

    def add(self, entries):
        with self.lock:
            self._fill(entries + [e for b in self.buckets for d in b.values() for e in d])

    def pop(self):
        """(ссылка, ворота, спокойно ли) | "wait" — все хосты заняты | None — очередь пуста."""
        with self.lock:
            held = []
            for b in self.buckets:
                for host in list(b):
                    if VIEWERS.watching(host):
                        held.append((b, host))
                        continue
                    gate = host_gate(b[host][0][1]["u"])
                    if gate.enter():
                        return self._take(b, host), gate, False
            if not self.left:
                return None
            if len(held) < sum(map(len, self.buckets)):
                return "wait"
            # остались только хосты, которые смотрят
            for b, host in held:
                new = collections.deque(e for e in b[host] if not e[2])
                self.skipped += len(b[host]) - len(new)
                self.left -= len(b[host]) - len(new)
                if new:
                    b[host] = new
                else:
                    del b[host]
            for b in self.buckets:
                for host in list(b):
                    gate = host_gate(b[host][0][1]["u"])
                    if gate.enter(calm=True):
                        return self._take(b, host), gate, True
            return "wait" if self.left else None

    def _take(self, bucket, host):
        d = bucket[host]
        e = d.popleft()
        if d:
            bucket.move_to_end(host)
        else:
            del bucket[host]
        self.left -= 1
        return e[1]


NET_CHECK = (("raw.githubusercontent.com", 443), ("cdn.jsdelivr.net", 443), ("ya.ru", 443), ("1.1.1.1", 443))


def online():
    """Есть ли интернет вообще (хоть один из известных адресов принимает соединение)."""
    for addr in NET_CHECK:
        try:
            socket.create_connection(addr, timeout=4).close()
            return True
        except OSError:
            continue
    return False


class Health:
    """Фоновая проверка: отвечает ли поток. Результат хранится в кэше, старше 12 часов — проверяется заново."""
    WORKERS, CALM_WORKERS = 48, 24  # второе — пока что-то смотрят
    STREAK = 150  # столько отказов подряд — повод убедиться, что пропал не интернет

    def __init__(self):
        self.path = os.path.join(CACHE, "health.json")
        self.lock = threading.Lock()
        self.state = {}  # url -> [ok(0/1), ts, kind]
        self.done = 0
        self.total = 0
        self.running = False
        self.stamp = int(time.time() * 1000)  # меняется с каждой законченной проверкой: странице пора обновить отметки
        self.focus = (frozenset(), "")  # (ссылки избранного, код страны) — их проверяем первыми
        self.queue = None
        self.fails, self.offline = [], False
        try:
            with open(self.path, encoding="utf-8") as f:
                self.state = json.load(f)
        except Exception:
            pass

    def save(self):
        with self.lock:
            data = json.dumps(self.state)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, self.path)

    def mark(self, url, ok, kind=""):
        with self.lock:
            prev = self.state.get(url)
            self.state[url] = [1 if ok else 0, int(time.time()), kind]
            if ok:
                self.fails.clear()
            else:
                self.fails.append((url, prev))

    def set_focus(self, fav_urls, country):
        focus = (frozenset(fav_urls), country)
        if focus != self.focus:
            self.focus = focus
            q = self.queue
            if q:
                q.refocus(focus)

    def add(self, items):
        """Появились каналы своих списков: ещё не проверенные — в начало идущей проверки, иначе проход начнётся сразу."""
        q = self.queue
        if q:
            new = [e for e in self.due([it for it in items if it.get("own")]) if not e[2]]
            if new:
                q.add(new)
                with self.lock:
                    self.total += len(new)
        CHECK_NOW.set()  # проверка могла как раз заканчиваться: следующий проход возьмёт только непроверенное

    def check_net(self, least):
        """Длинная череда отказов: если это пропал интернет, возвращаем прежние отметки и прекращаем проверку,
        иначе один обрыв связи пометил бы «не отвечает» весь каталог."""
        with self.lock:
            if len(self.fails) < least or self.offline:
                return
            batch, self.fails = self.fails, []
        if online():
            return
        self.offline = True
        self._undo(batch)

    def _undo(self, batch):
        with self.lock:
            for url, prev in reversed(batch):
                if prev is None:
                    self.state.pop(url, None)
                else:
                    self.state[url] = prev

    def probe(self, it):
        headers = {"User-Agent": clean_ua(it.get("ua"))}
        if it.get("r"):
            headers["Referer"] = it["r"]
        ok, kind = False, ""
        # Источники с лимитом запросов (mcquack.net → 429) проверяем по очереди и повторяем отказ:
        # иначе живые ссылки помечаются мёртвыми.
        gate = host_gate(it["u"])
        for attempt in range(4):
            gate.wait()
            ok, kind, retry = self._probe_once(it, headers)
            if ok or not retry:
                break
            if retry == 429:
                gate.interval = 2.0
            time.sleep(1.0)
        self.mark(it["u"], ok, kind)
        with self.lock:
            self.done += 1
            n = self.done
        if n % 1000 == 0:
            self.save()

    def _probe_once(self, it, headers):
        """(ok, kind, стоит ли повторить): повтор — только если источник ответил отказом 403/429/5xx."""
        ok, kind = False, ""
        ck = site_session(it["u"])
        if ck:
            headers = dict(headers, Cookie=ck)
        try:
            req = urllib.request.Request(viewcams.resolve(it["u"]), headers=headers)
            # rostv.app отдаёт мастер-плейлист через свой прокси, бывает дольше 8 с
            with urllib.request.urlopen(req, timeout=15 if ck else 8, context=SSL_LAX) as r:
                head = r.read(4096)
                if head[:2] == GZIP_MAGIC:
                    head = gunzip_partial(head)
                if it["x"] in ("hls", "ts"):
                    # заглушки при блокировке: cinerama.uz → /blocked/, Ростелеком (zabava) → rtk_block.m3u8
                    ok = b"#EXTM3U" in head and not BLOCK_RE.search(r.geturl())
                    if not ok and is_mpegts(head):  # прямой поток MPEG-TS без плейлиста
                        ok = ts_playable(r, head)
                        kind = "ts1" if ok else ""
                elif it["x"] == "jpeg":
                    ok = image_is_fresh(r, head)
                else:
                    ok = len(head) > 0
        except urllib.error.HTTPError as e:
            if e.code == 404 and ck:  # сессия сайта исчерпала лимит каналов: повтор с новой
                site_session(it["u"], stale=ck)
                return False, "", 404
            return False, "", e.code if e.code in (403, 429, 500, 502, 503) else 0
        except ConnectionResetError:  # в т.ч. RemoteDisconnected: bl.rutube.ru рвёт часть соединений при пачке запросов
            return False, "", 1
        except urllib.error.URLError as e:
            return False, "", 1 if isinstance(e.reason, ConnectionResetError) or ck else 0
        except Exception:  # в т.ч. таймаут; у сайтов с сессией (rostv.app) — повторяем
            return False, "", 1 if ck else False
        return ok, kind, False

    def due(self, items):
        """Что пора проверить: [(канал, вариант, проверялся ли раньше)]."""
        now = time.time()
        todo, seen = [], set()
        for it in items:
            if it.get("sch"):  # камеры по расписанию (зоопарки): ночью выключены, не метим мёртвыми
                continue
            for v in variants(it):
                if v["x"] in ("yt", "link") or v["u"] in seen:
                    continue
                seen.add(v["u"])
                st = self.state.get(v["u"], [0, 0])
                # Старые записи «не отвечает» у ссылок без .m3u8 проверяем заново: они могли быть сырым MPEG-TS
                legacy = v["x"] == "hls" and not M3U8_RE.search(v["u"]) and (
                    (len(st) < 3 and not st[0]) or (len(st) > 2 and st[2] == "ts"))
                if now - st[1] > RECHECK_AFTER or legacy:
                    todo.append((it, v, st[1] > 0))
        return todo

    def run(self, items):
        """Один проход по всему, что пора проверить. False — нет интернета (отметки не тронуты)."""
        todo = self.due(items)
        if not todo:
            return True
        if not online():
            return False
        self.fails, self.offline = [], False
        self.total, self.done = len(todo), 0
        q = self.queue = CheckQueue(todo, self.focus)
        self.running = True
        try:
            log(f"проверяю {len(todo)} ссылок в фоне…")
            with ThreadPoolExecutor(max_workers=self.WORKERS) as pool:
                list(pool.map(self._worker, [q] * self.WORKERS, range(self.WORKERS)))
            self.check_net(20)
            if self.offline:
                self._undo(self.fails)  # что успели отметить потоки, пока остальные останавливались
            else:
                self._prune(items)
            self.save()
        finally:
            self.queue = None
            self.stamp = int(time.time() * 1000)
            self.running = False
        if self.offline:
            log("проверка прервана: нет интернета")
            return False
        good = sum(1 for it in items if any(self.state.get(v["u"], [0])[0] for v in variants(it)))
        log(f"проверка закончена: живых {good} из {len(items)}"
            + (f", отложено (сейчас смотрят этот источник): {q.skipped}" if q.skipped else ""))
        return True

    def _worker(self, q, n):
        while not self.offline:
            if n >= self.CALM_WORKERS and VIEWERS.active() and q.left:
                time.sleep(1.0)
                continue
            got = q.pop()
            if got is None:
                return
            if got == "wait":
                time.sleep(0.3)
                continue
            v, gate, calm = got
            try:
                self.probe(v)
            except Exception as e:  # одна ссылка не должна остановить проверку
                log("проверка ссылки:", e)
            finally:
                gate.leave(calm)
            self.check_net(self.STREAK)

    def _prune(self, items):
        """Ссылки с временными ключами меняются каждый день: забытые каталогом неделю назад не храним."""
        keep, old = {v["u"] for it in items for v in variants(it)}, time.time() - 7 * DAY
        with self.lock:
            self.state = {u: st for u, st in self.state.items() if u in keep or st[1] > old}

    def summary(self, items, adult=False):
        """ok — есть рабочая ссылка; bad — проверены все, ни одна не ответила;
        pref — {id: номер варианта}, если основная ссылка не работает, а запасная да.
        Каналы 18+ попадают в ответ только при adult=True (после входа)."""
        with self.lock:
            ok, bad, pref, dv, ts = [], [], {}, [], []
            for it in items:
                if it.get("ad") and not adult:
                    continue
                sts = [self.state.get(v["u"]) for v in variants(it)]
                ts += ["%d:%d" % (it["id"], i) for i, st in enumerate(sts) if st and st[0] and len(st) > 2 and st[2] == "ts1"]
                if len(sts) > 1:  # какие запасные ссылки уже проверены и не отвечают
                    dv += ["%d:%d" % (it["id"], i) for i, st in enumerate(sts) if st and not st[0]]
                good = next((i for i, st in enumerate(sts) if st and st[0]), None)
                if good is not None:
                    ok.append(it["id"])
                    if good:
                        pref[it["id"]] = good
                elif all(sts):
                    bad.append(it["id"])
        return {"running": self.running, "done": self.done,
                "total": self.total, "ok": ok, "bad": bad, "pref": pref, "dv": dv, "ts": ts}


HEALTH = Health()
CHECK_NOW = threading.Event()  # проверить новые ссылки, не дожидаясь очередного часа


REBUILD_AFTER = DAY + 600  # каталог — раз в сутки (с запасом, чтобы устарели все списки, а не часть)
RETRY_AFTER = 3600     # списки не скачались (нет сети) — повтор не чаще раза в час
HEALTH_TICK = 3600     # раз в час смотрим, каким ссылкам исполнилось 12 часов
MAIN_LIST = "tv.m3u"   # по времени этого файла судим, давно ли скачаны списки


def catalog_due(last_try, now=None):
    now = now or time.time()
    if not CATALOG.items:
        return now - last_try >= 60
    try:
        lists = os.path.getmtime(os.path.join(CACHE, MAIN_LIST))
    except OSError:
        lists = last_try
    return now - min(lists, last_try) >= REBUILD_AFTER and now - last_try >= RETRY_AFTER


def startup():
    """Фоновая работа, пока программа открыта: каталог, проверка ссылок и их повторы. Не возвращается."""
    updater.start_background()  # сверка версии с GitHub — в фоне
    threading.Thread(target=confirm_started, daemon=True).start()
    built, checked = 0.0, 0.0
    while True:
        try:
            if not built or catalog_due(built):
                CATALOG.build()
                built, checked = time.time(), 0.0  # новые ссылки проверяем сразу
            if CHECK_NOW.is_set():
                CHECK_NOW.clear()
                checked = 0.0
            if CATALOG.items and time.time() - checked >= HEALTH_TICK and HEALTH.run(CATALOG.items):
                checked = time.time()
        except Exception as e:
            log("фоновая работа:", e)
        CHECK_NOW.wait(30)


def confirm_started():
    """После самообновления: сервер ответил и программа прожила несколько секунд — прежнюю версию можно не хранить."""
    if not updater.pending():
        return
    good = 0
    while good < 2:
        time.sleep(4)
        try:
            good = good + 1 if ports.answers(PORT, 5) else 0
        except Exception:
            good = 0
    updater.confirm()


# ----------------------------------------------------------------- прокси

URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def clean_ua(ua):
    """В некоторых записях User-Agent приходит с хвостом '#EXTVLCOPT:http-user-agent='."""
    if ua and "=" in ua and ua.lstrip().startswith("#EXTVLCOPT"):
        ua = ua.split("=", 1)[1]
    return ua or UA


# ------------------------------------------------ соединения к источникам
# Раньше каждый запрос шёл через urllib с «Connection: close»: на каждый манифест
# и каждый сегмент — новое TCP+TLS-рукопожатие (0,3–1 с). Теперь держим
# keep-alive соединения по хостам.

class UpResp:
    def __init__(self, resp, conn, key, url):
        self.resp, self.conn, self.key, self.url = resp, conn, key, url
        self.status, self.headers = resp.status, resp.headers

    def read(self, n=None):  # None — до конца ответа (-1 у http.client ждало бы закрытия keep-alive)
        return self.resp.read(n)

    def release(self):
        """Полностью прочитанное соединение возвращаем в пул, иначе закрываем."""
        if self.resp.isclosed() and not self.resp.will_close:
            POOL.give(self.key, self.conn)
        else:
            self.conn.close()


class ConnPool:
    IDLE = 20   # секунд: дольше простаивающее соединение источник уже мог закрыть
    PER_HOST = 4

    def __init__(self):
        self.idle, self.lock = {}, threading.Lock()

    def take(self, key):
        now = time.time()
        with self.lock:
            lst = self.idle.get(key, [])
            while lst:
                conn, t = lst.pop()
                if now - t < self.IDLE:
                    return conn
                conn.close()
        return None

    def give(self, key, conn):
        with self.lock:
            lst = self.idle.setdefault(key, [])
            if len(lst) < self.PER_HOST:
                lst.append((conn, time.time()))
                return
        conn.close()


POOL = ConnPool()
PATH_SAFE = "/%:@!$&'()*+,;=~-._?[]"


# Сайты, где адрес потока постоянный, но отвечает (иначе 404) только с cookie сессии, которую сайт
# ставит при заходе на любую страницу канала. Хост: (начало пути потоков, страница для получения сессии).
SESSION_SITES = {"rostv.app": ("/chan/", "https://rostv.app/fx")}
SESSION_TTL = 15 * 60  # PHP-сессия по умолчанию живёт ~24 мин без обращений
SESSION_FAIL_TTL = 20  # страница сессии не ответила: пробуем снова не раньше чем через столько секунд
# rostv.app: одна сессия отдаёт ~34 разных канала, дальше 404 (повтор того же канала не считается) —
# на 404 берём новую сессию (upstream_open, проверка ссылок).
_SESS = {}
_SESS_LOCK = threading.Lock()


def site_session(url, stale=None):
    """Cookie сессии для потока такого сайта (или None, если адрес не из SESSION_SITES или сессии нет).
    stale — cookie, на которую сайт ответил 404: новая сессия берётся, только если она всё ещё текущая
    (иначе пачка одновременных 404 заводила бы по сессии на каждый запрос)."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    site = SESSION_SITES.get(host)
    if not site or not parts.path.startswith(site[0]):
        return None
    with _SESS_LOCK:
        c = _SESS.get(host)
        if c and (not stale or c[0] != stale) \
                and time.time() - c[1] < (SESSION_TTL if c[0] else SESSION_FAIL_TTL):
            return c[0] or None
        val = ""
        try:
            req = urllib.request.Request(site[1], headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=10, context=SSL_LAX) as r:
                r.read()
                val = "; ".join(h.split(";", 1)[0] for h in (r.headers.get_all("Set-Cookie") or []))
        except Exception:
            pass
        _SESS[host] = (val, time.time())
        return val or None


def upstream_open(url, headers, timeout=15, redirects=5):
    """GET с keep-alive и ручными редиректами. Коды 4xx/5xx отдаём как есть.
    Для сайтов из SESSION_SITES подставляет cookie сессии; на 404 берёт новую сессию и повторяет."""
    ck = site_session(url)
    if not ck:
        return _upstream_open(url, headers, timeout, redirects)
    up = _upstream_open(url, dict(headers, Cookie=ck), timeout, redirects)
    if up.status != 404:
        return up
    up.release()
    ck = site_session(url, stale=ck)
    return _upstream_open(url, dict(headers, Cookie=ck) if ck else headers, timeout, redirects)


def _upstream_open(url, headers, timeout=15, redirects=5):
    for _ in range(redirects + 1):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("bad url")
        key = (parts.scheme, parts.netloc)
        path = urllib.parse.quote((parts.path or "/") + ("?" + parts.query if parts.query else ""),
                                  safe=PATH_SAFE)
        resp = None
        for attempt in (0, 1):
            conn = POOL.take(key) if attempt == 0 else None
            reused = conn is not None
            if conn is None:
                if parts.scheme == "https":
                    conn = http.client.HTTPSConnection(parts.hostname, parts.port,
                                                       timeout=timeout, context=SSL_LAX)
                else:
                    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
            try:
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                break
            except (http.client.HTTPException, OSError):
                conn.close()
                if not reused:   # пул отдал уже закрытое источником соединение — пробуем свежее
                    raise
        up = UpResp(resp, conn, key, url)
        loc = resp.getheader("Location")
        if resp.status in (301, 302, 303, 307, 308) and loc:
            try:
                resp.read()
            except Exception:
                pass
            up.release()
            url = urllib.parse.urljoin(url, loc)
            continue
        return up
    raise OSError("too many redirects")


class WarmCache:
    """Предзагруженные ответы (манифесты и первый сегмент). Выдаются один раз:
    живой плейлист не должен «застаиваться», а сегмент плееру нужен однократно."""
    TTL, MAX_BYTES = 25, 48 * 1024 * 1024

    def __init__(self):
        self.d, self.size, self.lock = collections.OrderedDict(), 0, threading.Lock()

    def put(self, key, val):
        with self.lock:
            old = self.d.pop(key, None)
            if old:
                self.size -= len(old[2])
            self.d[key] = (time.time(), val[0], val[1])   # (время, content-type, тело)
            self.size += len(val[1])
            while self.size > self.MAX_BYTES or len(self.d) > 60:
                _, (_, _, b) = self.d.popitem(last=False)
                self.size -= len(b)

    def pop(self, key):
        with self.lock:
            v = self.d.pop(key, None)
            if v:
                self.size -= len(v[2])
        if v and time.time() - v[0] < self.TTL:
            return v[1], v[2]
        return None


class LiveSeq:
    """Держит живой плейлист на одной «нумерации» сегментов.
    Некоторые CDN (Rutube: *.rtbcdn.ru) отдают один и тот же адрес попеременно от двух
    упаковщиков с разной нумерацией (MEDIA-SEQUENCE 898 ↔ 6212) — окнами по несколько секунд.
    hls.js на таком скачке теряет позицию: дыры в буфере, остановки и откат видео назад.
    Плейлист из «чужой» нумерации подменяем прошлым, продлённым готовыми сегментами своей нумерации
    (extend: у Rutube их имена предсказуемы, а сами сегменты обоих упаковщиков доступны всегда;
    «чужие» окна бывают до 13 с — без продления буфер плеера пустеет). Если не вышло — переспрашиваем
    источник (RETRIES), потом отдаём прошлый как есть (hls.js перезапросит чуть позже).
    Если чужая нумерация держится дольше HOLD секунд — поток действительно перезапустился, принимаем её."""
    HOLD, FORGET = 20, 60
    RETRIES, RETRY_PAUSE = 2, 1.0
    BUDGET = 3.0   # секунд на всё это: hls.js ждёт плейлист не дольше 8 с

    def __init__(self):
        self.d, self.lock = {}, threading.Lock()

    def extend(self, key, other, ua, ref, adult=False, deadline=None):
        """Прошлый плейлист своей нумерации, продлённый сегментами, которые уже готовы (судя по `other` —
        свежему плейлисту чужой нумерации). Новое тело (и оно запоминается) или None."""
        with self.lock:
            prev = self.d.get(key)
        if not prev or not prev.get("base"):
            return None
        headers = {"User-Agent": clean_ua(ua), "Accept": "*/*", "Range": "bytes=0-0"}
        if ref:
            headers["Referer"] = ref

        def exists(url):
            if deadline and time.time() > deadline:
                return False
            try:
                up = upstream_open(url, headers, timeout=max(0.5, min(3.0, deadline - time.time())) if deadline else 3.0)
                try:
                    up.read(4096)
                    return up.status in (200, 206)
                finally:
                    up.release()
            except Exception:
                return False

        text = extend_playlist(prev["text"], prev["base"], other, exists)
        if not text:
            return None
        body = rewrite_playlist(text, prev["base"], ua, ref, adult).encode("utf-8")
        with self.lock:
            if self.d.get(key) is prev:
                self.d[key] = {"t": time.time(), "info": self.parse(text), "body": body,
                               "text": text, "base": prev["base"]}
        return body

    @staticmethod
    def parse(text):
        if "#EXT-X-ENDLIST" in text or "#EXT-X-STREAM-INF" in text:
            return None   # VOD и мастер-плейлист не проверяем
        m = re.search(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", text)
        n = sum(1 for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#"))
        t = re.search(r"#EXT-X-TARGETDURATION:\s*(\d+)", text)
        return (int(m.group(1)) if m else 0), n, max(1, int(t.group(1)) if t else 6)

    def check(self, key, text, body, base=None):
        """(True, None) — плейлист годится (и запомнен); иначе (False, прошлое тело) для подмены.
        base — адрес исходного плейлиста (нужен extend; у предзагруженного из WARM его нет)."""
        info = self.parse(text)
        if not info:
            return True, None
        msn, n, td = info
        now = time.time()
        with self.lock:
            prev = self.d.get(key)
            if prev and now - prev["t"] < self.FORGET:
                pmsn, pn, ptd = prev["info"]
                # ожидаемое: номер не уменьшается и растёт не быстрее, чем идёт время (+ запас)
                ahead = pmsn + max(pn, 3) + int((now - prev["t"]) / ptd) + 3
                if not (pmsn - 1 <= msn <= ahead):
                    bad = prev.setdefault("bad_since", now)
                    if now - bad < self.HOLD:
                        return False, prev["body"]
            if len(self.d) > 200:
                for k in [k for k, v in self.d.items() if now - v["t"] > self.FORGET]:
                    del self.d[k]
            self.d[key] = {"t": now, "info": info, "body": body, "text": text, "base": base}
        return True, None


SEG_TS_RE = re.compile(r"^(.*seg_)(\d{8}_\d{6})-(\d+)(\.ts(?:\?.*)?)$")  # Rutube: 360p/seg_20261123_122311-1269.ts
PLAIN_TAGS = ("#EXTM3U", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION", "#EXT-X-MEDIA-SEQUENCE", "#EXTINF")


def _seg_info(line):
    """(префикс, время, номер, хвост) из имени сегмента Rutube или None."""
    m = SEG_TS_RE.match(line)
    if not m:
        return None
    try:
        return m.group(1), datetime.datetime.strptime(m.group(2), "%Y%m%d_%H%M%S"), int(m.group(3)), m.group(4)
    except ValueError:
        return None


def extend_playlist(text, base, other, exists, most=3):
    """Продолжение живого плейлиста без него самого: следующие сегменты той же нумерации угадываются по
    имени (время начала + длительность, номер + 1) и берутся, только если уже закончены (судя по последнему
    сегменту плейлиста другой нумерации `other` — его время идёт по тем же часам) и есть у источника (exists).
    Только для простых плейлистов (без ключей, разрывов, byterange). -> текст или None."""
    def simple(t):
        lines = [l.strip() for l in t.splitlines() if l.strip()]
        if not lines or any(l.startswith("#") and not l.startswith(PLAIN_TAGS) for l in lines):
            return None
        segs = [i for i, l in enumerate(lines) if not l.startswith("#")]
        if not segs or segs[0] == 0 or any(not lines[i - 1].startswith("#EXTINF") for i in segs) \
                or len(lines) - (segs[0] - 1) != 2 * len(segs):
            return None
        return lines[:segs[0] - 1], [(lines[i - 1], lines[i]) for i in segs]

    mine, theirs = simple(text), simple(other)
    if not mine or not theirs:
        return None
    head, pairs = mine
    last, edge = _seg_info(pairs[-1][1]), _seg_info(theirs[1][-1][1])
    msn = re.search(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", text)
    dm, de = re.match(r"#EXTINF:\s*([\d.]+)", pairs[-1][0]), re.match(r"#EXTINF:\s*([\d.]+)", theirs[1][-1][0])
    if not (last and edge and msn and dm and de):
        return None
    dur = float(dm.group(1))
    step = max(1, round(dur))
    done_by = edge[1] + datetime.timedelta(seconds=float(de.group(1)))  # конец самого свежего готового сегмента
    prefix, t, n, tail = last
    added = []
    for _ in range(most):
        # обычно шаг = длительности (±1 с), но бывают сбои времени у упаковщика (то же время, +10 с) — ищем шире
        for dt in [step, step + 1, step - 1] + [d for d in range(0, 2 * step + 3) if abs(d - step) > 1]:
            nt = t + datetime.timedelta(seconds=dt)
            if nt + datetime.timedelta(seconds=dur) > done_by:
                continue
            uri = "%s%s-%d%s" % (prefix, nt.strftime("%Y%m%d_%H%M%S"), n + 1, tail)
            if exists(urllib.parse.urljoin(base, uri)):
                added.append((pairs[-1][0], uri))
                t, n = nt, n + 1
                break
        else:
            break
    if not added:
        return None
    pairs = (pairs + added)[len(added):]
    new_msn = int(msn.group(1)) + len(added)
    head = [re.sub(r"(#EXT-X-MEDIA-SEQUENCE:\s*)\d+", lambda m: m.group(1) + str(new_msn), l) for l in head]
    return "\n".join(head + [x for p in pairs for x in p]) + "\n"


WARM = WarmCache()
LIVE = LiveSeq()
WARM_SLOTS = threading.Semaphore(3)
WARMING = set()


def read_all(url, ua, ref, limit=8 * 1024 * 1024):
    headers = {"User-Agent": clean_ua(ua), "Accept": "*/*", "Accept-Encoding": "identity"}
    if ref:
        headers["Referer"] = ref
    up = upstream_open(url, headers, timeout=10)
    try:
        if up.status != 200:
            return None
        data = up.read(limit + 1)
        return (up.headers.get("Content-Type", "application/octet-stream"), data, up.url) \
            if len(data) <= limit else None
    finally:
        up.release()


def reread_playlist(url, ua, ref):
    """Тот же плейлист ещё раз (для LiveSeq): (текст, итоговый адрес) или None."""
    try:
        res = read_all(url, ua, ref, limit=5 * 1024 * 1024)
    except Exception:
        return None
    if not res:
        return None
    data = res[1]
    if data[:2] == GZIP_MAGIC:
        data = gunzip_partial(data)
    if not data.lstrip().startswith(b"#EXTM3U"):
        return None
    return data.decode("utf-8", "replace"), res[2]


def next_in_playlist(text, base):
    """Что плеер запросит следующим: самый лёгкий уровень (startLevel 0)
    или сегмент, с которого он начнёт (у лайва — третий с конца)."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if any(l.startswith("#EXT-X-STREAM-INF") for l in lines):
        best, bw = None, None
        for i, l in enumerate(lines):
            if l.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                m = re.search(r"BANDWIDTH=(\d+)", l)
                b = int(m.group(1)) if m else 0
                if bw is None or b < bw:
                    bw, best = b, lines[i + 1]
        return [urllib.parse.urljoin(base, best)] if best and not best.startswith("#") else None
    if any(l.startswith("#EXT-X-BYTERANGE") for l in lines):
        return None
    segs = [l for l in lines if not l.startswith("#")]
    if not segs:
        return None
    # Лайв: hls.js (проверено замером) берёт предпоследний или третий с конца сегмент, у VOD — первый.
    ids = [0] if "#EXT-X-ENDLIST" in text else sorted({max(0, len(segs) - 2), max(0, len(segs) - 3)})
    return [urllib.parse.urljoin(base, segs[i]) for i in ids]


def warm(url, ua, ref, adult=False):
    """Тянет вперёд цепочку манифест → уровень → сегмент и кладёт в WARM."""
    key0 = (url, ua or "", ref or "")
    if key0 in WARMING:
        return
    if not WARM_SLOTS.acquire(blocking=False):
        return
    WARMING.add(key0)
    try:
        urls = [viewcams.resolve(url)]
        for _ in range(3):
            nxt = []
            for url in urls:
                if not url.startswith(("http://", "https://")):
                    continue
                res = read_all(url, ua, ref)
                if not res:
                    continue
                ctype, data, final = res
                if data.lstrip().startswith(b"#EXTM3U") or "mpegurl" in ctype.lower():
                    text = data.decode("utf-8", "replace")
                    WARM.put((url, ua or "", ref or ""),
                             ("application/vnd.apple.mpegurl", rewrite_playlist(text, final, ua, ref, adult).encode("utf-8")))
                    nxt += next_in_playlist(text, final) or []
                else:
                    WARM.put((url, ua or "", ref or ""), (ctype, data))
            urls = nxt
            if not urls:
                return
    except Exception:
        pass
    finally:
        WARMING.discard(key0)
        WARM_SLOTS.release()


def proxify(url, ua, ref, adult=False):
    q = {"u": url}
    if ua:
        q["ua"] = ua
    if ref:
        q["r"] = ref
    if adult:  # сегменты и вложенные плейлисты канала 18+ тоже требуют входа
        q["a"] = "1"
    return "/p?" + urllib.parse.urlencode(q)


def rewrite_playlist(text, base, ua, ref, adult=False):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
        elif s.startswith("#"):
            if 'URI="' in s:
                s = URI_ATTR_RE.sub(
                    lambda m: 'URI="%s"' % proxify(
                        urllib.parse.urljoin(base, m.group(1)), ua, ref, adult), s)
            out.append(s)
        else:
            out.append(proxify(urllib.parse.urljoin(base, s), ua, ref, adult))
    return "\n".join(out) + "\n"


# Что источник прислал как видео, звук или картинку — отдаём с его типом, остальное (text/html, xml, text/plain,
# пустой или странный тип) — как безымянные данные: плеер смотрит на содержимое, а браузер такое не исполнит.
MEDIA_CTYPE_RE = re.compile(r"^\s*(?:(?:video|audio|image)/[\w.+-]+|multipart/x-mixed-replace|application/"
                            r"(?:vnd\.apple\.mpegurl|x-mpegurl|mp4|octet-stream))\s*(?:;[^\r\n]*)?$", re.I)
# SVG нужен логотипам как image/svg+xml; открытый отдельной страницей он (и что угодно из /p) остаётся без скриптов
PROXY_HEADERS = {"Content-Security-Policy": "sandbox"}


def safe_ctype(ctype):
    return ctype if MEDIA_CTYPE_RE.match(ctype or "") else "application/octet-stream"


# ---------------------------------------------------------------- сервер

VENDOR = os.path.join(ROOT, "vendor")  # плееры лежат в поставке; скачивание — запасной путь
PLAYERS = {"/hls.min.js": ("hls.min.js", HLS_JS_URL), "/mpegts.min.js": ("mpegts.js", MPEGTS_JS_URL)}


def player_js(name, url):
    try:
        with open(os.path.join(VENDOR, name), "rb") as f:
            data = f.read()
        if data:
            return data
    except OSError:
        pass
    return cached(name, url, max_age=3650 * DAY)


STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/logo.png": ("logo.png", "image/png"),
    "/favicon.png": ("favicon.png", "image/png"),
    "/favicon.ico": ("app.ico", "image/x-icon"),
}


class Handler(BaseHTTPRequestHandler):
    server_version = ports.MARK

    def log_message(self, fmt, *args):  # не засоряем консоль запросами
        pass

    def send_bytes(self, code, data, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_json(self, obj, code=200):
        self.send_bytes(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8")

    def do_HEAD(self):
        self.do_GET()

    def cookie_val(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def token(self):
        return self.cookie_val("okno_s")

    def session_user(self):
        return ACCOUNTS.user(self.token())

    def host_ok(self):
        """Обратились по адресу программы, а не по чужому имени, которое указывает на 127.0.0.1 (DNS rebinding)."""
        try:
            return urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname in ("127.0.0.1", "localhost")
        except ValueError:
            return False

    def foreign_site(self):
        """Запрос послала чужая страница. Своя — тот же адрес и порт; набранный вручную адрес тоже разрешён."""
        if self.headers.get("Sec-Fetch-Site", "same-origin").strip().lower() not in ("same-origin", "none"):
            return True
        src = self.headers.get("Origin")
        if src is None and "Sec-Fetch-Site" not in self.headers:  # старый браузер
            src = self.headers.get("Referer")
        return bool(src) and urllib.parse.urlsplit(src).netloc.lower() != self.headers.get("Host", "").strip().lower()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            # защита от чужих сайтов: только с этой же страницы и только JSON
            host = self.headers.get("Host", "").split(":")[0]
            origin = self.headers.get("Origin", "")
            if host not in ("127.0.0.1", "localhost") or (origin and urllib.parse.urlparse(origin).hostname != host) \
                    or "application/json" not in self.headers.get("Content-Type", ""):
                return self.send_json({"error": "запрос отклонён"}, 403)
            if path.startswith("/api/lists/"):
                return self.lists_post(path)
            if path == "/api/prefs":
                return self.prefs_post()
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(min(n, 2048)) or b"{}")
            cookie = "okno_s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
            if path in ("/api/register", "/api/login", "/api/reset"):
                if path == "/api/register" and data.get("age") is not True:
                    return self.send_json({"error": "Нужно подтвердить, что вам есть 18 лет"}, 400)
                if path == "/api/reset":
                    res, err = ACCOUNTS.reset(str(data.get("name", "")), str(data.get("code", "")), str(data.get("password", "")))
                else:
                    fn = ACCOUNTS.register if path == "/api/register" else ACCOUNTS.login
                    res, err = fn(str(data.get("name", "")), str(data.get("password", "")))
                if not res:
                    return self.send_json({"error": err}, 400)
                out = {"user": res[0]}
                if res[2]:
                    out["code"] = res[2]  # код восстановления: показывается один раз
                body = json.dumps(out, ensure_ascii=False).encode("utf-8")
                return self.send_bytes(200, body, "application/json; charset=utf-8", {"Set-Cookie": cookie % res[1]})
            if path == "/api/update/apply":
                # скачать релиз, заменить файлы, перезапуститься — в фоне; ход страница берёт из /api/update
                return self.send_json({"ok": True, "run": updater.RUN, "already": not updater.start(restart_program)})
            if path == "/api/update/check":
                return self.update_check()
            if path == "/api/logout":
                ACCOUNTS.logout(self.token())
                return self.send_bytes(200, b'{"user":null}', "application/json; charset=utf-8",
                                       {"Set-Cookie": "okno_s=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})
            return self.send_json({"error": "нет такого запроса"}, 404)
        except Exception:
            return self.send_json({"error": "некорректный запрос"}, 400)

    def update_check(self):
        """Нажали на номер версии: спросить GitHub сейчас. Проверки do_POST уже пройдены."""
        if self.foreign_site():
            return self.send_json({"error": "запрос отклонён"}, 403)
        try:
            return self.send_json(updater.check_now())
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return None  # страница закрылась, не дождавшись ответа

    def read_body(self, limit):
        """Тело запроса или None, если оно пустое или больше limit."""
        n = int(self.headers.get("Content-Length") or 0)
        if 0 < n <= limit:
            return self.rfile.read(n)
        left = min(n, 3 * mylists.MAX_BODY)  # дочитываем впустую, иначе браузер увидит обрыв, а не ответ
        while left > 0 and (chunk := self.rfile.read(min(left, 1 << 20))):
            left -= len(chunk)
        return None

    def prefs_post(self):
        """Сверка избранного и настроек страницы с cache/prefs.json. Проверки do_POST уже пройдены."""
        if self.foreign_site():
            return self.send_json({"error": "запрос отклонён"}, 403)
        body = self.read_body(prefs.MAX_BODY)
        if body is None:
            return self.send_json({"error": "слишком большой запрос"}, 413)
        data = json.loads(body)
        try:
            return self.send_json(PREFS.sync(data, bool(self.session_user()), is_adult_url, is_plain_url))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return None  # страница закрылась, не дождавшись ответа; изменения уже записаны
        except OSError as e:
            log("избранное:", e)
            return self.send_json({"error": "Не удалось сохранить избранное на диск."}, 500)

    def lists_post(self, path):
        """Окно «Мои списки»: добавить (ссылка или файл в base64) и удалить. Проверки do_POST уже пройдены."""
        if self.foreign_site():
            return self.send_json({"error": "запрос отклонён"}, 403)
        body = self.read_body(mylists.MAX_BODY if path == "/api/lists/add" else 2048)
        if body is None:
            return self.send_json({"error": str(mylists.too_big())}, 413)
        data = json.loads(body)
        out = {"ok": True}
        try:
            if path == "/api/lists/add":
                raw = data.get("data")
                rec = MYLISTS.add(str(data.get("name") or ""), str(data.get("url") or ""),
                                  None if raw is None else str(raw), data.get("adult") is True)
                out["id"] = rec["id"]
                log(f"добавлен свой список, каналов: {rec['n']}")
            elif path == "/api/lists/delete":
                MYLISTS.delete(str(data.get("id") or ""))
            else:
                return self.send_json({"error": "нет такого запроса"}, 404)
        except mylists.ListError as e:
            return self.send_json({"error": str(e)}, 400)
        except OSError as e:
            log("свои списки:", e)
            return self.send_json({"error": "Не удалось сохранить список на диск."}, 500)
        CATALOG.lists_changed()
        out["lists"] = lists_info(self.session_user())
        return self.send_json(out)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, q = parsed.path, dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        try:
            if not self.host_ok() or (path in ("/p", "/warm") and self.foreign_site()):
                return self.send_bytes(403, b"forbidden", "text/plain")
            if path == "/" and self.headers.get("User-Agent"):  # браузер, а не ports._get
                PAGE_CAME.set()
            if path in STATIC:
                name, ctype = STATIC[path]
                with open(os.path.join(ROOT, name), "rb") as f:
                    return self.send_bytes(200, f.read(), ctype)
            if path in ("/help", "/help.html"):
                with open(os.path.join(ROOT, "help.html"), "rb") as f:
                    body = f.read().replace(b"{{VERSION}}", updater.current().encode("ascii"))
                return self.send_bytes(200, body, "text/html; charset=utf-8")
            if path in PLAYERS:
                try:
                    data = player_js(*PLAYERS[path])
                except Exception:  # файла нет ни в поставке, ни в кэше, и нет сети: ответить, а не рвать соединение
                    return self.send_bytes(503, b"// no network", "application/javascript")
                return self.send_bytes(200, data, "application/javascript")
            if path == "/api/catalog":
                CATALOG.ready.wait(180)
                snap = CATALOG.snap
                if not snap or not snap.items:
                    return self.send_json({"error": CATALOG.error or "каталог ещё собирается"}, 503)
                body = snap.body_gz if self.session_user() else snap.body_gz_pub
                if "gzip" in self.headers.get("Accept-Encoding", ""):
                    return self.send_bytes(200, body, "application/json; charset=utf-8",
                                           {"Content-Encoding": "gzip"})
                return self.send_bytes(200, gzip.decompress(body),
                                       "application/json; charset=utf-8")
            if path == "/api/me":
                user = self.session_user()
                # продлеваем cookie: вход «запоминается» на год с последнего захода
                extra = {"Set-Cookie": "okno_s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000" % self.token()} if user else None
                return self.send_bytes(200, json.dumps({"user": user}, ensure_ascii=False).encode("utf-8"),
                                       "application/json; charset=utf-8", extra)
            if path == "/api/lists":
                if self.foreign_site():
                    return self.send_bytes(403, b"forbidden", "text/plain")
                return self.send_json({"lists": lists_info(self.session_user()), "max": mylists.MAX_BYTES})
            if path == "/api/update":
                return self.send_json(updater.status())
            if path == "/api/health":
                return self.health(q)
            if path in ("/p", "/warm"):
                # ссылки каналов 18+ (и всё, что от них отдано с a=1) — только после входа
                adult = q.get("u") in ADULT_URLS or q.get("a") == "1"
                if adult and not self.session_user():
                    return self.send_bytes(403, b"login required", "text/plain")
                if path == "/p":
                    return self.proxy(q, adult)
                if q.get("u"):  # «подогрев» канала, который скоро включат
                    threading.Thread(target=warm, args=(q["u"], q.get("ua"), q.get("r"), adult),
                                     daemon=True).start()
                return self.send_bytes(204, b"", "text/plain")
            self.send_bytes(404, b"not found", "text/plain")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def health(self, q):
        """v — версия каталога на странице: id в ответе верны только для неё, у устаревшей страницы — {"stale"}.
        h — метка последней проверки, которую страница уже видела; c и f — страна и id избранного (их проверяем первыми)."""
        snap = CATALOG.snap
        items, ver = (snap.items, snap.ver) if snap else ([], "")
        v = q.get("v")
        if v and v != ver:
            return self.send_json({"stale": True, "v": ver})
        if v and "f" in q and not self.foreign_site():
            fav = [int(x) for x in q.get("f", "").split(",")[:500] if x.isdigit()]
            HEALTH.set_focus([items[i]["u"] for i in fav if i < len(items)], q.get("c", "")[:8])
        stamp, running = HEALTH.stamp, HEALTH.running
        if v and not running and q.get("h") == str(stamp):
            return self.send_json({"same": True, "v": ver, "h": stamp, "running": False})
        out = HEALTH.summary(items, bool(self.session_user()))
        out.update(v=ver, h=stamp)
        return self.send_json(out)

    def proxy(self, q, adult=False):
        url, ua, ref = q.get("u", ""), q.get("ua"), q.get("r")
        try:
            url = viewcams.resolve(url)
        except Exception:
            return self.send_bytes(502, b"cannot resolve", "text/plain")
        if not url.startswith(("http://", "https://")):
            return self.send_bytes(400, b"bad url", "text/plain")
        VIEWERS.touch(q["u"])
        VIEWERS.touch(url)
        rng = self.headers.get("Range")
        key = (url, ua or "", ref or "")
        if not rng:  # предзагруженный ответ (см. warm) — отдаём без обращения к источнику
            hit = WARM.pop(key)
            # плейлист из «чужой» нумерации (см. LiveSeq) не отдаём, а идём к источнику — ниже с повтором
            if hit and ("mpegurl" not in hit[0] or LIVE.check(key, hit[1].decode("utf-8", "replace"), hit[1])[0]):
                return self.send_bytes(200, hit[1], safe_ctype(hit[0]), PROXY_HEADERS)
        headers = {"User-Agent": clean_ua(ua), "Accept": "*/*", "Accept-Encoding": "identity"}
        if ref:
            headers["Referer"] = ref
        if rng:
            headers["Range"] = rng
        try:
            resp = upstream_open(url, headers)
        except Exception:
            return self.send_bytes(502, b"upstream unreachable", "text/plain")
        if resp.status >= 400:
            resp.release()
            return self.send_bytes(resp.status, b"upstream error", "text/plain")

        try:
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            first = resp.read(8192)
            if first[:2] == GZIP_MAGIC and ("mpegurl" in ctype.lower() or "text" in ctype.lower()):
                # некоторые источники (mcquack.net) отдают плейлист в gzip, даже когда просят identity
                first = gunzip_partial(first + resp.read(5 * 1024 * 1024))
            looks_playlist = (first.lstrip().startswith(b"#EXTM3U")
                              or "mpegurl" in ctype.lower())
            if looks_playlist:
                rest = resp.read(5 * 1024 * 1024)
                text = (first + rest).decode("utf-8", "replace")
                body = rewrite_playlist(text, resp.url, ua, ref, adult).encode("utf-8")
                good, old = LIVE.check(key, text, body, resp.url)
                deadline = time.time() + LIVE.BUDGET
                for attempt in range(LIVE.RETRIES + 1):
                    if good:
                        break
                    # «чужая» нумерация: продлеваем свою готовыми сегментами, не вышло — переспрашиваем источник
                    ext = LIVE.extend(key, text, ua, ref, adult, deadline)
                    if ext:
                        body, good = ext, True
                        break
                    if attempt == LIVE.RETRIES or time.time() + LIVE.RETRY_PAUSE > deadline:
                        break
                    time.sleep(LIVE.RETRY_PAUSE)
                    again = reread_playlist(url, ua, ref)
                    if not again:
                        break
                    text, final = again
                    body = rewrite_playlist(text, final, ua, ref, adult).encode("utf-8")
                    good, old = LIVE.check(key, text, body, final)
                return self.send_bytes(200, body if good else old, "application/vnd.apple.mpegurl", PROXY_HEADERS)

            self.send_response(resp.status)
            self.send_header("Content-Type", safe_ctype(ctype))
            for k, v in PROXY_HEADERS.items():
                self.send_header(k, v)
            for h in ("Content-Length", "Content-Range", "Accept-Ranges"):
                if resp.headers.get(h):
                    self.send_header(h, resp.headers[h])
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            self.wfile.write(first)
            while True:  # MJPEG-камеры шлют бесконечный поток
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (http.client.HTTPException, OSError) as e:
            if isinstance(e, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                raise
        finally:
            resp.release()


RESTART = {"fn": None}  # launcher.py ставит сюда свой перезапуск (с закрытием значка в трее)


PAGE_CAME = threading.Event()  # после запуска браузер уже загружал страницу
PAGE_WAIT = 10  # открытая страница стучится раз в 1–3 с, в фоновой вкладке чуть реже


def page_came():
    """После обновления: вернулась ли открытая страница сама. Нет — вкладку закрыли, её надо открыть."""
    return PAGE_CAME.wait(PAGE_WAIT)


def restart_program():
    """Перезапуск после обновления: помощник дожидается нашего выхода и запускает программу заново."""
    time.sleep(0.7)
    fn = RESTART["fn"]
    if fn:
        return fn()
    if sys.platform == "win32":  # запуск из консоли: python server.py
        # путь в кавычках: Start-Process отдаёт ArgumentList строкой, а в пути к программе бывают пробелы
        args = '"%s"' % os.path.join(ROOT, "server.py") + (" --no-browser" if "--no-browser" in sys.argv else "")
        updater.spawn_relaunch(sys.executable, args, hidden=False, port=PORT)
        os._exit(0)
    os.environ[ports.RESUME] = str(PORT)
    os.execv(sys.executable, [sys.executable] + sys.argv)


def make_server(sock):
    """Сервер на уже занятом сокете (ports.claim). Отсюда же программа узнаёт свой настоящий порт."""
    global PORT
    srv = ThreadingHTTPServer(sock.getsockname(), Handler, bind_and_activate=False)
    srv.socket.close()
    srv.socket = sock
    srv.server_name, srv.server_port = srv.server_address = sock.getsockname()
    srv.daemon_threads = True
    PORT = srv.server_port
    updater.note_start()
    return srv


def main():
    browser = "--no-browser" not in sys.argv
    got = ports.claim(log, updater.restarting())
    if not got.sock:
        if not got.port:
            sys.exit("Окно в мир уже запущено из этой папки, но не отвечает. Закройте его и запустите снова.")
        log("Окно в мир уже работает:", ports.url(got.port))
        if browser:
            webbrowser.open(ports.url(got.port))
        return
    srv = make_server(got.sock)
    threading.Thread(target=startup, daemon=True).start()
    url = ports.url(PORT)
    log("Окно в мир работает:", url, "(закрыть — Ctrl+C)")
    # после обновления страница сама ждёт на прежнем порту (если его не успели занять)
    waiting = updater.restart_flag_fresh() and got.port == got.asked
    if browser:
        threading.Timer(1.0, lambda: waiting and page_came() or webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
