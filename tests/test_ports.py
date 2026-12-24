"""Порт: занятый, повторный запуск из той же папки, копия из другой папки, старая версия, перезапуск после обновления.
Настоящий 8765 не занимаем и не трогаем: на нём может работать программа автора."""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from common import BASE, TMP, server, updater

import ports

# server.main без сборки каталога, то есть без интернета
RUN = "import server; server.startup = lambda: None; server.main()"


def free_block():
    """Порт, за которым свободны ещё несколько."""
    for start in range(21000, 48000, 37):
        try:
            socks = [ports.bind(p) for p in range(start, start + 5)]
        except OSError:
            continue
        for s in socks:
            s.close()
        return start
    raise RuntimeError("нет свободных портов")


class Old(BaseHTTPRequestHandler):
    """Версия до 1.8: Server другой, сокет с SO_REUSEADDR."""
    server_version, page = "OknoVMir/0.1", b""

    def do_GET(self):
        body = b'{"user": null}' if self.path == "/api/me" else self.page
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.root = os.path.join(tempfile.mkdtemp(dir=BASE), "Окно в мир")
        self.port, self.logs = free_block(), []
        for p in (mock.patch.object(ports, "RUN", os.path.join(self.root, "cache", "run")), mock.patch.object(ports, "_held", []),
                  mock.patch.dict(os.environ, {"PORT": str(self.port)})):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop(ports.RESUME, None)

    def claim(self, **kw):
        c = ports.claim(lambda *a: self.logs.append(" ".join(map(str, a))), **kw)
        if c.sock:
            self.addCleanup(c.sock.close)
            for fd in ports._held:
                self.addCleanup(self.close_fd, fd)
        return c

    @staticmethod
    def close_fd(fd):
        try:
            os.close(fd)
        except OSError:
            pass

    def serve(self, handler, port, host="127.0.0.1"):
        s = ThreadingHTTPServer((host, port), handler)
        threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return s


class Claim(Base):
    def test_free(self):
        c = self.claim()
        self.assertEqual((c.port, c.asked, self.logs), (self.port, self.port, []))
        if os.name == "nt":
            with self.assertRaises(OSError):  # на наш порт никто не сядет, даже с SO_REUSEADDR
                ThreadingHTTPServer(("127.0.0.1", self.port), Old).server_close()

    def test_busy_by_another_program(self):
        for host in ("127.0.0.1", "0.0.0.0"):
            with self.subTest(host):
                s = socket.socket()
                s.bind((host, self.port))
                s.listen(1)
                try:
                    c = self.claim()
                    self.assertEqual((c.port, c.asked), (self.port + 1, self.port))
                    self.assertIn(f"порт {self.port} (задан в PORT) занят", self.logs[0])
                    self.assertIn(ports.url(self.port + 1), self.logs[-1])
                    c.sock.close()
                    self.close_fd(ports._held.pop())
                finally:
                    s.close()

    def test_all_near_ports_are_busy(self):
        real = ports.bind

        def bind(p):
            if p:
                raise OSError("занят")
            return real(0)
        with mock.patch.object(ports, "bind", bind):
            self.assertNotIn(self.claim().port, range(self.port, self.port + 21))

    def test_wanted(self):
        for raw, want in (("", 8765), ("9000", 9000), (" 9000 ", 9000), ("abc", 8765), ("0", 8765), ("70000", 8765), ("²", 8765)):
            with mock.patch.dict(os.environ, {"PORT": raw}):
                self.assertEqual(ports.wanted(self.logs.append), want, raw)
        self.assertEqual(ports.candidates(8765, 8765), list(range(8765, 8786)) + [0])
        self.assertNotIn(6000, ports.candidates(5999, 5999))

    def test_old_version(self):
        with open(os.path.join(ports.ROOT, "index.html"), "rb") as f:
            page = f.read()
        s = self.serve(type("Same", (Old,), {"page": page}), self.port)
        c = self.claim()  # новую версию распаковали поверх работающей: вторую не запускаем
        self.assertEqual((c.sock, c.port), (None, self.port))
        s.RequestHandlerClass = type("Other", (Old,), {"page": b"<html>1.7"})
        self.assertEqual(self.claim().port, self.port + 1)  # старая версия в другой папке

    def test_new_copy_from_another_folder(self):
        self.serve(server.Handler, self.port)  # та же страница, но без нашего замка
        self.assertEqual(self.claim().port, self.port + 1)

    def test_same_folder_other_port(self):
        other = {"PORT": str(self.port + 1)}
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.port))
            s.listen(1)
            self.serve_on(self.claim())                          # хотела port, работает на port + 1
        with mock.patch.dict(os.environ, other):
            c = self.claim()                                     # задан порт, где уже работаем мы сами
        self.assertEqual((c.sock, c.port), (None, self.port + 1))
        with mock.patch.dict(os.environ, {"PORT": str(self.port + 2)}):
            self.assertEqual(self.claim().port, self.port + 2)   # явно заданный свободный порт уважаем

    def serve_on(self, c):
        with mock.patch.object(server, "PORT", 0):
            s = server.make_server(c.sock)
            self.assertEqual(server.PORT, c.port)
        threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(s.shutdown)

    def test_running_but_silent(self):
        self.claim()
        c = self.claim(wait=0.5)
        self.assertEqual((c.sock, c.port), (None, 0))

    def test_restart_returns_to_the_same_port(self):
        """Программа работала на соседнем порту; после обновления 8765 уже свободен, но страница ждёт на прежнем."""
        s = ports.bind(self.port + 1)
        threading.Timer(0.8, s.close).start()  # прежний процесс освобождает порт не сразу
        with mock.patch.dict(os.environ, {ports.RESUME: str(self.port + 1)}):
            c = self.claim(restarted=True)
            self.assertNotIn(ports.RESUME, os.environ)
        self.assertEqual((c.port, c.asked), (self.port + 1, self.port + 1))
        self.assertTrue(os.path.exists(os.path.join(ports.RUN, f"{self.port}.lock")))  # замок по-прежнему на желаемом порту

    def test_relaunch_env(self):
        with mock.patch.object(updater.subprocess, "Popen") as run, mock.patch.object(updater.sys, "platform", "win32"):
            updater.spawn_relaunch("x.bat", port=self.port + 3)
        env = run.call_args.kwargs["env"]
        self.assertEqual((env[ports.RESUME], env["R_PORT"], env["PORT"]), (str(self.port + 3), str(self.port + 3), str(self.port)))
        self.assertTrue(updater.restarting() and updater.restarting() and updater.restart_flag_fresh() and not updater.restarting())


class Processes(Base):
    """Настоящие процессы: python server.py из двух папок."""

    def setUp(self):
        super().setUp()
        self.other = os.path.join(tempfile.mkdtemp(dir=BASE), "Копия")
        for d in (self.root, self.other):
            shutil.copytree(TMP, d, dirs_exist_ok=True, ignore=shutil.ignore_patterns("cache", "__pycache__"))

    def start(self, folder):
        p = subprocess.Popen([sys.executable, "-c", RUN, "--no-browser"], cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env=dict(os.environ, PORT=str(self.port), PYTHONIOENCODING="utf-8", PYTHONUTF8="1"))
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    @staticmethod
    def running_at(folder, want):
        end = time.time() + 20
        path = os.path.join(folder, "cache", "run", f"{want}.lock")
        while time.time() < end:
            p = ports._read(path)
            if p and ports.answers(p):
                return p
            time.sleep(0.1)
        raise AssertionError("программа не запустилась")

    def test_second_start(self):
        first = self.start(self.root)
        self.assertEqual(self.running_at(self.root, self.port), self.port)
        again = self.start(self.root)
        out = again.communicate(timeout=30)[0].decode("utf-8", "replace")
        self.assertEqual(again.returncode, 0, out)
        self.assertIn("уже работает: " + ports.url(self.port), out)
        copy = self.start(self.other)
        self.assertEqual(self.running_at(self.other, self.port), self.port + 1)
        first.kill()
        first.wait()
        again = self.start(self.other)  # 8765 освободился, но копия работает рядом — открываем её
        self.assertIn("уже работает: " + ports.url(self.port + 1), again.communicate(timeout=30)[0].decode("utf-8", "replace"))
        self.assertIsNone(copy.poll())
        self.start(self.root)           # упавшая программа замок не оставляет
        self.assertEqual(self.running_at(self.root, self.port), self.port)

    def test_simultaneous_start(self):
        procs = [self.start(self.root) for _ in range(4)]
        self.running_at(self.root, self.port)
        end = time.time() + 30
        while sum(p.poll() is None for p in procs) > 1 and time.time() < end:
            time.sleep(0.1)
        self.assertEqual(sum(p.poll() is None for p in procs), 1)

    def test_nothing_about_the_folder_is_told(self):
        self.start(self.root)
        port = self.running_at(self.root, self.port)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        for method, path, body in (("GET", "/api/me", None), ("GET", "/api/update", None), ("GET", "/api/lists", None),
                                   ("POST", "/api/prefs", json.dumps({"first": True, "favs": []}))):
            c.request(method, path, body, {"Content-Type": "application/json"})
            r = c.getresponse()
            text = str(r.headers) + r.read().decode("utf-8")
            self.assertEqual(r.status, 200)
            self.assertNotIn("okno-test-", text)
            self.assertNotIn("place", text)
        c.close()


if __name__ == "__main__":
    unittest.main()
