import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, features

# The queue script reads its environment at import time.
os.environ.setdefault("WORKER_API_URL", "https://worker.example")
os.environ.setdefault("WORKER_API_SECRET", "test-secret")
os.environ.setdefault("BOT_TOKEN", "123:test-token")
os.environ.setdefault("CHANNEL_ID", "@test-channel")

from scripts.process_queue import publish_photos
from app.photo_validation import validate_telegram_photo


class FakeResponse:
    status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return {"ok": True, "result": []}


class TelegramPhotoPublishTests(unittest.TestCase):
    def make_photos(self, folder, count):
        paths = []
        for index in range(count):
            path = Path(folder) / f"{index + 1:03}.jpg"
            Image.new("RGB", (32, 24), (index, 0, 0)).save(path, format="JPEG")
            paths.append(path)
        return paths

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_single_photo_uses_send_photo(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 1)
            publish_photos(photos, "caption")
        self.assertTrue(post.call_args.args[0].endswith("/sendPhoto"))
        self.assertEqual(post.call_args.kwargs["data"]["caption"], "caption")

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_two_photos_use_one_media_group_with_first_caption(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            publish_photos(self.make_photos(tmp, 2), "caption")
        self.assertTrue(post.call_args.args[0].endswith("/sendMediaGroup"))
        media = json.loads(post.call_args.kwargs["data"]["media"])
        self.assertEqual(len(media), 2)
        self.assertEqual(media[0]["caption"], "caption")
        self.assertNotIn("caption", media[1])

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_more_than_ten_photos_split_into_groups(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            publish_photos(self.make_photos(tmp, 12), "caption")
        self.assertEqual(post.call_count, 2)
        first = json.loads(post.call_args_list[0].kwargs["data"]["media"])
        second = json.loads(post.call_args_list[1].kwargs["data"]["media"])
        self.assertEqual(len(first), 10)
        self.assertEqual(len(second), 2)
        self.assertEqual(first[0]["caption"], "caption")
        self.assertNotIn("caption", second[0])

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_oversized_photo_is_rejected_before_upload(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp) / "large.jpg"
            with photo.open("wb") as output:
                output.truncate(10 * 1024 * 1024 + 1)
            with self.assertRaisesRegex(RuntimeError, "10 MB"):
                publish_photos([photo], "")
        post.assert_not_called()

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_dimension_sum_over_10000_rejected_before_any_upload(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            valid = self.make_photos(tmp, 1)[0]
            invalid = Path(tmp) / "too-large-dimensions.jpg"
            Image.new("RGB", (5001, 5000)).save(invalid, format="JPEG")
            with self.assertRaisesRegex(RuntimeError, "10,000-pixel"):
                publish_photos([valid, invalid], "")
        post.assert_not_called()

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_aspect_ratio_over_20_rejected_before_upload(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp) / "panorama.jpg"
            Image.new("RGB", (2100, 100)).save(photo, format="JPEG")
            with self.assertRaisesRegex(RuntimeError, "20:1"):
                publish_photos([photo], "")
        post.assert_not_called()

    def test_webp_photo_passes_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp) / "photo.webp"
            Image.new("RGB", (40, 30), (20, 80, 120)).save(photo, format="WEBP")
            validate_telegram_photo(photo)

    @unittest.skipUnless(features.check("avif"), "Pillow AVIF codec is unavailable")
    def test_avif_photo_passes_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp) / "photo.avif"
            Image.new("RGB", (40, 30), (20, 80, 120)).save(photo, format="AVIF")
            validate_telegram_photo(photo)

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_corrupt_image_rejected_before_upload(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            photo = Path(tmp) / "broken.jpg"
            photo.write_bytes(b"not an image")
            with self.assertRaisesRegex(RuntimeError, "unreadable"):
                publish_photos([photo], "")
        post.assert_not_called()

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_telegram_api_error_is_reported(self, post):
        response = FakeResponse()
        response.json = lambda: {"ok": False, "description": "bad album"}
        post.return_value = response
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "bad album"):
                publish_photos(self.make_photos(tmp, 2), "")


    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_eleven_photos_use_album_of_ten_then_single_photo(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 11)
            publish_photos(photos, "caption")
        self.assertEqual(post.call_count, 2)
        first_url = post.call_args_list[0].args[0]
        second_url = post.call_args_list[1].args[0]
        self.assertTrue(first_url.endswith("/sendMediaGroup"))
        self.assertTrue(second_url.endswith("/sendPhoto"))
        first_media = json.loads(post.call_args_list[0].kwargs["data"]["media"])
        self.assertEqual(len(first_media), 10)
        self.assertEqual(first_media[0]["caption"], "caption")
        self.assertEqual(post.call_args_list[1].kwargs["data"]["caption"], "")

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_photo_batches_preserve_filename_order(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 12)
            publish_photos(photos, "caption")
        uploaded = []
        for call in post.call_args_list:
            if call.args[0].endswith("/sendMediaGroup"):
                media = json.loads(call.kwargs["data"]["media"])
                uploaded.extend(item["media"] for item in media)
            else:
                uploaded.append("single-photo")
        self.assertEqual(len(uploaded), 12)
        expected_names = [f"{index:03}.jpg" for index in range(1, 13)]
        actual_names = []
        for call in post.call_args_list:
            for _field, file_tuple in call.kwargs["files"]:
                actual_names.append(file_tuple[0])
        self.assertEqual(actual_names, expected_names)
        first = json.loads(post.call_args_list[0].kwargs["data"]["media"])
        second = json.loads(post.call_args_list[1].kwargs["data"]["media"])
        self.assertEqual([item["media"] for item in first], [f"attach://photo{i}" for i in range(10)])
        self.assertEqual([item["media"] for item in second], ["attach://photo0", "attach://photo1"])

    @patch("scripts.process_queue._is_native_live_photo_compatible", return_value=False)
    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_single_live_photo_uses_send_video_when_native_constraints_fail(self, post, compatible):
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 1)
            video = Path(tmp) / "liveclip_001.mp4"
            video.write_bytes(b"\\x00\\x00\\x00\\x18ftypisom0000")
            publish_photos(photos, "moving caption", live_videos={1: video})
        self.assertTrue(post.call_args.args[0].endswith("/sendVideo"))
        self.assertEqual(post.call_args.kwargs["data"]["caption"], "moving caption")
        self.assertEqual(post.call_args.kwargs["data"]["supports_streaming"], "true")
        self.assertIn("video", [item[0] for item in post.call_args.kwargs["files"]])

    @patch("scripts.process_queue._is_native_live_photo_compatible", return_value=True)
    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_single_compatible_live_photo_uses_native_send_live_photo(self, post, compatible):
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 1)
            video = Path(tmp) / "liveclip_001.mp4"
            video.write_bytes(b"\\x00\\x00\\x00\\x18ftypisom0000")
            publish_photos(photos, "native caption", live_videos={1: video})
        self.assertTrue(post.call_args.args[0].endswith("/sendLivePhoto"))
        self.assertEqual(post.call_args.kwargs["data"]["live_photo"], "attach://livevideo")
        self.assertEqual(post.call_args.kwargs["data"]["photo"], "attach://livephoto")
        self.assertEqual(post.call_args.kwargs["data"]["caption"], "native caption")
        self.assertEqual([item[0] for item in post.call_args.kwargs["files"]], ["livevideo", "livephoto"])

    @patch("scripts.process_queue._is_native_live_photo_compatible", return_value=True)
    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_native_live_photo_can_be_part_of_a_mixed_album(self, post, compatible):
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 2)
            video = Path(tmp) / "liveclip_002.mp4"
            video.write_bytes(b"\\x00\\x00\\x00\\x18ftypisom0000")
            publish_photos(photos, "caption", live_videos={2: video})
        media = json.loads(post.call_args.kwargs["data"]["media"])
        self.assertEqual([item["type"] for item in media], ["photo", "live_photo"])
        self.assertEqual(media[1]["media"], "attach://video1")
        self.assertEqual(media[1]["photo"], "attach://photo1")
        self.assertEqual(
            [item[0] for item in post.call_args.kwargs["files"]],
            ["photo0", "video1", "photo1"],
        )

    @patch("scripts.process_queue._is_native_live_photo_compatible", return_value=True)
    @patch("scripts.process_queue.requests.post")
    def test_unsupported_send_live_photo_falls_back_to_send_video(self, post, compatible):
        rejected = FakeResponse()
        rejected.json = lambda: {"ok": False, "description": "Method sendLivePhoto not found"}
        post.side_effect = [rejected, FakeResponse()]
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 1)
            video = Path(tmp) / "liveclip_001.mp4"
            video.write_bytes(b"\\x00\\x00\\x00\\x18ftypisom0000")
            publish_photos(photos, "caption", live_videos={1: video})
        self.assertEqual(post.call_count, 2)
        self.assertTrue(post.call_args_list[0].args[0].endswith("/sendLivePhoto"))
        self.assertTrue(post.call_args_list[1].args[0].endswith("/sendVideo"))

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_live_and_static_slides_are_sent_as_mixed_telegram_album(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 2)
            video = Path(tmp) / "liveclip_002.mp4"
            video.write_bytes(b"\\x00\\x00\\x00\\x18ftypisom0000")
            publish_photos(photos, "caption", live_videos={2: video})
        self.assertTrue(post.call_args.args[0].endswith("/sendMediaGroup"))
        media = json.loads(post.call_args.kwargs["data"]["media"])
        self.assertEqual([item["type"] for item in media], ["photo", "video"])
        self.assertEqual(media[0]["caption"], "caption")
        self.assertTrue(media[1]["supports_streaming"])
        self.assertEqual(
            [entry[0] for entry in post.call_args.kwargs["files"]],
            ["photo0", "video1"],
        )

    @patch("scripts.process_queue.requests.post", return_value=FakeResponse())
    def test_missing_live_video_falls_back_to_static_photo(self, post):
        with tempfile.TemporaryDirectory() as tmp:
            publish_photos(self.make_photos(tmp, 1), "caption", live_videos={})
        self.assertTrue(post.call_args.args[0].endswith("/sendPhoto"))
        self.assertIn("photo", [item[0] for item in post.call_args.kwargs["files"]])

    @patch("scripts.process_queue._is_native_live_photo_compatible", return_value=True)
    @patch("scripts.process_queue.requests.post")
    def test_unsupported_live_photo_album_falls_back_to_video_and_photo_group(self, post, compatible):
        rejected = FakeResponse()
        rejected.json = lambda: {"ok": False, "description": "Unsupported live_photo media type"}
        post.side_effect = [rejected, FakeResponse()]
        with tempfile.TemporaryDirectory() as tmp:
            photos = self.make_photos(tmp, 2)
            video = Path(tmp) / "liveclip_002.mp4"
            video.write_bytes(b"\\x00\\x00\\x00\\x18ftypisom0000")
            publish_photos(photos, "caption", live_videos={2: video})
        self.assertEqual(post.call_count, 2)
        first_media = json.loads(post.call_args_list[0].kwargs["data"]["media"])
        fallback_media = json.loads(post.call_args_list[1].kwargs["data"]["media"])
        self.assertEqual(first_media[1]["type"], "live_photo")
        self.assertEqual([item["type"] for item in fallback_media], ["photo", "video"])


if __name__ == "__main__":
    unittest.main()
