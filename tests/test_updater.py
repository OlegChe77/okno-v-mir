"""Самообновление: контрольная сумма, замена файлов, подтверждение запуска и возврат прежней версии."""
import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from unittest import mock

from common import BASE, server, updater

SRC = os.path.join(os.path.dirname(updater.__file__), "updater.py")


def make_zip(files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, t in files.items():
            z.writestr("okno-v-mir/" + n, t)
    return b.getvalue()


NEW = {"server.py": "new", "launcher.py": "new", "index.html": "new", "VERSION": "2.0", "vendor/x.js": "js",
       "updater.py": "broken(", "python/python.exe": "ЧУЖОЙ", "cache/users.json": "ЧУЖОЙ", "keys.json": "ЧУЖОЙ"}
OLD = {"server.py": "old", "launcher.py": "old", "index.html": "old", "VERSION": "1.0",
       "python/python.exe": "мой", "cache/users.json": "мой", "keys.json": "мой"}


@unittest.skipUnless(sys.platform == "win32", "только Windows")
class LauncherQuit(unittest.TestCase):
    """Выход ради перезапуска после обновления не подтверждает новую версию, обычный выход — подтверждает."""
    def app(self):
        import launcher
        a = launcher.App(mock.Mock(port=8765))
        a.srv = mock.Mock()
        return a

    def test_restart_keeps_backup(self):
        import tray
        a = self.app()
        with mock.patch.object(updater, "pending", return_value=True), mock.patch.object(updater, "confirm") as confirm, \
                mock.patch.object(updater, "spawn_relaunch", return_value=True), mock.patch("os._exit"), mock.patch("time.sleep"), \
                mock.patch.object(tray, "request_exit", side_effect=a.quit):
            a.restart_after_update()
        confirm.assert_not_called()

    def test_plain_quit_confirms(self):
        with mock.patch.object(updater, "pending", return_value=True), mock.patch.object(updater, "confirm") as confirm:
            self.app().quit()
        confirm.assert_called_once()


class Update(unittest.TestCase):
    def setUp(self):
        self.root = os.path.join(tempfile.mkdtemp(dir=BASE), "Окно в мир")
        for n, t in OLD.items():
            self.write(n, t)
        shutil.copy2(SRC, os.path.join(self.root, "updater.py"))
        cache = os.path.join(self.root, "cache")
        paths = {"ROOT": self.root, "CACHE": cache, "BACKUP": os.path.join(cache, "update_old"),
                 "PENDING": os.path.join(cache, "update_pending.json"), "FAILED": os.path.join(cache, "update_failed.json")}
        for k, v in paths.items():
            p = mock.patch.object(updater, k, v)
            p.start()
            self.addCleanup(p.stop)
        self.zip = make_zip(NEW)
        self.rel = {"tag_name": "v2.0", "body": "## Что нового\n- **Раз**: два\n",
                    "assets": [{"name": "okno-v-mir.zip", "digest": "sha256:" + hashlib.sha256(self.zip).hexdigest()}]}
        p = mock.patch.object(updater, "_get", self.fake_get)
        p.start()
        self.addCleanup(p.stop)
        updater._state.update(checking=False, checked=None, latest=None, error=None, applying=False)

    def fake_get(self, url, timeout=20):
        return io.BytesIO(json.dumps(self.rel).encode() if url == updater.API_URL else self.zip)

    def write(self, name, text):
        p = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, name):
        try:
            with open(os.path.join(self.root, name), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def user_files_untouched(self):
        self.assertEqual([self.read(n) for n in ("python/python.exe", "cache/users.json", "keys.json")], ["мой"] * 3)

    def test_update_and_confirm(self):
        self.assertEqual(updater.apply(), ("2.0", None))
        self.assertEqual((self.read("server.py"), self.read("VERSION"), self.read("vendor/x.js")), ("new", "2.0", "js"))
        self.user_files_untouched()
        self.assertTrue(updater.pending())
        updater.confirm()
        self.assertFalse(updater.pending() or os.path.exists(updater.BACKUP))

    def test_wrong_checksum_changes_nothing(self):
        self.rel["assets"][0]["digest"] = "sha256:" + "0" * 64
        ver, err = updater.apply()
        self.assertIsNone(ver)
        self.assertIn("контрольная сумма", err)
        self.assertEqual((self.read("server.py"), self.read("VERSION"), updater.pending()), ("old", "1.0", False))

    def test_no_digest_still_updates(self):
        for assets in ([{"name": "okno-v-mir.zip"}], [{"name": "okno-v-mir.zip", "digest": None}], [], None):
            self.rel["assets"] = assets
            self.write("VERSION", "1.0")
            self.assertEqual(updater.apply(), ("2.0", None), assets)

    def test_digest_of_other_file_ignored(self):
        self.assertIsNone(updater._digest({"assets": [{"name": "okno-v-mir-v2.0.zip", "digest": "sha256:" + "1" * 64}]}))

    def test_rollback_by_helper(self):
        """Как у помощника: отдельный процесс, прежний updater.py из резервной копии (новый — испорчен)."""
        good = self.read("updater.py")
        updater.apply()
        self.assertEqual(self.read("updater.py"), "broken(")
        r = subprocess.run([sys.executable, os.path.join(updater.BACKUP, "updater.py"), "rollback", self.root])
        self.assertEqual(r.returncode, 0)
        self.assertEqual((self.read("server.py"), self.read("VERSION"), self.read("vendor/x.js")), ("old", "1.0", None))
        self.assertEqual(self.read("updater.py"), good)
        self.user_files_untouched()
        self.assertFalse(updater.pending())
        updater.check()
        st = updater.status()
        self.assertEqual((st["available"], st["failed"], st["current"]), (True, True, "1.0"))

    def test_failed_mark_is_only_for_that_version(self):
        self.write("cache/update_failed.json", '{"version": "1.9"}')
        updater.check()
        self.assertFalse(updater.status()["failed"])

    def test_error_during_copy_restores(self):
        real, n = os.replace, []

        def flaky(a, b):
            n.append(b)
            if len(n) == 3:
                raise PermissionError("файл занят")
            return real(a, b)
        with mock.patch.object(updater.os, "replace", flaky):
            self.assertIsNone(updater.apply()[0])
        self.assertEqual([self.read(x) for x in ("server.py", "launcher.py", "index.html", "VERSION")], ["old"] * 3 + ["1.0"])
        self.assertFalse(updater.pending())

    def test_dangerous_paths(self):
        for bad in ("../evil.py", "a/../../evil.py", "C:/evil.py"):
            with self.assertRaises(ValueError):
                updater._plan(zipfile.ZipFile(io.BytesIO(make_zip(dict(NEW, **{bad: "x"})))))


class CheckNow(unittest.TestCase):
    """Проверка по нажатию на номер версии и расписание проверок."""

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.asked, self.answer = 0, "v99.0"
        for p in (mock.patch.object(updater, "_get", self.fake_get), mock.patch.dict(updater._state, checking=False, checked=None,
                                                                                     latest=None, error=None, applying=False)):
            p.start()
            self.addCleanup(p.stop)

    def fake_get(self, url, timeout=20):
        self.asked += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return io.BytesIO(json.dumps({"tag_name": self.answer}).encode())

    def req(self, method="POST", path="/api/update/check", **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        h = {"Content-Type": "application/json"}
        h.update({k.replace("_", "-"): v for k, v in headers.items()})
        c.request(method, path, "{}" if method == "POST" else None, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data) if data[:1] == b"{" else data.decode("utf-8")

    def later(self):
        updater._state["checked"] -= updater.CHECK_GAP + 1

    def test_answers(self):
        st, d = self.req()
        self.assertEqual((st, d["available"], d["latest"], d["current"], d["error"]), (200, True, "99.0", updater.current(), None))
        self.answer = "v" + updater.current()
        self.later()
        d = self.req()[1]
        self.assertEqual((d["available"], d["latest"], d["error"], d["checking"]), (False, None, None, False))

    def test_errors_are_clear_and_known_update_stays(self):
        for e, part in ((urllib.error.URLError("getaddrinfo failed"), "нет связи"), (TimeoutError(), "нет связи"),
                        (urllib.error.HTTPError("u", 403, "rate limit", {}, None), "ограничил"),
                        (urllib.error.HTTPError("u", 502, "bad", {}, None), "502"), (ValueError("x"), "непонятный")):
            self.answer = e
            updater._state["checked"] = None
            d = self.req()[1]
            self.assertIn(part, d["error"])
            self.assertFalse(d["available"])
        self.answer = "v99.0"
        self.later()
        self.assertIsNone(self.req()[1]["error"])
        self.answer = TimeoutError()
        self.later()
        d = self.req()[1]
        self.assertTrue(d["available"] and d["error"])

    def test_not_too_often(self):
        with ThreadPoolExecutor(8) as ex:
            got = list(ex.map(lambda _: self.req()[1]["latest"], range(8)))
        self.assertEqual((got, self.asked), (["99.0"] * 8, 1))
        self.later()
        self.req()
        self.assertEqual(self.asked, 2)

    def test_other_sites_are_rejected(self):
        for h in ({"Origin": "http://evil.com"}, {"Origin": "http://127.0.0.1:1"}, {"Sec_Fetch_Site": "cross-site"},
                  {"Host": "evil.com"}, {"Content_Type": "text/plain"}):
            self.assertEqual(self.req(**h)[0], 403, h)
        self.assertEqual(self.req("GET")[0], 404)
        self.assertEqual(self.asked, 0)

    def test_page_waits_for_first_answer(self):
        self.assertTrue(self.req("GET", "/api/update")[1]["checking"])
        updater.check()
        self.assertFalse(self.req("GET", "/api/update")[1]["checking"])

    def test_schedule(self):
        class Stop(Exception):
            pass
        naps = []

        def nap(sec):
            naps.append((self.asked, sec))
            if len(naps) == 4:
                raise Stop
        with mock.patch.object(updater.threading, "Thread") as th, mock.patch.object(updater.time, "sleep", nap):
            updater.start_background()
            with self.assertRaises(Stop):
                th.call_args.kwargs["target"]()
        self.assertEqual(naps, [(1, updater.RECHECK_SOON), (2, updater.RECHECK), (3, updater.RECHECK), (4, updater.RECHECK)])
        self.assertTrue(120 <= updater.RECHECK_SOON <= 600 and 3600 <= updater.RECHECK <= 7200)

    def test_help_shows_version(self):
        st, page = self.req("GET", "/help")
        self.assertEqual(st, 200)
        self.assertIn("версия " + updater.current(), page)
        self.assertNotIn("{{", page)


if __name__ == "__main__":
    unittest.main()
