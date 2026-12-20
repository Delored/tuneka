"""Process supervision and the yt-dlp/ffmpeg download, split, and cover logic."""
import json
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Note: these names are bound by value at import time. Patching tools.YTDLP_PATH
# does not affect media; patch media paths via media.* or the shared subprocess
# module object (as the tests do).
from tools import FFMPEG_PATH, YTDLP_PATH, _AllowedHTTPSRedirects, hidden_console_kwargs

YOUTUBE_THUMBNAIL_HOSTS = {"i.ytimg.com", "img.youtube.com"}
MAX_COVER_BYTES = 5 * 1024 * 1024
# A silent yt-dlp or ffmpeg process is treated as hung after this many seconds.
# Merging multi-gigabyte streams can stay quiet for a while, so the limit is
# generous; it only exists to break a permanent stall.
PROCESS_IDLE_TIMEOUT = 30 * 60
AUDIO_FORMATS = {
    "mp3": {"extension": "mp3", "codec": ["-c:a", "libmp3lame", "-q:a", "2"], "cover": True},
    "m4a": {"extension": "m4a", "codec": ["-c:a", "aac", "-b:a", "192k"], "cover": True},
    "flac": {"extension": "flac", "codec": ["-c:a", "flac"], "cover": True},
    "wav": {"extension": "wav", "codec": ["-c:a", "pcm_s16le"], "cover": False},
}


def valid_youtube_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        return (
            parsed.scheme == "https"
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 443)
            and (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"))
        )
    except ValueError:
        return False


def youtube_video_url_from_entry(item: dict) -> str | None:
    """Build a canonical video URL without trusting extractor-provided hosts."""
    video_id = item.get("id")
    if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        video_id = item.get("url")
    if isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return f"https://www.youtube.com/watch?v={video_id}"

    for candidate in (item.get("webpage_url"), item.get("url")):
        if not isinstance(candidate, str) or not valid_youtube_url(candidate):
            continue
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
        parts = [part for part in parsed.path.split("/") if part]
        if host == "youtu.be" and parts:
            video_id = parts[0]
        elif parts == ["watch"]:
            values = parse_qs(parsed.query).get("v", [])
            video_id = values[0] if values else ""
        elif len(parts) == 2 and parts[0] in {"shorts", "live", "embed", "v"}:
            video_id = parts[1]
        else:
            video_id = ""
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return f"https://www.youtube.com/watch?v={video_id}"
    return None


def parse_youtube_urls(value: str) -> tuple[list[str], list[str]]:
    """Read one or more video links separated by whitespace, commas, or semicolons."""
    urls, invalid, seen = [], [], set()
    for item in re.split(r"[\s,;]+", value):
        item = item.strip().rstrip(".,)")
        if not item:
            continue
        if not valid_youtube_url(item):
            invalid.append(item)
        elif item not in seen:
            urls.append(item)
            seen.add(item)
    return urls, invalid


def run(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False, **hidden_console_kwargs())


class DownloadCancelled(Exception):
    """Raised when the user cancels an active download."""


def retry_download_once_on_403(download, progress, control=None):
    """Retry once when the media source temporarily rejects a request."""
    try:
        return download()
    except RuntimeError as exc:
        if "HTTP Error 403: Forbidden" not in str(exc):
            raise
        if control:
            control.check_cancelled()
        progress("Повторюю завантаження після тимчасової відмови джерела…", 0)
        time.sleep(1)
        if control:
            control.check_cancelled()
        return download()


def process_group_kwargs() -> dict:
    options = hidden_console_kwargs()
    if os.name != "nt":
        options["start_new_session"] = True
    return options


class DownloadController:
    def __init__(self):
        self._lock = threading.Lock()
        self.process = None
        self.paused = False
        self.cancelled = False

    def attach(self, process):
        with self._lock:
            self.process = process
            paused, cancelled = self.paused, self.cancelled
        if cancelled:
            self._terminate(process)
        elif paused:
            self._send_signal(process, signal.SIGSTOP)

    def detach(self, process):
        with self._lock:
            if self.process is process:
                self.process = None

    def pause(self):
        if os.name == "nt":
            raise OSError("Пауза процесу наразі підтримується в Linux та macOS.")
        with self._lock:
            if self.cancelled or self.paused:
                return
            self.paused = True
            process = self.process
        if process is not None:
            self._send_signal(process, signal.SIGSTOP)

    def resume(self):
        if os.name == "nt":
            raise OSError("Продовження процесу наразі підтримується в Linux та macOS.")
        with self._lock:
            if self.cancelled or not self.paused:
                return
            self.paused = False
            process = self.process
        if process is not None:
            self._send_signal(process, signal.SIGCONT)

    def cancel(self):
        with self._lock:
            if self.cancelled:
                return
            self.cancelled = True
            self.paused = False
            process = self.process
        if process is not None:
            self._terminate(process)

    def check_cancelled(self):
        with self._lock:
            if self.cancelled:
                raise DownloadCancelled("Завантаження скасовано.")

    @staticmethod
    def _send_signal(process, sig):
        try:
            if os.name == "nt":
                # signal.SIGKILL is not defined on Windows; every caller uses
                # Popen.kill() there instead, but stay safe if one does not.
                if sig == getattr(signal, "SIGKILL", None):
                    process.kill()
                else:
                    process.send_signal(sig)
            else:
                os.killpg(process.pid, sig)
            return
        except (OSError, ProcessLookupError):
            pass
        # The process may no longer lead its own group; signal it directly.
        try:
            if sig == getattr(signal, "SIGKILL", None):
                process.kill()
            else:
                process.send_signal(sig)
        except (OSError, ProcessLookupError):
            pass

    @classmethod
    def _terminate(cls, process):
        if os.name != "nt":
            cls._send_signal(process, signal.SIGCONT)
            cls._send_signal(process, signal.SIGTERM)
        else:
            try:
                process.terminate()
            except OSError:
                pass

    @classmethod
    def _wait_or_kill(cls, process, timeout: float = 5.0) -> bool:
        """Wait for a terminated process, escalating to SIGKILL when needed."""
        try:
            process.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            pass
        if os.name != "nt":
            cls._send_signal(process, signal.SIGKILL)
        else:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=5)
            return True
        except subprocess.TimeoutExpired:
            pass
        # Last resort: kill the process itself, even if the group is gone.
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
            return True
        except subprocess.TimeoutExpired:
            return False


def iter_process_output(process, control: DownloadController | None = None,
                        idle_timeout: float = PROCESS_IDLE_TIMEOUT):
    """Yield stdout lines, stopping a process that stays silent for too long.

    A blocked ``for line in process.stdout`` never returns when the child hangs
    without output, so the read happens in a helper thread and the caller keeps
    a wall-clock deadline.
    """
    lines: queue.Queue = queue.Queue()
    stopped = threading.Event()

    def reader():
        try:
            for line in process.stdout or []:
                if stopped.is_set():
                    break
                lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    last_output = time.monotonic()
    try:
        while True:
            if control:
                control.check_cancelled()
            try:
                line = lines.get(timeout=0.5)
            except queue.Empty:
                if control:
                    control.check_cancelled()
                    if control.paused:
                        # A paused process is stopped, not hung.
                        last_output = time.monotonic()
                        continue
                if time.monotonic() - last_output > idle_timeout:
                    DownloadController._terminate(process)
                    DownloadController._wait_or_kill(process)
                    raise RuntimeError("yt-dlp не відповідає. Завантаження зупинено.")
                continue
            if line is None:
                return
            last_output = time.monotonic()
            yield line
    finally:
        stopped.set()
        stream = getattr(process, "stdout", None)
        close = getattr(stream, "close", None)
        if close is not None:
            try:
                close()
            except (OSError, ValueError):
                pass


def run_controlled(args: list[str], timeout: int, controller: DownloadController):
    controller.check_cancelled()
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, **process_group_kwargs())
    controller.attach(process)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                controller.check_cancelled()
                if not controller.paused and time.monotonic() >= deadline:
                    DownloadController._terminate(process)
                    DownloadController._wait_or_kill(process)
                    try:
                        process.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    raise subprocess.TimeoutExpired(args, timeout)
    finally:
        if process.poll() is None:
            DownloadController._terminate(process)
            DownloadController._wait_or_kill(process)
        controller.detach(process)
    controller.check_cancelled()
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def info_for(url: str, control: DownloadController | None = None) -> dict:
    command = [str(YTDLP_PATH), "--no-warnings", "--dump-single-json", "--skip-download", url]
    result = run_controlled(command, 180, control) if control else run(command, timeout=180)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[-1200:] or "Не вдалося прочитати відео.")
    data = json.loads(result.stdout)
    chapters = data.get("chapters") or []
    has_chapters = bool(chapters)
    title = data.get("title") or "Відео"
    duration = data.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        duration = None
    if not chapters:
        chapters = [{"title": title, "start_time": 0, "end_time": duration}]
    normalized_chapters = []
    for index, chapter in enumerate(chapters):
        start = chapter.get("start_time") or 0
        end = chapter.get("end_time")
        if end is None or end <= start:
            if index + 1 < len(chapters):
                next_start = chapters[index + 1].get("start_time")
                end = next_start if next_start is not None and next_start > start else None
            elif duration is not None and duration > start:
                end = duration
            else:
                end = None
        normalized_chapters.append({
            "index": index,
            "title": chapter.get("title") or f"Трек {index + 1}",
            "start": start,
            "end": end,
        })
    return {
        "title": title, "thumbnail": data.get("thumbnail"),
        "duration": duration,
        "has_chapters": has_chapters,
        "chapters": normalized_chapters,
    }


def playlist_info_for(url: str) -> dict:
    result = run([str(YTDLP_PATH), "--no-warnings", "--flat-playlist", "--dump-single-json",
                  "--skip-download", url], timeout=600)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[-1200:] or "Не вдалося прочитати плейлист.")
    data = json.loads(result.stdout)
    raw_entries = data.get("entries") or []
    entries = []
    for item in raw_entries:
        if not item:
            continue
        item_id = item.get("id")
        item_url = youtube_video_url_from_entry(item)
        if not item_url:
            continue
        entries.append({
            "index": len(entries),
            "id": item_id,
            "url": item_url,
            "title": item.get("title") or f"Відео {len(entries) + 1}",
            "duration": item.get("duration"),
        })
    if not entries:
        raise RuntimeError("У плейлисті не знайдено доступних відео.")
    return {"title": data.get("title") or "Плейлист", "entries": entries}


def download_video_file(url: str, title: str, output_dir: Path, progress, *,
                        resolution: str = "best", container: str = "mp4", prefix: str = "",
                        control: DownloadController | None = None) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    if not FFMPEG_PATH.is_file():
        raise RuntimeError("Не знайдено вбудований ffmpeg. Онови інструменти й повтори завантаження.")
    safe_title = safe_filename(title)
    stem = f"{prefix}{safe_title}"
    output_template = str(output_dir / f"{stem}.%(ext)s")
    height = re.search(r"(\d+)p", resolution.lower())
    height_filter = f"[height<={height.group(1)}]" if height else ""
    container = container.lower()
    if container not in {"mp4", "mkv", "webm"}:
        raise ValueError("Підтримуються формати MP4, MKV та WebM.")
    format_selector = f"bv*{height_filter}+ba/b{height_filter}"
    command = [str(YTDLP_PATH), "--no-warnings", "--no-colors", "--newline", "--progress",
               "--no-simulate", "--no-playlist",
               "--ffmpeg-location", str(FFMPEG_PATH),
               "--progress-template",
               "download:TUNEKA_PROGRESS %(progress._percent_str)s · %(progress._speed_str)s · ETA %(progress._eta_str)s",
               "--progress-template", "postprocess:TUNEKA_POSTPROCESS %(progress._default_template)s",
               "-f", format_selector, "--merge-output-format", container, "--remux-video", container,
               "-o", output_template, "--print", "after_move:filepath", url]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               bufsize=1, **process_group_kwargs())
    if control:
        control.attach(process)
    output_lines = []
    error_lines = []
    downloaded = None
    progress("Отримую інформацію про відео…", 0)
    last_phase = None
    try:
        for line in iter_process_output(process, control):
            if control:
                control.check_cancelled()
            line = line.strip()
            if not line:
                continue
            output_lines.append(line)
            output_lines = output_lines[-12:]
            if line.startswith("ERROR:") or line.startswith("ERROR "):
                error_lines.append(line)
                error_lines = error_lines[-8:]
            if line.startswith("TUNEKA_PROGRESS"):
                match = re.search(r"(\d+(?:\.\d+)?)%", line)
                if match:
                    percent = float(match.group(1))
                    detail = line.partition("TUNEKA_PROGRESS")[2].strip()
                    progress(f"Завантажую відео… {detail}", max(1, min(98, int(percent))))
                continue
            if line.startswith("TUNEKA_POSTPROCESS"):
                detail = line.partition("TUNEKA_POSTPROCESS")[2].strip()
                progress(f"Обробляю відео… {detail}", 98)
                continue
            match = re.search(r"(\d+(?:\.\d+)?)%", line)
            if match:
                percent = float(match.group(1))
                progress(f"Завантажую відео… {percent:.1f}%", max(1, min(98, int(percent))))
            elif line.startswith(("[youtube]", "[youtube:tab]", "[generic]")):
                phase = "Отримую інформацію про відео…"
                if phase != last_phase:
                    progress(phase, 0)
                    last_phase = phase
            elif line.startswith(("[Merger]", "[VideoRemuxer]", "[Fixup")):
                phase = "Обробляю відео та готую файл…"
                if phase != last_phase:
                    progress(phase, 98)
                    last_phase = phase
            candidate_text = line.strip("\"'")
            if candidate_text and (candidate_text.startswith("/") or re.match(r"^[A-Za-z]:\\", candidate_text)):
                candidate = Path(candidate_text)
                if candidate.is_file():
                    downloaded = candidate
        code = process.wait()
    finally:
        if control:
            if process.poll() is None:
                DownloadController._terminate(process)
                DownloadController._wait_or_kill(process)
            control.detach(process)
    if control:
        try:
            control.check_cancelled()
        except DownloadCancelled:
            for partial in output_dir.iterdir():
                if partial.name.startswith(f"{stem}.") and partial.name.endswith((".part", ".ytdl")):
                    partial.unlink(missing_ok=True)
            raise
    expected_path = output_dir / f"{stem}.{container}"
    if expected_path.is_file() and expected_path.stat().st_size > 0:
        downloaded = expected_path
    if downloaded is None:
        candidates = [path for path in output_dir.iterdir()
                      if path.is_file() and path.name.startswith(f"{stem}.") and path.suffix != ".part"]
        if candidates:
            downloaded = max(candidates, key=lambda path: path.stat().st_mtime)
    if code or downloaded is None:
        diagnostics = [line for line in output_lines if not line.startswith((
            "TUNEKA_PROGRESS", "TUNEKA_POSTPROCESS", "[Merger] Merging formats into:",
        )) and not (line.startswith("/") or re.match(r"^[A-Za-z]:\\", line))]
        details = "\n".join(error_lines or diagnostics).strip()[-1200:]
        raise RuntimeError(details or f"yt-dlp не завантажив відео (код {code}).")
    if downloaded.name != expected_path.name:
        raise RuntimeError(
            "yt-dlp зберіг окремі аудіо- та відеопотоки замість готового відео. "
            "Перевір наявність ffmpeg і повтори завантаження."
        )
    progress("Відео завантажено.", 100)
    return downloaded


def safe_filename(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", value).strip().rstrip(".")
    value = re.sub(r"\s+", " ", value)[:160] or "track"
    reserved = {"CON", "PRN", "AUX", "NUL",
                *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if value.split(".", 1)[0].strip().upper() in reserved:
        value = f"_{value}"[:160]
    return value


def safe_foldername(value: str) -> str:
    # Replace characters forbidden in Windows/macOS/Linux path components with spaces.
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", value)
    value = re.sub(r"\s+", " ", value).strip().rstrip(". ")
    value = value[:120].strip().rstrip(". ") or "Відео"
    if value.upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        value = f"_{value}"
    return value


def unique_path(target: Path, taken: set[Path]) -> Path:
    """Return a target path that is unique within ``taken``.

    Comparison is case-insensitive because Windows treats ``Track.mp3`` and
    ``track.mp3`` as the same file.
    """
    def is_taken(path: Path) -> bool:
        key = str(path).casefold()
        return any(str(item).casefold() == key for item in taken)

    candidate = target
    counter = 2
    while is_taken(candidate):
        candidate = target.with_name(f"{target.stem} ({counter}){target.suffix}")
        counter += 1
    taken.add(candidate)
    return candidate


def timestamp(seconds: float) -> str:
    millis = round(seconds * 1000)
    hours, rest = divmod(millis, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02}.{ms:03}"


def download_cover(url: str | None, target: Path) -> Path | None:
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (parsed.scheme != "https" or host not in YOUTUBE_THUMBNAIL_HOSTS
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            return None
        request = urllib.request.Request(url, headers={"User-Agent": "Tuneka/1.0"})
        opener = urllib.request.build_opener(_AllowedHTTPSRedirects(YOUTUBE_THUMBNAIL_HOSTS))
        received = 0
        allowed_types = {"image/jpeg", "image/png", "image/webp"}
        with opener.open(request, timeout=30) as response:
            final = urlparse(response.geturl())
            final_host = (final.hostname or "").lower().rstrip(".")
            if (final.scheme != "https" or final_host not in YOUTUBE_THUMBNAIL_HOSTS
                    or response.headers.get_content_type().lower() not in allowed_types):
                return None
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_COVER_BYTES:
                return None
            with target.open("wb") as output:
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > MAX_COVER_BYTES:
                        raise ValueError("Зображення обкладинки перевищує допустимий розмір.")
                    output.write(chunk)
        if received:
            return target
    except (OSError, RuntimeError, ValueError):
        target.unlink(missing_ok=True)
    return None


def split_video(url: str, video: dict, selected: list[int], download_parent: Path, progress,
                jobdir_override: Path | None = None, filename_prefix: str = "",
                control: DownloadController | None = None, number_tracks: bool = True,
                audio_format: str = "mp3") -> tuple[Path, list[Path], bool]:
    audio_format = audio_format.lower()
    audio_output = AUDIO_FORMATS.get(audio_format)
    if audio_output is None:
        raise ValueError("Підтримуються формати аудіо MP3, M4A, FLAC та WAV.")
    if jobdir_override is not None:
        jobdir = jobdir_override
    elif video.get("has_chapters") is False:
        jobdir = download_parent
    else:
        jobdir = download_parent / safe_foldername(video["title"])
    jobdir.mkdir(parents=True, exist_ok=True)
    # Keep the downloaded source out of the user's output folder and always
    # remove it, including when yt-dlp or ffmpeg fails partway through.
    with tempfile.TemporaryDirectory(prefix=".tuneka-", dir=jobdir) as temporary_dir:
        cover_warning = False
        cover_path = Path(temporary_dir) / "video-cover"
        if audio_output["cover"]:
            progress("Завантажую обкладинку відео…", 0)
            cover_path = download_cover(video.get("thumbnail"), cover_path)
        else:
            cover_path = None
        if control:
            control.check_cancelled()
        if cover_path is None and audio_output["cover"]:
            cover_warning = True
        source_template = str(Path(temporary_dir) / "source.%(ext)s")
        command = [str(YTDLP_PATH), "--no-warnings", "--newline", "--progress", "--no-colors", "--no-playlist",
                   "-f", "bestaudio/best", "-o", source_template, "--print", "after_move:filepath", url]
        progress("Завантажую аудіо…", 0)
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   bufsize=1, **process_group_kwargs())
        if control:
            control.attach(process)
        source = None
        output_lines = []
        try:
            for line in iter_process_output(process, control):
                if control:
                    control.check_cancelled()
                line = line.strip()
                if line:
                    output_lines.append(line)
                    output_lines = output_lines[-12:]
                match = re.search(r"(\d+(?:\.\d+)?)%", line)
                if match:
                    progress(f"Завантажую аудіо… {match.group(1)}%", min(90, int(float(match.group(1)) * .9)))
                candidate_text = line.strip('"\'')
                if candidate_text and (candidate_text.startswith("/") or re.match(r"^[A-Za-z]:\\", candidate_text)):
                    candidate = Path(candidate_text)
                    if candidate.is_file():
                        source = candidate
            code = process.wait()
        finally:
            if control:
                if process.poll() is None:
                    DownloadController._terminate(process)
                    DownloadController._wait_or_kill(process)
                control.detach(process)
        if control:
            control.check_cancelled()
        if source is None:
            # --print output can differ between yt-dlp releases and extractors;
            # recover the media from the temporary output directory instead.
            candidates = [path for path in Path(temporary_dir).glob("source.*")
                          if path.is_file() and not path.name.endswith((".part", ".ytdl"))]
            if candidates:
                source = max(candidates, key=lambda path: path.stat().st_mtime)
        if source is None:
            details = "\n".join(output_lines).strip()
            if details:
                details = details[-1200:]
                raise RuntimeError(f"yt-dlp не завантажив аудіо (код {code}):\n{details}")
            raise RuntimeError(f"yt-dlp не завантажив аудіо (код {code}). Перевірте доступ до відео та інтернет-з'єднання.")

        by_index = {chapter["index"]: chapter for chapter in video["chapters"]}
        tracks = []
        taken_paths: set[Path] = set()
        for order, index in enumerate(selected, 1):
            if control:
                control.check_cancelled()
            chapter = by_index[index]
            chapter_prefix = f"{order:02d} - " if number_tracks else ""
            filename = f"{filename_prefix}{chapter_prefix}{safe_filename(chapter['title'])}.{audio_output['extension']}"
            target = unique_path(jobdir / filename, taken_paths)
            progress(f"Нарізаю треки… {order}/{len(selected)}", 90 + int(10 * (order - 1) / max(1, len(selected))))
            segment_duration = None
            if chapter["end"] is not None:
                segment_duration = max(0.01, chapter["end"] - chapter["start"])
            # Apply seek and duration to the audio input. Putting -t on the
            # output also counts the one-frame cover stream and can truncate
            # the MP3 to only a fraction of a second.
            command = [str(FFMPEG_PATH), "-hide_banner", "-loglevel", "error", "-y", "-ss",
                       timestamp(chapter["start"])]
            if segment_duration is not None:
                command += ["-t", timestamp(segment_duration)]
            command += ["-i", str(source)]
            if cover_path is not None:
                command += ["-i", str(cover_path)]
            command += ["-map", "0:a:0", *audio_output["codec"],
                        "-metadata", f"title={chapter['title']}", "-metadata", f"album={video['title']}"]
            if cover_path is not None:
                command += ["-map", "1:v:0", "-c:v", "mjpeg"]
                if audio_format == "mp3":
                    command += ["-id3v2_version", "3"]
                command += ["-metadata:s:v:0", "title=Album cover", "-metadata:s:v:0", "comment=Cover (front)",
                            "-disposition:v:0", "attached_pic"]
            else:
                command.append("-vn")
            command.append(str(target))
            try:
                result = run_controlled(command, 1800, control) if control else run(command, timeout=1800)
            except DownloadCancelled:
                target.unlink(missing_ok=True)
                raise
            if result.returncode and cover_path is not None:
                # Still produce usable MP3s when a platform's ffmpeg build
                # cannot decode or embed the thumbnail format.
                cover_warning = True
                command = [str(FFMPEG_PATH), "-hide_banner", "-loglevel", "error", "-y", "-ss",
                           timestamp(chapter["start"]), "-i", str(source)]
                if segment_duration is not None:
                    command += ["-t", timestamp(segment_duration)]
                command += ["-vn", *audio_output["codec"], "-metadata", f"title={chapter['title']}",
                            "-metadata", f"album={video['title']}", str(target)]
                try:
                    result = run_controlled(command, 1800, control) if control else run(command, timeout=1800)
                except DownloadCancelled:
                    target.unlink(missing_ok=True)
                    raise
            if result.returncode:
                raise RuntimeError((result.stderr or "Помилка ffmpeg").strip()[-1200:])
            tracks.append(target)
    progress(f"Готово: {len(tracks)} треків", 100)
    return jobdir, tracks, cover_warning
