"""Порт программы: занять монопольно, а если он занят — взять следующий свободный. Общее для launcher.py и server.py.

Свою копию узнаём по замку cache/run/<порт>.lock: его держит работающая программа (Windows снимает замок сама, даже если
программа упала), внутри — настоящий порт. У копии из другой папки свой cache, поэтому её замок здесь не виден, а сайтам
и другим программам папка нигде не показывается. <порт> в имени — тот, который хотели занять (8765 или PORT).
"""
import collections
import errno
import glob
import http.client
import json
import os
import socket
import time

HOST = "127.0.0.1"
DEFAULT = 8765
SPAN = 20  # 8766…8785, дальше — любой, какой даст Windows
# такие порты браузеры не открывают (ERR_UNSAFE_PORT)
UNSAFE = {2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}
ROOT = os.path.dirname(os.path.abspath(__file__))
RUN = os.path.join(ROOT, "cache", "run")
NAME = "OknoVMir/"
MARK = NAME + "2"  # заголовок Server; у версий до 1.8, которые замок не ставят, — OknoVMir/0.1
RESUME = "OKNO_PORT"  # перезапуск после обновления: порт, на котором ждёт открытая страница
LOCK_AT = 1 << 20  # замок ставится на байт далеко за концом файла, чтобы сам файл можно было читать

# sock — занятый порт (None: программа уже запущена); port — где она работает (0: запущена, но не отвечает);
# asked — порт, который занимали первым
Claim = collections.namedtuple("Claim", "sock port asked")
_held = []  # замок живёт, пока жива программа


def url(port):
    return f"http://{HOST}:{port}/"


def wanted(log=print):
    raw = os.environ.get("PORT", "").strip()
    if not raw:
        return DEFAULT
    if raw.isascii() and raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    log(f"PORT={raw[:20]!r} — не номер порта, беру {DEFAULT}")
    return DEFAULT


# ------------------------------------------------------------- занять порт

def _exclusive(sock):
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    return sock


def _taken_by_all_addresses(port):
    """Порт слушает программа на всех адресах сразу (0.0.0.0 или [::])? 127.0.0.1 Windows при этом всё равно отдаёт."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            _exclusive(s).bind(("::", port))
    except OSError as e:
        return e.errno in (errno.EADDRINUSE, errno.EACCES)  # прочее — нет IPv6
    return False


def bind(port):
    """Слушающий сокет, порт только наш. http.server ставит SO_REUSEADDR, с ним второй сервер в Windows «молча»
    садится на занятый порт, поэтому сокет открываем сами. Занят — OSError."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            if port and _taken_by_all_addresses(port):
                raise OSError(errno.EADDRINUSE, "порт занят")
            _exclusive(s)
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HOST, port))
        s.listen(128)
        return s
    except BaseException:
        s.close()
        raise


# -------------------------------------------------------------- кто на порту

def _get(port, path, timeout=1.5):
    """(Server, тело) ответа «Окна в мир» или None. Без urllib: он мог бы пойти к 127.0.0.1 через системный прокси."""
    c = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        c.request("GET", path)
        r = c.getresponse()
        name = r.headers.get("Server") or ""
        return (name, r.read()) if r.status == 200 and name.startswith(NAME) else None  # чужой ответ не читаем
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        c.close()


def answers(port, timeout=1.5):
    """На порту отвечает «Окно в мир» (любая версия, из любой папки)?"""
    r = _get(port, "/api/me", timeout)
    try:
        return bool(r) and "user" in json.loads(r[1].decode("utf-8"))
    except (ValueError, TypeError):
        return False


def _old_version_here(port):
    """Версия до 1.8, запущенная из этой же папки (новую распаковали поверх работающей). Замка у неё нет, но страницу
    она читает с диска при каждом запросе, поэтому отдаёт наш index.html. Новая копия из другой папки отвечает MARK."""
    r = _get(port, "/")
    if not r or r[0].startswith(MARK):
        return False
    try:
        with open(os.path.join(ROOT, "index.html"), "rb") as f:
            return f.read() == r[1]
    except OSError:
        return False


# -------------------------------------------------------------------- замок

if os.name == "nt":
    import msvcrt

    def _lock(fd):
        os.lseek(fd, LOCK_AT, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl

    def _lock(fd):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _take(path):
    """Дескриптор с замком или None, если его держит другая копия."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        _lock(fd)
        return fd
    except OSError:
        os.close(fd)
        return None


def _read(path):
    try:
        with open(path, "rb") as f:
            return int(json.loads(f.read(200)).get("port") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return 0


def _write(fd, data):
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, data)


def _ours(port):
    """Порт занимает копия из этой же папки, запущенная с другим PORT?"""
    for path in glob.glob(os.path.join(glob.escape(RUN), "*.lock")):
        if _read(path) != port:
            continue
        try:
            fd = _take(path)
        except OSError:
            continue
        if fd is None:
            return True
        os.close(fd)
    return False


# ------------------------------------------------------------------- запуск

def candidates(first, want):
    near = [p for p in range(want + 1, want + 1 + SPAN) if p < 65536 and p not in UNSAFE]
    return list(dict.fromkeys([first, want] + near + [0]))


def claim(log=print, restarted=False, wait=20.0):
    """Занимает порт для этой копии программы. restarted — запуск после обновления: страница ждёт на прежнем порту,
    поэтому он может освободиться не сразу. Нет ни одного свободного порта — OSError."""
    want = wanted(log)
    resume = os.environ.pop(RESUME, "")
    first = int(resume) if restarted and resume.isascii() and resume.isdigit() and 0 < int(resume) < 65536 else want
    path = os.path.join(RUN, f"{want}.lock")
    fd, end = None, time.monotonic() + wait
    while True:
        try:
            os.makedirs(RUN, exist_ok=True)
            fd = _take(path)
        except OSError as e:  # папка только для чтения: работаем без замка
            log("замок запуска:", e)
            break
        if fd is not None:
            break
        port = _read(path)
        if port and answers(port):
            return Claim(None, port, first)
        if time.monotonic() > end:
            return Claim(None, 0, first)
        time.sleep(0.2)
    try:
        if fd is not None:
            _write(fd, b"")
        got = _bind_first(first, want, log, end if restarted else 0)
        if got.sock and fd is not None:
            _write(fd, json.dumps({"port": got.port, "pid": os.getpid()}).encode())
            _held.append(fd)
            fd = None
        return got
    finally:
        if fd is not None:
            os.close(fd)


def _bind_first(first, want, log, patience):
    err = None
    for port in candidates(first, want):
        sock = None
        while sock is None:
            try:
                sock = bind(port)
            except OSError as e:
                err = e
                if port != first or time.monotonic() > patience:
                    break
                time.sleep(0.3)
        if sock is None and port in (first, want):
            if _ours(port) or _old_version_here(port):
                return Claim(None, port, first)
            try:  # пока выясняли, порт мог освободиться (программу закрыли и сразу открыли)
                sock = bind(port)
            except OSError:
                log(f"порт {port}{' (задан в PORT)' if port == want != DEFAULT else ''} занят, ищу свободный")
        if sock is not None:
            got = sock.getsockname()[1]
            if got != first:
                log(f"порт {first} занят, программа работает на порту {got}: {url(got)}")
            return Claim(sock, got, first)
    raise err


def pid_files():
    """Маска файлов с pid работающих копий — для помощника перезапуска (updater.spawn_relaunch)."""
    return os.path.join(RUN, "*.lock")
