import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.tiktok_photos import (
    download_tiktok_live_photo_videos,
    download_tiktok_photos,
    extract_live_photo_video_urls,
    find_tiktok_audio_track,
    is_tiktok_photo_url,
)


class TikTokPhotoTests(unittest.TestCase):
    def test_detects_photo_path_only_on_tiktok_https_hosts(self):
        self.assertTrue(is_tiktok_photo_url("https://www.tiktok.com/@user/photo/123"))
        self.assertTrue(is_tiktok_photo_url("https://m.tiktok.com/@user/photo/123"))
        self.assertFalse(is_tiktok_photo_url("https://www.tiktok.com/@user/video/123"))
        self.assertFalse(is_tiktok_photo_url("https://example.com/@user/photo/123"))
        self.assertFalse(is_tiktok_photo_url("https://tiktok.com.example.org/@user/photo/123"))
        self.assertFalse(is_tiktok_photo_url("http://www.tiktok.com/@user/photo/123"))

    def test_download_rejects_non_tiktok_photo_url_before_running_gallery_dl(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos.subprocess.run") as runner:
                with self.assertRaisesRegex(RuntimeError, "HTTPS TikTok Photo Mode URL"):
                    download_tiktok_photos("https://example.com/@u/photo/1", Path(tmp))
        runner.assert_not_called()

    def test_downloads_and_sorts_images_by_slide_number(self):
        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(command, **kwargs):
            folder = Path(command[command.index("--directory") + 1])
            (folder / "002.jpg").write_bytes(b"second")
            (folder / "001.jpg").write_bytes(b"first")
            (folder / "soundtrack.m4a").write_bytes(b"audio")
            (folder / "notes.txt").write_text("ignore")
            return Result()

        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos.subprocess.run", side_effect=fake_run) as runner:
                photos = download_tiktok_photos("https://www.tiktok.com/@u/photo/1", Path(tmp))
            self.assertEqual([p.name for p in photos], ["001.jpg", "002.jpg"])
            command = runner.call_args.args[0]
            self.assertIn("{num:03}.{extension}", command)
            self.assertIn("extractor.tiktok.photos=true", command)
            self.assertIn("extractor.tiktok.audio=true", command)
            self.assertEqual(find_tiktok_audio_track(Path(tmp)).name, "soundtrack.m4a")

    def test_audio_track_lookup_returns_none_when_photo_has_no_soundtrack(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "001.jpg").write_bytes(b"image")
            self.assertIsNone(find_tiktok_audio_track(Path(tmp)))

    def test_raises_when_gallery_dl_fails(self):
        class Result:
            returncode = 1
            stdout = ""
            stderr = "private post"

        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos.subprocess.run", return_value=Result()):
                with self.assertRaisesRegex(RuntimeError, "private post"):
                    download_tiktok_photos("https://www.tiktok.com/@u/photo/1", Path(tmp))

    def test_retries_transient_gallery_dl_failure(self):
        class Failed:
            returncode = 1
            stdout = ""
            stderr = "HTTP Error 503: service unavailable"

        class Success:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(command, **kwargs):
            if fake_run.calls == 0:
                fake_run.calls += 1
                return Failed()
            folder = Path(command[command.index("--directory") + 1])
            (folder / "001.jpg").write_bytes(b"image")
            return Success()
        fake_run.calls = 0

        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos.subprocess.run", side_effect=fake_run) as runner, \
                 patch("app.tiktok_photos.time.sleep"):
                photos = download_tiktok_photos("https://www.tiktok.com/@u/photo/1", Path(tmp))
        self.assertEqual([photo.name for photo in photos], ["001.jpg"])
        self.assertEqual(runner.call_count, 2)

    def test_does_not_retry_private_post(self):
        class Failed:
            returncode = 1
            stdout = ""
            stderr = "private post"

        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos.subprocess.run", return_value=Failed()) as runner:
                with self.assertRaisesRegex(RuntimeError, "private"):
                    download_tiktok_photos("https://www.tiktok.com/@u/photo/1", Path(tmp))
        self.assertEqual(runner.call_count, 1)

    def test_retries_gallery_dl_timeout_then_reports_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos.subprocess.run", side_effect=subprocess.TimeoutExpired("gallery-dl", 180)) as runner, \
                 patch("app.tiktok_photos.time.sleep"):
                with self.assertRaisesRegex(RuntimeError, "3 attempts.*timed out"):
                    download_tiktok_photos("https://www.tiktok.com/@u/photo/1", Path(tmp))
        self.assertEqual(runner.call_count, 3)

    def test_raises_when_no_images_returned(self):
        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos.subprocess.run", return_value=Result()):
                with self.assertRaisesRegex(RuntimeError, "no images"):
                    download_tiktok_photos("https://www.tiktok.com/@u/photo/1", Path(tmp))

    def test_extracts_video_url_from_live_photo_slide_and_ignores_static_slides(self):
        item = {
            "imagePost": {
                "images": [
                    {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/photo.jpg"]},
                     "video": {"playAddr": {"urlList": ["https://v16m.tiktokcdn.com/live.mp4"]}}},
                    {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/still.jpg"]}},
                ]
            }
        }
        self.assertEqual(
            extract_live_photo_video_urls(item),
            {1: "https://v16m.tiktokcdn.com/live.mp4"},
        )

    def test_live_photo_video_extractor_ignores_non_tiktok_urls(self):
        item = {"imagePost": {"images": [{"video": {"playAddr": "https://example.com/not-video.mp4"}}]}}
        self.assertEqual(extract_live_photo_video_urls(item), {})

    def test_download_live_photo_video_map_keeps_slide_indices(self):
        item = {
            "imagePost": {
                "images": [
                    {"video": {"playAddr": {"urlList": ["https://v16m.tiktokcdn.com/one.mp4"]}}},
                    {},
                    {"video": {"play_addr": {"url_list": ["https://v16m.tiktokcdn.com/three.mp4"]}}},
                ]
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos._fetch_tiktok_post_item", return_value=item), \
                 patch("app.tiktok_photos._download_live_video", side_effect=lambda url, path, max_mb: path):
                result = download_tiktok_live_photo_videos(
                    "https://www.tiktok.com/@u/photo/123", Path(tmp)
                )
        self.assertEqual(list(result), [1, 3])
        self.assertEqual(result[3].name, "liveclip_003.mp4")

    def test_live_photo_metadata_failure_returns_empty_map_for_static_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("app.tiktok_photos._fetch_tiktok_post_item", side_effect=RuntimeError("blocked")):
                result = download_tiktok_live_photo_videos(
                    "https://www.tiktok.com/@u/photo/123", Path(tmp)
                )
        self.assertEqual(result, {})

    def test_live_photo_clips_are_not_mistaken_for_soundtrack(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "liveclip_001.mp4").write_bytes(b"video")
            Path(tmp, "soundtrack.m4a").write_bytes(b"audio")
            self.assertEqual(find_tiktok_audio_track(Path(tmp)).name, "soundtrack.m4a")

    def test_extracts_single_live_photo_from_image_info_payload(self):
        item = {
            "images": [{"url_list": ["https://p16-sign.tiktokcdn.com/still.jpg"]}],
            "image_info": {
                "live_photo": {
                    "video": {
                        "play_addr": {
                            "url_list": ["https://v26-web.douyinvod.com/live.mp4"]
                        }
                    }
                }
            },
        }
        self.assertEqual(
            extract_live_photo_video_urls(item),
            {1: "https://v26-web.douyinvod.com/live.mp4"},
        )

    def test_extracts_live_photo_clip_type_from_bitrate_list(self):
        item = {
            "images": [
                {},
                {
                    "clipType": 5,
                    "video": {
                        "bitRateList": [
                            {"playAddr": [{"src": "https://v26-web.douyinvod.com/slide2.mp4"}]}
                        ]
                    },
                },
            ]
        }
        self.assertEqual(
            extract_live_photo_video_urls(item),
            {2: "https://v26-web.douyinvod.com/slide2.mp4"},
        )

    def test_fetches_live_photo_post_metadata_from_canonical_video_route(self):
        class PageResponse:
            text = (
                '<html><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" '
                'type="application/json">{"__DEFAULT_SCOPE__":{"webapp.video-detail":'
                '{"itemInfo":{"itemStruct":{"imagePost":{"images":[{"video":'
                '{"playAddr":"https://v16m.tiktokcdn.com/clip.mp4"}}]}}}}}}</script></html>'
            )
            def raise_for_status(self):
                return None

        with patch("app.tiktok_photos.requests.get", return_value=PageResponse()) as get:
            from app.tiktok_photos import _fetch_tiktok_post_item
            item = _fetch_tiktok_post_item("https://www.tiktok.com/@u/photo/123?share=1")
        self.assertIn("/video/123", get.call_args.args[0])
        self.assertEqual(
            extract_live_photo_video_urls(item),
            {1: "https://v16m.tiktokcdn.com/clip.mp4"},
        )


    def test_extracts_only_moving_slides_from_four_item_mixed_album(self):
        item = {
            "imagePost": {
                "images": [
                    {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/one.jpg"]}},
                    {
                        "imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/two.jpg"]},
                        "video": {"playAddr": {"urlList": ["https://v16m.tiktokcdn.com/two.mp4"]}},
                    },
                    {
                        "imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/three.jpg"]},
                        "livePhoto": {"play_addr": {"url_list": ["https://v16m.tiktokcdn.com/three.mp4"]}},
                    },
                    {"imageURL": {"urlList": ["https://p16-sign.tiktokcdn.com/four.jpg"]}},
                ]
            }
        }
        self.assertEqual(
            extract_live_photo_video_urls(item),
            {
                2: "https://v16m.tiktokcdn.com/two.mp4",
                3: "https://v16m.tiktokcdn.com/three.mp4",
            },
        )


if __name__ == "__main__":
    unittest.main()
