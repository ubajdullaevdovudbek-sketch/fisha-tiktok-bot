import unittest

from scripts.news_scanner import ET, SOURCES, host_allowed, is_recent, legal_screen, media_from_entry, plain_text


class NewsScannerTests(unittest.TestCase):
    def test_only_https_official_hosts_are_accepted(self):
        allowed = ["uza.uz"]
        self.assertTrue(host_allowed("https://uza.uz/ru/posts/1", allowed))
        self.assertTrue(host_allowed("https://www.uza.uz/ru/posts/1", allowed))
        self.assertFalse(host_allowed("http://uza.uz/ru/posts/1", allowed))
        self.assertFalse(host_allowed("https://uza.uz.evil.example/news", allowed))
        self.assertFalse(host_allowed("https://example.com/?next=uza.uz", allowed))

    def test_all_configured_news_feeds_are_russian_and_cover_required_topics(self):
        self.assertTrue(all(source["language"] == "ru" for source in SOURCES))
        categories = {source["category"] for source in SOURCES}
        self.assertTrue({"world", "uzbekistan", "anime"}.issubset(categories))
        names = {source["name"] for source in SOURCES}
        self.assertTrue(any("Kun.uz" in name for name in names))
        self.assertTrue(any("аниме" in name.lower() for name in names))
        feeds = {source["name"]: source["feed_url"] for source in SOURCES}
        kun = next(source for source in SOURCES if "Kun.uz" in source["name"])
        un = next(source for source in SOURCES if "ООН" in source["name"])
        self.assertEqual(kun["feed_url"], "https://kun.uz/news/rss?lang=ru")
        self.assertEqual(un["feed_url"], "https://news.un.org/feed/subscribe/ru/news/all/rss.xml")

    def test_stale_feed_items_are_filtered(self):
        self.assertFalse(is_recent("Mon, 01 Jan 2001 00:00:00 GMT"))
        self.assertTrue(is_recent(""))

    def test_html_is_reduced_to_plain_text(self):
        self.assertEqual(plain_text("<p>Привет <b>мир</b></p>"), "Привет мир")

    def test_rss_media_extraction_keeps_https_images_and_videos(self):
        entry = ET.fromstring(
            '<item><media:thumbnail xmlns:media="urn:media" url="https://cdn.example/image.jpg"/>'
            '<media:content xmlns:media="urn:media" url="https://cdn.example/clip.mp4" medium="video"/>'
            '</item>'
        )
        image_url, video_url = media_from_entry(entry)
        self.assertEqual(image_url, "https://cdn.example/image.jpg")
        self.assertEqual(video_url, "https://cdn.example/clip.mp4")

    def test_legal_screen_warns_about_accusations(self):
        risk, reasons = legal_screen("Чиновник обвиняется в мошенничестве", "")
        self.assertEqual(risk, "high")
        self.assertTrue(reasons)

    def test_legal_screen_marks_sensitive_topics(self):
        risk, reasons = legal_screen("Суд рассмотрел политический конфликт", "")
        self.assertEqual(risk, "medium")
        self.assertTrue(reasons)

    def test_uzbek_accusation_gets_a_legal_warning(self):
        risk, reasons = legal_screen("Shaxs firibgarlikda ayblanmoqda", "")
        self.assertEqual(risk, "high")
        self.assertTrue(reasons)

    def test_normal_item_has_no_warning(self):
        risk, reasons = legal_screen("Открылась новая научная лаборатория", "")
        self.assertEqual(risk, "low")
        self.assertEqual(reasons, [])


if __name__ == "__main__":
    unittest.main()
