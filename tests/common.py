"""Общее для тестов: программа копируется во временную папку, поэтому настоящие cache/ и аккаунты не участвуют."""
import atexit
import glob
import importlib
import os
import shutil
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = tempfile.mkdtemp(prefix="okno-test-")
atexit.register(shutil.rmtree, BASE, ignore_errors=True)
TMP = os.path.join(BASE, "Окно в мир")  # пробел и кириллица в пути — как у людей
os.makedirs(TMP)
for f in glob.glob(os.path.join(REPO, "*.py")) + [os.path.join(REPO, n) for n in ("index.html", "help.html", "VERSION", "rostv.json")]:
    shutil.copy2(f, TMP)
shutil.copytree(os.path.join(REPO, "vendor"), os.path.join(TMP, "vendor"))
sys.path.insert(0, TMP)

server = importlib.import_module("server")
sources = importlib.import_module("sources")
updater = importlib.import_module("updater")
assert os.path.dirname(os.path.abspath(server.__file__)) == TMP
server.log = lambda *a: None
updater._log = lambda *a: None


def tv(name, url, c="RU", **kw):
    return dict({"k": "tv", "n": name, "c": c, "cn": c, "u": url, "x": "hls", "s": ["тест"], "t": ["news"]}, **kw)
