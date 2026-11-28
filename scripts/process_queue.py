import json
import mimetypes
import os
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urljoin

import requests
import yt_dlp

from app.audio import extract_audio_mp3
from app.photo_validation import validate_telegram_photo
from app.queue_runner import process_batch
from app.tiktok_photos import (
    download_tiktok_live_photo_videos,
    download_tiktok_photos,
    find_tiktok_audio_track,
    is_tiktok_photo_url,
    resolve_tiktok_url,
)
from scripts.process_audio_queue import process_one as process_audio_for_video


API_URL = os.environ["WORKER_API_URL"].rstrip("/")
API_SECRET = os.environ["WORKER_API_SECRET"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = os.environ["CHANNEL_ID"]
MAX_VIDEO_MB = int(os.getenv("MAX_VIDEO_MB", "48"))
MAX_JOBS_PER_RUN = max(1, min(10, int(os.getenv("MAX_JOBS_PER_RUN", "5"))))


def api(path: str, payload=None):
    response = requests.post(
        urljoin(API_URL + "/", path.lstrip("/")),
        headers={"Authorization": f"Bearer {API_SECRET}"},
        json=payload or {},
        timeout=30,
    )
    if response.status_code == 204:
        return None
    response.raise_for_status()
    data = response.json()
    if isinstance(data, dict) and data.get("ok") is False:
        raise RuntimeError(data.get("error", f"Worker API {path} failed"))
    return data


def telegram_file(file_id: str, target: Path) -> None:
    info = requests.get(
        f"https://api.telegram.org/bot{BOT_TOKEN}/getFile",
        params={"file_id": file_id},
        timeout=30,
    )
    info.raise_for_status()
    data = info.json()
    if not data.get("ok"):
        raise RuntimeError("Telegram getFile failed")
    file_path = data["result"]["file_path"]
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    with requests.get(url, stream=True, timeout=120) as response:
        response.raise_for_status()
        with target.open("wb") as output:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    output.write(chunk)


def download_tiktok(url: str, folder: Path):
    options = {
        "outtmpl": str(folder / "%(id)s.%(ext)s"),
        "format": "mp4/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "max_filesize": MAX_VIDEO_MB * 1024 * 1024,
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
        path = Path(ydl.prepare_filename(info))
        if not path.exists():
            path = path.with_suffix(".mp4")
        if not path.exists():
            files = list(folder.glob("*"))
            if not files:
                raise FileNotFoundError("Downloaded video not found")
            path = files[0]
        return path, info


def make_caption(caption: str, author: str) -> str:
    parts = []
    if caption.strip():
        parts.append(caption.strip())
    if author.strip():
        parts.append(f"Автор оригинала: {author.strip()}")
    parts.append("Источник: TikTok")
    return "\n\n".join(parts)[:1024]


def publish(path: Path, caption: str, before_send=None):
    if path.stat().st_size > MAX_VIDEO_MB * 1024 * 1024:
        raise RuntimeError(f"Видео превышает лимит {MAX_VIDEO_MB} МБ")
    if before_send:
        before_send()
    with path.open("rb") as video:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
            data={"chat_id": CHANNEL_ID, "caption": caption, "supports_streaming": "true"},
            files={"video": (path.name, video, "video/mp4")},
            timeout=300,
        )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram sendVideo failed"))


def publish_audio(mp3_path: Path, title: str):
    """Send an extracted MP3 as a separate Telegram audio message."""
    if mp3_path.stat().st_size > 50 * 1024 * 1024:
        raise RuntimeError("Extracted MP3 exceeds Telegram's 50 MB audio limit")
    with mp3_path.open("rb") as audio:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendAudio",
            data={"chat_id": CHANNEL_ID, "title": title[:64] or "TikTok audio", "performer": "TikTok"},
            files={"audio": (mp3_path.name, audio, "audio/mpeg")},
            timeout=300,
        )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram sendAudio failed"))


def publish_audio_best_effort(video_path: Path, folder: Path, title: str):
    """Extract and send audio after video publication; audio errors never fail the job."""
    try:
        mp3_path = extract_audio_mp3(video_path, folder / "audio.mp3")
        publish_audio(mp3_path, title)
        print(f"Published separate MP3 audio: {mp3_path.stat().st_size} bytes")
    except Exception as exc:
        print(f"Audio extraction/publication skipped; video is already published: {exc}")


def _is_native_live_photo_compatible(video_path: Path) -> bool:
    """Telegram native Live Photo accepts an MP4 fragment up to 10 seconds/10 MB."""
    if video_path.stat().st_size > 10 * 1024 * 1024:
        return False
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        duration = float(probe.stdout.strip()) if probe.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return duration is not None and 0 < duration <= 10


def _telegram_post(method: str, data: dict, files: list[tuple]):
    response = requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=data,
        files=files,
        timeout=300,
    )
    try:
        result = response.json()
    except ValueError:
        response.raise_for_status()
        raise RuntimeError(f"Telegram API {method} returned a non-JSON response")
    if not result.get("ok"):
        raise RuntimeError(result.get("description", f"Telegram API {method} failed"))
    response.raise_for_status()
    return result


def _send_legacy_video_or_photo_group(batch, caption: str, offset: int):
    """Compatibility fallback: publish Live Photo clips as ordinary videos."""
    media = []
    files = []
    for index, (photo_path, video_path, kind) in enumerate(batch):
        if kind == "live_photo":
            kind = "video"
        if kind == "video":
            attach_name = f"video{index}"
            item = {"type": "video", "media": f"attach://{attach_name}", "supports_streaming": True}
            mime = "video/mp4"
            path = video_path
        else:
            attach_name = f"photo{index}"
            item = {"type": "photo", "media": f"attach://{attach_name}"}
            mime = mimetypes.guess_type(photo_path.name)[0] or "application/octet-stream"
            path = photo_path
        if offset == 0 and index == 0 and caption:
            item["caption"] = caption
        media.append(item)
        files.append((attach_name, (path.name, path.open("rb"), mime)))
    try:
        return _telegram_post(
            "sendMediaGroup",
            {"chat_id": CHANNEL_ID, "media": json.dumps(media, ensure_ascii=False)},
            files,
        )
    finally:
        for _name, (_filename, handle, _mime) in files:
            handle.close()


def publish_photos(paths: list[Path], caption: str, before_send=None,
                   start_offset: int = 0, before_batch=None, after_batch=None,
                   live_videos: dict[int, Path] | None = None):
    """
    Publish a Photo Mode carousel in slide order.

    live_videos uses 1-based slide numbers. Compatible fragments are sent as
    native Telegram Live Photos (still + MP4); other fragments are sent as
    ordinary videos. Missing fragments fall back to the original still image.
    """
    if not paths:
        raise RuntimeError("No photos to publish")
    if (start_offset < 0 or start_offset > len(paths) or
            (start_offset != len(paths) and start_offset % 10)):
        raise RuntimeError(f"Invalid saved photo album offset: {start_offset}")

    live_videos = live_videos or {}
    native_live_photo_slides = set()
    # Preflight every file before sending anything, avoiding partial albums
    # caused by a later file violating Telegram's upload constraints.
    for slide_index, photo_path in enumerate(paths, start=1):
        video_path = live_videos.get(slide_index)
        if video_path is None:
            validate_telegram_photo(photo_path)
            continue
        if not video_path.is_file():
            raise RuntimeError(f"Live Photo video is missing: {video_path.name}")
        if video_path.stat().st_size > MAX_VIDEO_MB * 1024 * 1024:
            raise RuntimeError(f"Live Photo video exceeds {MAX_VIDEO_MB} MB: {video_path.name}")
        with video_path.open("rb") as source:
            if b"ftyp" not in source.read(64):
                raise RuntimeError(f"Live Photo fragment is not a valid MP4: {video_path.name}")
        # The static image is part of the native Telegram Live Photo pair.
        # It is not required for the sendVideo fallback.
        if _is_native_live_photo_compatible(video_path):
            validate_telegram_photo(photo_path)
            native_live_photo_slides.add(slide_index)

    # Checkpoints remain measured in original slide indices, preserving the
    # existing /api/photo-batch-start and /api/photo-progress recovery model.
    for offset in range(start_offset, len(paths), 10):
        batch = []
        for slide_index in range(offset + 1, min(offset + 11, len(paths) + 1)):
            photo_path = paths[slide_index - 1]
            video_path = live_videos.get(slide_index)
            if video_path is None:
                kind = "photo"
            elif slide_index in native_live_photo_slides:
                kind = "live_photo"
            else:
                kind = "video"
            batch.append((photo_path, video_path, kind))

        method = (
            "sendLivePhoto" if len(batch) == 1 and batch[0][2] == "live_photo"
            else "sendVideo" if len(batch) == 1 and batch[0][2] == "video"
            else "sendPhoto" if len(batch) == 1
            else "sendMediaGroup"
        )
        if before_send:
            before_send()
        if before_batch:
            before_batch(offset, len(paths))

        if len(batch) == 1:
            photo_path, video_path, kind = batch[0]
            if kind == "live_photo":
                with ExitStack() as stack:
                    video_handle = stack.enter_context(video_path.open("rb"))
                    photo_handle = stack.enter_context(photo_path.open("rb"))
                    try:
                        _telegram_post(
                            "sendLivePhoto",
                            {
                                "chat_id": CHANNEL_ID,
                                "caption": caption if offset == 0 else "",
                                "live_photo": "attach://livevideo",
                                "photo": "attach://livephoto",
                            },
                            [
                                ("livevideo", (video_path.name, video_handle, "video/mp4")),
                                ("livephoto", (
                                    photo_path.name,
                                    photo_handle,
                                    mimetypes.guess_type(photo_path.name)[0] or "application/octet-stream",
                                )),
                            ],
                        )
                    except RuntimeError as exc:
                        lowered = str(exc).lower()
                        if not any(token in lowered for token in (
                            "live_photo", "live photo", "unsupported", "unknown method", "not found"
                        )):
                            raise
                        # A Telegram server without the newer Live Photo
                        # method still receives the moving fragment as video.
                        with video_path.open("rb") as fallback_video:
                            _telegram_post(
                                "sendVideo",
                                {
                                    "chat_id": CHANNEL_ID,
                                    "caption": caption if offset == 0 else "",
                                    "supports_streaming": "true",
                                },
                                [("video", (video_path.name, fallback_video, "video/mp4"))],
                            )
            elif kind == "video":
                with video_path.open("rb") as video_handle:
                    _telegram_post(
                        "sendVideo",
                        {
                            "chat_id": CHANNEL_ID,
                            "caption": caption if offset == 0 else "",
                            "supports_streaming": "true",
                        },
                        [("video", (video_path.name, video_handle, "video/mp4"))],
                    )
            else:
                with photo_path.open("rb") as photo_handle:
                    _telegram_post(
                        "sendPhoto",
                        {"chat_id": CHANNEL_ID, "caption": caption if offset == 0 else ""},
                        [("photo", (
                            photo_path.name,
                            photo_handle,
                            mimetypes.guess_type(photo_path.name)[0] or "application/octet-stream",
                        ))],
                    )
        else:
            media = []
            files = []
            with ExitStack() as stack:
                for index, (photo_path, video_path, kind) in enumerate(batch):
                    if kind == "live_photo":
                        video_name = f"video{index}"
                        photo_name = f"photo{index}"
                        item = {
                            "type": "live_photo",
                            "media": f"attach://{video_name}",
                            "photo": f"attach://{photo_name}",
                        }
                        video_handle = stack.enter_context(video_path.open("rb"))
                        photo_handle = stack.enter_context(photo_path.open("rb"))
                        files.append((video_name, (video_path.name, video_handle, "video/mp4")))
                        files.append((photo_name, (
                            photo_path.name,
                            photo_handle,
                            mimetypes.guess_type(photo_path.name)[0] or "application/octet-stream",
                        )))
                    elif kind == "video":
                        video_name = f"video{index}"
                        item = {
                            "type": "video",
                            "media": f"attach://{video_name}",
                            "supports_streaming": True,
                        }
                        video_handle = stack.enter_context(video_path.open("rb"))
                        files.append((video_name, (video_path.name, video_handle, "video/mp4")))
                    else:
                        photo_name = f"photo{index}"
                        item = {"type": "photo", "media": f"attach://{photo_name}"}
                        photo_handle = stack.enter_context(photo_path.open("rb"))
                        files.append((photo_name, (
                            photo_path.name,
                            photo_handle,
                            mimetypes.guess_type(photo_path.name)[0] or "application/octet-stream",
                        )))
                    if offset == 0 and index == 0 and caption:
                        item["caption"] = caption
                    media.append(item)

                response = requests.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendMediaGroup",
                    data={"chat_id": CHANNEL_ID, "media": json.dumps(media, ensure_ascii=False)},
                    files=files,
                    timeout=300,
                )
                result = response.json()
                if not result.get("ok"):
                    description = str(result.get("description", "Telegram sendMediaGroup failed"))
                    # If a Bot API deployment does not yet recognize the
                    # newer live_photo media type, retry only after Telegram
                    # explicitly rejected the request, using video/photo media.
                    lowered = description.lower()
                    if any(token in lowered for token in (
                        "live_photo", "live photo", "unsupported", "unknown method", "not found"
                    )):
                        _send_legacy_video_or_photo_group(batch, caption, offset)
                    else:
                        raise RuntimeError(description)
                else:
                    response.raise_for_status()

        if after_batch:
            after_batch(offset + len(batch))


def process_one() -> bool:
    job_response = api("/api/claim")
    if not job_response:
        return False

    job = job_response["job"]
    job_id = int(job["id"])

    try:
        with tempfile.TemporaryDirectory(prefix="fisha-video-") as tmp:
            folder = Path(tmp)
            author = str(job.get("source_author") or "")
            caption = str(job.get("source_caption") or "")

            delivery_started = False
            audio_task = None
            audio_source_path = None
            audio_media_label = "видео"

            def mark_delivery_started():
                nonlocal delivery_started
                if not delivery_started:
                    api("/api/started", {"id": job_id})
                    delivery_started = True

            if job["kind"] == "tiktok_url":
                source_url = job["source_url"]
                try:
                    resolved_url = resolve_tiktok_url(source_url)
                except requests.RequestException as exc:
                    # Never let short-link resolution block the primary video
                    # path: yt-dlp can resolve TikTok short links itself.
                    print(f"Short-link preflight failed; using yt-dlp directly: {exc}")
                    resolved_url = source_url

                if is_tiktok_photo_url(resolved_url):
                    photos = download_tiktok_photos(resolved_url, folder)
                    # A Live Photo slide contains a separate short MP4 in the
                    # TikTok page metadata. Resolve/download it independently:
                    # any missing/blocked fragment falls back to its still.
                    live_videos = download_tiktok_live_photo_videos(
                        resolved_url, folder, max_mb=MAX_VIDEO_MB
                    )
                    audio_source_path = find_tiktok_audio_track(folder)
                    audio_media_label = "фотоальбому"
                    saved_offset = int(job.get("album_next_offset") or 0)
                    publish_photos(
                        photos,
                        make_caption(caption, author),
                        before_send=mark_delivery_started,
                        start_offset=saved_offset,
                        before_batch=lambda offset, total: api(
                            "/api/photo-batch-start",
                            {"id": job_id, "offset": offset, "total_count": total},
                        ),
                        after_batch=lambda next_offset: api(
                            "/api/photo-progress",
                            {"id": job_id, "next_offset": next_offset},
                        ),
                        live_videos=live_videos,
                    )
                    print(
                        f"Published TikTok photo carousel #{job_id} "
                        f"({len(photos)} slides, {len(live_videos)} moving)"
                    )
                    if audio_source_path:
                        audio_task = {"kind": "tiktok_url", "source_url": resolved_url, "title": caption.strip() or f"TikTok photo post {job_id}"}
                        print(f"Found soundtrack for Photo Mode job #{job_id}")
                    else:
                        print(f"No downloadable soundtrack found for Photo Mode job #{job_id}")
                else:
                    path, metadata = download_tiktok(resolved_url, folder)
                    author = str(metadata.get("uploader") or metadata.get("creator") or author)
                    caption = caption or str(metadata.get("description") or metadata.get("title") or "")
                    final_caption = make_caption(caption, author)
                    publish(path, final_caption, before_send=mark_delivery_started)
                    audio_source_path = path
                    print(f"Published video #{job_id}")
                    # Defer optional MP3 until the video job is durably completed.
                    audio_title = caption.strip() or str(metadata.get("title") or "TikTok audio")
                    audio_task = {"kind": "tiktok_url", "source_url": source_url, "title": audio_title}
            elif job["kind"] == "telegram_file":
                path = folder / f"telegram_{job_id}.mp4"
                telegram_file(job["telegram_file_id"], path)
                publish(path, make_caption(caption, author), before_send=mark_delivery_started)
                audio_source_path = path
                # Persist the optional MP3 task with video completion.
                audio_task = {"kind": "telegram_file", "telegram_file_id": job["telegram_file_id"], "title": caption.strip() or f"Telegram video {job_id}"}
            else:
                raise RuntimeError(f"Unsupported job type: {job['kind']}")

            # Complete the video and persist its optional audio task in one
            # Worker-side D1 transaction, so a crash cannot lose the MP3 job.
            completion = {"id": job_id}
            if audio_task:
                completion["audio_task"] = audio_task
            api("/api/complete", completion)
            if audio_task:
                print(f"Queued MP3 for {audio_media_label} #{job_id}; publishing it before the next media item")
                process_audio_for_video(
                    video_id=job_id,
                    source_path=audio_source_path,
                    media_label=audio_media_label,
                )
        return True
    except Exception as exc:
        print(f"Job #{job_id} failed; continuing with the next queue item: {exc}")
        try:
            api("/api/fail", {"id": job_id, "error": str(exc)[:500]})
        except Exception as api_error:
            print(f"Could not mark job #{job_id} failed: {api_error}")
        # This item was claimed, so count the attempt and continue. Claim/API
        # errors happen before this try block and still abort the batch.
        return True


def main():
    processed = process_batch(process_one, MAX_JOBS_PER_RUN)
    print(f"Run finished. Claimed/attempted {processed} job(s); limit={MAX_JOBS_PER_RUN}.")


if __name__ == "__main__":
    main()
