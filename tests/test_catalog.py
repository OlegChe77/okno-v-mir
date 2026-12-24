"""Пересборка каталога, 18+, проверка ссылок и их очередь."""
import gzip
import json
import os
import time
import unittest
from unittest import mock

from common import server, sources, tv


def body(gz):
    return json.loads(gzip.decompress(gz))


class Rebuild(unittest.TestCase):
    def setUp(self):
        server.ADULT_URLS = frozenset()
        self.cat = server.Catalog()

    def build(self, *items, error=None):
        def collect():
            if error:
                raise error
            return sources.merge([dict(i) for i in items]), len(items)
        with mock.patch.object(self.cat, "collect", collect):
            return self.cat.build()

    def test_same_content_keeps_version(self):
        self.assertTrue(self.build(tv("A", "http://a")))
        snap = self.cat.snap
        self.assertFalse(self.build(tv("A", "http://a")))
        self.assertIs(self.cat.snap, snap)

    def test_change_gives_new_version(self):
        self.build(tv("A", "http://a"))
        v = self.cat.snap.ver
        self.assertTrue(self.build(tv("A", "http://a"), tv("B", "http://b")))
        self.assertNotEqual(self.cat.snap.ver, v)
        self.assertEqual(body(self.cat.snap.body_gz)["ver"], self.cat.snap.ver)
        self.assertEqual(body(self.cat.snap.body_gz_pub)["ver"], self.cat.snap.ver)

    def test_failure_keeps_old(self):
        self.build(tv("A", "http://a"))
        self.assertFalse(self.build(error=OSError("нет сети")))
        self.assertEqual((len(self.cat.items), self.cat.error), (1, None))

    def test_collapse_keeps_old(self):
        self.build(*[tv(f"K{i}", f"http://a/{i}") for i in range(10)])
        self.assertFalse(self.build(tv("K0", "http://a/0")))
        self.assertEqual(len(self.cat.items), 10)

    def test_first_failure_then_success(self):
        self.build(error=OSError("нет сети"))
        self.assertTrue(self.cat.ready.is_set() and self.cat.error)
        self.assertTrue(self.build(tv("A", "http://a")))
        self.assertIsNone(self.cat.error)

    def test_public_body_hides_adult(self):
        self.build(tv("A", "http://a"), tv("SECRET", "http://x", ad=1, t=["adult"]))
        self.assertNotIn("SECRET", json.dumps(body(self.cat.snap.body_gz_pub)))
        self.assertNotIn("http://x", json.dumps(body(self.cat.snap.body_gz_pub)))
        self.assertEqual([i["id"] for i in body(self.cat.snap.body_gz_pub)["items"]], [0, 1])

    def test_adult_closed_before_catalog_is_shown(self):
        """В момент подмены каталога новые ссылки 18+ уже закрыты, а прежние ещё закрыты."""
        seen, cat = [], self.cat

        class Spy(type(cat)):
            def __setattr__(self, k, v):
                if k == "snap" and v:
                    seen.append(set(server.ADULT_URLS))
                super().__setattr__(k, v)
        cat.__class__ = Spy
        self.build(tv("X", "http://x1", ad=1))
        self.build(tv("Y", "http://y1", ad=1, alt=[{"u": "http://y2", "x": "hls", "s": []}]))
        self.assertEqual(seen, [{"http://x1"}, {"http://x1", "http://y1", "http://y2"}])
        self.assertIn("http://x1", server.ADULT_URLS)

    def test_lost_adult_mark_stays_closed(self):
        self.build(tv("X", "http://x1", ad=1, t=["adult"]), tv("A", "http://a"))
        self.build(tv("X", "http://x1"), tv("A", "http://a", alt=[{"u": "http://b", "x": "hls", "s": []}]))
        x = next(i for i in self.cat.items if i["u"] == "http://x1")
        self.assertEqual(x["ad"], 1)
        self.assertIn("http://x1", server.ADULT_URLS)
        self.assertNotIn("http://a", server.ADULT_URLS)

    def test_adult_alt_does_not_close_plain_channel(self):
        rest = [tv(f"K{i}", f"http://k/{i}") for i in range(5)]
        self.build(tv("X", "http://x1", ad=1), tv("A", "http://a"), *rest)
        self.build(tv("A", "http://a", alt=[{"u": "http://x1", "x": "hls", "s": []}]), *rest)
        self.assertEqual([(i["u"], i.get("ad"), i.get("alt")) for i in self.cat.items][0], ("http://a", None, None))
        self.assertEqual(len(self.cat.items), 6)


class Schedule(unittest.TestCase):
    def test_due(self):
        now = time.time()
        p = os.path.join(server.CACHE, server.MAIN_LIST)
        open(p, "w").close()
        with mock.patch.object(server.CATALOG, "snap", server.Snapshot([tv("A", "http://a", id=0)])):
            os.utime(p, (now - 100, now - 100))
            self.assertFalse(server.catalog_due(now - 7200, now))
            os.utime(p, (now - 2 * server.DAY,) * 2)      # списки старые: пора
            self.assertTrue(server.catalog_due(now - 7200, now))
            self.assertFalse(server.catalog_due(now - 600, now))  # но не чаще раза в час


class Check(unittest.TestCase):
    def setUp(self):
        self.h = server.Health()
        self.h.state = {}
        server._HOST_GATES.clear()
        server.VIEWERS.__init__()
        self.h.WORKERS = self.h.CALM_WORKERS = 4
        patch = mock.patch.object(server, "online", lambda: True)
        patch.start()
        self.addCleanup(patch.stop)

    def items(self, n=6):
        return [dict(tv(f"K{i}", f"http://h{i}/x.m3u8", "US" if i % 2 else "RU"), id=i) for i in range(n)]

    def order(self, items, focus):
        q = server.CheckQueue([(i, v, False) for i in items for v in server.variants(i)], focus)
        out = []
        while (e := q.pop()) is not None:
            out.append(e[0]["u"])
            e[1].leave()
        return out

    def test_favorites_then_country_then_rest(self):
        got = self.order(self.items(), (frozenset(["http://h3/x.m3u8"]), "RU"))
        self.assertEqual(got[0], "http://h3/x.m3u8")
        self.assertEqual(set(got[1:4]), {"http://h0/x.m3u8", "http://h2/x.m3u8", "http://h4/x.m3u8"})
        self.assertEqual(len(got), 6)

    def test_refocus_in_progress(self):
        q = server.CheckQueue([(i, i, False) for i in self.items()], (frozenset(), ""))
        q.pop()[1].leave()
        q.refocus((frozenset(["http://h5/x.m3u8"]), ""))
        self.assertEqual(q.pop()[0]["u"], "http://h5/x.m3u8")
        self.assertEqual(q.left, 4)

    def test_busy_host_does_not_block_others(self):
        items = [tv(f"A{i}", f"http://slow/{i}") for i in range(10)] + [tv("B", "http://fast/1")]
        q = server.CheckQueue([(i, i, False) for i in items], (frozenset(), ""))
        got = [q.pop() for _ in range(8)]
        self.assertIn("http://fast/1", [g[0]["u"] for g in got if g != "wait"])
        self.assertEqual(got[-1], "wait")   # не больше 6 сразу на один хост

    def test_watched_host_waits(self):
        items = [tv("A", "http://seen/1"), tv("B", "http://seen/2"), tv("C", "http://other/1")]
        server.VIEWERS.touch("http://seen/live.m3u8")
        q = server.CheckQueue([(items[0], items[0], True), (items[1], items[1], False), (items[2], items[2], True)], (frozenset(), ""))
        self.assertEqual(q.pop()[0]["u"], "http://other/1")
        v, gate, calm = q.pop()                      # проверявшуюся пропустили, новую — спокойно
        self.assertEqual((v["u"], calm, q.skipped), ("http://seen/2", True, 1))
        self.assertIsNone(q.pop())

    def test_run_marks_and_bumps_stamp(self):
        items = self.items()
        self.h._probe_once = lambda it, hd: (it["u"] != "http://h1/x.m3u8", "", False)
        was = self.h.stamp
        time.sleep(0.002)
        self.assertTrue(self.h.run(items))
        s = self.h.summary(items)
        self.assertEqual((sorted(s["ok"]), s["bad"], s["running"]), ([0, 2, 3, 4, 5], [1], False))
        self.assertNotEqual(self.h.stamp, was)
        self.assertEqual(self.h.due(items), [])

    def test_lost_internet_restores_marks(self):
        items = self.items(40)
        old = int(time.time()) - server.DAY
        self.h.state = {i["u"]: [1, old, ""] for i in items[:-1]}   # последняя — новая, без отметки
        before = dict(self.h.state)
        self.h.STREAK = 10
        self.h._probe_once = lambda it, hd: (False, "", False)
        with mock.patch.object(server, "online", side_effect=[True] + [False] * 50):
            self.assertFalse(self.h.run(items))
        self.assertEqual(self.h.state, before)
        self.assertFalse(self.h.running)

    def test_dead_links_while_online_are_marked(self):
        items = self.items(40)
        self.h.STREAK = 10
        self.h._probe_once = lambda it, hd: (False, "", False)
        self.assertTrue(self.h.run(items))
        self.assertEqual(len(self.h.summary(items)["bad"]), 40)

    def test_summary_hides_adult(self):
        items = [dict(tv("A", "http://a"), id=0), dict(tv("X", "http://x", ad=1), id=1)]
        self.h.state = {"http://a": [1, 1, ""], "http://x": [1, 1, ""]}
        self.assertEqual(self.h.summary(items)["ok"], [0])
        self.assertEqual(self.h.summary(items, True)["ok"], [0, 1])


if __name__ == "__main__":
    unittest.main()
