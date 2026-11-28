import json
import mimetypes
import os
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


def publish_photos(paths: list[Path], caption: str, before_send=None,
                   start_offset: int = 0, before_batch=None, after_batch=None,
                   live_videos: dict[int, Path] | None = None):
    """
    Publish a Photo Mode carousel in slide order.

    live_videos uses 1-based slide numbers. A slide with a downloaded MP4 is
    sent as video; every other slide falls back to its original still image.
    Telegram has no native Live Photo type, so mixed photo/video albums are
    sent through sendMediaGroup and a single moving slide through sendVideo.
    """
    if not paths:
        raise RuntimeError("No photos to publish")
    if (start_offset < 0 or start_offset > len(paths) or
            (start_offset != len(paths) and start_offset % 10)):
        raise RuntimeError(f"Invalid saved photo album offset: {start_offset}")

    live_videos = live_videos or {}
    # Validate all media before sending anything, avoiding partial albums
    # caused by a later file violating Telegram's upload constraints.
    for slide_index, photo_path in enumerate(paths, start=1):
        video_path = live_videos.get(slide_index)
        if video_path is None:
            validate_telegram_photo(photo_path)
        else:
            if not video_path.is_file():
                raise RuntimeError(f"Live Photo video is missing: {video_path.name}")
            if video_path.stat().st_size > MAX_VIDEO_MB * 1024 * 1024:
                raise RuntimeError(f"Live Photo video exceeds {MAX_VIDEO_MB} MB: {video_path.name}")
            with video_path.open("rb") as source:
                if b"ftyp" not in source.read(64):
                    raise RuntimeError(f"Live Photo fragment is not a valid MP4: {video_path.name}")

    # Keep checkpoints measured in original slide indices, so existing
    # uncertain-batch recovery remains compatible with photo-only albums.
    for offset in range(start_offset, len(paths), 10):
        batch = []
        for slide_index in range(offset + 1, min(offset + 11, len(paths) + 1)):
            video_path = live_videos.get(slide_index)
            batch.append((video_path or paths[slide_index - 1], "video" if video_path else "photo"))

        method = "sendPhoto" if len(batch) == 1 and batch[0][1] == "photo" else (
            "sendVideo" if len(batch) == 1 else "sendMediaGroup"
        )
        if before_send:
            before_send()
        if before_batch:
            before_batch(offset, len(paths))
        with ExitStack() as stack:
            handles = [stack.enter_context(path.open("rb")) for path, _kind in batch]
            if method in {"sendPhoto", "sendVideo"}:
                path, kind = batch[0]
                field = "video" if kind == "video" else "photo"
                data = {"chat_id": CHANNEL_ID, "caption": caption if offset == 0 else ""}
                if kind == "video":
                    data["supports_streaming"] = "true"
                mime = "video/mp4" if kind == "video" else (
                    mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                )
                response = requests.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                    data=data,
                    files={field: (path.name, handles[0], mime)},
                    timeout=300,
                )
            else:
                media = []
                files = []
                for index, ((path, kind), handle) in enumerate(zip(batch, handles)):
                    attach_name = f"{kind}{index}"
                    item = {
                        "type": kind,
                        "media": f"attach://{attach_name}",
                    }
                    if kind == "video":
                        item["supports_streaming"] = True
                    if offset == 0 and index == 0 and caption:
                        item["caption"] = caption
                    media.append(item)
                    mime = "video/mp4" if kind == "video" else (
                        mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                    )
                    files.append((attach_name, (path.name, handle, mime)))
                response = requests.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendMediaGroup",
                    data={"chat_id": CHANNEL_ID, "media": json.dumps(media, ensure_ascii=False)},
                    files=files,
                    timeout=300,
                )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(result.get("description", f"Telegram API {method} failed"))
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
