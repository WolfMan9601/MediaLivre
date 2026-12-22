import unittest
import io
import json
import hashlib
import tempfile
import threading
import time
import os
from pathlib import Path
from unittest.mock import patch

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QApplication
from yt_dlp.utils import DownloadError

from medialivre import (
    CollectionSelectionDialog,
    DirectMediaCancelled,
    DownloadWorker,
    InstallerDownloadWorker,
    ParallelDownloadWorker,
    SkipCurrentItem,
    UpdateCheckWorker,
    collection_items,
    classify_collection_artists,
    collection_item_matches,
    container_options,
    extract_sha256,
    is_collection_url,
    is_http_url,
    media_processing_options,
    matching_extractors,
    output_suffix_for_url,
    parse_parallel_urls,
    playlist_enabled,
    progress_details,
    quality_format,
    should_try_direct_media,
    probe_direct_media_url,
    start_installer_process,
    user_facing_download_error,
    version_tuple,
)


class UrlValidationTests(unittest.TestCase):
    def test_release_versions_are_comparable(self):
        self.assertEqual(version_tuple("v0.8.0"), (0, 8, 0))
        self.assertGreater(version_tuple("v0.9.0"), version_tuple("0.8.0"))
        self.assertGreater(version_tuple("1.0"), version_tuple("0.99.9"))

    def test_accepts_absolute_http_and_https_urls(self):
        self.assertTrue(is_http_url("https://example.com/video?id=1"))
        self.assertTrue(is_http_url("http://example.com/path"))
        self.assertTrue(is_http_url("  https://example.com/video  "))

    def test_rejects_local_paths_and_unsupported_schemes(self):
        self.assertFalse(is_http_url("C:\\Users\\me\\video.mp4"))
        self.assertFalse(is_http_url("file:///tmp/video.mp4"))
        self.assertFalse(is_http_url("javascript:alert(1)"))
        self.assertFalse(is_http_url("//example.com/video"))
        self.assertFalse(is_http_url("https:///missing-host"))
        self.assertFalse(is_http_url("https://user:password@example.com/video"))
        self.assertFalse(is_http_url(""))

    def test_detects_youtube_playlist_and_channel_urls(self):
        collection_urls = [
            "https://www.youtube.com/playlist?list=PL123",
            "https://www.youtube.com/watch?v=abc&list=PL123",
            "https://www.youtube.com/@artist/videos",
            "https://www.youtube.com/channel/UC123",
            "https://www.youtube.com/c/artist",
            "https://www.youtube.com/user/artist",
        ]
        for url in collection_urls:
            with self.subTest(url=url):
                self.assertTrue(is_collection_url(url))
        self.assertFalse(is_collection_url("https://www.youtube.com/watch?v=abc"))
        self.assertFalse(playlist_enabled("https://www.youtube.com/playlist?list=PL123", False))
        self.assertFalse(playlist_enabled("https://www.youtube.com/watch?v=abc", True))
        self.assertTrue(playlist_enabled("https://www.youtube.com/playlist?list=PL123", True))
        self.assertFalse(playlist_enabled("https://www.youtube.com/watch?v=abc", False))

    def test_detects_other_supported_sources_without_misclassifying_videos(self):
        self.assertTrue(is_http_url("https://www.tiktok.com/@artist"))
        self.assertTrue(is_collection_url("https://www.tiktok.com/@artist"))
        self.assertFalse(is_collection_url("https://www.tiktok.com/@artist/video/123"))
        self.assertTrue(is_collection_url("https://www.instagram.com/artist/"))
        self.assertFalse(is_collection_url("https://www.instagram.com/reel/ABC123/"))
        self.assertFalse(is_collection_url("https://www.instagram.com/p/ABC123/"))

    def test_normalizes_flat_collection_entries(self):
        items = collection_items({
            "entries": [
                {"playlist_index": 2, "id": "b", "title": "Segundo", "webpage_url": "https://example.com/b"},
                None,
                {"id": "c", "title": "Terceiro", "url": "https://example.com/c"},
            ]
        })
        self.assertEqual([item["index"] for item in items], [2, 3])
        self.assertEqual([item["title"] for item in items], ["Segundo", "Terceiro"])

    def test_preserves_available_flat_collection_metadata(self):
        item = collection_items({
            "entries": [{
                "id": "track-1",
                "title": "Coração Distante",
                "url": "https://example.com/track-1",
                "artist": "Os Filhos de Goiás",
                "artists": ["Os Filhos de Goiás", "Mariana Silva"],
                "album_artist": "Os Filhos de Goiás",
                "uploader": "Canal Goiás",
                "genre": "Sertanejo",
                "categories": ["Music"],
                "tags": ["modão", "amor distante"],
            }]
        })[0]
        self.assertEqual(item["artist"], "Os Filhos de Goiás")
        self.assertEqual(item["genre"], "Sertanejo")
        self.assertEqual(item["categories"], ["Music"])
        self.assertEqual(item["tags"], ["modão", "amor distante"])
        self.assertEqual(item["artists"], ["Os Filhos de Goiás", "Mariana Silva"])
        self.assertEqual(item["album_artist"], "Os Filhos de Goiás")
        self.assertEqual(item["uploader"], "Canal Goiás")

    def test_collection_search_ignores_accents_and_uses_metadata(self):
        item = {
            "title": "Coração Distante",
            "artist": "Os Filhos de Goiás",
            "tags": ["modão", "amor distante"],
        }
        self.assertTrue(collection_item_matches(item, query="coracao distante"))
        self.assertTrue(collection_item_matches(item, query="modao"))
        self.assertFalse(collection_item_matches(item, query="pop"))

    def test_artist_detection_prefers_metadata_then_estimates_from_title_or_channel(self):
        explicit = {"title": "Canção", "artist": "Os Filhos de Goiás"}
        collaboration = {"title": "Dueto", "artists": [{"name": "Lia"}, "João"]}
        estimated = {"title": "Os Filhos de Goiás - Coração Distante"}
        channel = {"title": "Faixa sem artista no título", "channel": "Canal Goiás"}
        unknown = {"title": "Faixa sem dados"}
        self.assertEqual(classify_collection_artists(explicit), (("Os Filhos de Goiás",), False))
        self.assertEqual(classify_collection_artists(collaboration), (("Lia", "João"), False))
        self.assertEqual(classify_collection_artists(estimated), (("Os Filhos de Goiás",), True))
        self.assertEqual(classify_collection_artists(channel), (("Canal Goiás",), True))
        self.assertEqual(classify_collection_artists(unknown), (("Não identificado",), True))
        self.assertTrue(collection_item_matches(estimated, selected_artist="os filhos de goias"))
        self.assertFalse(collection_item_matches(unknown, selected_artist="Os Filhos de Goiás"))


    def test_reports_specific_extractor_for_supported_source(self):
        names = matching_extractors("https://www.youtube.com/watch?v=abc123")
        self.assertTrue(any(name.lower().startswith("youtube") for name in names))

    def test_explains_generic_unsupported_page_without_promising_scraping(self):
        message = user_facing_download_error(
            "ERROR: Unsupported URL: https://boraflix.rest/filme/reza-a-lenda",
            "https://boraflix.rest/filme/reza-a-lenda",
        )
        self.assertIn("boraflix.rest", message)
        self.assertIn("não tem um extrator específico", message)
        self.assertIn("URL direta HTTP(S)", message)
        self.assertIn("não contorna DRM", message)
        self.assertNotIn("FFmpeg", message.split("Isto não é", 1)[0])

    def test_direct_media_fallback_is_limited_to_unsupported_extractor_errors(self):
        self.assertTrue(should_try_direct_media("ERROR: Unsupported URL: https://example.test/player"))
        self.assertTrue(should_try_direct_media("No suitable extractor found"))
        self.assertFalse(should_try_direct_media("ERROR: HTTP Error 403: Forbidden"))

    def test_unsupported_url_failure_is_emitted_once(self):
        logs = []
        failures = []
        worker = DownloadWorker(
            "https://boraflix.rest/filme/reza-a-lenda",
            Path(tempfile.mkdtemp()),
            "Melhor disponível",
            audio_only=False,
            allow_playlist=False,
            container="Automático",
        )
        worker.log_line.connect(logs.append)
        worker.failed.connect(failures.append)
        with patch(
            "medialivre.YoutubeDL.download",
            side_effect=DownloadError(
                "ERROR: Unsupported URL: https://boraflix.rest/filme/reza-a-lenda"
            ),
        ), patch("medialivre.probe_direct_media_url", return_value=None):
            worker.run()
        self.assertEqual(len(failures), 1)
        self.assertEqual([line for line in logs if line.startswith("Erro:")], [])
        self.assertEqual(failures[0].count("A página boraflix.rest"), 1)

    def test_download_worker_accepts_missing_or_none_output_suffix(self):
        for suffix in (None, ""):
            with self.subTest(suffix=suffix):
                worker = DownloadWorker(
                    "https://www.instagram.com/reel/ABC123/",
                    Path(tempfile.mkdtemp()),
                    "Melhor disponível",
                    audio_only=False,
                    allow_playlist=False,
                    container="Automático",
                    output_suffix=suffix,
                )
                self.assertEqual(worker.output_suffix, "")

    def test_facebook_reel_id_is_used_to_find_existing_output(self):
        worker = DownloadWorker(
            "https://www.facebook.com/reel/1649266366591892",
            Path(tempfile.mkdtemp()),
            "Melhor disponível",
            audio_only=False,
            allow_playlist=False,
            container="MP4",
        )
        tokens = worker._item_output_tokens({
            "id": "single",
            "url": "https://www.facebook.com/reel/1649266366591892",
        })
        self.assertIn("1649266366591892", tokens)

    def test_parse_parallel_urls_deduplicates_and_validates(self):
        urls = parse_parallel_urls(
            " https://example.test/a \nhttps://example.test/b\n\nhttps://example.test/a"
        )
        self.assertEqual(urls, ["https://example.test/a", "https://example.test/b"])
        with self.assertRaisesRegex(ValueError, "duas URLs"):
            parse_parallel_urls("https://example.test/a\nhttps://example.test/a")
        with self.assertRaisesRegex(ValueError, "linha 2"):
            parse_parallel_urls("https://example.test/a\nfile:///tmp/video.mp4")

    def test_parallel_output_namespaces_are_stable_and_unique_per_url(self):
        first = "https://cdn.example.test/file.mp4?sig=one"
        second = "https://cdn.example.test/file.mp4?sig=two"
        self.assertEqual(output_suffix_for_url(first), output_suffix_for_url(first))
        self.assertNotEqual(output_suffix_for_url(first), output_suffix_for_url(second))

    def test_invalid_video_lookup_does_not_cross_parallel_namespaces(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir)
            item = {"id": "same-video-id", "url": "https://example.test/video"}
            output_a = destination / f"Title [same-video-id] [link-{'a' * 16}].mp4"
            output_a.write_bytes(b"old invalid file")
            legacy_output = destination / "Legacy [same-video-id].mp4"
            legacy_output.write_bytes(b"old legacy file")
            worker_a = DownloadWorker(
                "https://example.test/source-a", destination, "Melhor disponível",
                audio_only=False, allow_playlist=False, container="MP4", output_suffix="a" * 16,
            )
            worker_b = DownloadWorker(
                "https://example.test/source-b", destination, "Melhor disponível",
                audio_only=False, allow_playlist=False, container="MP4", output_suffix="b" * 16,
            )
            worker_single = DownloadWorker(
                "https://example.test/source-single", destination, "Melhor disponível",
                audio_only=False, allow_playlist=False, container="MP4",
            )
            with patch("medialivre.media_has_video_stream", return_value=False):
                self.assertIsNone(worker_b._existing_invalid_video(item))
                self.assertEqual(worker_a._existing_invalid_video(item), output_a)
                self.assertEqual(worker_single._existing_invalid_video(item), legacy_output)

    def test_direct_media_probe_stops_immediately_when_cancelled(self):
        cancel_event = threading.Event()
        cancel_event.set()
        with self.assertRaises(DirectMediaCancelled):
            probe_direct_media_url("https://example.test/media", cancel_event=cancel_event)


class ParallelDownloadTests(unittest.TestCase):
    def test_runs_no_more_than_configured_workers_and_completes_all(self):
        lock = threading.Lock()
        rendezvous = threading.Barrier(2)
        activity = {"active": 0, "maximum": 0}
        completed = []
        failed = []
        output_suffixes = []

        class FakeDownloadWorker(QObject):
            progress = Signal(int, str)
            item_progress = Signal(int, str)
            log_line = Signal(str)
            completed = Signal(str)
            failed = Signal(str)
            cancelled = Signal()

            def __init__(self, **kwargs):
                super().__init__()
                self.destination = kwargs["destination"]
                output_suffixes.append(kwargs["output_suffix"])

            def cancel(self):
                return None

            def run(self):
                with lock:
                    activity["active"] += 1
                    activity["maximum"] = max(activity["maximum"], activity["active"])
                try:
                    self.progress.emit(40, "teste")
                    rendezvous.wait(timeout=3)
                    time.sleep(0.02)
                    self.completed.emit(str(self.destination))
                finally:
                    with lock:
                        activity["active"] -= 1

        urls = [f"https://example.test/video/{index}" for index in range(4)]
        batch = ParallelDownloadWorker(
            urls, Path(tempfile.mkdtemp()), "Melhor disponível", False, False,
            "Automático", False, concurrency=2,
        )
        batch.completed.connect(completed.append)
        batch.failed.connect(failed.append)
        with patch("medialivre.DownloadWorker", side_effect=FakeDownloadWorker):
            batch.run()
        self.assertEqual(activity["maximum"], 2)
        self.assertEqual(batch._done_count, 4)
        self.assertEqual(len(set(output_suffixes)), 4)
        self.assertEqual(len(completed), 1)
        self.assertFalse(failed, failed)

    def test_failed_batch_does_not_repeat_worker_error_messages(self):
        log_lines = []
        failures = []

        class FakeDownloadWorker(QObject):
            progress = Signal(int, str)
            item_progress = Signal(int, str)
            log_line = Signal(str)
            completed = Signal(str)
            failed = Signal(str)
            cancelled = Signal()

            def __init__(self, **_kwargs):
                super().__init__()

            def cancel(self):
                return None

            def run(self):
                self.log_line.emit("Erro: serviço indisponível")
                self.failed.emit("serviço indisponível")

        batch = ParallelDownloadWorker(
            ["https://example.test/one", "https://example.test/two"],
            Path(tempfile.mkdtemp()), "Melhor disponível", False, False,
            "Automático", False, concurrency=2,
        )
        batch.log_line.connect(log_lines.append, Qt.ConnectionType.DirectConnection)
        batch.failed.connect(failures.append, Qt.ConnectionType.DirectConnection)
        with patch("medialivre.DownloadWorker", side_effect=FakeDownloadWorker):
            batch.run()
        self.assertEqual(sum("serviço indisponível" in line for line in log_lines), 2)
        self.assertFalse(any("Falhou:" in line for line in log_lines))
        self.assertEqual(len(failures), 1)
        self.assertIn("2 falha(s)", failures[0])
        self.assertEqual(set(batch.failed_urls), {"https://example.test/one", "https://example.test/two"})

    def test_partial_batch_exposes_only_failed_urls_for_retry(self):
        completed = []

        class FakeDownloadWorker(QObject):
            progress = Signal(int, str)
            item_progress = Signal(int, str)
            log_line = Signal(str)
            completed = Signal(str)
            failed = Signal(str)
            cancelled = Signal()

            def __init__(self, **kwargs):
                super().__init__()
                self.url = kwargs["url"]

            def cancel(self):
                return None

            def run(self):
                if self.url.endswith("bad"):
                    self.failed.emit("serviço indisponível")
                else:
                    self.completed.emit("/tmp")

        urls = ["https://example.test/good", "https://example.test/bad"]
        batch = ParallelDownloadWorker(
            urls, Path(tempfile.mkdtemp()), "Melhor disponível", False, False,
            "Automático", False, concurrency=2,
        )
        batch.completed.connect(completed.append, Qt.ConnectionType.DirectConnection)
        with patch("medialivre.DownloadWorker", side_effect=FakeDownloadWorker):
            batch.run()
        self.assertEqual(len(completed), 1)
        self.assertEqual(batch.failure_count, 1)
        self.assertEqual(batch.failed_urls, ["https://example.test/bad"])

    def test_cancelled_batch_preserves_failures_that_happened_before_cancel(self):
        failed_logged = threading.Event()
        active_started = threading.Event()
        cancelled = []

        class FakeDownloadWorker(QObject):
            progress = Signal(int, str)
            item_progress = Signal(int, str)
            log_line = Signal(str)
            completed = Signal(str)
            failed = Signal(str)
            cancelled = Signal()

            def __init__(self, **kwargs):
                super().__init__()
                self.url = kwargs["url"]
                self.stop = threading.Event()

            def cancel(self):
                self.stop.set()

            def run(self):
                if self.url.endswith("bad"):
                    self.log_line.emit("Erro: falha simulada")
                    self.failed.emit("falha simulada")
                    failed_logged.set()
                    return
                active_started.set()
                self.stop.wait(timeout=3)
                self.cancelled.emit()

        bad = "https://example.test/bad"
        batch = ParallelDownloadWorker(
            [bad, "https://example.test/slow", "https://example.test/queued"],
            Path(tempfile.mkdtemp()), "Melhor disponível", False, False,
            "Automático", False, concurrency=2,
        )
        batch.cancelled.connect(lambda: cancelled.append(True), Qt.ConnectionType.DirectConnection)
        with patch("medialivre.DownloadWorker", side_effect=FakeDownloadWorker):
            thread = threading.Thread(target=batch.run)
            thread.start()
            self.assertTrue(failed_logged.wait(timeout=3))
            self.assertTrue(active_started.wait(timeout=3))
            batch.cancel()
            thread.join(timeout=4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(cancelled, [True])
        self.assertEqual(batch.failed_urls, [bad])
        self.assertEqual(batch._done_count, 3)

    def test_cancel_stops_all_active_workers(self):
        lock = threading.Lock()
        both_started = threading.Event()
        active = {"count": 0}
        cancelled = []
        progress_states = []
        stop_events = []

        class FakeDownloadWorker(QObject):
            progress = Signal(int, str)
            item_progress = Signal(int, str)
            log_line = Signal(str)
            completed = Signal(str)
            failed = Signal(str)
            cancelled = Signal()

            def __init__(self, **_kwargs):
                super().__init__()
                self.stop = threading.Event()
                stop_events.append(self.stop)

            def cancel(self):
                self.stop.set()

            def run(self):
                with lock:
                    active["count"] += 1
                    if active["count"] == 2:
                        both_started.set()
                self.stop.wait(timeout=5)
                self.cancelled.emit()

        urls = ["https://example.test/one", "https://example.test/two", "https://example.test/three"]
        batch = ParallelDownloadWorker(
            urls, Path(tempfile.mkdtemp()), "Melhor disponível", False, False,
            "Automático", False, concurrency=2,
        )
        batch.cancelled.connect(lambda: cancelled.append(True), Qt.ConnectionType.DirectConnection)
        batch.progress.connect(
            lambda _percent, detail: progress_states.append(detail), Qt.ConnectionType.DirectConnection
        )
        with patch("medialivre.DownloadWorker", side_effect=FakeDownloadWorker):
            thread = threading.Thread(target=batch.run)
            thread.start()
            self.assertTrue(both_started.wait(timeout=3))
            batch.cancel()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(len(stop_events), 2)
        self.assertTrue(all(event.is_set() for event in stop_events))
        self.assertEqual(batch._done_count, 3)
        self.assertTrue(all(batch._task_finished))
        self.assertIn("3/3 tarefas terminadas", progress_states[-1])


class UpdateCheckTests(unittest.TestCase):
    def test_detects_new_release_and_installer_asset(self):
        payload_bytes = b"installer bytes"
        checksum = hashlib.sha256(payload_bytes).hexdigest()
        payload = [{
            "tag_name": "v0.9.0",
            "name": "MediaLivre 0.9.0",
            "html_url": "https://github.com/WolfMan9601/MediaLivre/releases/tag/v0.9.0",
            "assets": [{
                "name": "MediaLivre-Setup-0.9.0-win64.exe",
                "browser_download_url": "https://github.com/WolfMan9601/MediaLivre/releases/download/v0.9.0/MediaLivre-Setup-0.9.0-win64.exe",
            }, {
                "name": "MediaLivre-Setup-0.9.0-win64.exe.sha256",
                "browser_download_url": "https://github.com/WolfMan9601/MediaLivre/releases/download/v0.9.0/MediaLivre-Setup-0.9.0-win64.exe.sha256",
            }],
        }]
        events = []
        worker = UpdateCheckWorker("WolfMan9601/MediaLivre", "0.8.0")
        worker.releases.connect(lambda releases: events.append(releases))
        with patch("medialivre.urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
            worker.run()
        self.assertEqual(events[0][0]["version"], "v0.9.0")
        self.assertTrue(events[0][0]["installer_url"].endswith("MediaLivre-Setup-0.9.0-win64.exe"))
        self.assertTrue(events[0][0]["checksum_url"].endswith(".exe.sha256"))

    def test_extracts_sha256_digest(self):
        digest = "a" * 64
        self.assertEqual(extract_sha256(f"{digest}  MediaLivre-Setup.exe"), digest)
        self.assertIsNone(extract_sha256("checksum ausente"))

    def test_download_worker_validates_checksum_before_completion(self):
        payload_bytes = b"installer bytes"
        checksum = hashlib.sha256(payload_bytes).hexdigest()

        class FakeResponse(io.BytesIO):
            def __init__(self, data, headers=None):
                super().__init__(data)
                self.headers = headers or {}

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "MediaLivre-Setup-test.exe"
            events = []
            worker = InstallerDownloadWorker(
                "https://example.test/MediaLivre-Setup-test.exe",
                "https://example.test/MediaLivre-Setup-test.exe.sha256",
                target,
            )
            worker.completed.connect(lambda path: events.append(("completed", path)))
            worker.failed.connect(lambda message: events.append(("failed", message)))
            with patch(
                "medialivre.urlopen",
                side_effect=[
                    FakeResponse(payload_bytes, {"Content-Length": str(len(payload_bytes))}),
                    FakeResponse(f"{checksum}  MediaLivre-Setup-test.exe".encode()),
                ],
            ):
                worker.run()
            self.assertEqual(events[0][0], "completed")
            self.assertEqual(Path(events[0][1]).read_bytes(), payload_bytes)
            self.assertFalse(target.with_name(f".{target.name}.part").exists())

    def test_download_worker_rejects_release_without_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "MediaLivre-Setup-test.exe"
            events = []
            worker = InstallerDownloadWorker(
                "https://example.test/MediaLivre-Setup-test.exe",
                "",
                target,
            )
            worker.failed.connect(lambda message: events.append(message))
            worker.run()
            self.assertIn("checksum SHA-256", events[0])
            self.assertFalse(target.exists())

    def test_start_installer_process_unwraps_qprocess_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "MediaLivre-Setup-test.exe"
            target.write_bytes(b"installer")
            with patch("medialivre.QProcess.startDetached", return_value=(False, -1)) as start:
                self.assertFalse(start_installer_process(str(target)))
            with patch("medialivre.QProcess.startDetached", return_value=(True, 1234)) as start:
                self.assertTrue(start_installer_process(str(target)))
                self.assertEqual(start.call_args.args[0], str(target))
                self.assertIn("/VERYSILENT", start.call_args.args[1])


class FormatSelectionTests(unittest.TestCase):
    def test_quality_limit_is_applied(self):
        self.assertEqual(
            quality_format("720p", False),
            "bestvideo[height<=720]+bestaudio/best[height<=720]",
        )
        self.assertEqual(quality_format("480p", False), "bestvideo[height<=480]+bestaudio/best[height<=480]")

    def test_mp4_selects_compatible_streams(self):
        self.assertEqual(
            quality_format("720p", False, "MP4"),
            "bestvideo[vcodec^=avc1][ext=mp4][height<=720]+bestaudio[ext=m4a]/best[vcodec^=avc1][ext=mp4][height<=720]/bestvideo[ext=mp4][height<=720]+bestaudio[ext=m4a]/best[ext=mp4][height<=720]",
        )

    def test_best_available_and_audio_only(self):
        self.assertEqual(quality_format("Melhor disponível", False), "bestvideo+bestaudio/best")
        self.assertEqual(quality_format("1080p", True), "bestaudio/best")

    def test_video_container_postprocessors(self):
        self.assertEqual(container_options("Automático"), {})
        self.assertEqual(container_options("MP4"), {"merge_output_format": "mp4"})
        self.assertEqual(
            container_options("MKV")["postprocessors"],
            [{"key": "FFmpegVideoConvertor", "preferedformat": "mkv"}],
        )
        avi = container_options("AVI")
        self.assertEqual(avi["postprocessors"], [{"key": "FFmpegVideoConvertor", "preferedformat": "avi"}])
        self.assertIn("-c:a", avi["postprocessor_args"]["videoconvertor+ffmpeg_o"])

    def test_thumbnail_download_and_embed_options(self):
        audio = media_processing_options(True, True, "MP4")
        self.assertTrue(audio["writethumbnail"])
        self.assertEqual(
            [pp["key"] for pp in audio["postprocessors"]],
            ["FFmpegThumbnailsConvertor", "FFmpegExtractAudio", "EmbedThumbnail"],
        )
        self.assertFalse(audio["postprocessors"][-1]["already_have_thumbnail"])
        avi = media_processing_options(True, False, "AVI")
        self.assertEqual(
            [pp["key"] for pp in avi["postprocessors"]],
            ["FFmpegVideoConvertor"],
        )
        automatic = media_processing_options(True, False, "Automático")
        self.assertNotIn("postprocessors", automatic)
        disabled = media_processing_options(False, False, "MP4")
        self.assertNotIn("writethumbnail", disabled)

class PlaylistProgressTests(unittest.TestCase):
    def test_reports_item_percent_and_overall_playlist_percent(self):
        overall, item, item_label, batch_label = progress_details({
            "status": "downloading",
            "downloaded_bytes": 50,
            "total_bytes": 100,
            "info_dict": {
                "playlist_index": 3,
                "n_entries": 10,
                "playlist_title": "A minha lista",
                "title": "Vídeo atual",
            },
        })
        self.assertEqual((overall, item), (25, 50))
        self.assertIn("3/10", item_label)
        self.assertIn("Vídeo atual", item_label)
        self.assertIn("A minha lista", batch_label)

    def test_handles_unknown_playlist_total_and_finished_item(self):
        overall, item, item_label, batch_label = progress_details({
            "status": "finished",
            "info_dict": {"playlist_index": 4, "n_entries": "N/A", "title": "Último vídeo"},
        })
        self.assertEqual((overall, item), (100, 100))
        self.assertIn("Item 4", item_label)
        self.assertIn("total por determinar", batch_label)

    def test_worker_emits_updated_item_when_playlist_entry_changes(self):
        worker = DownloadWorker("https://example.com/list", Path("."), "720p", False, True)
        overall_events = []
        item_events = []
        worker.progress.connect(lambda percent, label: overall_events.append((percent, label)))
        worker.item_progress.connect(lambda percent, label: item_events.append((percent, label)))
        for index, title, downloaded in [(1, "Primeiro", 50), (2, "Segundo", 20)]:
            worker._progress_hook({
                "status": "downloading",
                "downloaded_bytes": downloaded,
                "total_bytes": 100,
                "info_dict": {
                    "playlist_index": index,
                    "n_entries": 2,
                    "playlist_title": "Demonstração",
                    "id": str(index),
                    "title": title,
                },
            })
        self.assertEqual([event[0] for event in overall_events], [25, 60])
        self.assertEqual([event[0] for event in item_events], [50, 20])
        self.assertIn("Primeiro", item_events[0][1])
        self.assertIn("Segundo", item_events[1][1])

    def test_skip_request_targets_only_current_item(self):
        worker = DownloadWorker("https://example.com/list", Path("."), "720p", False, True)
        worker.total_items = 2
        worker.current_position = 1
        worker.skip_current_item()
        with self.assertRaises(SkipCurrentItem):
            worker._progress_hook({"status": "downloading", "info_dict": {"title": "Primeiro"}})
        self.assertFalse(worker.skip_requested.is_set())


class CollectionSelectionDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_artist_options_filter_playlist_and_select_only_visible_unchecks_hidden_items(self):
        items = [
            {"index": 1, "id": "s1", "title": "Coração Distante", "artist": "Os Filhos de Goiás", "url": "https://example.test/1"},
            {"index": 2, "id": "p1", "title": "Noite de Verão", "artist": "Banda Solar", "url": "https://example.test/2"},
            {"index": 3, "id": "s2", "title": "Dueto", "artists": ["Os Filhos de Goiás", "Mariana Silva"], "url": "https://example.test/3"},
        ]
        dialog = CollectionSelectionDialog("Teste", items)
        try:
            artist_index = dialog.artist_filter.findData("os filhos de goias")
            self.assertGreaterEqual(artist_index, 0)
            self.assertIn("(2)", dialog.artist_filter.itemText(artist_index))
            dialog.artist_filter.setCurrentIndex(artist_index)
            self.assertFalse(dialog.items_list.item(0).isHidden())
            self.assertTrue(dialog.items_list.item(1).isHidden())
            self.assertFalse(dialog.items_list.item(2).isHidden())
            dialog._select_filtered()
            self.assertEqual([item["id"] for item in dialog.selected_items()], ["s1", "s2"])
            self.assertIn("2 de 3", dialog.results_label.text())
        finally:
            dialog.close()


if __name__ == "__main__":
    unittest.main()
