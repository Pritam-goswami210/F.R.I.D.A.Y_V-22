"""Offline tests for the topic photograph pipeline (core.topic_images).

No network: article parsing, licence gating, credit formatting and the disk
cache are exercised with fixtures and a stubbed HTTP layer.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import topic_images as ti


SAMPLE_HTML = """
<table class="infobox"><tr><td class="infobox-image">
<figure><img src="//upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Example_photo.jpg/640px-Example_photo.jpg"
 data-file-width="1200"><figcaption>A real photograph of the subject.</figcaption></figure>
</td></tr></table>
<figure><img src="//upload.wikimedia.org/wikipedia/commons/thumb/c/cd/Small_one.png/300px-Small_one.png"
 data-file-width="300"><figcaption>Too small.</figcaption></figure>
<figure><img src="//upload.wikimedia.org/wikipedia/commons/2/2e/Another_Study_12.30.05.png"
 data-file-width="900">
</figure>
<figure><img src="//upload.wikimedia.org/wikipedia/commons/1/11/Logo.svg"
 data-file-width="900"><figcaption>Not a photograph.</figcaption></figure>
"""


class FileExtractionTests(unittest.TestCase):
    def test_extracts_commons_figures_with_captions(self):
        files = ti._files(SAMPLE_HTML, key=None)
        self.assertEqual([f for f, _ in files],
                         ["Example_photo.jpg", "Another_Study_12.30.05.png"])
        self.assertEqual(files[0][1], "A real photograph of the subject.")
        # Caption falls back to the prettified file name (ITACHI's Named()).
        self.assertEqual(files[1][1], "Another Study")

    def test_key_filters_files_to_the_asked_member(self):
        self.assertEqual(ti._files(SAMPLE_HTML, key="5080"), [])
        html = SAMPLE_HTML.replace("Example_photo.jpg", "RTX_5080_front.png")
        self.assertEqual(ti._files(html, key="5080")[0][0], "RTX_5080_front.png")

    def test_missing_words_detect_the_member_the_title_lacks(self):
        self.assertEqual(ti._missing("NVIDIA RTX 5080", "GeForce RTX 50 series"), ["5080"])
        self.assertEqual(ti._missing("Charlie Chaplin", "Charlie Chaplin"), [])

    def test_named_strips_extensions_and_timestamps(self):
        self.assertEqual(ti._named("Clip_00.02.11.124.png"), "Clip")


class LicenseAndCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)
        patcher = mock.patch.object(ti, "_CACHE_DIR", self.cache)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def info(licence="CC BY 4.0", artist="Jane Doe", width=1600, url="https://x/thumb.jpg"):
        return {
            "width": width,
            "url": url,
            "thumburl": url,
            "extmetadata": {
                "LicenseShortName": {"value": licence},
                "Artist": {"value": "<a href=''>Jane Doe</a>"},
            },
        }

    def test_non_reusable_licence_is_refused_without_download(self):
        with mock.patch.object(ti, "_request") as req:
            self.assertIsNone(ti._keep("x.jpg", self.info(licence="Fair use")))
            req.assert_not_called()

    def test_keep_downloads_once_then_serves_from_disk(self):
        payload = b"\xff\xd8" + b"0" * 2000
        with mock.patch.object(ti, "_request", return_value=payload) as req:
            first = ti._keep("Photo_One.jpg", self.info())
            second = ti._keep("Photo_One.jpg", self.info())  # same file twice
        self.assertEqual(req.call_count, 1, "thumbnail must be cached on disk")
        self.assertTrue((self.cache / first["src"].split("/")[1]).is_file())
        self.assertEqual(first["src"], second["src"])
        self.assertIn("Photo: Jane Doe, CC BY 4.0, Wikimedia Commons", first["credit"])

    def test_small_originals_are_refused(self):
        with mock.patch.object(ti, "_request") as req:
            self.assertIsNone(ti._keep("x.jpg", self.info(width=478)))
            req.assert_not_called()

    def test_doubled_artist_is_printed_once(self):
        # Commons lists some authors twice back to back ("A A").
        info = self.info()
        info["extmetadata"]["Artist"]["value"] = "Unknown authorUnknown author"
        with mock.patch.object(ti, "_request", return_value=b"\xff\xd8" + b"0" * 2000):
            credit = ti._keep("Photo_Dup.jpg", info)["credit"]
        self.assertEqual(credit, "Photo: Unknown author, CC BY 4.0, Wikimedia Commons")


class FetchBehaviourTests(unittest.TestCase):
    def setUp(self):
        # Module-level memo and offline back-off leak between tests otherwise.
        ti._memo.clear()
        ti._offline_until = 0.0
        self.addCleanup(ti._memo.clear)

    def test_blank_and_tiny_topics_skip_the_network(self):
        with mock.patch.object(ti, "_request") as req:
            self.assertEqual(ti.fetch(""), [])
            self.assertEqual(ti.fetch("AI"), [])
            req.assert_not_called()

    def test_network_failure_returns_no_images_and_backs_off(self):
        import urllib.error
        with mock.patch.object(ti, "_json",
                               side_effect=urllib.error.URLError("down")):
            self.assertEqual(ti.fetch("Charlie Chaplin"), [])
        with mock.patch.object(ti, "_json") as j:
            self.assertEqual(ti.fetch("Charlie Chaplin"), [])
            j.assert_not_called()  # offline back-off avoids repeated stalls

    def test_success_is_memoised(self):
        pictures = [{"src": f"fetch/{i}.jpg", "caption": "c", "credit": "p"}
                    for i in range(ti.MAX_IMAGES)]
        with mock.patch.object(ti, "_look", return_value=("T", "<p>x</p>", None)), \
                mock.patch.object(ti, "_keep_all", return_value=pictures) as keep:
            self.assertEqual(ti.fetch("Charlie Chaplin"), pictures)
            self.assertEqual(ti.fetch("Charlie Chaplin"), pictures)
            keep.assert_called_once()

    def test_compact_topic_retries_the_spaced_search(self):
        # "rtx5080" finds nothing on Wikipedia; "rtx 5080" does, so the
        # lookup must retry the words the way a reader would type them.
        empty = {"query": {"search": []}}
        hit = {"query": {"search": [{"title": "GeForce RTX 50 series"}]}}
        page = {"parse": {"title": "GeForce RTX 50 series", "text": "<p>x</p>"}}
        with mock.patch.object(ti, "_json", side_effect=[empty, hit, page]) as j:
            looked = ti._look("rtx5080")
        self.assertEqual(looked[0], "GeForce RTX 50 series")
        self.assertEqual(j.call_count, 3)  # search, spaced search, parse
        self.assertNotEqual(j.call_args_list[0].args[0], j.call_args_list[1].args[0])


if __name__ == "__main__":
    unittest.main()
