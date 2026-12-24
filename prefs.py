"""Избранное и настройки страницы: cache/prefs.json.

В браузере они лежат в localStorage, а он у каждого порта свой: сменился порт — звёздочки «пропали». Поэтому главная копия
здесь, а localStorage — черновик одного порта. Страница присылает не «вот мой список», а свои изменения с прошлой сверки
(add/del), иначе забытая копия другого порта возвращала бы удалённые звёздочки. Прошлая сверка хранится в браузере по
метке этого файла (id). Браузер, который с этим файлом ещё не сверялся, приносит всё, что у него есть (first): так
переезжает избранное прежних версий. Удалённое помним в gone, чтобы оно не вернулось и этим путём.
"""
import hashlib
import json
import os
import secrets
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 4 << 20
MAX_FAVS, MAX_GONE, MAX_URL = 5000, 20000, 4096
SETTINGS = {"okno." + k for k in ("mode", "country", "topic", "muted", "vol", "yt", "cat", "mine", "last", "updSkip",
                                  "hasAcc", "adultHide")}
LAST = "okno.last"  # последний канал: это может быть канал 18+


def _urls(v):
    return list(dict.fromkeys(u for u in v if isinstance(u, str) and 0 < len(u) <= MAX_URL)) if isinstance(v, list) else []


def _card(c):
    """Сведения о канале звёздочки (favCard на странице); порядок полей тот же: страница сравнивает их как текст."""
    if not isinstance(c, dict) or not isinstance(c.get("n"), str):
        return None
    out = {"n": c["n"][:300], "c": str(c.get("c") or "")[:8], "k": "cam" if c.get("k") == "cam" else "tv"}
    for k in ("ad", "own"):
        if c.get(k):
            out[k] = 1
    out["a"] = _urls(c.get("a"))[:20]
    return out


def _setting(v):
    return v is None or isinstance(v, (bool, int, float)) or isinstance(v, str) and len(v) <= MAX_URL


class Prefs:
    def __init__(self, path=os.path.join(ROOT, "cache", "prefs.json")):
        self.path, self.lock = path, threading.Lock()
        self.seen, self.d = None, None

    def _place(self, uid):
        """Метка папки: у скопированной программы своя жизнь и должен быть свой id, иначе копии путали бы сверки."""
        return hashlib.sha256((uid + os.path.normcase(os.path.realpath(self.path))).encode("utf-8", "replace")).hexdigest()[:16]

    def _stat(self):
        try:
            st = os.stat(self.path)
            return st.st_mtime_ns, st.st_size
        except FileNotFoundError:
            return None

    def _load(self):
        """Файл могла изменить вторая копия программы из этой же папки (другой PORT): перечитываем по времени изменения."""
        st = self._stat()
        if self.d and st == self.seen:
            return
        d = {}
        if st:
            with open(self.path, "rb") as f:
                raw = f.read()
            try:
                d = json.loads(raw.decode("utf-8"))
                if not isinstance(d["favs"], list) or not all(isinstance(d[k], dict) for k in ("info", "gone", "set")):
                    raise ValueError
            except (ValueError, KeyError, TypeError):  # испорчен: начнём новый, страница принесёт свою копию
                os.replace(self.path, self.path + ".bad")
                d = {}
        if not d or d.get("place") != self._place(str(d.get("id"))):
            uid = secrets.token_hex(8)
            d = {"id": uid, "place": self._place(uid), "favs": d.get("favs", []), "info": d.get("info", {}),
                 "gone": d.get("gone", {}), "set": d.get("set", {}), "last18": d.get("last18", False)}
            st = None  # новый id ещё не записан
        self.d, self.seen = d, st

    def _save(self, d):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self.d, self.seen = d, self._stat()

    def sync(self, req, user, adult, plain):
        """req — изменения страницы {id, first, favs, add, del, info, set}; ответ — что теперь хранится.
        adult(url) — ссылка канала 18+; plain(url) — ссылка обычного канала каталога (False и тогда, когда он не собран)."""
        with self.lock:
            self._load()
            first = req.get("first") is True
            if not first and req.get("id") != self.d["id"]:
                return {"id": self.d["id"], "again": True}  # сверялись с другой папкой: страница пришлёт изменения заново
            d = json.loads(json.dumps(self.d))
            self._merge(d, req, first, user, adult)
            if d != self.d or self.seen is None:
                self._save(d)
            return self._answer(d, set(_urls(req.get("favs"))), user, adult, plain)

    @staticmethod
    def _merge(d, req, first, user, adult):
        favs, info, gone, now = d["favs"], d["info"], d["gone"], int(time.time())
        mine, dels = _urls(req.get("favs")), set() if first else set(_urls(req.get("del")))
        cards = req.get("info") if isinstance(req.get("info"), dict) else {}
        cards = {u: _card(c) for u, c in cards.items()}
        for u in dels:
            if u in favs:
                favs.remove(u)
            for x in [u] + (info.pop(u, None) or {}).get("a", []):
                gone[x] = now
        before = {u: p for p, u in zip([None] + mine, mine)}  # чтобы порядок остался как на странице
        for u in _urls(req.get("add")):
            if first and u in gone:
                continue
            for x in [u] + (cards.get(u) or {}).get("a", []):
                if x not in dels:
                    gone.pop(x, None)
            if u in favs or len(favs) >= MAX_FAVS:
                continue
            prev = before.get(u)
            at = favs.index(prev) + 1 if prev in favs else 0 if prev is None and len(mine) > 1 and mine[0] == u else len(favs)
            favs.insert(len(favs) if first else at, u)
        for u, c in cards.items():
            old = info.get(u)
            if not c or u not in favs or (old and old.get("ad") and not user):
                continue
            if adult(u):
                c["ad"] = 1
            info[u] = c
        if len(gone) > MAX_GONE:
            d["gone"] = dict(sorted(gone.items(), key=lambda x: x[1])[-MAX_GONE:])
        new = req.get("set") if isinstance(req.get("set"), dict) else {}
        for k, v in new.items():
            if k in SETTINGS and _setting(v) and not (first and k in d["set"]):
                d["set"][k] = v
                if k == LAST:
                    d["last18"] = adult(v)

    @staticmethod
    def _answer(d, known, user, adult, plain):
        """Без входа звёздочки 18+ не отдаём: ни названий, ни ссылок. known — что страница прислала сама: такую ссылку
        подтверждаем, чтобы она не выпала из браузера, но без сведений о канале."""
        out, more = {"id": d["id"], "favs": [], "info": {}, "set": dict(d["set"])}, False
        for u in d["favs"]:
            c = d["info"].get(u)
            if user:
                hide = False
            elif c:
                hide = bool(c.get("ad")) or any(adult(x) for x in [u] + c["a"])
            else:  # звёздочка прежней версии без сведений: пока её нет в каталоге, неизвестно, что это
                hide = not plain(u)
                more = more or hide and u not in known
            if not hide or u in known:
                out["favs"].append(u)
            if c and not hide:
                out["info"][u] = c
        if not user and (d.get("last18") or adult(d["set"].get(LAST))):
            out["set"].pop(LAST, None)
        if more:
            out["more"] = True
        return out
