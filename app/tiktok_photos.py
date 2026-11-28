import json
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import requests


PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".avif"}
MAX_DOWNLOAD_ATTEMPTS = 3
LIVE_VIDEO_MAX_DOWNLOAD_ATTEMPTS = 2
TIKTOK_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PERMANENT_ERROR_MARKERS = (
    "private", "deleted", "not found", "item is unavailable", "video unavailable", "post unavailable", "login",
    "unauthorized", "forbidden", "http error 401", "http error 403",
    "http error 404", "status code 401", "status code 403", "status code 404",
)
VIDEO_URL_KEYS = {
    "playaddr", "play_addr", "downloadaddr", "download_addr",
    "videourl", "video_url", "playurl", "play_url",
    "url", "urllist", "url_list", "uri",
}
VIDEO_CDN_SUFFIXES = (
    ".tiktok.com", ".tiktokcdn.com", ".tiktokv.com",
    ".byteoversea.com", ".ibytedtos.com", ".muscdn.com", ".bytecdn.cn",
    ".tiktokcdn-us.com", ".tiktokcdn-eu.com", ".tiktokcdn-in.com",
    ".douyinvod.com", ".douyin.com", ".douyinpic.com",
)


class TikTokPhotoDownloadError(RuntimeError):
    """A TikTok Photo Mode download failed with a user-actionable explanation."""


def resolve_tiktok_url(url: str) -> str:
    """Resolve TikTok short links without downloading the response body."""
    if "/photo/" in urlparse(url).path or "/video/" in urlparse(url).path:
        return url
    if urlparse(url).hostname not in {"vt.tiktok.com", "vm.tiktok.com", "tiktok.com", "www.tiktok.com"}:
        return url
    response = requests.get(url, allow_redirects=True, stream=True, timeout=(10, 20))
    try:
        response.raise_for_status()
        return response.url
    finally:
        response.close()


def is_tiktok_photo_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    is_tiktok_host = host == "tiktok.com" or host.endswith(".tiktok.com")
    return parsed.scheme == "https" and is_tiktok_host and "/photo/" in parsed.path


def download_tiktok_photos(url: str, target_dir: Path) -> list[Path]:
    """Download every image from a public TikTok Photo Mode post in slide order."""
    if not is_tiktok_photo_url(url):
        raise TikTokPhotoDownloadError("Expected an HTTPS TikTok Photo Mode URL")
    target_dir.mkdir(parents=True, exist_ok=True)
    command = [
        "gallery-dl",
        "--config-ignore",
        "--no-input",
        "--quiet",
        "--directory", str(target_dir),
        "--filename", "{num:03}.{extension}",
        "-o", "extractor.tiktok.photos=true",
        "-o", "extractor.tiktok.covers=false",
        "-o", "extractor.tiktok.audio=true",
        # gallery-dl currently extracts Photo Mode images and soundtrack, but
        # does not expose the per-image Live Photo video payload. That payload
        # is resolved separately below from TikTok's post metadata.
        "-o", "extractor.tiktok.videos=false",
        url,
    ]
    last_error = "gallery-dl failed"
    for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS + 1):
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except subprocess.TimeoutExpired:
            last_error = "download timed out after 180 seconds"
        else:
            if result.returncode == 0:
                break
            detail = (result.stderr or result.stdout or "gallery-dl failed").strip()
            last_error = detail[-700:]
            lowered = last_error.lower()
            if any(marker in lowered for marker in PERMANENT_ERROR_MARKERS):
                raise TikTokPhotoDownloadError(
                    f"TikTok post is private, deleted, unavailable, or requires login: {last_error}"
                )
        if attempt < MAX_DOWNLOAD_ATTEMPTS:
            time.sleep(attempt)
    else:
        raise TikTokPhotoDownloadError(
            f"TikTok photo download failed after {MAX_DOWNLOAD_ATTEMPTS} attempts: {last_error}"
        )
    photos = [
        path for path in target_dir.iterdir()
        if path.is_file() and path.suffix.lower() in PHOTO_EXTENSIONS
    ]
    photos.sort(key=lambda path: (int(path.stem) if path.stem.isdigit() else 10**9, path.name))
    if not photos:
        raise TikTokPhotoDownloadError(
            "TikTok Photo Mode returned no images; the post may be unavailable or contain no downloadable slides"
        )
    return photos


def _post_metadata_url(url: str) -> str:
    """Use TikTok's canonical video-page route for the same photo post."""
    parsed = urlparse(url)
    return urlunparse(parsed._replace(path=parsed.path.replace("/photo/", "/video/", 1),
                                     query="", fragment=""))


def _fetch_tiktok_post_item(url: str) -> dict:
    response = requests.get(
        _post_metadata_url(url),
        headers={
            "User-Agent": TIKTOK_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.tiktok.com/",
        },
        timeout=(15, 35),
    )
    response.raise_for_status()
    match = re.search(
        r'<script\b(?=[^>]*\bid=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'])[^>]*>(.*?)</script>',
        response.text,
        flags=re.DOTALL,
    )
    if not match:
        raise TikTokPhotoDownloadError("TikTok did not return its post metadata page")
    try:
        data = json.loads(match.group(1))
        scope = data.get("__DEFAULT_SCOPE__", {})
        detail = scope.get("webapp.video-detail", {})
        item = detail.get("itemInfo", {}).get("itemStruct", {})
    except (TypeError, ValueError, AttributeError) as exc:
        raise TikTokPhotoDownloadError(f"Could not parse TikTok post metadata: {exc}") from exc
    has_photo_list = (
        isinstance(item, dict)
        and (
            isinstance(item.get("imagePost"), dict)
            or isinstance(item.get("images"), list)
            or isinstance(item.get("image_info"), dict)
        )
    )
    if not has_photo_list:
        raise TikTokPhotoDownloadError("TikTok post metadata contains no Photo Mode image list")
    return item


def _video_url_from_payload(value) -> str | None:
    """Find a direct video URL inside a Live Photo's video-specific payload."""
    if isinstance(value, str):
        candidate = value.strip()
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
        if parsed.scheme in {"http", "https"} and any(host.endswith(suffix) for suffix in VIDEO_CDN_SUFFIXES):
            return candidate
        return None

    if isinstance(value, list):
        for entry in value:
            found = _video_url_from_payload(entry)
            if found:
                return found
        return None

    if isinstance(value, dict):
        # Prefer explicit playback/download fields over generic nested values.
        for key in (
            "playAddr", "play_addr", "downloadAddr", "download_addr",
            "videoUrl", "video_url", "playUrl", "play_url",
            "urlList", "url_list", "url", "uri",
        ):
            if key in value:
                found = _video_url_from_payload(value[key])
                if found:
                    return found
        for key, nested in value.items():
            if key not in VIDEO_URL_KEYS:
                found = _video_url_from_payload(nested)
                if found:
                    return found
    return None


def extract_live_photo_video_urls(post_item: dict) -> dict[int, str]:
    """
    Return 1-based slide index -> video URL for Live Photo slides.

    TikTok/Douyin have used several response shapes over time:
    imagePost.images[].video, images[].video with clipType/livePhotoType
    markers, and image_info.live_photo.video for single-image Live Photos.
    """
    image_post = post_item.get("imagePost") or {}
    images = image_post.get("images") or post_item.get("images") or []
    result = {}
    if not isinstance(images, list):
        images = []

    for index, image in enumerate(images, start=1):
        if not isinstance(image, dict):
            continue
        video_payload = None
        for key in ("video", "livePhoto", "live_photo", "videoInfo", "video_info"):
            candidate = image.get(key)
            if candidate:
                video_payload = candidate
                break
        if video_payload is None:
            continue
        video_url = _video_url_from_payload(video_payload)
        if video_url:
            result[index] = video_url

    # Single-image Live Photo payload used by some TikTok/Douyin responses.
    image_info = post_item.get("image_info") or post_item.get("imageInfo") or {}
    if isinstance(image_info, dict):
        live_payload = image_info.get("live_photo") or image_info.get("livePhoto")
        if live_payload:
            if isinstance(live_payload, dict):
                video_payload = live_payload.get("video") or live_payload
                raw_index = live_payload.get("index", 0)
            else:
                video_payload = image_info.get("video") or post_item.get("video")
                raw_index = 0
            try:
                index = int(raw_index) + 1
            except (TypeError, ValueError):
                index = 1
            video_url = _video_url_from_payload(video_payload)
            if video_url:
                result.setdefault(max(1, index), video_url)

    return result

def _download_live_video(url: str, destination: Path, max_mb: int) -> Path:
    max_bytes = max_mb * 1024 * 1024
    temporary = destination.with_name(destination.name + ".part")
    response = requests.get(
        url,
        headers={
            "User-Agent": TIKTOK_USER_AGENT,
            "Referer": "https://www.tiktok.com/",
        },
        stream=True,
        timeout=(15, 90),
    )
    try:
        response.raise_for_status()
        declared_size = response.headers.get("Content-Length")
        if declared_size and int(declared_size) > max_bytes:
            raise TikTokPhotoDownloadError(
                f"Live Photo video exceeds the {max_mb} MB Telegram upload limit"
            )
        total = 0
        with temporary.open("wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise TikTokPhotoDownloadError(
                        f"Live Photo video exceeds the {max_mb} MB Telegram upload limit"
                    )
                output.write(chunk)
    finally:
        response.close()

    with temporary.open("rb") as source:
        header = source.read(64)
    # Telegram's sendVideo playback path expects an MP4-compatible video.
    # A missing/unsupported fragment is treated as unavailable and the still
    # image for that slide remains eligible for the normal photo fallback.
    if len(header) < 12 or b"ftyp" not in header:
        temporary.unlink(missing_ok=True)
        raise TikTokPhotoDownloadError("TikTok Live Photo fragment is not a valid MP4 video")
    temporary.replace(destination)
    return destination


def download_tiktok_live_photo_videos(
    url: str,
    target_dir: Path,
    max_mb: int = 48,
) -> dict[int, Path]:
    """
    Download available moving fragments for Live Photo slides.

    A missing metadata page, missing video field, or failed individual fragment
    is non-fatal: the caller publishes the corresponding still image instead.
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        post_item = _fetch_tiktok_post_item(url)
        video_urls = extract_live_photo_video_urls(post_item)
    except Exception as exc:
        print(f"Live Photo metadata unavailable; using still images: {exc}")
        return {}

    downloaded = {}
    for index, video_url in video_urls.items():
        destination = target_dir / f"liveclip_{index:03}.mp4"
        for attempt in range(1, LIVE_VIDEO_MAX_DOWNLOAD_ATTEMPTS + 1):
            try:
                downloaded[index] = _download_live_video(video_url, destination, max_mb)
                break
            except Exception as exc:
                destination.with_name(destination.name + ".part").unlink(missing_ok=True)
                if attempt == LIVE_VIDEO_MAX_DOWNLOAD_ATTEMPTS:
                    print(f"Live Photo slide {index}: video unavailable; using still image ({exc})")
                else:
                    time.sleep(attempt)
    return downloaded


def find_tiktok_audio_track(target_dir: Path) -> Path | None:
    """Return the soundtrack file downloaded by gallery-dl for a Photo Mode post."""
    audio_extensions = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus", ".flac", ".mp4", ".m4v", ".webm", ".mkv"}
    candidates = [
        path for path in target_dir.iterdir()
        if path.is_file()
        and path.suffix.lower() in audio_extensions
        and not path.name.startswith("liveclip_")
    ]
    candidates.sort(key=lambda path: path.name)
    return candidates[0] if candidates else None
