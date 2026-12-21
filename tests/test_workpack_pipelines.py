import json
import hashlib
import time
import zipfile

import pytest
from pathlib import Path

from app.services.subtitle_extraction import SubtitleExtractionResult
from app.services.ocr_client import OcrResult, OcrWorkerError
from app.services.process_runner import ProcessExecutionError
from tests.helpers import wait_workpack, embedded_reference


def _configure_probe(monkeypatch, subtitle_type: str = "text", duration=100.0) -> None:
    async def probe(path, timeout):
        return {"path": str(path), "name": path.name, "sizeBytes": path.stat().st_size,
                "container": "matroska", "durationSeconds": duration, "width": 1920, "height": 1080,
                "avgFrameRate": "24000/1001", "rFrameRate": "24000/1001", "videoCodec": "h264",
                "audioTracks": [], "embeddedSubtitles": [embedded_reference(subtitle_type)]}

    monkeypatch.setattr("app.services.job_manager.probe_media", probe)


def _configure_extraction(monkeypatch) -> None:
    async def extract(reference, media_path, target, timeout):
        target.mkdir(parents=True, exist_ok=True)
        output = target / "selected.eng.srt"
        output.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
        return SubtitleExtractionResult([output], [])

    monkeypatch.setattr("app.services.job_manager.extract_embedded", extract)


def test_inspection_v2_does_not_copy_materials_and_keeps_rejections(client, settings):
    media = settings.media_roots[0] / "Lost.S01E23.mkv"
    media.write_bytes(b"media")
    (media.parent / "Lost.S01E23.pl.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nTekst\n")
    (media.parent / "Lost.S01E24.pl.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nInny\n")
    response = client.post("/api/workpacks", json={"mediaPath": str(media), "taskType": "INSPECT"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "INSPECTION_READY"
    report = body["report"]
    assert report["reportVersion"] == 2 and report["pipeline"] == "INSPECT"
    assert report["media"]["identity"]["kind"] == "EPISODE"
    assert report["mediaInspection"]["fps"]["fraction"] == "24/1"
    assert report["mediaInspection"]["container"] == "matroska"
    assert report["mediaInspection"]["video_codec"] == "h264"
    assert (report["mediaInspection"]["width"], report["mediaInspection"]["height"]) == (1920, 1080)
    assert report["embeddedSubtitleTracks"] == []
    assert report["polishCandidateInspection"][0]["segments"] == 1
    assert report["polishCandidateInspection"][0]["structuralErrors"]["malformedSegments"] == 0
    assert report["rejectedSubtitleCandidates"] == [] and report["rejectedPolishCandidates"] == []
    assert report["ignoredUnrelatedSubtitleFiles"] == 1
    assert report["polishCandidates"] == [] and report["incompleteReasons"] == []
    assert report["workpack"] is None
    assert not (settings.data_root / "work" / "jobs" / body["jobId"]).exists()


def test_sync_requires_english_and_a_valid_polish_candidate(client, media_file):
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_SYNC"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "WORKPACK_INCOMPLETE"
    assert set(body["report"]["incompleteReasons"]) == {
        "Brak wymaganej referencji", "Brak prawidłowo dopasowanego kandydata polskiego"}


def test_sync_is_ready_with_english_and_matched_polish(client, media_file, monkeypatch):
    _configure_probe(monkeypatch); _configure_extraction(monkeypatch)
    media_file.with_name("Example Movie.pl.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nTekst\n")
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_SYNC"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "WORKPACK_READY"
    assert body["report"]["pipeline"] == "PREPARE_SYNC"
    assert body["report"]["incompleteReasons"] == []
    hypothesis = body["report"]["synchronizationHypotheses"][0]
    assert {"englishSegments", "polishSegments", "hypothesis", "offsetMs", "spreadMs",
            "analysisCoverage", "confidence", "verification", "sufficientAnchors"} <= hypothesis.keys()
    assert hypothesis["sufficientAnchors"] is False
    with zipfile.ZipFile(body["report"]["workpack"]["path"]) as archive:
        names = set(archive.namelist())
        assert names == {"manifest.json", "REQUEST.md", "reference/selected/selected.eng.srt",
                         "polish/candidate-001.pl.srt", "analysis/inspection-report.json",
                         "analysis/media-summary.json", "analysis/subtitle-streams.json",
                         "analysis/timing-comparison.json", "checksums.sha256"}
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["schema_version"] == "subtitle-workpack-v2"
        assert manifest["expected_output"]["preserve_timing"] is False
        assert manifest["expected_output"]["preserve_text"] is True
        assert "AI-Synced" in manifest["expected_output"]["filename"]
        timing = json.loads(archive.read("analysis/timing-comparison.json"))
        assert timing["readySynchronization"] is False
        inspection = json.loads(archive.read("analysis/inspection-report.json"))
        assert {"mediaIdentity", "media", "embeddedSubtitleTracks", "englishRanking",
                "polishCandidates", "rejectedPolishCandidates", "synchronizationHypotheses"} <= inspection.keys()


def test_raw_overrun_is_reviewable_and_does_not_establish_different_production(client, settings, monkeypatch):
    media = settings.media_roots[0] / "Scenes From A Marriage - S01E01 - Innocence and Panic Bluray-1080p.mkv"
    media.write_bytes(b"media")
    subtitle = media.with_name("Scenes From A Marriage - S01E01 - Innocence and Panic Bluray-1080p.pol.srt")
    cue_starts = [round(16_040 + index * (3_351_289 - 16_040) / 622) for index in range(623)]
    subtitle.write_text("\n".join(
        f"{number}\n{start // 3_600_000:02d}:{start // 60_000 % 60:02d}:{start // 1_000 % 60:02d},{start % 1_000:03d} --> "
        f"{(start + 1_000) // 3_600_000:02d}:{(start + 1_000) // 60_000 % 60:02d}:"
        f"{(start + 1_000) // 1_000 % 60:02d},{(start + 1_000) % 1_000:03d}\nTekst {number}\n"
        for number, start in enumerate(cue_starts, 1)
    ), encoding="utf-8")

    async def probe(path, timeout):
        reference = embedded_reference("graphic")
        reference["codec"] = "dvd_subtitle"
        return {"path": str(path), "name": path.name, "sizeBytes": path.stat().st_size,
                "container": "matroska", "durationSeconds": 3130.388, "width": 1440, "height": 1080,
                "avgFrameRate": "24000/1001", "rFrameRate": "24000/1001", "videoCodec": "hevc",
                "audioTracks": [{"language": "swe"}], "embeddedSubtitles": [reference]}

    async def extract(reference, media_path, target, timeout):
        target.mkdir(parents=True, exist_ok=True)
        index_path = target / "selected.eng.idx"
        timestamps = [round(46_463 + index * (3_057_388 - 46_463) / 759) for index in range(760)]
        index_path.write_text("# VobSub index file, v7\nid: en, index: 0\n" + "\n".join(
            f"timestamp: {value // 3_600_000:02d}:{value // 60_000 % 60:02d}:"
            f"{value // 1_000 % 60:02d}:{value % 1_000:03d}, filepos: {number:09X}"
            for number, value in enumerate(timestamps)
        ), encoding="utf-8")
        sub_path = target / "selected.eng.sub"
        sub_path.write_bytes(b"vobsub")
        return SubtitleExtractionResult([index_path, sub_path], [])

    monkeypatch.setattr("app.services.job_manager.probe_media", probe)
    monkeypatch.setattr("app.services.job_manager.extract_embedded", extract)
    response = client.post("/api/workpacks", json={"mediaPath": str(media), "taskType": "PREPARE_SYNC"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "NEEDS_OCR"
    assert len(body["report"]["polishCandidates"]) == 1
    suspect = body["report"]["polishCandidateInspection"][0]
    assert suspect["timingCompatibility"] == "UNKNOWN"
    assert suspect["reasonCode"] == "RAW_TIMING_OVERRUN"
    assert suspect["contentCompatibility"] == "UNDETERMINED"
    assert suspect["eligibleByDefault"] is True
    assert body["report"]["incompleteReasons"] == []
    assert body["report"]["synchronizationHypotheses"] == []
    with zipfile.ZipFile(body["report"]["workpack"]["path"]) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["reference"]["cueCount"] == 760
        assert manifest["reference"]["firstMs"] == 46_463
        assert manifest["reference"]["lastMs"] == 3_057_388
        assert manifest["polish_candidates"][0]["exportPurpose"] == "SYNCHRONIZATION"
        assert manifest["polish_candidates"][0]["eligibleByDefault"] is True
        assert manifest["expected_output"]["preserve_timing"] is False
        assert manifest["expected_output"]["preserve_text"] is True
        assert "AI-Synced" in manifest["expected_output"]["filename"]
        assert archive.read(manifest["polish_candidates"][0]["archiveName"]) == subtitle.read_bytes()
        assert manifest["polish_candidates"][0]["archiveName"] in archive.read("REQUEST.md").decode()


def test_workpack_process_error_is_visible_in_failed_event(client, media_file, monkeypatch):
    _configure_probe(monkeypatch)

    async def fail(*args, **kwargs):
        raise ProcessExecutionError("Nie udało się wyeksportować ścieżki DVD/VobSub. kod 2: test")

    monkeypatch.setattr("app.services.job_manager.extract_embedded", fail)
    created = client.post("/api/tasks", json={"mediaPath": str(media_file), "mode": "PREPARE_SYNC"})
    body = wait_workpack(client, created.json()["jobId"])
    assert body["status"] == "FAILED"
    assert "DVD/VobSub" in body["errorMessage"]
    assert "DVD/VobSub" in client.app.state.jobs.events(body["jobId"])[-1].message


def test_polish_subtitle_overrun_is_reported(client, media_file):
    media_file.with_name("Example Movie.pl.srt").write_text(
        "1\n00:01:45,000 --> 00:01:46,000\nTekst\n", encoding="utf-8"
    )
    created = client.post("/api/tasks", json={"mediaPath": str(media_file), "mode": "INSPECT"})
    body = wait_workpack(client, created.json()["jobId"])
    assert any("00:00:06.000 po zakończeniu materiału" in warning for warning in body["report"]["warnings"])
    assert body["report"]["polishCandidateInspection"][0]["endOverrunSeconds"] == 6


def test_translation_requires_text_english_but_not_polish(client, media_file, monkeypatch):
    _configure_probe(monkeypatch); _configure_extraction(monkeypatch)
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_TRANSLATION"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "WORKPACK_READY"
    assert body["report"]["pipeline"] == "PREPARE_TRANSLATION"
    assert body["report"]["requiresOcr"] is False
    assert body["report"]["polishCandidates"] == [] and body["report"]["incompleteReasons"] == []
    with zipfile.ZipFile(body["report"]["workpack"]["path"]) as archive:
        assert set(archive.namelist()) == {"manifest.json", "REQUEST.md",
            "reference/selected/selected.eng.srt", "analysis/media-summary.json", "analysis/reference-timeline.json",
            "analysis/source-ranking.json", "analysis/subtitle-streams.json", "checksums.sha256"}
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["reference"]["requiresOcr"] is False
        assert manifest["nextAction"] == "TRANSLATE"
        assert "AI-Translated" in manifest["expected_output"]["filename"]
        assert manifest["expected_output"]["preserve_timing"] is True
        assert manifest["expected_output"]["preserve_text"] is False


def test_translation_vobsub_builds_downloadable_ocr_pack(client, media_file, settings, monkeypatch):
    _configure_probe(monkeypatch, "graphic")
    settings.ocr_worker_url = "http://subtitle-ocr-worker:8090"
    calls = []

    async def fake_process(arguments, timeout, accepted_returncodes=(0,)):
        calls.append(arguments[0])
        output = Path(arguments[-1].split(":", 1)[-1])
        if arguments[0] == "ffmpeg":
            output.write_bytes(b"temporary-matroska")
        else:
            timestamps = [round(46_463 + index * (3_057_388 - 46_463) / 759) for index in range(760)]
            output.write_text(
                "# VobSub index file, v7\nid: en, index: 0\n" + "\n".join(
                    f"timestamp: {value // 3_600_000:02d}:{value // 60_000 % 60:02d}:"
                    f"{value // 1_000 % 60:02d}:{value % 1_000:03d}, filepos: {number:09X}"
                    for number, value in enumerate(timestamps)
                ) + "\n",
                encoding="utf-8",
            )
            output.with_suffix(".sub").write_bytes(b"vobsub-payload")
        return type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr("app.services.subtitle_extraction.run_process", fake_process)
    def stamp(milliseconds):
        return (f"{milliseconds // 3_600_000:02d}:{milliseconds // 60_000 % 60:02d}:"
                f"{milliseconds // 1_000 % 60:02d},{milliseconds % 1_000:03d}")

    starts = [46_463 + round(number * (3_057_388 - 46_463) / 759) for number in range(760)]
    ocr_cues = "\n".join(
        f"{number + 1}\n{stamp(start)} --> {stamp(start + 1_000)}\n"
        f"{'| dont' if number == 0 else 'English dialogue'} {number + 1}\n"
        for number, start in enumerate(starts)
    ).encode()

    async def recognize(paths, worker_url, timeout, maximum_output_bytes):
        assert {path.name for path in paths} == {"selected.eng.idx", "selected.eng.sub"}
        assert worker_url == settings.ocr_worker_url
        return OcrResult(ocr_cues, "seconv+tesseract", 760, 0, 46_463, 3_057_388, 3_058_388, [])

    monkeypatch.setattr("app.services.job_manager.recognize_reference", recognize)
    original_probe = __import__("app.services.job_manager", fromlist=["probe_media"]).probe_media

    async def dvd_probe(path, timeout):
        data = await original_probe(path, timeout)
        data["embeddedSubtitles"][0]["codec"] = "dvd_subtitle"
        data["durationSeconds"] = 3130.388
        return data

    monkeypatch.setattr("app.services.job_manager.probe_media", dvd_probe)
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_TRANSLATION"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "WORKPACK_READY"
    assert body["progress"] == 100
    assert body["report"]["requiresOcr"] is False
    assert body["report"]["nextAction"] == "TRANSLATE_AND_REVIEW_OCR"
    assert body["report"]["ocr"]["engine"] == "seconv+tesseract"
    assert body["report"]["ocr"]["structuralQuality"] == "GOOD"
    assert body["report"]["ocr"]["textQuality"] == "WARNING"
    assert body["report"]["incompleteReasons"] == []
    assert body["report"]["workpack"] is not None
    assert calls == ["ffmpeg", "mkvextract"]
    event_messages = [event.message for event in client.app.state.jobs.events(body["jobId"])]
    assert any(message.startswith("ffprobe: kontener=") for message in event_messages)
    assert any(message.startswith("Źródła napisów:") for message in event_messages)
    assert any(message.startswith("Wybrano referencję:") for message in event_messages)
    assert any(message.startswith("Ekstrakcja zakończona:") for message in event_messages)
    assert any(message.startswith("Timeline graficzny:") for message in event_messages)
    assert any(message.startswith("OCR zakończony:") for message in event_messages)
    assert any(message.startswith("Archiwum:") for message in event_messages)
    downloaded = client.get(f"/api/tasks/{body['jobId']}/download")
    assert downloaded.status_code == 200
    with zipfile.ZipFile(__import__("io").BytesIO(downloaded.content)) as archive:
        names = set(archive.namelist())
        assert {"reference/selected/selected.eng.idx", "reference/selected/selected.eng.sub",
                "reference/selected/selected.eng.ocr.srt", "analysis/reference-graphic-timeline.json",
                "analysis/reference-timeline.json", "analysis/source-ranking.json"} <= names
        assert not any(name.startswith("polish/") for name in names)
        timeline = json.loads(archive.read("analysis/reference-graphic-timeline.json"))
        assert timeline == {"cueCount": 760, "durationCoverage": 3057388 / 3130388,
                            "firstMs": 46463, "lastMs": 3057388}
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["reference"]["requiresOcr"] is False
        assert manifest["reference"]["ocr"]["cueCount"] == 760
        assert manifest["reference"]["ocr"]["structuralQuality"] == "GOOD"
        assert manifest["reference"]["ocr"]["textQuality"] == "WARNING"
        assert manifest["reference"]["ocr"]["structuralWarnings"] == []
        assert manifest["reference"]["ocr"]["textWarnings"]
        assert "warnings" not in manifest["reference"]["ocr"]
        ranking = json.loads(archive.read("analysis/source-ranking.json"))
        assert ranking["polish"] == []
        quality = json.loads(archive.read("analysis/ocr-quality-report.json"))
        assert "quality" not in quality
        assert quality["structuralQuality"] == "GOOD"
        assert quality["textQuality"] == "WARNING"
        assert manifest["nextAction"] == "TRANSLATE_AND_REVIEW_OCR"
        assert "analysis/ocr-quality-report.json" in names
        assert "AI-Translated" in manifest["expected_output"]["filename"]
        checksum_lines = archive.read("checksums.sha256").decode().splitlines()
        for line in checksum_lines:
            digest, name = line.split("  ", 1)
            assert hashlib.sha256(archive.read(name)).hexdigest() == digest
    job_dir = settings.data_root / "work" / "jobs" / body["jobId"]
    assert not any(path.name.endswith(".mks") for path in job_dir.rglob("*"))


def test_translation_pgs_builds_ocr_pack_with_sup(client, media_file, monkeypatch):
    _configure_probe(monkeypatch, "graphic")

    async def extract(reference, media_path, target, timeout):
        target.mkdir(parents=True, exist_ok=True)
        output = target / "selected.eng.sup"
        output.write_bytes(b"pgs")
        return SubtitleExtractionResult([output], [])

    async def graphic(*args, **kwargs):
        return {"event_count": 2, "events": [{"start_ms": 1000}, {"start_ms": 99000}]}

    monkeypatch.setattr("app.services.job_manager.extract_embedded", extract)
    monkeypatch.setattr("app.services.job_manager.graphic_timeline", graphic)
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_TRANSLATION"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "NEEDS_OCR" and body["report"]["workpack"]
    with zipfile.ZipFile(body["report"]["workpack"]["path"]) as archive:
        assert "reference/selected/selected.eng.sup" in archive.namelist()
        assert "analysis/reference-graphic-timeline.json" in archive.namelist()


def test_translation_keeps_needs_ocr_pack_when_worker_fails(client, media_file, settings, monkeypatch):
    _configure_probe(monkeypatch, "graphic")
    settings.ocr_worker_url = "http://subtitle-ocr-worker:8090"

    async def extract(reference, media_path, target, timeout):
        target.mkdir(parents=True, exist_ok=True)
        output = target / "selected.eng.sup"
        output.write_bytes(b"pgs")
        return SubtitleExtractionResult([output], [])

    async def graphic(*args, **kwargs):
        return {"event_count": 2, "events": [{"start_ms": 1000}, {"start_ms": 99000}]}

    async def failed_ocr(*args, **kwargs):
        raise OcrWorkerError("worker testowo niedostępny")

    monkeypatch.setattr("app.services.job_manager.extract_embedded", extract)
    monkeypatch.setattr("app.services.job_manager.graphic_timeline", graphic)
    monkeypatch.setattr("app.services.job_manager.recognize_reference", failed_ocr)
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_TRANSLATION"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "NEEDS_OCR"
    assert any("worker testowo niedostępny" in warning for warning in body["report"]["warnings"])
    with zipfile.ZipFile(body["report"]["workpack"]["path"]) as archive:
        assert "reference/selected/selected.eng.sup" in archive.namelist()


def test_translation_invalid_ocr_srt_falls_back_to_graphic_pack(client, media_file, settings, monkeypatch):
    _configure_probe(monkeypatch, "graphic")
    settings.ocr_worker_url = "http://subtitle-ocr-worker:8090"

    async def extract(reference, media_path, target, timeout):
        target.mkdir(parents=True, exist_ok=True)
        output = target / "selected.eng.sup"
        output.write_bytes(b"pgs")
        return SubtitleExtractionResult([output], [])

    async def graphic(*args, **kwargs):
        return {"event_count": 1, "events": [{"start_ms": 1000}]}

    async def invalid_ocr(*args, **kwargs):
        return OcrResult(b"not an srt", "seconv+tesseract", 1, 0, None, None, None, [])

    monkeypatch.setattr("app.services.job_manager.extract_embedded", extract)
    monkeypatch.setattr("app.services.job_manager.graphic_timeline", graphic)
    monkeypatch.setattr("app.services.job_manager.recognize_reference", invalid_ocr)
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_TRANSLATION"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "NEEDS_OCR"
    with zipfile.ZipFile(body["report"]["workpack"]["path"]) as archive:
        names = archive.namelist()
        assert "reference/selected/selected.eng.sup" in names
        assert "reference/selected/selected.eng.ocr.srt" not in names
        assert "analysis/ocr-quality-report.json" not in names


def test_translation_without_english_reference_is_incomplete(client, media_file):
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_TRANSLATION"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "WORKPACK_INCOMPLETE"
    assert body["report"]["workpack"] is not None
    assert body["report"]["incompleteReasons"] == ["Brak wymaganej referencji"]


def test_translation_incomplete_vobsub_pair_fails_without_zip(client, media_file, settings, monkeypatch):
    _configure_probe(monkeypatch, "graphic")

    async def fake_process(arguments, timeout, accepted_returncodes=(0,)):
        output = Path(arguments[-1].split(":", 1)[-1])
        if arguments[0] == "ffmpeg":
            output.write_bytes(b"temporary-matroska")
        else:
            output.write_text(
                "# VobSub index file, v7\nid: en, index: 0\n"
                "timestamp: 00:00:01:000, filepos: 000000000\n", encoding="utf-8"
            )
        return type("Result", (), {"returncode": 0, "stderr": "", "stdout": ""})()

    monkeypatch.setattr("app.services.subtitle_extraction.run_process", fake_process)
    original_probe = __import__("app.services.job_manager", fromlist=["probe_media"]).probe_media

    async def dvd_probe(path, timeout):
        data = await original_probe(path, timeout)
        data["embeddedSubtitles"][0]["codec"] = "dvd_subtitle"
        return data

    monkeypatch.setattr("app.services.job_manager.probe_media", dvd_probe)
    response = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "PREPARE_TRANSLATION"})
    body = wait_workpack(client, response.json()["jobId"])
    assert body["status"] == "FAILED"
    assert "DVD/VobSub" in body["errorMessage"]
    job_dir = settings.data_root / "work" / "jobs" / body["jobId"]
    assert not list(job_dir.glob("*.zip"))
    assert not any(path.name.endswith(".mks") for path in job_dir.rglob("*"))


def test_graphic_inspection_uses_timeline_without_export_and_leaves_no_directory(client, media_file, settings, monkeypatch):
    _configure_probe(monkeypatch, "graphic")
    async def forbidden_extract(*args, **kwargs):
        raise AssertionError("INSPECT must not export PGS/SUP")
    async def fake_timeline(*args, **kwargs):
        return {"event_count": 1, "events": [{"start_ms": 1000}]}
    monkeypatch.setattr("app.services.job_manager.extract_embedded", forbidden_extract)
    monkeypatch.setattr("app.services.job_manager.graphic_timeline", fake_timeline)
    created = client.post("/api/tasks", json={"mediaPath": str(media_file), "mode": "INSPECT"})
    body = wait_workpack(client, created.json()["jobId"])
    assert body["status"] == "INSPECTION_READY" and body["report"]["workpack"] is None
    assert not (settings.data_root / "work" / "jobs" / body["jobId"]).exists()


def test_unified_tasks_api_accepts_mode_and_legacy_endpoint_remains(client, media_file):
    created = client.post("/api/tasks", json={"mediaPath": str(media_file), "mode": "INSPECT"})
    assert created.status_code == 202 and created.json()["mode"] == "INSPECT"
    body = wait_workpack(client, created.json()["jobId"])
    assert body["report"]["pipeline"] == "INSPECT"
    assert client.get(f"/api/tasks/{created.json()['jobId']}").status_code == 200
    legacy = client.post("/api/workpacks", json={"mediaPath": str(media_file), "taskType": "INSPECT"})
    assert legacy.status_code == 202


def test_gui_exposes_only_three_polish_modes_and_config_is_v2(client):
    html = client.get("/").text
    assert all(label in html for label in ("Sprawdź napisy", "Przygotuj do synchronizacji",
                                           "Przygotuj do tłumaczenia"))
    assert "SYNC_AND_LANGUAGE_REVIEW" not in html and "INSPECT_SUBTITLES" not in html
    assert client.get("/api/workpacks/config").json()["schemaVersion"] == "subtitle-workpack-v2"
    assert client.get("/api/workpacks/config").json()["ocrWorkerEnabled"] is False
    javascript = client.get("/static/app.js").text
    assert "Pobierz pakiet do OCR i tłumaczenia" not in javascript
    assert "function fileSize" in javascript
    assert "fileSize(pack.sizeBytes)" in javascript
    assert "Struktura OCR poprawna — tekst wymaga korekty językowej" in javascript
    assert "requestAnimationFrame" in javascript
    assert "data.progress" in javascript
    assert "Pobieranie workpacka · Film:" in javascript


@pytest.mark.parametrize("mode, count", [("PREPARE_TRANSLATION", 2), ("PREPARE_SYNC", 1)])
def test_external_english_requires_confirmation_and_copies_selected_file(client, media_file, settings, mode, count):
    content = "1\n00:00:01,000 --> 00:00:02,000\nYou are not the one and you know it is true.\n"
    external = media_file.with_suffix('.srt')
    external.write_text(content)
    other = media_file.with_name(media_file.stem + '.eng.srt')
    if count > 1:
        other.write_text(content.replace('true', 'false'))
    if mode == 'PREPARE_SYNC':
        media_file.with_name(media_file.stem + '.pl.srt').write_text(content.replace('You are not the one and you know it is true.', 'To jest polski tekst.'))
    response = client.post('/api/tasks', json={'mediaPath': str(media_file), 'mode': mode})
    job_id = response.json()['jobId']
    body = wait_workpack(client, job_id)
    assert body['status'] == 'WORKPACK_INCOMPLETE'
    assert body['report']['selectedEnglish'] is None
    assert body['report']['externalReferenceConfirmationRequired'] is True
    assert len(body['report']['englishRanking']) == count
    assert not list((settings.data_root / 'work' / 'jobs' / job_id).rglob('selected.eng.srt'))
    assert client.post(f'/api/workpacks/{job_id}/reference', json={'referenceSourceId': 'external:missing.srt'}).status_code == 422
    response = client.post(f'/api/workpacks/{job_id}/reference', json={'referenceSourceId': f'external:{external.name}'})
    assert response.status_code == 202
    for _ in range(300):
        body = client.get(f'/api/workpacks/{job_id}').json()
        if body['report'].get('selectedEnglish') or body['status'] == 'FAILED':
            break
        time.sleep(.01)
    assert body['status'] == 'WORKPACK_READY', body
    assert body['report']['externalReferenceConfirmationRequired'] is False
    assert body['report']['selectedEnglish']['name'] == external.name
    with zipfile.ZipFile(body['report']['workpack']['path']) as archive:
        assert archive.read('reference/selected/selected.eng.srt') == content.encode()
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['reference']['sourceType'] == 'external'
        assert str(media_file.parent) not in json.dumps(manifest)
    assert external.read_text() == content
    events = client.get(f'/api/jobs/{job_id}/events?after={response.json()["afterSequence"]}').text
    assert 'WORKPACK_INCOMPLETE' not in events
    assert 'WORKPACK_READY' in events


def test_embedded_reference_remains_automatic_with_external_english(client, media_file, monkeypatch):
    _configure_probe(monkeypatch)
    _configure_extraction(monkeypatch)
    media_file.with_suffix('.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nYou are not the one and you know it is true.\n')
    response = client.post('/api/tasks', json={'mediaPath': str(media_file), 'mode': 'PREPARE_TRANSLATION'})
    body = wait_workpack(client, response.json()['jobId'])
    assert body['status'] == 'WORKPACK_READY'
    assert body['report']['selectedEnglish']['sourceType'] == 'embedded'
    assert body['report']['externalReferenceConfirmationRequired'] is False


def test_manual_embedded_reference_rebuild_changes_selected_track_and_zip(client, media_file, settings, monkeypatch):
    settings.include_graphic_reference = True
    tracks = [
        {**embedded_reference('graphic'), 'streamIndex': 4, 'title': 'English', 'default': False},
        {**embedded_reference(), 'streamIndex': 13, 'title': None, 'default': False},
    ]

    async def probe(path, timeout):
        return {'path': str(path), 'name': path.name, 'sizeBytes': path.stat().st_size,
                'durationSeconds': 100, 'audioTracks': [], 'embeddedSubtitles': tracks}

    async def extract(reference, media_path, target, timeout):
        target.mkdir(parents=True, exist_ok=True)
        output = target / ('selected.eng.sup' if reference['type'] == 'graphic' else 'selected.eng.srt')
        output.write_bytes(b'PGS fixture' if reference['type'] == 'graphic' else
                           b'1\n00:00:01,000 --> 00:00:02,000\nHello\n')
        return SubtitleExtractionResult([output], [])

    async def graphic(*args):
        return {'event_count': 1, 'events': [{'start_ms': 1000, 'end_ms': 2000}]}

    monkeypatch.setattr('app.services.job_manager.probe_media', probe)
    monkeypatch.setattr('app.services.job_manager.extract_embedded', extract)
    monkeypatch.setattr('app.services.job_manager.graphic_timeline', graphic)
    media_file.with_suffix('.pl.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nTo jest tekst.\n')
    created = client.post('/api/tasks', json={'mediaPath': str(media_file), 'mode': 'PREPARE_SYNC'})
    job_id = created.json()['jobId']
    body = wait_workpack(client, job_id)
    assert body['status'] == 'NEEDS_OCR'
    assert body['report']['selectedEnglish']['streamIndex'] == 4
    assert body['report']['workpack']['referenceAmbiguous'] is False
    for stream, suffix in [(13, 'srt'), (4, 'sup')]:
        response = client.post(f'/api/workpacks/{job_id}/reference',
                               json={'referenceSourceId': f'embedded:{stream}'})
        assert response.status_code == 202
        body = wait_workpack(client, job_id)
        assert body['status'] == ('NEEDS_OCR' if stream == 4 else 'WORKPACK_READY'), body
        assert body['report']['selectedEnglish']['streamIndex'] == stream
        with zipfile.ZipFile(body['report']['workpack']['path']) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            assert manifest['reference']['streamIndex'] == stream
            selected_files = [name for name in archive.namelist() if name.startswith('reference/selected/')]
            assert selected_files == [f'reference/selected/selected.eng.{suffix}']
        events = client.get(f'/api/jobs/{job_id}/events?after={response.json()["afterSequence"]}').text
        assert ('NEEDS_OCR' if stream == 4 else 'WORKPACK_READY') in events


@pytest.mark.parametrize('mode', ['INSPECT', 'PREPARE_SYNC', 'PREPARE_TRANSLATION'])
def test_real_mov_text_pipeline(client, settings, mov_text_media, monkeypatch, mode):
    from app.services.media_analysis import probe_media

    monkeypatch.setattr('app.services.job_manager.probe_media', probe_media)
    before = hashlib.sha256(mov_text_media.read_bytes()).hexdigest()
    mov_text_media.with_suffix('.pl.srt').write_text('1\n00:00:00,500 --> 00:00:01,500\nTo jest tekst.\n')
    response = client.post('/api/tasks', json={'mediaPath': str(mov_text_media), 'mode': mode})
    assert response.status_code == 202
    body = wait_workpack(client, response.json()['jobId'])
    assert body['status'] == ('INSPECTION_READY' if mode == 'INSPECT' else 'WORKPACK_READY'), body
    assert body['report']['selectedEnglish']['codec'] == 'mov_text'
    if mode == 'INSPECT':
        assert body['report']['workpack'] is None
        assert not (settings.data_root / 'work' / 'jobs' / body['jobId']).exists()
    else:
        with zipfile.ZipFile(body['report']['workpack']['path']) as archive:
            assert b'Hello world.' in archive.read('reference/selected/selected.eng.srt')
            if mode == 'PREPARE_TRANSLATION':
                assert 'reference/selected/selected.original.mp4' in archive.namelist()
    assert hashlib.sha256(mov_text_media.read_bytes()).hexdigest() == before


@pytest.mark.parametrize('mode', ['PREPARE_SYNC', 'PREPARE_TRANSLATION'])
@pytest.mark.parametrize('probe_timeout, extraction_timeout', [(30, 600), (900, 600)])
def test_graphic_packet_scan_uses_full_file_timeout_without_extracting_alternatives(
        client, settings, media_file, monkeypatch, mode, probe_timeout, extraction_timeout):
    settings.include_graphic_reference = True
    settings.ffprobe_timeout_seconds = probe_timeout
    settings.ffmpeg_timeout_seconds = extraction_timeout
    tracks = [
        {**embedded_reference('graphic'), 'streamIndex': 5, 'title': 'English', 'default': False},
        {**embedded_reference(), 'streamIndex': 13, 'title': None},
    ]
    calls = []

    async def probe(path, timeout):
        assert timeout == probe_timeout
        return {'path': str(path), 'name': path.name, 'sizeBytes': path.stat().st_size,
                'durationSeconds': 100, 'audioTracks': [], 'embeddedSubtitles': tracks}

    async def extract(reference, path, target, timeout):
        calls.append(reference['streamIndex'])
        target.mkdir(parents=True, exist_ok=True)
        output = target / 'selected.eng.sup'
        output.write_bytes(b'pgs')
        return SubtitleExtractionResult([output], [])

    async def graphic(path, stream, timeout):
        assert path == media_file and stream == 5
        assert timeout == max(probe_timeout, extraction_timeout)
        return {'event_count': 1, 'events': [{'start_ms': 1000}]}

    monkeypatch.setattr('app.services.job_manager.probe_media', probe)
    monkeypatch.setattr('app.services.job_manager.extract_embedded', extract)
    monkeypatch.setattr('app.services.job_manager.graphic_timeline', graphic)
    media_file.with_suffix('.pl.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nTo jest tekst.\n')
    response = client.post('/api/tasks', json={'mediaPath': str(media_file), 'mode': mode})
    body = wait_workpack(client, response.json()['jobId'])
    assert body['status'] == 'NEEDS_OCR', body
    assert calls == [5]
    assert body['report']['workpack']['referenceAmbiguous'] is True
    assert body['report']['referenceAlternatives'][0]['streamIndex'] == 13
    with zipfile.ZipFile(body['report']['workpack']['path']) as archive:
        assert 'reference/selected/selected.eng.sup' in archive.namelist()
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['reference_alternatives'][0]['streamIndex'] == 13
    events = client.get(f'/api/jobs/{body["jobId"]}/events').text
    assert f'odczyt całego materiału, limit {max(probe_timeout, extraction_timeout)} s' in events


@pytest.mark.parametrize('codec', ['hdmv_pgs_subtitle', 'dvd_subtitle'])
@pytest.mark.parametrize('include_graphics', [False, True])
@pytest.mark.parametrize('outcome', ['success', 'unavailable', 'invalid', 'unconfigured'])
def test_sync_graphic_ocr_pipeline(client, media_file, settings, monkeypatch, codec, include_graphics, outcome):
    import base64
    import io
    import httpx

    settings.include_graphic_reference = include_graphics
    settings.ocr_worker_url = None if outcome == 'unconfigured' else 'http://ocr-worker:8090'
    reference = {**embedded_reference('graphic'), 'codec': codec, 'title': 'English SDH', 'hearingImpaired': True}
    original = media_file.read_bytes()
    graphic_names = ['selected.eng.sup'] if codec == 'hdmv_pgs_subtitle' else ['selected.eng.idx', 'selected.eng.sub']
    ocr_srt = b'1\n00:00:03,000 --> 00:00:04,000\nHello world.\n\n2\n00:00:05,000 --> 00:00:06,000\nGoodbye.\n'
    requests = []

    async def probe(path, timeout):
        return {'path': str(path), 'name': path.name, 'sizeBytes': path.stat().st_size,
                'durationSeconds': 100, 'audioTracks': [], 'embeddedSubtitles': [reference]}

    async def extract(ref, path, target, timeout):
        target.mkdir(parents=True, exist_ok=True)
        files = [target / name for name in graphic_names]
        for path in files:
            path.write_bytes(b'graphic fixture')
            if path.suffix == '.idx':
                path.write_text('# VobSub index file, v7\nid: en, index: 0\ntimestamp: 00:00:01:000, filepos: 000000000\n')
        return SubtitleExtractionResult(files, [])

    async def graphic(*args):
        # Deliberately different from the OCR result: synchronization must use SRT.
        return {'event_count': 1, 'events': [{'start_ms': 1000}]}

    def worker(request):
        requests.append(request)
        assert str(request.url) == 'http://ocr-worker:8090/v1/ocr'
        with zipfile.ZipFile(io.BytesIO(request.content)) as archive:
            assert sorted(archive.namelist()) == sorted(graphic_names)
        if outcome == 'unavailable':
            raise httpx.ConnectError('offline', request=request)
        content = ocr_srt if outcome == 'success' else b'not an srt'
        return httpx.Response(200, json={'srtBase64': base64.b64encode(content).decode(),
                              'engine': 'test-ocr', 'cueCount': 2, 'firstMs': 3000, 'lastMs': 6000})

    async_client = httpx.AsyncClient
    monkeypatch.setattr('app.services.ocr_client.httpx.AsyncClient',
                        lambda **kwargs: async_client(transport=httpx.MockTransport(worker), **kwargs))
    monkeypatch.setattr('app.services.job_manager.probe_media', probe)
    monkeypatch.setattr('app.services.job_manager.extract_embedded', extract)
    monkeypatch.setattr('app.services.job_manager.graphic_timeline', graphic)
    media_file.with_suffix('.pl.srt').write_text('1\n00:00:03,000 --> 00:00:04,000\nTo jest tekst.\n')
    created = client.post('/api/tasks', json={'mediaPath': str(media_file), 'mode': 'PREPARE_SYNC'})
    body = wait_workpack(client, created.json()['jobId'])
    assert body['status'] == ('WORKPACK_READY' if outcome == 'success' else 'NEEDS_OCR'), body
    assert len(requests) == (0 if outcome == 'unconfigured' else 1)
    with zipfile.ZipFile(body['report']['workpack']['path']) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read('manifest.json'))
        assert set(manifest['files']) == names
        for name in graphic_names:
            assert (f'reference/selected/{name}' in names) is include_graphics
        ref = manifest['reference']
        for key in ('streamIndex', 'codec', 'title', 'hearingImpaired'):
            assert ref[key] == reference[key]
            assert ref['ocrSource'][key] == reference[key]
        assert all(item['name'] in names for item in ref['files'])
        for item in ref['files']:
            assert item['sha256'] == hashlib.sha256(archive.read(item['name'])).hexdigest()
        quality = json.loads(archive.read('analysis/ocr-quality-report.json'))
        if outcome == 'success':
            assert archive.read('reference/selected/selected.eng.ocr.srt') == ocr_srt
            assert quality['cueCount'] == 2
            timeline = json.loads(archive.read('analysis/reference-timeline.json'))
            assert timeline['cue_count'] == 2 and timeline['first_ms'] == 3000
            hypotheses = body['report']['synchronizationHypotheses']
            assert hypotheses[0]['englishSegments'] == 2
            assert hypotheses[0]['structuralOnly'] is False
            assert body['report']['ocr']['engine'] == 'test-ocr'
            assert ref['requiresOcr'] is False
        else:
            assert 'reference/selected/selected.eng.ocr.srt' not in names
            assert quality['status'] == 'FAILED' and quality['error']
            assert body['report']['ocrError']
            assert body['report']['synchronizationHypotheses'] == []
            assert ref['requiresOcr'] is True
    assert media_file.read_bytes() == original


def test_sync_text_reference_does_not_call_configured_ocr(client, settings, media_file, monkeypatch):
    settings.ocr_worker_url = 'http://ocr-worker:8090'
    _configure_probe(monkeypatch)
    _configure_extraction(monkeypatch)

    async def forbidden_ocr(*args):
        raise AssertionError('Text references must not use OCR')

    monkeypatch.setattr('app.services.job_manager.recognize_reference', forbidden_ocr)
    media_file.with_suffix('.pl.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nTo jest tekst.\n')
    created = client.post('/api/tasks', json={'mediaPath': str(media_file), 'mode': 'PREPARE_SYNC'})
    body = wait_workpack(client, created.json()['jobId'])
    assert body['status'] == 'WORKPACK_READY', body
    with zipfile.ZipFile(body['report']['workpack']['path']) as archive:
        assert 'reference/selected/selected.eng.srt' in archive.namelist()
        assert 'analysis/ocr-quality-report.json' not in archive.namelist()
        assert 'reference/selected/selected.eng.ocr.srt' not in archive.namelist()


def test_sync_pgs_show_hide_ocr_integration(client, settings, media_file, monkeypatch, pgs_ocr_case):
    import base64
    import io
    import httpx

    settings.ocr_worker_url = 'http://ocr-worker:8090'
    assert settings.include_graphic_reference is False
    _configure_probe(monkeypatch, 'graphic')
    received = []

    async def extract(reference, source, target, timeout):
        assert reference['codec'] == 'hdmv_pgs_subtitle'
        target.mkdir(parents=True, exist_ok=True)
        sup = target / 'selected.eng.sup'
        sup.write_bytes(b'graphic reference fixture')
        return SubtitleExtractionResult([sup], [])

    async def packets(source, stream_index, timeout):
        return {'event_count': 4536, 'events': pgs_ocr_case['events']}

    def worker(request):
        with zipfile.ZipFile(io.BytesIO(request.content)) as archive:
            received.append(archive.read('selected.eng.sup'))
        return httpx.Response(200, json={
            'srtBase64': base64.b64encode(pgs_ocr_case['content']).decode(), 'engine': 'test-ocr',
            'cueCount': 2268, 'firstMs': 107483, 'lastStartMs': 7441728, 'lastMs': 7442728,
        })

    async_client = httpx.AsyncClient
    monkeypatch.setattr('app.services.ocr_client.httpx.AsyncClient',
                        lambda **kwargs: async_client(transport=httpx.MockTransport(worker), **kwargs))
    monkeypatch.setattr('app.services.job_manager.extract_embedded', extract)
    monkeypatch.setattr('app.services.job_manager.graphic_timeline', packets)
    media_file.with_suffix('.pl.srt').write_text('1\n00:01:47,483 --> 00:01:48,483\nTo jest tekst.\n')
    created = client.post('/api/tasks', json={'mediaPath': str(media_file), 'mode':'PREPARE_SYNC'})
    body = wait_workpack(client, created.json()['jobId'])
    assert body['status'] == 'WORKPACK_READY', body
    assert received == [b'graphic reference fixture']
    with zipfile.ZipFile(body['report']['workpack']['path']) as archive:
        names = archive.namelist()
        assert 'reference/selected/selected.eng.ocr.srt' in names
        assert 'polish/candidate-001.pl.srt' in names
        assert not any(name.endswith(('.sup', '.idx', '.sub')) for name in names)
        report = json.loads(archive.read('analysis/ocr-quality-report.json'))
        assert report['structuralQuality'] == 'GOOD'
        assert report['validSrt'] is True and report['timestampsMonotonic'] is True
        assert report['malformedCueCount'] == report['reversedIntervalCount'] == report['emptyCueCount'] == 0
        assert report['graphicCueCount'] == 4536 and report['cueCount'] == 2268
        assert report['graphicFirstMs'] == report['ocrFirstMs'] == 107483
        assert report['graphicLastMs'] == report['ocrLastEndMs'] == 7442728
        assert report['normalization']['pipeToICount'] == 2
        assert b"-I think I've seen it." in archive.read('reference/selected/selected.eng.ocr.srt')
        timeline = json.loads(archive.read('analysis/reference-timeline.json'))
        assert timeline['cue_count'] == 2268 and timeline['last_ms'] == 7442728
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['reference']['streamIndex'] == 2
        assert manifest['reference']['codec'] == 'hdmv_pgs_subtitle'
        assert manifest['reference']['ocrSource']['codec'] == 'hdmv_pgs_subtitle'
        assert set(manifest['files']) == set(names)
        for file in manifest['reference']['files']:
            assert hashlib.sha256(archive.read(file['name'])).hexdigest() == file['sha256']
    assert body['report']['synchronizationHypotheses'][0]['englishSegments'] == 2268
    assert body['report']['synchronizationHypotheses'][0]['structuralOnly'] is False


@pytest.mark.parametrize('task', ['PREPARE_SYNC', 'PREPARE_TRANSLATION'])
def test_ass_artifact_inventory_matches_zip_and_forced_reference_is_retained(client, media_file, monkeypatch, task):
    from app.services import job_manager
    _configure_probe(monkeypatch)
    original_probe = job_manager.probe_media

    async def forced_probe(path, timeout):
        media = await original_probe(path, timeout)
        media['embeddedSubtitles'][0].update(forced=True, codec='ass')
        return media

    async def extract(reference, media_path, target, timeout):
        target.mkdir(parents=True, exist_ok=True)
        original = target / 'selected.original.ass'
        original.write_bytes(b'[Events]\nOriginal ASS')
        converted = target / 'selected.eng.srt'
        converted.write_text('1\n00:00:01,000 --> 00:00:02,000\nAn independent line of dialogue.\n')
        return SubtitleExtractionResult([original, converted], [])

    monkeypatch.setattr(job_manager, 'probe_media', forced_probe)
    monkeypatch.setattr(job_manager, 'extract_embedded', extract)
    response = client.post('/api/workpacks', json={'mediaPath': str(media_file), 'taskType': task})
    job_id = response.json()['jobId']
    body = wait_workpack(client, job_id)
    assert body['report']['selectedReference']['forced'] is True
    assert any('forced=true' in warning for warning in body['report']['warnings'])
    import io
    with zipfile.ZipFile(io.BytesIO(client.get(f'/api/workpacks/{job_id}/download').content)) as bundle:
        manifest = json.loads(bundle.read('manifest.json'))
        assert set(manifest['files']) == set(bundle.namelist())
        reference = manifest['reference']
        assert reference['forced'] is True
        assert reference['completeness'] == 'UNVERIFIED'
        for artifact in reference['files']:
            assert hashlib.sha256(bundle.read(artifact['name'])).hexdigest() == artifact['sha256']
        original_name = 'reference/selected/selected.original.ass'
        assert (original_name in bundle.namelist()) == (task == 'PREPARE_TRANSLATION')
        assert (original_name in {item['name'] for item in reference['files']}) == (task == 'PREPARE_TRANSLATION')
        if task == 'PREPARE_SYNC':
            comparison = json.loads(bundle.read('analysis/timing-comparison.json'))
            assert comparison['readySynchronization'] is False
            assert 'wymagają weryfikacji' in comparison['notice']


def test_sync_exports_overrun_candidate_unchanged_with_no_content_model(client, settings, monkeypatch, tmp_path):
    from app.services.workpack import validate_zip
    _configure_probe(monkeypatch); _configure_extraction(monkeypatch)
    media = settings.media_roots[0] / 'Example.Show.S04E01.mkv'
    media.write_bytes(b'media')
    raw = b'1\n00:04:21,612 --> 00:04:24,272\nNie znam tej drogi.\n'
    source = media.with_suffix('.pl.srt'); source.write_bytes(raw)
    for episode in (2, 3):
        media.with_name(f'Example.Show.S04E{episode:02d}.pl.srt').write_bytes(raw)
    before = {path: path.read_bytes() for path in media.parent.iterdir()}
    created = client.post('/api/tasks', json={'mediaPath': str(media), 'mode': 'PREPARE_SYNC'})
    body = wait_workpack(client, created.json()['jobId'])
    assert body['status'] == 'WORKPACK_READY', body
    report = body['report']
    assert report['synchronizationHypotheses'][0]['readySynchronization'] is False
    assert report['synchronizationHypotheses'][0]['proposedCorrectedRange'] is None
    candidate = report['polishCandidates'][0]
    assert candidate['eligibleByDefault'] is True
    assert candidate['exportPurpose'] == 'SYNCHRONIZATION'
    assert candidate['contentCompatibility'] == 'UNDETERMINED'
    assert candidate['timingCompatibility'] == 'UNKNOWN'
    assert candidate['reasonCode'] == 'RAW_TIMING_OVERRUN'
    assert candidate['identityMatch']['status'] == 'MATCH'
    assert candidate['cueCount'] == 1
    assert report['incompatiblePolishCandidates'] == []
    result = client.get(f"/api/tasks/{body['jobId']}/download")
    assert result.status_code == 200
    archive_path = tmp_path / 'review.zip'; archive_path.write_bytes(result.content)
    validate_zip(archive_path)
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert len(manifest['polish_candidates']) == 1
        entry = manifest['polish_candidates'][0]
        assert archive.read(entry['archiveName']) == raw
        assert entry['sha256'] == hashlib.sha256(raw).hexdigest()
        request = archive.read('REQUEST.md').decode()
        assert entry['archiveName'] in request and 'automatyczne użycie zablokowane' not in request
        assert str(settings.media_roots[0]) not in archive.read('manifest.json').decode()
    assert before == {path: path.read_bytes() for path in media.parent.iterdir()}


def test_diagnostic_candidate_cannot_be_submitted_to_ai_in_mixed_ready_pack(client, media_file, monkeypatch):
    _configure_probe(monkeypatch); _configure_extraction(monkeypatch)
    media_file.with_suffix('.pl.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\nDobry tekst.\n')
    media_file.with_suffix('.AI-Synced-v001.pl.srt').write_text('1\n00:04:21,000 --> 00:04:24,000\nDo przeglądu.\n')
    created = client.post('/api/tasks', json={'mediaPath': str(media_file), 'mode': 'PREPARE_SYNC'})
    body = wait_workpack(client, created.json()['jobId'])
    assert body['status'] == 'WORKPACK_READY'
    messages = [event.message for event in client.app.state.jobs.events(body["jobId"])]
    assert any("dołączone=2, kwalifikujące się do AI=1" in message for message in messages)
    candidate = next(item for item in body['report']['polishCandidates'] if not item['eligibleByDefault'])
    assert candidate["generatedResult"] and candidate["exportPurpose"] == "MANUAL_REVIEW"
    result = client.post(f"/api/tasks/{body['jobId']}/ai-sync", json={
        'reference_source_id': 'embedded:2', 'polish_file': candidate['archiveName']})
    assert result.status_code == 422
    assert 'Wybierz przygotowany polski plik SRT' in result.json()['detail']['message']
    assert not (Path(body['report']['workpack']['path']).parent / 'ai-sync.pl.srt').exists()


@pytest.mark.parametrize("directory,manual,count", [
    (False, False, 1), (False, False, 3), (False, True, 3), (True, False, 3), (True, True, 3),
])
def test_s18e01_sync_overrun(client, settings, monkeypatch, directory, manual, count):
    from tests.helpers import wait_operation
    from tests.test_directory_batch import submit, wait_batch

    _configure_probe(monkeypatch, duration=3624.618)
    _configure_extraction(monkeypatch)
    folder = settings.media_roots[0] / "Season 18"
    folder.mkdir()
    media = folder / "Show.S18E01.mkv"
    media.write_bytes(b"media")
    raw = b"1\n01:02:13,000 --> 01:02:15,483\nPolski tekst.\n"
    for index in range(count):
        media.with_suffix(f".pl.copy{index}.srt").write_bytes(raw)
    (folder / "Show.S18E02.pl.srt").write_bytes(raw)
    warning = ("Napisy kończą się 110,865 s po filmie. "
               "Synchronizacja może wymagać korekty tempa lub przesunięcia")
    if directory:
        job_id = submit(client, folder)
        assert wait_batch(client, job_id)["status"] == "WORKPACK_READY"
        row, = client.get(f"/api/tasks/{job_id}/ai-inputs").json()["items"]
        assert row["available"] and len(row["polish_candidates"]) == count
        assert row["polish_candidates"][0]["compatibilityWarnings"] == [warning]
        child_id = row["job_id"]
    else:
        job_id = client.post("/api/tasks", json={"mediaPath": str(media), "mode": "PREPARE_SYNC"}).json()["jobId"]
        child_id = job_id
    body = wait_workpack(client, child_id)
    assert body["status"] == "WORKPACK_READY"
    report = body["report"]
    assert not report["requiresOcr"] and not report["incompleteReasons"]
    assert report["selectedReference"]["language"] == "eng"
    messages = [event.message for event in client.app.state.jobs.events(child_id)]
    assert any(f"dołączone={count}, kwalifikujące się do AI={count}" in m for m in messages)
    assert any(warning in m for m in messages)
    with zipfile.ZipFile(report["workpack"]["path"]) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        request = archive.read("REQUEST.md").decode()
        assert warning in request and "automatyczne użycie zablokowane" not in request
        entries = manifest["polish_candidates"]
        assert len(entries) == count
        for item in entries:
            assert "S18E01" in item["originalName"] and item["identityMatch"]["status"] == "MATCH"
            assert item["endOverrunSeconds"] == 110.865
            assert item["lastMs"] == 3735483 and item["reasonCode"] == "RAW_TIMING_OVERRUN"
            assert item["timingCompatibility"] == "UNKNOWN" and item["compatibilityWarnings"] == [warning]
            assert item["eligibleByDefault"] and item["exportPurpose"] == "SYNCHRONIZATION"
            assert item["contentCompatibility"] == "UNDETERMINED" and item["completeness"] == "UNVERIFIED"
            assert archive.read(item["archiveName"]) == raw

    async def reply(settings, instruction, data):
        assert data["duration_ms"] == 3624618 and data["polish"][0]["end_ms"] == 3735483
        return {"segments": [{"id": "pl:1", "start_ms": 1000, "end_ms": 2000}]}, .1, {}

    monkeypatch.setattr("app.api.ai_sync.chat_request", reply)
    expected = entries[-1 if manual else 0]["archiveName"]
    payload = {"reference_source_id": "embedded:2", "polish_file": expected if manual else None}
    if directory:
        payload = {"items": [{"job_id": child_id, **payload}]}
    response = client.post(f"/api/tasks/{job_id}/ai-sync", json=payload)
    assert response.status_code == 202, response.text
    done = wait_operation(client, response.json()["operation_id"])
    assert done["status"] == "completed", done
    if directory:
        assert done["items"][0]["used_polish_file"] == expected
    else:
        assert done["result"]["inputs"][1]["name"] == expected


def test_wrong_episode_alone_still_blocks_sync(client, settings, monkeypatch):
    _configure_probe(monkeypatch)
    _configure_extraction(monkeypatch)
    media = settings.media_roots[0] / "Show.S18E01.mkv"
    media.write_bytes(b"media")
    media.with_name("Show.S18E02.pl.srt").write_text("1\n00:03:00,000 --> 00:03:01,000\nTekst.\n")
    job_id = client.post("/api/tasks", json={"mediaPath": str(media), "mode": "PREPARE_SYNC"}).json()["jobId"]
    body = wait_workpack(client, job_id)
    assert body["status"] == "WORKPACK_INCOMPLETE" and not body["report"]["polishCandidates"]
    assert client.post(f"/api/tasks/{job_id}/ai-sync", json={"reference_source_id": "embedded:2"}).status_code == 422
