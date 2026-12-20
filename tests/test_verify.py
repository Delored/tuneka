"""Characterization tests for the tool-verification path.

These pin the current behaviour of the download/verification helpers so the
upcoming split of app.py into modules cannot silently change semantics.
They never touch the network: every opener is mocked.
"""
import contextlib
import hashlib
import json
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app  # noqa: E402
from app import (  # noqa: E402
    _AllowedHTTPSRedirects,
    _tool_download_progress,
    cached_tool_is_verified,
    download_verified_file,
    fallback_download_urls,
    file_sha256,
    latest_ffmpeg_asset,
    latest_ytdlp_asset,
    parse_sha256_sums,
    record_verified_tool,
    tool_assets,
    validate_binary,
    ytdlp_asset_without_api,
)

DIGIT = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


class FakeResponse:
    def __init__(self, body: bytes, url: str, headers=None):
        self._body = body
        self._pos = 0
        self._url = url
        self.headers = headers if headers is not None else {}

    def geturl(self):
        return self._url

    def read(self, size=-1):
        if size is None or size < 0:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        return self._responses.pop(0)


def git_blob_sha1(size: int, content: bytes) -> str:
    digest = hashlib.sha1(f"blob {size}\0".encode("ascii"))
    digest.update(content)
    return digest.hexdigest()


class ToolAssetTests(unittest.TestCase):
    def assets(self, system, machine):
        with patch("app.platform.system", return_value=system), \
                patch("app.platform.machine", return_value=machine):
            return tool_assets()

    def test_linux_x86_64_assets(self):
        self.assertEqual(self.assets("linux", "x86_64"),
                         ("yt-dlp_linux", "ffmpeg-linux-x86_64-v7.0.2"))

    def test_linux_aarch64_assets(self):
        self.assertEqual(self.assets("linux", "aarch64"),
                         ("yt-dlp_linux_aarch64", "ffmpeg-linux-aarch64-v7.0.2"))

    def test_windows_assets(self):
        self.assertEqual(self.assets("windows", "AMD64"),
                         ("yt-dlp.exe", "ffmpeg-win-x86_64-v7.1.exe"))
        self.assertEqual(self.assets("windows", "arm64")[0], "yt-dlp_arm64.exe")

    def test_darwin_assets(self):
        self.assertEqual(self.assets("darwin", "x86_64"),
                         ("yt-dlp_macos", "ffmpeg-macos-x86_64-v7.1"))
        self.assertEqual(self.assets("darwin", "arm64"),
                         ("yt-dlp_macos", "ffmpeg-macos-aarch64-v7.1"))

    def test_unsupported_platform_raises(self):
        with self.assertRaisesRegex(RuntimeError, "підтримується"):
            self.assets("freebsd", "amd64")


class BinaryValidationTests(unittest.TestCase):
    def test_validate_binary_success(self):
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"v", stderr=b"")
        with patch("app.subprocess.run", return_value=completed) as run:
            self.assertTrue(validate_binary(Path("/bin/tool"), "--version"))
        run.assert_called_once()
        args = run.call_args.args[0]
        self.assertEqual(args, ["/bin/tool", "--version"])
        self.assertEqual(run.call_args.kwargs["timeout"], 15)

    def test_validate_binary_nonzero_exit(self):
        completed = subprocess.CompletedProcess(args=[], returncode=1, stdout=b"", stderr=b"")
        with patch("app.subprocess.run", return_value=completed):
            self.assertFalse(validate_binary(Path("/bin/tool"), "--version"))

    def test_validate_binary_oserror_is_false(self):
        with patch("app.subprocess.run", side_effect=OSError("no such file")):
            self.assertFalse(validate_binary(Path("/bin/tool"), "--version"))

    def test_validate_binary_subprocess_error_is_false(self):
        with patch("app.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="x", timeout=15)):
            self.assertFalse(validate_binary(Path("/bin/tool"), "--version"))


class FileDigestTests(unittest.TestCase):
    def test_file_sha256_returns_size_and_digest(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "blob"
            target.write_bytes(b"abc")
            self.assertEqual(file_sha256(target), (3, hashlib.sha256(b"abc").hexdigest()))


class IntegrityCacheTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.integrity = Path(self._temp.name) / "integrity.json"
        self.tool = Path(self._temp.name) / "yt-dlp"
        self.tool.write_bytes(b"binary")
        patcher = patch("tools.TOOLS_INTEGRITY_PATH", self.integrity)
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed(self, size=None, digest=None, name="yt-dlp"):
        if size is None:
            size = len(b"binary")
        if digest is None:
            digest = hashlib.sha256(b"binary").hexdigest()
        self.integrity.write_text(json.dumps({name: {"size": size, "sha256": digest, "source": "x"}}),
                                  encoding="utf-8")

    def test_matching_record_and_binary_is_verified(self):
        self.seed()
        with patch("tools.validate_binary", return_value=True):
            self.assertTrue(cached_tool_is_verified(self.tool, "yt-dlp", "--version"))

    def test_size_mismatch_is_not_verified(self):
        self.seed(size=999)
        with patch("tools.validate_binary", return_value=True):
            self.assertFalse(cached_tool_is_verified(self.tool, "yt-dlp", "--version"))

    def test_digest_mismatch_is_not_verified(self):
        self.seed(digest="0" * 64)
        with patch("tools.validate_binary", return_value=True):
            self.assertFalse(cached_tool_is_verified(self.tool, "yt-dlp", "--version"))

    def test_unrunnable_binary_is_not_verified(self):
        self.seed()
        with patch("tools.validate_binary", return_value=False):
            self.assertFalse(cached_tool_is_verified(self.tool, "yt-dlp", "--version"))

    def test_missing_integrity_file_is_not_verified(self):
        self.integrity.unlink(missing_ok=True)
        with patch("tools.validate_binary", return_value=True):
            self.assertFalse(cached_tool_is_verified(self.tool, "yt-dlp", "--version"))

    def test_corrupt_integrity_file_is_not_verified(self):
        self.integrity.write_text("{not json", encoding="utf-8")
        with patch("tools.validate_binary", return_value=True):
            self.assertFalse(cached_tool_is_verified(self.tool, "yt-dlp", "--version"))

    def test_missing_name_key_is_not_verified(self):
        self.integrity.write_text(json.dumps({"other": {"size": 1, "sha256": "x"}}), encoding="utf-8")
        with patch("tools.validate_binary", return_value=True):
            self.assertFalse(cached_tool_is_verified(self.tool, "yt-dlp", "--version"))

    def test_record_verified_tool_keeps_other_records(self):
        self.integrity.write_text(json.dumps({"old": {"size": 1, "sha256": "a"}}), encoding="utf-8")
        record_verified_tool("yt-dlp", 6, hashlib.sha256(b"binary").hexdigest(), "https://src")
        records = json.loads(self.integrity.read_text(encoding="utf-8"))
        self.assertIn("old", records)
        self.assertEqual(records["yt-dlp"]["size"], 6)
        self.assertEqual(records["yt-dlp"]["source"], "https://src")
        self.assertTrue(self.integrity.read_text(encoding="utf-8").endswith("\n"))
        self.assertEqual(list(self.integrity.parent.glob(".integrity.*")), [])

    def test_record_verified_tool_replaces_corrupt_file(self):
        self.integrity.write_text("{oops", encoding="utf-8")
        record_verified_tool("yt-dlp", 6, "d" * 64, "https://src")
        self.assertEqual(json.loads(self.integrity.read_text(encoding="utf-8"))["yt-dlp"]["size"], 6)


class RedirectHandlerTests(unittest.TestCase):
    def setUp(self):
        self.handler = _AllowedHTTPSRedirects({"example.com"})
        self.request = urllib.request.Request("https://example.com/orig", method="GET")

    def redirect(self, newurl, code=302, request=None):
        return self.handler.redirect_request(request or self.request, None, code, "Found", {}, newurl)

    def test_allowed_redirect_returns_new_request(self):
        result = self.redirect("https://example.com/new")
        self.assertIsInstance(result, urllib.request.Request)
        self.assertEqual(result.full_url, "https://example.com/new")
        self.assertEqual(result.get_method(), "GET")

    def test_307_get_is_allowed(self):
        self.assertIsInstance(self.redirect("https://example.com/x", code=307), urllib.request.Request)

    def test_301_post_becomes_get(self):
        post = urllib.request.Request("https://example.com/orig", method="POST", data=b"x")
        result = self.redirect("https://example.com/x", code=301, request=post)
        self.assertEqual(result.get_method(), "GET")

    def test_trailing_dot_host_is_normalized(self):
        self.assertIsInstance(self.redirect("https://example.com./x"), urllib.request.Request)

    def test_rejected_redirects_raise(self):
        for bad in ("https://evil.com/x", "http://example.com/x", "https://example.com:8443/x",
                    "https://user@example.com/x", "ftp://example.com/x"):
            with self.subTest(url=bad), self.assertRaisesRegex(
                    RuntimeError, "недозволен"):
                self.redirect(bad)


def ytdlp_metadata(tag="2025.01.01", asset_name="yt-dlp_linux", **overrides):
    asset = {
        "name": asset_name,
        "browser_download_url": f"https://github.com/yt-dlp/yt-dlp/releases/download/{tag}/{asset_name}",
        "digest": f"sha256:{DIGIT.upper()}",
        "size": 1234,
    }
    metadata = {
        "tag_name": tag,
        "html_url": f"https://github.com/yt-dlp/yt-dlp/releases/tag/{tag}",
        "assets": [asset],
    }
    metadata.update(overrides)
    return metadata


class YtdlpApiTests(unittest.TestCase):
    def resolve(self, metadata, final_url=None, raw=None):
        body = json.dumps(metadata).encode("utf-8") if raw is None else raw
        opener = FakeOpener([FakeResponse(body, final_url or "https://api.github.com/repos/x")])
        with patch("urllib.request.build_opener", return_value=opener):
            return latest_ytdlp_asset("yt-dlp_linux"), opener

    def test_happy_path_returns_pinned_url_size_and_lower_digest(self):
        (url, size, digest), opener = self.resolve(ytdlp_metadata())
        self.assertEqual(url, "https://github.com/yt-dlp/yt-dlp/releases/download/2025.01.01/yt-dlp_linux")
        self.assertEqual(size, 1234)
        self.assertEqual(digest, DIGIT)
        self.assertEqual(opener.requests[0].full_url, app.YTDLP_RELEASE_API)
        self.assertEqual(opener.requests[0].get_header("User-agent"), "Tuneka/1.0")

    def test_redirect_away_from_api_host_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "неочікуваний хост"):
            self.resolve(ytdlp_metadata(), final_url="https://evil.com/x")

    def test_unexpected_html_url_is_rejected(self):
        metadata = ytdlp_metadata(html_url="https://example.com/other")
        with self.assertRaisesRegex(RuntimeError, "неочікувані метадані"):
            self.resolve(metadata)

    def test_bad_tag_name_is_rejected(self):
        metadata = ytdlp_metadata(tag="../evil")
        metadata["html_url"] = "https://github.com/yt-dlp/yt-dlp/releases/tag/../evil"
        with self.assertRaisesRegex(RuntimeError, "Назва релізу"):
            self.resolve(metadata)

    def test_missing_asset_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "не містить файл"):
            self.resolve(ytdlp_metadata(asset_name="other-asset"))

    def test_download_url_on_wrong_host_is_rejected(self):
        metadata = ytdlp_metadata()
        metadata["assets"][0]["browser_download_url"] = \
            "https://raw.githubusercontent.com/yt-dlp/yt-dlp/abc/yt-dlp_linux"
        with self.assertRaisesRegex(RuntimeError, "неочікувану адресу"):
            self.resolve(metadata)

    def test_missing_or_malformed_digest_is_rejected(self):
        for bad in ("", "sha1:abc", "sha256:zz"):
            metadata = ytdlp_metadata()
            metadata["assets"][0]["digest"] = bad
            with self.subTest(digest=bad), self.assertRaisesRegex(RuntimeError, "коректної контрольної суми"):
                self.resolve(metadata)

    def test_bad_size_is_rejected(self):
        for bad in (0, -5, 100 * 1024 * 1024 + 1, "1234", None):
            metadata = ytdlp_metadata()
            metadata["assets"][0]["size"] = bad
            with self.subTest(size=bad), self.assertRaisesRegex(RuntimeError, "коректної контрольної суми"):
                self.resolve(metadata)


def ffmpeg_responses(commit_sha="a" * 40, tree_sha="b" * 40, blob=None, truncated=False):
    commit = json.dumps({
        "sha": commit_sha,
        "commit": {"tree": {"sha": tree_sha}},
    }).encode("utf-8")
    tree = json.dumps({
        "truncated": truncated,
        "tree": blob if blob is not None else [{
            "path": "ffmpeg/ffmpeg-linux-x86_64-v7.0.2",
            "type": "blob",
            "size": 4567,
            "sha": "c" * 40,
        }],
    }).encode("utf-8")
    return [FakeResponse(commit, "https://api.github.com/repos/x/commits/master"),
            FakeResponse(tree, "https://api.github.com/repos/x/git/trees/" + tree_sha)]


class FfmpegApiTests(unittest.TestCase):
    def resolve(self, responses):
        opener = FakeOpener(responses)
        with patch("urllib.request.build_opener", return_value=opener):
            return latest_ffmpeg_asset("ffmpeg-linux-x86_64-v7.0.2"), opener

    def test_happy_path_pins_download_to_the_commit(self):
        (url, size, blob_sha), opener = self.resolve(ffmpeg_responses())
        self.assertEqual(url, "https://raw.githubusercontent.com/imageio/imageio-binaries/"
                              + "a" * 40 + "/ffmpeg/ffmpeg-linux-x86_64-v7.0.2")
        self.assertEqual(size, 4567)
        self.assertEqual(blob_sha, "c" * 40)
        self.assertEqual(len(opener.requests), 2)
        self.assertIn("/git/trees/" + "b" * 40 + "?recursive=1", opener.requests[1].full_url)

    def test_bad_commit_or_tree_sha_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "Не вдалося перевірити коміт"):
            self.resolve(ffmpeg_responses(commit_sha="nothex"))

    def test_truncated_tree_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "повністю перевірити дерево"):
            self.resolve(ffmpeg_responses(truncated=True))

    def test_missing_or_non_blob_entry_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "не містить очікуваний FFmpeg"):
            self.resolve(ffmpeg_responses(blob=[]))
        with self.assertRaisesRegex(RuntimeError, "не містить очікуваний FFmpeg"):
            self.resolve(ffmpeg_responses(blob=[{"path": "ffmpeg/ffmpeg-linux-x86_64-v7.0.2",
                                                 "type": "tree", "size": 10, "sha": "c" * 40}]))

    def test_non_integer_size_is_rejected(self):
        blob = [{"path": "ffmpeg/ffmpeg-linux-x86_64-v7.0.2", "type": "blob", "size": "big", "sha": "c" * 40}]
        with self.assertRaisesRegex(RuntimeError, "не містить очікуваний FFmpeg"):
            self.resolve(ffmpeg_responses(blob=blob))

    def test_bad_blob_size_or_sha_is_rejected(self):
        for size, sha in ((0, "c" * 40), (300 * 1024 * 1024 + 1, "c" * 40), (10, "nothex")):
            blob = [{"path": "ffmpeg/ffmpeg-linux-x86_64-v7.0.2", "type": "blob", "size": size, "sha": sha}]
            with self.subTest(size=size, sha=sha), self.assertRaisesRegex(RuntimeError, "неочікуваний"):
                self.resolve(ffmpeg_responses(blob=blob))


class DownloadVerifiedFileTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.folder = Path(self._temp.name)
        self.target = self.folder / "yt-dlp_linux"
        self.hosts = {"files.example.com"}

    def download(self, body, url="https://files.example.com/yt-dlp_linux", headers=None,
                 expected_size=None, expected_sha256=None, blob_sha1=None,
                 final_url=None, cap=None):
        opener = FakeOpener([FakeResponse(body, final_url or url, headers)])
        progress_calls = []
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("urllib.request.build_opener", return_value=opener))
            if cap is not None:
                stack.enter_context(patch("tools.MAX_ASSET_DOWNLOAD_BYTES", cap))
            path = download_verified_file(url, self.target, expected_size, expected_sha256,
                                          blob_sha1, self.hosts,
                                          lambda done, total: progress_calls.append((done, total)))
        return path, opener, progress_calls

    def test_happy_path_with_sha256(self):
        content = b"verified-binary"
        path, _, progress_calls = self.download(content, expected_size=len(content),
                                                expected_sha256=hashlib.sha256(content).hexdigest())
        self.assertEqual(path.read_bytes(), content)
        self.assertEqual(progress_calls, [(len(content), len(content))])
        if not app.IS_WINDOWS:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)

    def test_disallowed_host_is_rejected_before_any_io(self):
        with self.assertRaisesRegex(RuntimeError, "недозволен"):
            self.download(b"x", url="https://evil.example.net/tool")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_plain_http_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "недозволен"):
            self.download(b"x", url="http://files.example.com/tool")

    def test_announced_size_mismatch_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "Розмір відповіді не збігається"):
            self.download(b"12345", expected_size=999, headers={"Content-Length": "5"})

    def test_invalid_content_length_is_ignored(self):
        content = b"abc"
        path, _, _ = self.download(content, headers={"Content-Length": "not-a-number"})
        self.assertEqual(path.read_bytes(), content)

    def test_body_larger_than_expected_size_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "більший за офіційний розмір"):
            self.download(b"1234567890", expected_size=5)

    def test_unknown_size_falls_back_to_the_global_cap(self):
        with self.assertRaisesRegex(RuntimeError, "більший за офіційний розмір"):
            self.download(b"1234567890", cap=5)
        path, _, _ = self.download(b"12345", cap=5)
        self.assertEqual(path.read_bytes(), b"12345")

    def test_sha256_mismatch_is_rejected_and_cleans_up(self):
        with self.assertRaisesRegex(RuntimeError, "Контрольна сума або розмір"):
            self.download(b"content", expected_sha256="0" * 64)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_git_blob_sha1_mismatch_is_rejected(self):
        content = b"ffmpeg-bytes"
        with self.assertRaisesRegex(RuntimeError, "Контрольна сума або розмір"):
            self.download(content, expected_size=len(content), blob_sha1="0" * 40)

    def test_matching_git_blob_sha1_passes(self):
        content = b"ffmpeg-bytes"
        path, _, _ = self.download(content, expected_size=len(content),
                                   blob_sha1=git_blob_sha1(len(content), content))
        self.assertEqual(path.read_bytes(), content)

    def test_blob_check_is_skipped_without_a_known_size(self):
        content = b"ffmpeg-bytes"
        path, _, _ = self.download(content, blob_sha1="0" * 40)
        self.assertEqual(path.read_bytes(), content)

    def test_final_url_after_redirects_must_stay_allowed(self):
        with self.assertRaisesRegex(RuntimeError, "Фактичне джерело"):
            self.download(b"x", final_url="https://cdn.mirror.example/tool")

    def test_progress_reports_the_expected_size_not_the_received_count(self):
        content = b"0123456789"
        _, _, progress_calls = self.download(content, expected_size=len(content))
        self.assertEqual(progress_calls, [(10, 10)])
        _, _, progress_calls = self.download(content)
        self.assertEqual(progress_calls[-1], (10, None))


class FallbackAssetTests(unittest.TestCase):
    def test_asset_name_validation(self):
        self.assertEqual(fallback_download_urls("yt-dlp_linux")[0],
                         "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux")
        for bad in ("", "..", ".", "a" * 129, "../escape", "user@host", "name with space"):
            with self.subTest(name=bad), self.assertRaises(RuntimeError):
                fallback_download_urls(bad)

    def test_sums_parser_handles_real_world_shapes(self):
        text = (
            "# comment\r\n"
            f"{DIGIT}  yt-dlp\r\n"
            f"{DIGIT.upper()} *yt-dlp.exe\r\n"
            f"{'0' * 64}\tyt-dlp_tab\r\n"   # tab separator: ignored, no space after digest
            "short  junk\r\n"
            "\r\n"
        )
        self.assertEqual(parse_sha256_sums(text), {"yt-dlp": DIGIT, "yt-dlp.exe": DIGIT})

    def test_identical_duplicate_entries_do_not_raise(self):
        text = f"{DIGIT}  yt-dlp\n{DIGIT}  yt-dlp\n"
        self.assertEqual(parse_sha256_sums(text), {"yt-dlp": DIGIT})


class FallbackResolverTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.folder = Path(self._temp.name)
        patcher = patch("tools.BIN_DIR", self.folder)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_download(self, body):
        def download(url, target, expected_size, sha256, blob, hosts, progress):
            staged = self.folder / ".staged"
            staged.write_bytes(body)
            return staged
        return download

    def test_resolves_digest_from_sums_and_removes_the_staged_file(self):
        sums_text = f"# sums\n{DIGIT}  yt-dlp_linux\n"
        with patch("tools.download_verified_file", side_effect=self.fake_download(sums_text.encode())) as dl:
            url, size, digest = ytdlp_asset_without_api("yt-dlp_linux", {"github.com"}, lambda *_a: None)
        self.assertEqual(url, "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux")
        self.assertIsNone(size)
        self.assertEqual(digest, DIGIT)
        args = dl.call_args.args
        self.assertEqual(args[0], "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS")
        self.assertIsNone(args[2])
        self.assertFalse((self.folder / ".staged").exists())

    def test_missing_asset_in_sums_raises_and_cleans_up(self):
        sums_text = f"{DIGIT}  something-else\n"
        with patch("tools.download_verified_file", side_effect=self.fake_download(sums_text.encode())):
            with self.assertRaisesRegex(RuntimeError, "не містить файл"):
                ytdlp_asset_without_api("yt-dlp_linux", {"github.com"}, lambda *_a: None)
        self.assertFalse((self.folder / ".staged").exists())


class EnsureToolsCacheTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.folder = Path(self._temp.name)
        for name, value in (("BIN_DIR", self.folder),
                            ("YTDLP_PATH", self.folder / "yt-dlp"),
                            ("FFMPEG_PATH", self.folder / "ffmpeg"),
                            ("TOOLS_INTEGRITY_PATH", self.folder / "integrity.json")):
            patcher = patch("tools." + name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.messages = []

    def progress(self, text, value):
        self.messages.append((text, value))

    def test_verified_cache_skips_all_downloads(self):
        with patch("tools.cached_tool_is_verified", return_value=True), \
                patch("tools.latest_ytdlp_asset") as yt, patch("tools.latest_ffmpeg_asset") as ff, \
                patch("tools.download_verified_file") as dl:
            app.ensure_tools(self.progress)
        yt.assert_not_called()
        ff.assert_not_called()
        dl.assert_not_called()
        self.assertEqual(self.messages, [("Інструменти готові.", 100)])

    def test_force_redownloads_and_records_integrity(self):
        content = b"binary"
        digest = hashlib.sha256(content).hexdigest()

        def fake_download(url, target, expected_size, sha256, blob, hosts, progress):
            staged = self.folder / ".staged"
            staged.write_bytes(content)
            return staged

        with patch("tools.latest_ytdlp_asset",
                   return_value=("https://github.com/yt-dlp/yt-dlp/releases/download/x/yt-dlp_linux",
                                 len(content), digest)), \
                patch("tools.latest_ffmpeg_asset",
                      return_value=("https://raw.githubusercontent.com/imageio/imageio-binaries/c/x",
                                    len(content), "c" * 40)), \
                patch("tools.download_verified_file", side_effect=fake_download), \
                patch("tools.validate_binary", return_value=True), \
                patch("tools.file_sha256", return_value=(len(content), digest)):
            app.ensure_tools(self.progress, force=True)

        self.assertEqual((self.folder / "yt-dlp").read_bytes(), content)
        self.assertEqual((self.folder / "ffmpeg").read_bytes(), content)
        records = json.loads((self.folder / "integrity.json").read_text(encoding="utf-8"))
        self.assertEqual(records["yt-dlp"]["sha256"], digest)
        self.assertEqual(records["ffmpeg"]["size"], len(content))
        self.assertEqual(self.messages[-1], ("Інструменти готові.", 100))


class ToolProgressTests(unittest.TestCase):
    def test_reports_percent_when_size_known_and_kib_when_not(self):
        reported = []
        report = _tool_download_progress(lambda text, value: reported.append((text, value)), "yt-dlp")
        report(50, 100)
        report(1_500_000, None)
        self.assertEqual(reported, [("Завантажую yt-dlp… 50%", 50),
                                    ("Завантажую yt-dlp… 1464 KiB", 0)])


if __name__ == "__main__":
    unittest.main()