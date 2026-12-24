"""Свои списки каналов (M3U), добавленные через окно «Мои списки».

Хранятся в cache/mylists: lists.json (название, ссылка, пометка 18+) и по файлу <id>.m3u на список. Папку cache
не трогает ни одно самообновление, начиная с самых первых версий. Файл extra_sources.json, который заполняют
вручную, здесь только читается (sources.load_extra) и никогда не переписывается.

Каналы своих списков не сливаются с общим каталогом по названию: у каждого своя строка и своя ссылка. Сливается
только точно такая же ссылка: канал общего каталога получает пометку `my`. Поэтому добавление и удаление списка
общий каталог не меняет.
"""
import base64
import binascii
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

import sources

ROOT = os.path.dirname(os.path.abspath(__file__))
MAX_BYTES = 20 * 1024 * 1024     # размер одного списка
MAX_BODY = MAX_BYTES * 4 // 3 + 64 * 1024  # тело запроса с файлом: base64 плюс название
MAX_CHANNELS = 30_000            # каналов в одном списке
MAX_TOTAL = 60_000               # во всех своих списках вместе
MAX_LISTS = 50
MAX_LINE = 8000
REFRESH = 24 * 3600              # списки по ссылке перечитываются раз в сутки, вместе с каталогом
RETRY = 3600
FETCH_TIME = 40                  # на скачивание одного списка всего, секунд
REFRESH_WAIT = 25                # сколько сборка каталога ждёт свои списки; не успели — берётся прежняя копия
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
SSL_CTX = ssl.create_default_context()

ID_RE = re.compile(r"^[0-9a-f]{12}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
STREAM_RE = re.compile(r"^#EXT-X-(TARGETDURATION|STREAM-INF|MEDIA-SEQUENCE)", re.M)  # плейлист одного канала
ADULT_NAME = re.compile(r"18\s*\+|\+\s*18|\bxxx\b|эроти|порно|\bporn", re.I)
TS_RE = re.compile(r"\.ts$", re.I)
GROUP_TOPIC = {"sport": "sports", "movie": "movies", "kid": "kids", "documentaries": "documentary"}
GROUP_TOPICS = {"news", "sports", "movies", "series", "music", "kids", "entertainment", "documentary", "comedy", "education",
                "culture", "animation", "lifestyle", "classic", "outdoor", "shop", "business", "family", "travel", "cooking",
                "public", "auto", "science", "weather", "relax", "religious", "general"}


class ListError(Exception):
    """Ошибка с понятным пользователю текстом."""


def too_big():
    return ListError(f"Список слишком большой: можно до {MAX_BYTES // 1024 // 1024} МБ.")


# ------------------------------------------------------------ чтение списка

def decode(data):
    """Текст списка: UTF-8, UTF-16 или Windows-1251, в том числе сжатый gzip."""
    if data[:2] == b"\x1f\x8b":
        try:
            data = zlib.decompressobj(31).decompress(data, MAX_BYTES + 1)
        except zlib.error:
            raise ListError("Файл повреждён: не удалось распаковать.")
        if len(data) > MAX_BYTES:
            raise too_big()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    text = data.decode("utf-8-sig", "replace")
    bad = text.count("\ufffd")
    # пара битых символов — всё ещё UTF-8; если битых много (русский текст — почти весь), это Windows-1251
    if bad and bad * 3 > sum(1 for ch in text if ch > "\x7f"):
        text = data.decode("cp1251", "replace")
    return text


def parse(data):
    """Байты списка → (текст для хранения, записи sources.parse_m3u). ListError, если это не список каналов."""
    if len(data) > MAX_BYTES:
        raise too_big()
    text = decode(data)
    if not text.strip():
        raise ListError("Файл пустой.")
    if STREAM_RE.search(text):
        raise ListError("Это поток одного канала, а не список каналов.")
    if "#EXTINF" not in text:
        if text.lstrip().startswith("#EXTM3U"):
            raise ListError("Список пустой: в нём нет ни одного канала.")
        if text.lstrip().startswith("<"):
            raise ListError("Это страница сайта, а не плейлист. Нужна прямая ссылка на сам файл .m3u или .m3u8.")
        raise ListError("Это не плейлист M3U.")
    text = "\n".join(line for line in text.splitlines() if len(line) <= MAX_LINE)
    raws = sources.parse_m3u(text)
    if not raws:
        raise ListError("В списке нет каналов, которые можно показать: нужны ссылки http:// или https:// (не YouTube и не DASH).")
    if len(raws) > MAX_CHANNELS:
        raise ListError(f"Список слишком большой: каналов {len(raws)}, можно до {MAX_CHANNELS}.")
    return text, raws


def clean_url(url):
    url = (url or "").strip()
    try:
        p = urllib.parse.urlsplit(url)
        ok = p.scheme.lower() in ("http", "https") and p.hostname and len(url) <= 2000 and not CTRL_RE.search(url)
        host = p.hostname.encode("idna").decode() if ok else ""
        port = f":{p.port}" if ok and p.port else ""
    except (ValueError, UnicodeError):
        ok = False
    if not ok:
        raise ListError("Ссылка должна начинаться с http:// или https://")
    safe = "/%:@!$&'()*+,;=~-._?[]"
    return urllib.parse.urlunsplit((p.scheme.lower(), host + port, urllib.parse.quote(p.path, safe=safe),
                                    urllib.parse.quote(p.query, safe=safe), ""))


def download(url):
    """Байты списка по ссылке; размер и общее время ограничены."""
    end = time.time() + FETCH_TIME
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"})
        with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as r:
            data = bytearray()
            while True:
                chunk = r.read1(256 * 1024)
                if not chunk:
                    return bytes(data)
                data += chunk
                if len(data) > MAX_BYTES:
                    raise too_big()
                if STREAM_LIKE.match(data):
                    raise ListError("Это поток одного канала, а не список каналов.")
                if time.time() > end:
                    raise ListError("Сайт отдаёт список слишком медленно. Скачайте файл и добавьте его с компьютера.")
    except ListError:
        raise
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ListError(f"Сайт не разрешает открыть этот список (ошибка {e.code}).")
        if e.code in (404, 410):
            raise ListError(f"По этой ссылке списка нет (ошибка {e.code}).")
        raise ListError(f"Сайт ответил ошибкой {e.code}. Попробуйте позже.")
    except Exception as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise ListError("У сайта неверный или просроченный сертификат. Скачайте файл и добавьте его с компьютера.")
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise ListError("Сайт не ответил. Проверьте ссылку или попробуйте позже.")
        raise ListError("Не удалось открыть ссылку. Проверьте адрес и интернет.")


STREAM_LIKE = re.compile(rb"\x47.{187}\x47.{187}\x47", re.S)  # бесконечный MPEG-TS вместо текста


# ------------------------------------------------------------- каналы списка

def make_items(rec, raws, ctx, own_port=0):
    """Записи своего списка → каналы каталога (own — есть только в своих списках, my — в каких именно)."""
    names, codes = ctx["name_to_code"], ctx["code_to_name"]
    self_re = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\]):%d/" % own_port, re.I)
    out = []
    for r in raws:
        if self_re.match(r["u"]):  # ссылка на саму программу
            continue
        r = dict(r, n=CTRL_RE.sub(" ", r["n"]).strip()[:200] or "Без названия", grp=CTRL_RE.sub(" ", r["grp"]).strip()[:100])
        grp = r["grp"]
        c = next((c for c in (sources.GROUP_ALIAS.get(r["tc"], r["tc"]), sources.flag_country(grp), sources.id_country(r["id"]),
                              names.get(grp, "")) if c in codes), "")
        it = sources.make_tv(r, rec["name"], c, codes)
        it.update(my=[rec["id"]], own=1)
        if grp:
            it["g"] = grp
        if TS_RE.search(urllib.parse.urlsplit(r["u"]).path):
            it["x"] = "ts"  # сырой MPEG-TS: сразу нужным плеером, не дожидаясь проверки ссылок
        if (rec.get("adult") or r.get("nsfw") or sources.RU_ADULT_GRP.search(grp) or ADULT_NAME.search(it["n"])
                or sources.id_base(r["id"]) in ctx["adult_ids"] or sources.url_key(r["u"]) in ctx["adult_urls"]
                or sources.name_key(it["n"]) in ctx["adult_names"]):
            it["ad"], it["t"] = 1, ["adult"]
        else:
            g = grp.lower()
            t = GROUP_TOPIC.get(g, g)
            t = t if t in GROUP_TOPICS else next((t for t, rx in sources.RU_GROUP_TOPIC if rx.search(grp)), "") \
                or next((t for t, rx in sources.NAME_TOPICS if rx.search(it["n"])), "")
            if t:
                it["t"] = [t]
        out.append(it)
    return out


def adult_marks(base):
    """По каким ссылкам и названиям общего каталога узнаём каналы 18+ в своих списках."""
    urls, closed, plain = set(), set(), set()
    for it in base:
        if it.get("ad"):
            urls.update(sources.url_key(v["u"]) for v in [it] + list(it.get("alt", ())))
        if it["k"] == "tv":
            (closed if it.get("ad") else plain).add(sources.name_key(it["n"]))
    return {"adult_urls": urls, "adult_names": closed - plain - {""}}


def join(base, own, was_adult=frozenset()):
    """Общий каталог + каналы своих списков. base не меняется, номера его каналов прежние, свои идут следом.
    Канал, который в общем каталоге открыт, пометка 18+ из своего списка не прячет. was_adult — {(id списка, ссылка)},
    закрытые в прошлой версии каталога: они остаются закрытыми, даже если пометка потерялась."""
    out, where = list(base), {}
    for i, it in enumerate(base):
        where[it["u"]] = i
    for i, it in enumerate(base):
        for a in it.get("alt", ()):
            where.setdefault(a["u"], i)
    for it in own:
        lid = it["my"][0]
        if (lid, it["u"]) in was_adult:
            it["ad"], it["t"] = 1, ["adult"]
        i = where.get(it["u"])
        if i is None:
            it["id"] = where[it["u"]] = len(out)
            out.append(it)
            continue
        have = out[i]
        if it.get("ad") and not have.get("ad"):
            if not have.get("own"):
                continue
            have["ad"], have["t"] = 1, ["adult"]
        if lid not in have.get("my", ()):
            out[i] = dict(have, my=have.get("my", []) + [lid])
    return out


# ------------------------------------------------------------- хранение

class MyLists:
    def __init__(self, folder=None):
        self.dir = folder or os.path.join(ROOT, "cache", "mylists")
        self.index = os.path.join(self.dir, "lists.json")
        self.lock = threading.RLock()
        self.errors, self.tried = {}, {}  # id → почему не обновился; id → когда пробовали
        self.recs = self._load()

    def _load(self):
        try:
            with open(self.index, encoding="utf-8") as f:
                return [r for r in json.load(f) if ID_RE.match(r["id"]) and isinstance(r["name"], str)]
        except FileNotFoundError:
            return []
        except Exception:  # файл испорчен: не затираем, откладываем в сторону
            try:
                os.replace(self.index, self.index + ".bad")
            except OSError:
                pass
            return []

    def _write(self, path, data):
        os.makedirs(self.dir, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)

    def _save(self, recs):
        self._write(self.index, json.dumps(recs, ensure_ascii=False, indent=1).encode("utf-8"))
        self.recs = recs

    def path(self, lid):
        return os.path.join(self.dir, lid + ".m3u")

    def all(self):
        with self.lock:
            return list(self.recs)

    def _room(self, n, url):
        if len(self.recs) >= MAX_LISTS:
            raise ListError(f"Можно добавить до {MAX_LISTS} списков. Удалите ненужный.")
        if url and any(r.get("url") == url for r in self.recs):
            raise ListError("Этот список уже добавлен.")
        if n + sum(r.get("n", 0) for r in self.recs) > MAX_TOTAL:
            raise ListError(f"Во всех своих списках вместе можно до {MAX_TOTAL} каналов. Удалите ненужный список.")

    def add(self, name, url=None, data=None, adult=False):
        """Добавляет список по ссылке или из файла (data — base64). -> запись; ListError с понятной причиной."""
        if data is None:
            url = clean_url(url)
            with self.lock:
                self._room(0, url)
            body = download(url)
        else:
            url = None
            if len(data) > MAX_BODY:
                raise too_big()
            try:
                body = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError):
                raise ListError("Не удалось прочитать файл.")
        text, raws = parse(body)
        name = CTRL_RE.sub(" ", str(name or "")).strip()[:60].strip()
        name = name or (urllib.parse.urlsplit(url).hostname if url else "Мой список")
        with self.lock:
            self._room(len(raws), url)
            taken, base, i = {r["name"].casefold() for r in self.recs}, name, 2
            while name.casefold() in taken:
                name, i = f"{base} ({i})", i + 1
            rec = {"id": secrets.token_hex(6), "name": name, "n": len(raws), "added": int(time.time())}
            if url:
                rec["url"] = url
            if adult:
                rec["adult"] = True
            self._write(self.path(rec["id"]), text.encode("utf-8"))
            self._save(self.recs + [rec])
        return rec

    def delete(self, lid):
        with self.lock:
            if not any(r["id"] == lid for r in self.recs):
                raise ListError("Такого списка уже нет.")
            self._save([r for r in self.recs if r["id"] != lid])
            self.errors.pop(lid, None)
            try:
                os.remove(self.path(lid))
            except OSError:
                pass

    def raws(self, rec):
        with open(self.path(rec["id"]), "rb") as f:
            return parse(f.read())[1]

    # ---- обновление списков по ссылке

    def _age(self, rec):
        try:
            return time.time() - os.path.getmtime(self.path(rec["id"]))
        except OSError:
            return REFRESH + 1

    def _refresh_one(self, rec):
        lid = rec["id"]
        try:
            text, raws = parse(download(rec["url"]))
            with self.lock:
                if not any(r["id"] == lid for r in self.recs):  # пока скачивали, список удалили
                    return
                self._write(self.path(lid), text.encode("utf-8"))
                self._save([dict(r, n=len(raws)) if r["id"] == lid else r for r in self.recs])
                self.errors.pop(lid, None)
        except Exception as e:  # остаётся прежняя копия
            self.errors[lid] = str(e) if isinstance(e, ListError) else "Не удалось обновить."

    def refresh(self):
        """Скачивает заново списки старше суток, каждый в своём потоке. Возвращает функцию «дождаться»: она ждёт
        недолго, медленный список доделается к следующей сборке."""
        now, jobs = time.time(), []
        for rec in self.all():
            if rec.get("url") and self._age(rec) > REFRESH and now - self.tried.get(rec["id"], 0) > RETRY:
                self.tried[rec["id"]] = now
                jobs.append(threading.Thread(target=self._refresh_one, args=(rec,), daemon=True))
        for t in jobs:
            t.start()

        def wait():
            end = now + REFRESH_WAIT
            for t in jobs:
                t.join(max(0, end - time.time()))
        return wait
