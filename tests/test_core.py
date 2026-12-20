"""Fast, display-free tests for core validation and formatting helpers."""
import hashlib
import os
import sys
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import (  # noqa: E402
    AUDIO_FORMATS,
    DownloadController,
    TunekaApp,
    fallback_download_urls,
    ensure_tools,
    _tool_download_progress,
    info_for,
    iter_process_output,
    parse_sha256_sums,
    parse_youtube_urls,
    retry_download_once_on_403,
    safe_filename,
    safe_foldername,
    split_video,
    timestamp,
    tool_assets,
    unique_path,
    valid_youtube_url,
    youtube_video_url_from_entry,
)
from i18n import translate_error  # noqa: E402


class YouTubeUrlTests(unittest.TestCase):
    def test_accepts_supported_https_hosts(self):
        for url in (
            "https://youtube.com/watch?v=abcdefghijk",
            "https://www.youtube.com/watch?v=abcdefghijk",
            "https://music.youtube.com/watch?v=abcdefghijk",
            "https://youtu.be/abcdefghijk",
        ):
            with self.subTest(url=url):
                self.assertTrue(valid_youtube_url(url))

    def test_rejects_unsafe_or_unrelated_urls(self):
        for url in (
            "http://youtube.com/watch?v=abcdefghijk",
            "https://youtube.com.example.org/watch?v=abcdefghijk",
            "https://example.org/?next=https://youtube.com",
            "https://user:password@youtube.com/watch?v=abcdefghijk",
            "https://youtube.com:444/watch?v=abcdefghijk",
        ):
            with self.subTest(url=url):
                self.assertFalse(valid_youtube_url(url))

    def test_playlist_entry_is_canonicalized_from_video_id(self):
        self.assertEqual(
            youtube_video_url_from_entry({"id": "abcdefghijk", "url": "https://evil.example/video"}),
            "https://www.youtube.com/watch?v=abcdefghijk",
        )

    def test_playlist_entry_rejects_untrusted_url(self):
        self.assertIsNone(youtube_video_url_from_entry({"url": "https://evil.example/watch?v=abcdefghijk"}))

    def test_playlist_entry_accepts_youtube_short_url(self):
        self.assertEqual(
            youtube_video_url_from_entry({"webpage_url": "https://youtu.be/abcdefghijk"}),
            "https://www.youtube.com/watch?v=abcdefghijk",
        )

    def test_multiple_links_are_deduplicated_and_invalid_links_reported(self):
        urls, invalid = parse_youtube_urls(
            "https://youtu.be/abcdefghijk, https://youtu.be/abcdefghijk; https://evil.example/video"
        )
        self.assertEqual(urls, ["https://youtu.be/abcdefghijk"])
        self.assertEqual(invalid, ["https://evil.example/video"])


class FilenameAndTimeTests(unittest.TestCase):
    def test_filename_removes_path_and_reserved_characters(self):
        self.assertEqual(safe_filename('A/B:C? "Track"'), "ABC Track")
        self.assertEqual(safe_filename("<>"), "track")

    def test_foldername_replaces_forbidden_characters_with_spaces(self):
        self.assertEqual(safe_foldername("A/B:C?"), "A B C")
        self.assertEqual(safe_foldername("CON"), "_CON")

    def test_filename_prefixes_windows_reserved_names(self):
        self.assertEqual(safe_filename("CON"), "_CON")
        self.assertEqual(safe_filename("CON.txt"), "_CON.txt")
        self.assertEqual(safe_filename("lpt9"), "_lpt9")
        self.assertEqual(safe_filename("NUL"), "_NUL")

    def test_timestamp_formats_hours_minutes_seconds_and_milliseconds(self):
        self.assertEqual(timestamp(3661.234), "01:01:01.234")


class UniquePathTests(unittest.TestCase):
    def test_duplicate_paths_are_numbered_and_keep_the_extension(self):
        target = Path("Mix") / "Track.mp3"
        taken = set()
        paths = [unique_path(target, taken) for _ in range(3)]
        self.assertEqual(paths, [
            target,
            target.with_name("Track (2).mp3"),
            target.with_name("Track (3).mp3"),
        ])
        self.assertEqual(len(set(paths)), 3)
        self.assertEqual({path.suffix for path in paths}, {".mp3"})

    def test_case_only_differences_are_treated_as_duplicates(self):
        taken = set()
        first = unique_path(Path("Mix") / "Track.mp3", taken)
        second = unique_path(Path("Mix") / "track.mp3", taken)
        self.assertEqual(first.name, "Track.mp3")
        self.assertEqual(second.name, "track (2).mp3")


class ErrorLocalizationTests(unittest.TestCase):
    def test_translates_application_error_for_english_ui(self):
        self.assertEqual(
            translate_error("Завантаження перенаправлено на недозволене джерело.", "en"),
            "The download was redirected to an untrusted source.",
        )

    def test_keeps_external_diagnostics_while_translating_known_lines(self):
        message = "Не вдалося завантажити відео.\n\nERROR: extractor diagnostic"
        self.assertEqual(
            translate_error(message, "en"),
            "Could not download the video.\n\nERROR: extractor diagnostic",
        )

    def test_ukrainian_ui_keeps_original_error_text(self):
        message = "Завантаження перенаправлено на недозволене джерело."
        self.assertEqual(translate_error(message, "uk"), message)

    def test_translates_idle_process_error(self):
        self.assertEqual(
            translate_error("yt-dlp не відповідає. Завантаження зупинено.", "en"),
            "yt-dlp stopped responding. The download was stopped.",
        )

    def test_translates_missing_sums_entry_error(self):
        self.assertEqual(
            translate_error("Офіційний SHA2-256SUMS не містить файл yt-dlp_linux.", "en"),
            "The official SHA2-256SUMS file does not contain yt-dlp_linux.",
        )


class ProcessSupervisionTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX process groups required")
    def test_stubborn_process_is_killed_after_grace_period(self):
        process = subprocess.Popen(
            [sys.executable, "-c",
             "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        try:
            DownloadController._terminate(process)
            started = time.monotonic()
            self.assertTrue(DownloadController._wait_or_kill(process, timeout=0.3))
            self.assertLess(time.monotonic() - started, 5)
            self.assertIsNotNone(process.poll())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    def test_process_lines_are_streamed(self):
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", "print('one'); print('two')"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            lines = [line.strip() for line in iter_process_output(process, idle_timeout=5)]
            process.wait(timeout=5)
        finally:
            process.stdout.close()
        self.assertEqual(lines, ["one", "two"])

    def test_audio_download_keeps_progress_output_alive(self):
        commands = []

        class FakeYtDlpProcess:
            def __init__(self, command, **_kwargs):
                commands.append(command)
                output_template = Path(command[command.index("-o") + 1])
                self.source = Path(str(output_template).replace("%(ext)s", "webm"))
                self.source.write_bytes(b"audio source")
                self.stdout = iter([str(self.source)])
                self.returncode = 0

            def wait(self):
                return self.returncode

            def poll(self):
                return self.returncode

        video = {"title": "Mix", "thumbnail": None, "has_chapters": True,
                 "chapters": [{"index": 0, "title": "One", "start": 0, "end": 10}]}
        with tempfile.TemporaryDirectory() as folder, \
                patch("app.subprocess.Popen", FakeYtDlpProcess), \
                patch("media.run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            split_video("https://youtube.com/watch?v=abcdefghijk", video, [0], Path(folder),
                        lambda *_args: None)

        self.assertNotIn("--no-progress", commands[0])
        for flag in ("--newline", "--progress"):
            self.assertIn(flag, commands[0])

    @unittest.skipIf(os.name == "nt", "POSIX process groups required")
    def test_silent_process_is_stopped_after_idle_timeout(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
        )
        try:
            with self.assertRaisesRegex(RuntimeError, "не відповідає"):
                for _line in iter_process_output(process, idle_timeout=0.3):
                    pass
            self.assertIsNotNone(process.poll())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()


class ToolFallbackTests(unittest.TestCase):
    def test_sha256_sums_files_are_parsed(self):
        digest = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        text = (
            "# SHA256 sums for the latest release\n"
            f"{digest}  yt-dlp\n"
            f"{digest.upper()} *yt-dlp.exe\n"
            "not-a-digest  junk\n"
            "\n"
        )
        self.assertEqual(parse_sha256_sums(text), {"yt-dlp": digest, "yt-dlp.exe": digest})

    def test_fallback_assets_point_at_static_release_files(self):
        binary, sums = fallback_download_urls("yt-dlp_linux")
        self.assertEqual(binary,
                         "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux")
        self.assertEqual(sums,
                         "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS")
        with self.assertRaises(RuntimeError):
            fallback_download_urls("../escape")
        with self.assertRaises(RuntimeError):
            fallback_download_urls("..")

    def test_conflicting_sums_entries_are_rejected(self):
        digest = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        text = f"{digest}  yt-dlp\n{'0' * 64}  yt-dlp\n"
        with self.assertRaisesRegex(RuntimeError, "конфліктн"):
            parse_sha256_sums(text)

    def test_download_progress_without_a_known_size_reports_bytes(self):
        reported = []
        report = _tool_download_progress(lambda text, value: reported.append((text, value)), "yt-dlp")
        report(1_500_000, None)
        self.assertEqual(reported, [("Завантажую yt-dlp… 1464 KiB", 0)])
        report(50, 100)
        self.assertEqual(reported[-1], ("Завантажую yt-dlp… 50%", 50))

    def test_ensure_tools_falls_back_when_the_api_fails(self):
        yt_asset, ffmpeg_asset = tool_assets()
        binary_digest = hashlib.sha256(b"binary").hexdigest()
        sums_text = f"{binary_digest}  {yt_asset}\n"
        calls = []

        def fake_download(url, target_path, expected_size, sha256, blob, hosts, progress):
            calls.append({"url": url, "size": expected_size, "sha256": sha256})
            if url.endswith("SHA2-256SUMS"):
                content = sums_text.encode("utf-8")
            elif "yt-dlp" in url:
                content = b"binary"
            else:
                content = b"ffmpeg"
            fd, name = tempfile.mkstemp(dir=str(target_path.parent))
            Path(name).write_bytes(content)
            return Path(name)

        with tempfile.TemporaryDirectory() as folder:
            bin_dir = Path(folder) / "bin"
            with patch("tools.latest_ytdlp_asset", side_effect=RuntimeError("rate limited")), \
                    patch("tools.latest_ffmpeg_asset",
                          return_value=("https://raw.githubusercontent.com/imageio/imageio-binaries/abc/ffmpeg/ffmpeg", 6, None)), \
                    patch("tools.download_verified_file", side_effect=fake_download), \
                    patch("tools.validate_binary", return_value=True), \
                    patch("tools.BIN_DIR", bin_dir), \
                    patch("tools.YTDLP_PATH", bin_dir / yt_asset), \
                    patch("tools.FFMPEG_PATH", bin_dir / ffmpeg_asset), \
                    patch("tools.TOOLS_INTEGRITY_PATH", bin_dir / "integrity.json"):
                ensure_tools(lambda *_args: None)

            self.assertEqual((bin_dir / yt_asset).read_bytes(), b"binary")
            self.assertEqual(len(calls), 3)

            sums_call, binary_call, ffmpeg_call = calls[0], calls[1], calls[2]
            self.assertTrue(sums_call["url"].endswith("SHA2-256SUMS"))
            self.assertIsNone(sums_call["size"])
            self.assertIsNone(sums_call["sha256"])
            self.assertEqual(binary_call["url"],
                             f"https://github.com/yt-dlp/yt-dlp/releases/latest/download/{yt_asset}")
            self.assertIsNone(binary_call["size"])
            self.assertEqual(binary_call["sha256"], binary_digest)
            self.assertEqual(ffmpeg_call["size"], 6)
            record = json.loads((bin_dir / "integrity.json").read_text(encoding="utf-8"))["yt-dlp"]
            self.assertEqual(record["sha256"], binary_digest)

    def test_ffmpeg_api_failure_is_reported_without_a_silent_fallback(self):
        yt_asset, ffmpeg_asset = tool_assets()
        calls = []

        def fake_download(url, target_path, expected_size, sha256, blob, hosts, progress):
            calls.append({"url": url})
            fd, name = tempfile.mkstemp(dir=str(target_path.parent))
            Path(name).write_bytes(b"binary")
            return Path(name)

        with tempfile.TemporaryDirectory() as folder:
            bin_dir = Path(folder) / "bin"
            with patch("tools.latest_ytdlp_asset",
                       return_value=("https://github.com/yt-dlp/yt-dlp/releases/download/x/yt-dlp", 6, None)), \
                    patch("tools.latest_ffmpeg_asset", side_effect=RuntimeError("GitHub API недоступний")), \
                    patch("tools.download_verified_file", side_effect=fake_download), \
                    patch("tools.validate_binary", return_value=True), \
                    patch("tools.BIN_DIR", bin_dir), \
                    patch("tools.YTDLP_PATH", bin_dir / yt_asset), \
                    patch("tools.FFMPEG_PATH", bin_dir / ffmpeg_asset), \
                    patch("tools.TOOLS_INTEGRITY_PATH", bin_dir / "integrity.json"):
                with self.assertRaises(RuntimeError):
                    ensure_tools(lambda *_args: None)

        self.assertEqual(calls, [{"url": "https://github.com/yt-dlp/yt-dlp/releases/download/x/yt-dlp"}])


class DownloadRetryTests(unittest.TestCase):
    def test_retries_once_after_http_403(self):
        attempts = []
        progress = []

        def download():
            attempts.append(True)
            if len(attempts) == 1:
                raise RuntimeError("HTTP Error 403: Forbidden")
            return "downloaded"

        with patch("app.time.sleep") as sleep:
            result = retry_download_once_on_403(download, lambda *args: progress.append(args))

        self.assertEqual(result, "downloaded")
        self.assertEqual(len(attempts), 2)
        sleep.assert_called_once_with(1)
        self.assertEqual(len(progress), 1)

    def test_does_not_retry_other_errors(self):
        attempts = []

        def download():
            attempts.append(True)
            raise RuntimeError("Video unavailable")

        with patch("app.time.sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "Video unavailable"):
                retry_download_once_on_403(download, lambda *_args: None)

        self.assertEqual(len(attempts), 1)
        sleep.assert_not_called()


class AudioExportTests(unittest.TestCase):
    def test_video_without_chapters_is_reported_as_one_track(self):
        payload = json.dumps({"title": "Single mix", "duration": 90, "chapters": None})
        with patch("media.run", return_value=subprocess.CompletedProcess([], 0, payload, "")):
            video = info_for("https://youtube.com/watch?v=abcdefghijk")
        self.assertFalse(video["has_chapters"])
        self.assertEqual(len(video["chapters"]), 1)
        self.assertEqual(video["chapters"][0]["title"], "Single mix")

    def _export(self, audio_format, has_chapters):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            ffmpeg_commands = []

            class FakeYtDlpProcess:
                def __init__(self, command, **_kwargs):
                    output_template = Path(command[command.index("-o") + 1])
                    self.source = Path(str(output_template).replace("%(ext)s", "webm"))
                    self.source.write_bytes(b"audio source")
                    self.stdout = iter([str(self.source)])
                    self.returncode = 0

                def wait(self):
                    return self.returncode

                def poll(self):
                    return self.returncode

            def fake_ffmpeg(command, timeout):
                ffmpeg_commands.append(command)
                Path(command[-1]).write_bytes(b"encoded audio")
                return subprocess.CompletedProcess(command, 0, "", "")

            video = {
                "title": "Mix: Test",
                "thumbnail": None,
                "has_chapters": has_chapters,
                "chapters": [{"index": 0, "title": "Track: One", "start": 0, "end": 60}],
            }
            with patch("app.subprocess.Popen", FakeYtDlpProcess), patch("media.run", side_effect=fake_ffmpeg):
                jobdir, tracks, cover_warning = split_video(
                    "https://youtube.com/watch?v=abcdefghijk", video, [0], parent,
                    lambda *_args: None, audio_format=audio_format,
                )

            track_exists = [track.is_file() for track in tracks]
            return parent, jobdir, tracks, cover_warning, ffmpeg_commands, track_exists

    def test_exports_supported_music_formats_with_the_matching_extension_and_codec(self):
        for audio_format, options in AUDIO_FORMATS.items():
            with self.subTest(audio_format=audio_format):
                parent, jobdir, tracks, _cover_warning, commands, track_exists = self._export(audio_format, True)
                self.assertEqual(jobdir, parent / "Mix Test")
                self.assertEqual(len(tracks), 1)
                self.assertEqual(tracks[0].suffix, f".{options['extension']}")
                self.assertTrue(track_exists[0])
                command = commands[0]
                for option in options["codec"]:
                    self.assertIn(option, command)

    def test_chapterless_audio_goes_in_the_selected_folder(self):
        parent, jobdir, tracks, _cover_warning, _commands, _exists = self._export("mp3", False)
        self.assertEqual(jobdir, parent)
        self.assertEqual(tracks[0].parent, parent)


class PreferencePersistenceTests(unittest.TestCase):
    def test_selected_video_and_music_defaults_roundtrip_through_settings(self):
        with tempfile.TemporaryDirectory() as folder, patch("app.SETTINGS_PATH", Path(folder) / "settings.json"):
            app = object.__new__(TunekaApp)
            app.download_parent = Path(folder) / "downloads"
            app.theme_name = "light"
            app.default_video_format = "webm"
            app.default_video_resolution = "1440p"
            app.default_playlist_output = "music"
            app.default_playlist_music_format = "flac"
            app.language = "en"

            app._save_settings()
            preferences = TunekaApp._load_preferences()

        self.assertEqual(preferences["default_video_format"], "webm")
        self.assertEqual(preferences["default_video_resolution"], "1440p")
        self.assertEqual(preferences["default_playlist_output"], "music")
        self.assertEqual(preferences["default_playlist_music_format"], "flac")
        self.assertEqual(preferences["language"], "en")

    def test_legacy_playlist_mp3_setting_migrates_to_music_mode(self):
        with tempfile.TemporaryDirectory() as folder, patch("app.SETTINGS_PATH", Path(folder) / "settings.json"):
            Path(folder, "settings.json").write_text(
                json.dumps({"default_playlist_output": "mp3"}), encoding="utf-8",
            )
            preferences = TunekaApp._load_preferences()
        self.assertEqual(preferences["default_playlist_output"], "music")

    def test_invalid_video_preferences_fall_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as folder, patch("app.SETTINGS_PATH", Path(folder) / "settings.json"):
            Path(folder, "settings.json").write_text(
                json.dumps({"default_video_format": "avi", "default_video_resolution": "8k"}),
                encoding="utf-8",
            )
            preferences = TunekaApp._load_preferences()
        self.assertEqual(preferences["default_video_format"], "mp4")
        self.assertEqual(preferences["default_video_resolution"], "best")

    def test_valid_video_preferences_are_preserved(self):
        with tempfile.TemporaryDirectory() as folder, patch("app.SETTINGS_PATH", Path(folder) / "settings.json"):
            Path(folder, "settings.json").write_text(
                json.dumps({"default_video_format": "webm", "default_video_resolution": "1080p"}),
                encoding="utf-8",
            )
            preferences = TunekaApp._load_preferences()
        self.assertEqual(preferences["default_video_format"], "webm")
        self.assertEqual(preferences["default_video_resolution"], "1080p")


class PlaylistDownloadTests(unittest.TestCase):
    class FakeController:
        def check_cancelled(self):
            return None

    def setUp(self):
        self.app = object.__new__(TunekaApp)
        self.app._thread_progress = lambda *_args: None
        self.playlist = {"title": "Playlist: Test"}
        self.entries = [{"url": "https://youtube.com/watch?v=abcdefghijk", "title": "Video One"}]

    def test_music_files_are_written_to_a_playlist_folder_in_selected_format(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)

            def fake_split(_url, _video, _selected, output_dir, _progress, **kwargs):
                target = output_dir / f"{kwargs['filename_prefix']}Video One.{kwargs['audio_format']}"
                target.write_bytes(b"music")
                return output_dir, [target], False

            with patch("app.info_for", return_value={"title": "Video One", "duration": 50}), \
                    patch("app.split_video", side_effect=fake_split) as split:
                result = self.app._playlist_download_worker(
                    self.playlist, self.entries, "music", "flac", "best", "mp4", parent,
                    self.FakeController(),
                )

        self.assertEqual(result["output_dir"], parent / "Playlist Test")
        self.assertEqual(result["files"][0].parent, result["output_dir"])
        self.assertEqual(result["files"][0].suffix, ".flac")
        self.assertEqual(split.call_args.kwargs["audio_format"], "flac")

    def test_video_files_are_written_to_a_playlist_folder_with_selected_options(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)

            def fake_download(_url, _title, output_dir, _progress, **kwargs):
                target = output_dir / f"{kwargs['prefix']}Video One.{kwargs['container']}"
                target.write_bytes(b"video")
                return target

            with patch("app.download_video_file", side_effect=fake_download) as download:
                result = self.app._playlist_download_worker(
                    self.playlist, self.entries, "video", "mp3", "720p", "webm", parent,
                    self.FakeController(),
                )

        self.assertEqual(result["output_dir"], parent / "Playlist Test")
        self.assertEqual(result["files"][0].parent, result["output_dir"])
        self.assertEqual(result["files"][0].suffix, ".webm")
        self.assertEqual(download.call_args.kwargs["resolution"], "720p")
        self.assertEqual(download.call_args.kwargs["container"], "webm")


if __name__ == "__main__":
    unittest.main()
