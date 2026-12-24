"""Слияние каналов: дубли по ссылке и названию, запасные ссылки, 18+, нумерация."""
import unittest

from common import sources, tv


class Merge(unittest.TestCase):
    def test_same_url(self):
        out = sources.merge([tv("Первый", "http://a/1.m3u8"), tv("Первый канал", "https://www.a/1.m3u8/", s=["другой"])])
        self.assertEqual(len(out), 1)

    def test_same_name_becomes_alt(self):
        out = sources.merge([tv("Fox (Russia)", "http://a/1.m3u8"), tv("Fox HD", "http://b/2.m3u8")])
        self.assertEqual(len(out), 1)
        self.assertEqual([a["u"] for a in out[0]["alt"]], ["http://b/2.m3u8"])

    def test_other_country_is_other_channel(self):
        self.assertEqual(len(sources.merge([tv("News", "http://a/1", "US"), tv("News", "http://b/2", "FR")])), 2)

    def test_adult_not_merged_by_name(self):
        out = sources.merge([tv("Fox", "http://a/1"), tv("Fox", "http://b/2", ad=1, t=["adult"])])
        self.assertEqual([bool(i.get("ad")) for i in out], [False, True])

    def test_adult_mark_survives_same_url(self):
        out = sources.merge([tv("X", "http://a/1"), tv("Y", "http://a/1", ad=1, t=["adult"])])
        self.assertEqual((len(out), out[0]["ad"], out[0]["t"]), (1, 1, ["adult"]))

    def test_alt_limit(self):
        out = sources.merge([tv("A", f"http://h{i}/x") for i in range(30)])
        self.assertEqual((len(out), len(out[0]["alt"])), (1, sources.MAX_ALT))

    def test_ids_are_indexes(self):
        out = sources.merge([tv(f"K{i}", f"http://a/{i}") for i in range(5)] + [tv("K1", "http://z/1")])
        self.assertEqual([i["id"] for i in out], list(range(5)))


if __name__ == "__main__":
    unittest.main()
