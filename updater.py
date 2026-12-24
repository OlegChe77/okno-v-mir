"""Самообновление «Окна в мир»: сверка версии с последним релизом на GitHub, загрузка ZIP,
замена файлов программы и перезапуск. Только стандартная библиотека.

Адрес ZIP строится по номеру тега (v1.2 → releases/download/v1.2/okno-v-mir.zip), а не берётся из ответа API:
так скачать можно только файл релиза нашего репозитория.
"""
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(ROOT, "cache")
REPO = "OlegChe77/okno-v-mir"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
ZIP_URL = f"https://github.com/{REPO}/releases/download/{{tag}}/okno-v-mir.zip"
UA = "okno-v-mir-updater"
TAG_RE = re.compile(r"^v?(\d{1,4}(?:\.\d{1,4}){0,3})$")
# что при обновлении не трогаем (первый компонент пути внутри папки программы)
KEEP = {"cache", "python", "python.tmp", "keys.json", "extra_sources.json", ".git", "__pycache__"}
MAX_ZIP = 100 * 1024 * 1024
MAX_UNPACKED = 300 * 1024 * 1024
RESTART_FLAG = os.path.join(CACHE, "update_restart")  # «после обновления не открывать новую вкладку»
# Сразу после выхода релиза GitHub может ещё отвечать прежним номером, поэтому первую проверку скоро повторяем.
RECHECK_SOON = 5 * 60
RECHECK = 3600
CHECK_GAP = 10  # проверка по нажатию — не чаще, иначе упрёмся в лимит GitHub (60 запросов в час без ключа)
# Откат: до первого удачного запуска новой версии прежние файлы лежат в BACKUP, а PENDING описывает замену
# {"tag","from","replaced":[…],"added":[…]}. Помощник перезапуска ждёт, пока новая версия уберёт PENDING (confirm);
# не дождался START_WAIT секунд — возвращает прежние файлы (rollback) и запускает программу снова.
BACKUP = os.path.join(CACHE, "update_old")
PENDING = os.path.join(CACHE, "update_pending.json")
FAILED = os.path.join(CACHE, "update_failed.json")  # какая версия здесь не запустилась (для плашки)
START_WAIT = 120
# Ход обновления для страницы: stage — download (got/size — байты; size 0 — длина неизвестна), check, files
# (got/size — файлы), restart. Когда программа перезапустилась, страница узнаёт по RUN: он у каждого запуска свой.
RUN = "%x" % time.time_ns()
NOTE_FOR = 300  # сколько секунд после запуска рассказывать странице, чем кончилось обновление

_ctx = ssl.create_default_context()
_lock = threading.Lock()
_check_lock = threading.Lock()  # к GitHub обращаемся по одному
_state = {"checking": False, "checked": None, "latest": None, "error": None, "applying": False,
          "progress": None, "fail": None}
_started = {"at": time.monotonic(), "updated": None, "returned": None}


def _log(*a):
    try:
        print(time.strftime("%H:%M:%S"), "[обновление]", *a, flush=True)
    except Exception:
        pass


def _ver(s):
    """'v1.2.3' → (1, 2, 3); None, если это не номер версии."""
    m = TAG_RE.match(str(s or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def current():
    try:
        with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as f:
            v = f.read().strip()
        return v if _ver(v) else "0"
    except OSError:
        return "0"


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout, context=_ctx)


def _news(body):
    """Из тела релиза («## Что нового») — названия пунктов списка, коротко: жирный заголовок пункта
    или начало текста до двоеточия/точки. Остальное (подробности, абзацы, «Установка») отбрасываем."""
    sec = re.search(r"^#+\s*Что нового\s*$(.*?)(?=^#+\s|\Z)", str(body or ""), re.M | re.S | re.I)
    out = []
    for line in (sec.group(1) if sec else "").splitlines():
        m = re.match(r"\s*[-*]\s+(.+)", line)
        if not m:
            continue
        t = m.group(1).strip()
        b = re.match(r"\*\*(.+?)\*\*", t)
        t = b.group(1) if b else re.split(r"[:.]\s|[:.]$", t, maxsplit=1)[0]
        t = re.sub(r"[*_`]|\[([^\]]*)\]\([^)]*\)", lambda x: x.group(1) or "", t).strip(" :.")
        if t:
            out.append(t[:80])
    return out[:8]


def _digest(rel):
    """SHA-256 файла okno-v-mir.zip из ответа GitHub (поле digest у файла релиза) или None, если его нет."""
    try:
        for a in rel.get("assets") or []:
            if a.get("name") == ZIP_URL.rsplit("/", 1)[1]:
                m = re.fullmatch(r"sha256:([0-9a-f]{64})", str(a.get("digest") or "").strip().lower())
                return m.group(1) if m else None
    except AttributeError:
        pass
    return None


def _why(e):
    """Причина неудачной проверки — словами для человека."""
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (403, 429):
            return "GitHub временно ограничил число проверок, попробуйте через час"
        return f"GitHub ответил ошибкой {e.code}, попробуйте позже"
    if isinstance(e, OSError):  # сюда же URLError, обрыв и истёкшее время ожидания
        return "нет связи с GitHub, проверьте интернет"
    return "GitHub прислал непонятный ответ, попробуйте позже"


def check(gap=0):
    """Спрашивает GitHub про последний релиз. Результат — в состоянии (см. status), возвращает текст ошибки или None.
    Если проверка уже идёт, дожидается её; моложе gap секунд — берёт её ответ, а не спрашивает снова."""
    with _check_lock:
        at = _state["checked"]
        if not (gap and at is not None and time.monotonic() - at < gap):
            _state["checking"] = True
            _ask()
        return _state["error"]


def _ask():
    try:
        with _get(API_URL) as r:
            rel = json.loads(r.read(1_000_000).decode("utf-8"))
        tag = str(rel.get("tag_name", ""))
        if not _ver(tag):
            raise ValueError("непонятный номер версии: " + tag[:40])
        _state.update(latest=tag.lstrip("v"), tag=tag, error=None, news=_news(rel.get("body")), sha256=_digest(rel))
        _log("текущая", current(), "последняя", tag)
    except Exception as e:  # нет сети, лимит GitHub и т. п. — не страшно, проверим позже
        _state["error"] = _why(e)
        _log("не удалось проверить:", e)
    finally:
        _state.update(checking=False, checked=time.monotonic())


def check_now():
    """Проверка по нажатию на номер версии: то же, что status(), и текст ошибки, если проверить не удалось."""
    err = check(CHECK_GAP)
    return dict(status(), error=err)


def status():
    cur, latest = current(), _state.get("latest")
    avail = bool(latest and (_ver(latest) or ()) > (_ver(cur) or ()))
    return {"current": cur, "latest": latest if avail else None, "available": avail,
            "news": (_state.get("news") or []) if avail else [],
            "failed": avail and _read_json(FAILED).get("version") == latest,
            "checking": _state["checking"] or _state["checked"] is None, "applying": _state["applying"],
            "run": RUN, "progress": _state["progress"], "fail": _state["fail"], "pending": pending(), **_note()}


def _note():
    """Чем кончилось обновление, после которого запущена программа: updated — с какой версии обновились,
    returned — какая версия не запустилась."""
    fresh = time.monotonic() - _started["at"] < NOTE_FOR
    return {k: _started[k] if fresh else None for k in ("updated", "returned")}


def note_start():
    """Запоминает, что было перед этим запуском. Вызывать до confirm() и restart_flag_fresh()."""
    new, bad = _read_json(PENDING), _read_json(FAILED)
    _started["at"] = time.monotonic()
    _started["updated"] = new.get("from") if new and _ver(new.get("tag")) == _ver(current()) else None
    _started["returned"] = bad.get("version") if bad and not new and restarting() else None


def start_background():
    """Проверка при запуске, ещё одна через несколько минут и дальше раз в час — в фоне, на работу не влияет."""
    def loop():
        check()
        time.sleep(RECHECK_SOON)
        while True:
            check()
            time.sleep(RECHECK)
    threading.Thread(target=loop, daemon=True, name="updater").start()


# ---------------------------------------------------------------- установка

def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path, data):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


CUT = "связь оборвалась, архив скачан не полностью. Проверьте интернет и попробуйте ещё раз"


def _progress(stage, got=0, size=0):
    _state["progress"] = {"stage": stage, "got": got, "size": size, "version": (_state["progress"] or {}).get("version")}


def _download(tag, sha256=None):
    buf, total, size = io.BytesIO(), 0, 0
    _progress("download")
    try:
        with _get(ZIP_URL.format(tag=tag), timeout=60) as r:
            try:
                size = max(0, int(r.headers.get("Content-Length") or 0))
            except (AttributeError, ValueError):
                pass
            while True:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ZIP:
                    raise ValueError("архив слишком большой")
                buf.write(chunk)
                _progress("download", total, max(size, total) if size else 0)
    except urllib.error.HTTPError as e:
        raise ValueError(f"GitHub не отдал архив (ошибка {e.code}), попробуйте позже") from e
    except (OSError, http.client.HTTPException) as e:
        _log("скачивание:", e)
        raise ValueError(CUT if total else "нет связи с GitHub, проверьте интернет") from e
    if total < size:  # http.client об обрыве молчит: read(n) просто отдаёт меньше
        raise ValueError(CUT)
    _progress("check")
    if sha256 and hashlib.sha256(buf.getbuffer()).hexdigest() != sha256:
        raise ValueError("контрольная сумма архива не совпала, файлы не тронуты")
    return buf


def _plan(zf):
    """[(имя в архиве, относительный путь в папке программы)] без пропускаемого и без опасных путей."""
    names = [i for i in zf.infolist() if not i.is_dir()]
    if sum(i.file_size for i in names) > MAX_UNPACKED:
        raise ValueError("архив распаковывается в слишком большой объём")
    firsts = {i.filename.replace("\\", "/").split("/", 1)[0] for i in names}
    # в архиве релиза всё лежит в одной папке okno-v-mir/ — её снимаем
    strip = len(firsts) == 1 and all("/" in i.filename for i in names)
    out = []
    for i in names:
        rel = i.filename.replace("\\", "/")
        if strip:
            rel = rel.split("/", 1)[1]
        parts = [p for p in rel.split("/") if p]
        if (not parts or rel.startswith("/") or any(p in ("..", ".") or ":" in p for p in parts)):
            raise ValueError("опасный путь в архиве: " + i.filename[:80])
        if parts[0] in KEEP or rel.endswith(".pyc"):
            continue
        out.append((i, os.path.join(*parts)))
    have = {rel for _, rel in out}
    for need in ("server.py", "launcher.py", "index.html", "VERSION"):
        if need not in have:
            raise ValueError("в архиве нет " + need)
    return out


def install(tag, sha256=None):
    """Скачивает ZIP релиза, сверяет контрольную сумму (если известна) и заменяет файлы. При сбое возвращает старые.
    Бросает исключение при ошибке. Прежние файлы остаются в BACKUP до первого удачного запуска новой версии."""
    old_ver = current()
    try:
        zf = zipfile.ZipFile(_download(tag, sha256))
    except zipfile.BadZipFile as e:
        raise ValueError("архив повреждён, файлы не тронуты") from e
    plan = _plan(zf)
    stage, backup = os.path.join(CACHE, "update_new"), BACKUP
    _remove(PENDING)
    for d in (stage, backup):
        shutil.rmtree(d, ignore_errors=True)
    # сначала всё распаковываем в сторону: битый архив не тронет программу
    for info, rel in plan:
        dst = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with zf.open(info) as src, open(dst, "wb") as f:
            shutil.copyfileobj(src, f)
    done, added = [], []
    try:
        for n, (_, rel) in enumerate(plan):
            _progress("files", n, len(plan))
            dst, new = os.path.join(ROOT, rel), os.path.join(stage, rel)
            if os.path.exists(dst):
                bk = os.path.join(backup, rel)
                os.makedirs(os.path.dirname(bk), exist_ok=True)
                shutil.copy2(dst, bk)
            else:
                added.append(rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = dst + ".upd"
            shutil.copy2(new, tmp)
            os.replace(tmp, dst)
            done.append(rel)
        _write_json(PENDING, {"tag": tag, "from": old_ver, "added": added,
                              "replaced": [r for r in done if r not in added]})
    except Exception:
        for rel in done:  # откат
            bk, dst = os.path.join(backup, rel), os.path.join(ROOT, rel)
            try:
                if os.path.exists(bk):
                    shutil.copy2(bk, dst)
                else:
                    os.remove(dst)
            except OSError:
                pass
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    _log("установлена версия", tag, "файлов:", len(done))


def pending():
    """Обновление поставлено, но новая версия ещё не подтвердила, что запустилась."""
    return os.path.exists(PENDING)


def confirm():
    """Новая версия работает: прежние файлы больше не нужны."""
    _remove(PENDING)
    _remove(FAILED)
    shutil.rmtree(BACKUP, ignore_errors=True)
    _log("новая версия запустилась:", current())


def rollback(root):
    """Возвращает файлы прежней версии в папку программы root. Запускается помощником из копии этого файла
    в BACKUP (прежняя версия: новый updater.py мог быть испорчен), поэтому пути считаем от root."""
    cache = os.path.join(root, "cache")
    backup, plan_f = os.path.join(cache, "update_old"), os.path.join(cache, "update_pending.json")
    plan = _read_json(plan_f)
    if not plan:
        return False
    for rel in plan.get("replaced", []):
        dst = os.path.join(root, rel)
        shutil.copy2(os.path.join(backup, rel), dst + ".upd")
        os.replace(dst + ".upd", dst)
    for rel in plan.get("added", []):
        _remove(os.path.join(root, rel))
    _write_json(os.path.join(cache, "update_failed.json"),
                {"version": str(plan.get("tag", "")).lstrip("v"), "restored": plan.get("from")})
    _remove(plan_f)
    shutil.rmtree(backup, ignore_errors=True)
    with open(os.path.join(cache, "update_restart"), "w") as f:  # открытая страница обновится сама
        f.write(str(time.time()))
    return True


def _take():
    """Занимает обновление: второе одновременно не начнётся."""
    with _lock:
        if _state["applying"]:
            return False
        _state.update(applying=True, fail=None, progress={"stage": "download", "got": 0, "size": 0, "version": _state["latest"]})
        return True


def _work(restart=None):
    ver = err = None
    try:
        err = check()
        st = status()
        if err or not st["available"]:
            err = err or "новой версии нет"
        else:
            _state["progress"]["version"] = st["latest"]
            install(_state["tag"], _state.get("sha256"))
            ver = st["latest"]
    except OSError as e:
        _log("ошибка установки:", e)
        err = "не удалось заменить файлы, прежние возвращены (%s)" % (e.strerror or e)
    except Exception as e:
        _log("ошибка установки:", e)
        err = str(e)[:200]
    if ver and restart:
        _progress("restart")
        try:
            restart()  # отсюда программа уходит на перезапуск
        except Exception as e:
            _log("перезапуск:", e)
        err = f"версия {ver} установлена, но перезапустить программу не вышло. Закройте её и запустите снова"
    _state.update(applying=False, progress=None, fail=err)
    return (None, err) if err else (ver, None)


def apply():
    """Проверяет релиз заново и устанавливает. Возвращает (версия, None) или (None, текст ошибки)."""
    return _work() if _take() else (None, "обновление уже идёт")


def start(restart):
    """То же в фоне, потом перезапуск; ход — в status(). False — обновление уже идёт."""
    if not _take():
        return False
    threading.Thread(target=_work, args=(restart,), daemon=True, name="update").start()
    return True


def wait_files(sec=20):
    """Выходят из программы посреди замены файлов: даём её закончить, иначе останется смесь двух версий."""
    end = time.monotonic() + sec
    while (_state["progress"] or {}).get("stage") == "files" and time.monotonic() < end:
        time.sleep(0.1)


# ---------------------------------------------------------------- перезапуск

def restarting():
    """Нас запустил помощник перезапуска? Метка остаётся на месте."""
    try:
        return time.time() - os.path.getmtime(RESTART_FLAG) < 120
    except OSError:
        return False


def restart_flag_fresh():
    """Был перезапуск после обновления (метка свежая)? Метка снимается. Тогда новую вкладку сразу не открываем:
    открытая страница сама перезагрузится (а не пришла — server.page_came — всё-таки откроем)."""
    fresh = restarting()
    try:
        os.remove(RESTART_FLAG)
        return fresh
    except OSError:
        return False


def spawn_relaunch(cmd, args=None, hidden=True, port=None):
    """Запускает помощника: он дожидается выхода этого процесса и запускает программу заново
    (cmd — start.bat или python, args — аргумент). Сам процесс после этого должен завершиться.
    port — где программа работает сейчас: новая займёт его же, там её ждёт открытая страница."""
    os.makedirs(CACHE, exist_ok=True)
    with open(RESTART_FLAG, "w") as f:
        f.write(str(time.time()))
    if sys.platform != "win32":
        return False
    import ports  # не вверху файла: для отката updater.py запускается один, из BACKUP
    env = dict(os.environ, R_PID=str(os.getpid()), R_EXE=cmd, R_ARGS=args or "", R_DIR=ROOT,
               R_STYLE="Hidden" if hidden else "Normal", R_PY=sys.executable, R_PEND=PENDING, R_WAIT=str(START_WAIT),
               R_BACK='"%s" rollback "%s"' % (os.path.join(BACKUP, "updater.py"), ROOT),
               R_PORT=str(port or ports.wanted(_log)), R_RUN=ports.pid_files())
    if port:
        env[ports.RESUME] = str(port)
    ps = ("Wait-Process -Id ([int]$env:R_PID) -ErrorAction SilentlyContinue; Start-Sleep -Milliseconds 800; "
          "$a=@{FilePath=$env:R_EXE;WorkingDirectory=$env:R_DIR;WindowStyle=$env:R_STYLE}; "
          "if($env:R_ARGS){$a.ArgumentList=$env:R_ARGS}; $t0=Get-Date; Start-Process @a; "
          # новая версия убирает R_PEND, когда запустилась; не убрала — возвращаем прежнюю
          "$end=$t0.AddSeconds([int]$env:R_WAIT); "
          "while((Test-Path -LiteralPath $env:R_PEND) -and (Get-Date) -lt $end){Start-Sleep -Milliseconds 500}; "
          "if(Test-Path -LiteralPath $env:R_PEND){"
          # зависшая новая версия держит порт: закрываем только python, запущенный после перезапуска
          # (порт мог оказаться другим, поэтому смотрим и pid в замках запуска)
          "$ids=@((Get-NetTCPConnection -LocalPort ([int]$env:R_PORT) -State Listen -ErrorAction SilentlyContinue).OwningProcess); "
          "Get-ChildItem -Path $env:R_RUN -ErrorAction SilentlyContinue | "
          "ForEach-Object {try{$ids+=(Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json).pid}catch{}}; "
          "$ids | Where-Object {$_} | Select-Object -Unique | "
          "ForEach-Object {Get-Process -Id $_ -ErrorAction SilentlyContinue} | "
          "Where-Object {$_.ProcessName -like 'python*' -and $_.StartTime -ge $t0} | "
          "Stop-Process -Force -ErrorAction SilentlyContinue; Start-Sleep -Milliseconds 500; "
          "Start-Process -FilePath $env:R_PY -ArgumentList $env:R_BACK -WindowStyle Hidden -Wait; Start-Process @a}")
    subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                     creationflags=0x08000000 | 0x00000200,  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    return True


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "rollback":
    sys.exit(0 if rollback(sys.argv[2]) else 1)
