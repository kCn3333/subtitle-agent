import hashlib
import json
import re
import shutil
import zipfile
from pathlib import Path, PurePosixPath

from app.models.job import WorkpackTaskType
from app.services.alignment import (Cue, ExactTextAnchorProvider, fit_models, parse_cues,
                                    possible_non_dialogue, public_model, quality, select_model)
from app.services.srt_parser import parse_srt
from app.services.process_runner import ProcessTimeoutError, run_process
from app.services.subtitle_extraction import SubtitleExtractionResult, extract_subtitle

SCHEMA_VERSION = "subtitle-workpack-v2"
SAFE_NAME = re.compile(r"[^\w .()\[\]-]+", re.UNICODE)
VOBSUB_TIMESTAMP = re.compile(r"^timestamp:\s*(\d{2}):(\d{2}):(\d{2}):(\d{3}),\s*filepos:", re.MULTILINE)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_filename(value: str, fallback: str = "media") -> str:
    cleaned = SAFE_NAME.sub("_", Path(value).name).strip(" .")
    return cleaned[:180] or fallback


def safe_archive_name(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("Unsafe archive entry")
    return "/".join(safe_filename(part, "file") for part in path.parts)


def timeline(path: Path, source: str) -> dict:
    cues = parse_cues(path, source)
    entries = [{
        "cue_id": cue.cue_id, "sequence": cue.sequence, "start_ms": cue.start_ms,
        "end_ms": cue.end_ms, "duration_ms": cue.duration_ms,
        "character_count": len(cue.raw_text),
        "normalized_text_sha256": hashlib.sha256(cue.normalized_text.encode("utf-8")).hexdigest(),
    } for cue in cues]
    return {"cue_count": len(entries), "first_ms": entries[0]["start_ms"] if entries else None,
            "last_ms": entries[-1]["end_ms"] if entries else None, "cues": entries, "warnings": []}


def vobsub_timestamps(path: Path) -> list[int]:
    content = path.read_text(encoding="utf-8", errors="replace")
    return [((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(milliseconds)
            for hours, minutes, seconds, milliseconds in VOBSUB_TIMESTAMP.findall(content)]


def parse_vobsub_idx(path: Path, media_duration_ms: int | None = None) -> dict:
    timestamps = vobsub_timestamps(path)
    first = timestamps[0] if timestamps else None
    last = timestamps[-1] if timestamps else None
    return {"cueCount": len(timestamps), "firstMs": first, "lastMs": last,
            "durationCoverage": last / media_duration_ms if last is not None and media_duration_ms else None}


def _graphic_cues(timestamps: list[int], source: str) -> list[Cue]:
    return [Cue(f"{source}:{number}", number, start, timestamps[number] if number < len(timestamps) else start + 1,
                max(1, (timestamps[number] if number < len(timestamps) else start + 1) - start), "", "", source)
            for number, start in enumerate(timestamps, 1)]


def media_summary(media: dict) -> dict:
    rate = media.get("avgFrameRate") or media.get("rFrameRate")
    decimal = None
    if rate and "/" in rate:
        numerator, denominator = rate.split("/", 1)
        try:
            decimal = round(float(numerator) / float(denominator), 6)
        except (ValueError, ZeroDivisionError):
            pass
    return {
        "name": safe_filename(media.get("name") or "media"),
        "extension": Path(media.get("name") or "").suffix.lower(),
        "container": media.get("container"),
        "duration_ms": round((media.get("durationSeconds") or 0) * 1000),
        "size_bytes": media.get("sizeBytes"), "bitrate": media.get("bitrate"),
        "fps": {"fraction": rate, "decimal": decimal},
        "width": media.get("width"), "height": media.get("height"),
        "video_codec": media.get("videoCodec"),
        "identity": media.get("identity"),
        "audio_tracks": [{key: item.get(key) for key in ("streamIndex", "codec", "language", "title", "channels", "channelLayout")}
                         for item in media.get("audioTracks", [])],
    }


def subtitle_streams(media: dict) -> list[dict]:
    keys = ("streamIndex", "subtitleOrder", "codec", "language", "title", "default", "forced", "hearingImpaired", "type")
    return [{key: stream.get(key) for key in keys} for stream in media.get("embeddedSubtitles", [])]


def inspection_report(media: dict, english_ranking: list[dict], polish_ranking: list[dict],
                      rejected: list[dict], hypotheses: list[dict], ignored_files: int = 0) -> dict:
    duration = media.get("durationSeconds") or 0
    polish = []
    incompatible = []
    for item in polish_ranking:
        analysis = item.get("analysis") or {}
        language = (item.get("languageHint") or analysis.get("detected_language") or "").casefold()
        if item.get("sourceType") != "external" or language not in {"pl", "pol", "polish"}:
            continue
        details = {
            "name": item.get("name"), "score": item.get("score"), "rankingReasons": item.get("reasons", []),
            "identityMatch": item.get("identityMatch"),
            "timingCompatibility": item.get("timingCompatibility"),
            "eligibleByDefault": item.get("eligibleByDefault", False),
            "contentCompatibility": item.get("contentCompatibility", "UNDETERMINED"),
            "completeness": item.get("completeness", "UNVERIFIED"),
            "compatibilityWarnings": item.get("compatibilityWarnings", []),
            "reasonCode": item.get("reasonCode"), "segments": analysis.get("segment_count"),
            "firstTimestamp": analysis.get("first_time"), "lastTimestamp": analysis.get("last_time"),
            "movieCoverage": ((analysis.get("last_time") or 0) / duration if duration else None),
            "endOverrunSeconds": item.get("endOverrunSeconds"),
            "structuralErrors": {
                "malformedSegments": analysis.get("malformed_segments", 0),
                "reversedIntervals": analysis.get("reversed_intervals", 0),
                "overlappingSegments": analysis.get("overlapping_segments", 0),
                "monotonic": analysis.get("monotonic"), "warnings": analysis.get("warnings", []),
            },
        }
        (incompatible if item.get("timingCompatibility") == "INCOMPATIBLE" else polish).append(details)
    english_keys = ("sourceType", "name", "streamIndex", "codec", "language", "title", "type", "score", "reasons",
                    "default", "forced", "hearingImpaired")
    rejected_polish = [item for item in rejected if item.get("languageHint") in {"pl", "pol", "polish"}]
    return {
        "reportVersion": 2, "mediaIdentity": media.get("identity"), "media": media_summary(media),
        "embeddedSubtitleTracks": subtitle_streams(media),
        "englishRanking": [{key: item.get(key) for key in english_keys} for item in english_ranking],
        "polishCandidates": polish, "incompatiblePolishCandidates": incompatible,
        "rejectedPolishCandidates": rejected_polish,
        "ignoredUnrelatedSubtitleFiles": ignored_files, "synchronizationHypotheses": hypotheses,
    }


async def extract_embedded(reference: dict, media_path: Path, target: Path,
                           timeout: float) -> SubtitleExtractionResult:
    return await extract_subtitle(reference, media_path, target, timeout)


async def graphic_timeline(media_path: Path, stream_index: int, timeout: float) -> dict:
    try:
        result = await run_process(["ffprobe", "-v", "error", "-select_streams", str(stream_index),
                                    "-show_packets", "-show_entries", "packet=pts_time,duration_time,stream_index",
                                    "-of", "json", str(media_path)], timeout)
    except ProcessTimeoutError as exc:
        raise ProcessTimeoutError(
            f"Analiza osi czasu napisów graficznych (strumień {stream_index}) przekroczyła limit {timeout:g} s. "
            "Odczyt obejmuje cały materiał; sprawdź wydajność dostępu do pliku lub zwiększ FFMPEG_TIMEOUT_SECONDS."
        ) from exc
    payload = json.loads(result.stdout)
    events = []
    for sequence, packet in enumerate(payload.get("packets", []), 1):
        start = round(float(packet.get("pts_time", 0)) * 1000)
        duration = round(float(packet.get("duration_time", 0)) * 1000) if packet.get("duration_time") else None
        events.append({"sequence": sequence, "start_ms": start, "end_ms": start + duration if duration is not None else None,
                       "duration_ms": duration, "stream_index": packet.get("stream_index", stream_index)})
    return {"event_count": len(events), "events": events}


def eligible_for_ai(item: dict) -> bool:
    return item.get("eligibleByDefault", True) and item.get("archiveName", "").lower().endswith((".srt", ".ass"))


def copy_polish_candidates(ranking: list[dict], target: Path, maximum: int,
                           include_review: bool = False, maximum_bytes: int = 104857600) -> tuple[list[dict], list[dict]]:
    target.mkdir(parents=True, exist_ok=True)
    candidates = [item for item in ranking if item.get("sourceType") == "external" and
                  (item.get("eligibleByDefault", True) or include_review) and
                  item.get("identityMatch", {}).get("status", "MATCH") != "NO_MATCH" and
                  (item.get("languageHint") == "pl" or
                   item.get("analysis", {}).get("detected_language") == "pl")]
    included, omitted = [], []
    for item in candidates:
        source = Path(item["path"])
        reason = None
        if source.is_symlink() or any(parent.is_symlink() for parent in source.parents) or not source.is_file():
            reason = "UNSAFE_OR_UNAVAILABLE_SOURCE"
        elif include_review and source.stat().st_size > maximum_bytes:
            reason = "WORKPACK_MAX_ARCHIVE_BYTES"
        elif include_review and source.suffix.lower() == ".srt":
            analysis = parse_srt(source).to_dict()
            if not analysis["segment_count"] or analysis["malformed_segments"] or analysis["reversed_intervals"]:
                reason = "INVALID_SRT"
        if not reason and len(included) >= maximum:
            reason = "WORKPACK_MAX_POLISH_CANDIDATES"
        if reason:
            omitted.append(dict(item, omissionReason=reason))
            continue
        number = len(included) + 1
        extension = source.suffix.lower() if source.suffix.lower() in {".srt", ".ass", ".ssa", ".vtt"} else ".sub"
        archive_name = f"polish/candidate-{number:03d}.pl{extension}"
        destination = target.parent / archive_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        included.append({**item, "archiveName": archive_name, "originalName": source.name,
                         "sizeBytes": destination.stat().st_size, "sha256": sha256_file(destination),
                         "generatedResult": item.get("generatedResult", bool(item.get("aiSync"))),
                         "exportPurpose": "SYNCHRONIZATION" if item.get("eligibleByDefault", True) else "MANUAL_REVIEW",
                         "contentCompatibility": item.get("contentCompatibility", "UNDETERMINED"),
                         "completeness": item.get("completeness", "UNVERIFIED")})
    return included, omitted


def content_assessment(cues: list[Cue], anchors: list) -> dict:
    confirmed = {anchor.polish_index for anchor in anchors}
    categories = {"possibleAuthorCredits": [], "possibleTitleCards": [], "unconfirmedDialogue": []}
    for index, cue in enumerate(cues):
        category = possible_non_dialogue(cue)
        if not category and index not in confirmed:
            category = "unconfirmedDialogue"
        if not category:
            continue
        categories[category].append(cue.cue_id)
    return {**categories, "requiresReview": True, "completeness": "UNVERIFIED",
            "notice": "Podpisy autorów i plansze są oznaczone heurystycznie i wymagają oceny. "
                      "Kwestie bez potwierdzenia nie oznaczają brakującego dialogu w referencji. "
                      "Różna liczba segmentów nie dowodzi niekompletności."}


def diagnostic_hypotheses(reference_path: Path | None, polish: list[dict], job_dir: Path, duration_ms: int,
                          graphic_timestamps: list[int] | None = None) -> list[dict]:
    if reference_path and reference_path.suffix.lower() == ".srt":
        english = parse_cues(reference_path, "reference")
        structural_only = False
    elif graphic_timestamps:
        english = _graphic_cues(graphic_timestamps, "graphic-reference")
        structural_only = True
    else:
        return []
    results = []
    for item in polish:
        candidate = job_dir / item["archiveName"] if item.get("archiveName") else Path(item["path"])
        if candidate.suffix.lower() != ".srt":
            continue
        candidate_name = item.get("archiveName") or item.get("name") or candidate.name
        cues = parse_cues(candidate, candidate_name)
        anchors = ExactTextAnchorProvider().provide(english, cues, duration_ms, {}) if not structural_only else []
        models = fit_models(anchors, duration_ms=duration_ms)
        selected = select_model(models)
        measured_grade = quality(selected)
        grade = "LOW" if structural_only and measured_grade in {"HIGH", "MEDIUM"} else measured_grade
        model_names = {"IDENTITY": "zgodne osie czasu", "GLOBAL_OFFSET": "stałe przesunięcie",
                       "AFFINE_DRIFT": "dryf liniowy", "PIECEWISE_LINEAR": "model odcinkowy",
                       "STANDARD_FPS": "standardowa konwersja FPS"}
        credible = not structural_only and grade in {"HIGH", "MEDIUM"}
        corrected_range = None
        if credible and cues:
            starts = [selected["predict"](cue.start_ms) for cue in cues]
            ends = [selected["predict"](cue.end_ms) for cue in cues]
            corrected_range = {"firstMs": round(min(starts)), "lastMs": round(max(ends)),
                               "withinMedia": min(starts) >= 0 and max(ends) <= duration_ms}
        results.append({
            "candidate": candidate_name, "originalName": item.get("originalName") or item.get("name"),
            "identityMatch": item.get("identityMatch"),
            "timingCompatibility": item.get("timingCompatibility"),
            "eligibleByDefault": item.get("eligibleByDefault"),
            "compatibilityWarnings": item.get("compatibilityWarnings", []),
            "reasonCode": item.get("reasonCode"),
            "englishSegments": len(english), "polishSegments": len(cues), "anchorCount": len(anchors),
            "hypothesis": model_names.get((selected or {}).get("strategy")) if credible else "brak wiarygodnej hipotezy",
            "offsetMs": (selected or {}).get("offsetMs") if credible else None,
            "spreadMs": (selected or {}).get("p95ResidualMs") if credible else None,
            "analysisCoverage": (selected or {}).get("coverage", 0), "confidence": grade,
            "sufficientAnchors": not structural_only and grade in {"HIGH", "MEDIUM"},
            "structuralOnly": structural_only,
            "anchorEvidence": "EXACT_UNIQUE_TEXT", "readySynchronization": False,
            "contentAssessment": content_assessment(cues, anchors),
            "proposedCorrectedRange": corrected_range,
            "verification": "Porównaj segmenty z początku, środka i końca",
            "models": [{**public_model(model),
                        "quality": ("LOW" if structural_only and quality(model) in {"HIGH", "MEDIUM"}
                                    else quality(model)),
                        "rejection_reasons": (["Analiza wyłącznie strukturalna wymaga weryfikacji semantycznej"]
                                              if structural_only else [] if quality(model) in {"HIGH", "MEDIUM"} else
                                              ["Za mało wiarygodnych kotwic do uznania hipotezy za synchronizację"])}
                       for model in models],
        })
    return results


def validate_zip(archive: Path) -> None:
    """Validate actual published bytes, including nested artifact declarations."""
    with zipfile.ZipFile(archive) as bundle:
        names = set(bundle.namelist())
        manifest = json.loads(bundle.read("manifest.json"))
        for name in manifest.get("files", []):
            if safe_archive_name(name) != name or name not in names:
                raise ValueError(f"Missing declared artifact: {name}")
        if "files" in manifest and set(manifest["files"]) != names:
            raise ValueError("ZIP manifest artifact inventory mismatch")
        sums = dict((name, digest) for digest, name in
                    (line.split("  ", 1) for line in bundle.read("checksums.sha256").decode().splitlines()))
        if set(sums) != names - {"checksums.sha256"}:
            raise ValueError("ZIP checksum inventory mismatch")
        for name, digest in sums.items():
            if hashlib.sha256(bundle.read(name)).hexdigest() != digest:
                raise ValueError(f"Artifact checksum mismatch: {name}")
        def validate_entries(value, artifacts=False):
            if isinstance(value, dict):
                name = value.get("archiveName") or (value.get("name") if "sha256" in value or artifacts else None)
                if name:
                    if name not in names:
                        raise ValueError(f"Missing declared artifact: {name}")
                    if not value.get("sha256") or hashlib.sha256(bundle.read(name)).hexdigest() != value["sha256"]:
                        raise ValueError(f"Artifact checksum mismatch: {name}")
                for key, child in value.items():
                    validate_entries(child, artifacts=key == "files")
            elif isinstance(value, list):
                for child in value:
                    if artifacts and isinstance(child, str) and child not in names:
                        raise ValueError(f"Missing declared artifact: {child}")
                    validate_entries(child, artifacts=artifacts)
        validate_entries(manifest)


REQUESTS = {
    WorkpackTaskType.INSPECT: "Oceń wykryte napisy: wskaż pełne dialogi, komentarz, SDH, forced i ścieżki częściowe. Uzasadnij wybór najlepszego źródła.",
    WorkpackTaskType.PREPARE_SYNC: "Dopasuj polskie napisy znajdujące się w katalogu polish/ do referencji z reference/selected/. Napisy referencyjne są poprawnie zsynchronizowane z filmem. Zachowaj polską treść.",
    WorkpackTaskType.PREPARE_TRANSLATION: "Wykonaj kompletne profesjonalne tłumaczenie napisów referencyjnych na język polski, zachowując ich synchronizację.",
    WorkpackTaskType.SYNC_ONLY: "Dopasuj polskie napisy znajdujące się w katalogu polish/ do referencji z reference/selected/. Napisy referencyjne są poprawnie zsynchronizowane z filmem. Zachowaj polską treść, o ile nie zawiera oczywistych błędów technicznych.",
    WorkpackTaskType.LANGUAGE_REVIEW: "Popraw polskie napisy pod względem gramatycznym, stylistycznym, ortograficznym i interpunkcyjnym. Zachowaj dokładnie synchronizację wskazanego polskiego pliku bazowego.",
    WorkpackTaskType.SYNC_AND_LANGUAGE_REVIEW: "Dopasuj polskie napisy do poprawnie zsynchronizowanej referencji, a następnie wykonaj profesjonalną korektę językową. Zachowaj znaczenie dialogów, naturalny język polski i czytelność napisów.",
    WorkpackTaskType.TRANSLATE_TO_POLISH: "Wykonaj kompletne profesjonalne tłumaczenie napisów referencyjnych na język polski, zachowując ich synchronizację.",
    WorkpackTaskType.INSPECT_SUBTITLES: "Oceń wykryte napisy: wskaż pełne dialogi, komentarz, SDH, forced i ścieżki częściowe. Uzasadnij wybór najlepszego źródła.",
}


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def request_text(task: WorkpackTaskType, manifest: dict) -> str:
    polish = "\n".join(f"- {item['archiveName']} ({item['originalName']})"
                       + (" — tylko ręczna weryfikacja; automatyczne użycie zablokowane: "
                          + ("wynik AI" if item.get("generatedResult") else "niejednoznaczna tożsamość")
                          if item.get("eligibleByDefault") is False else "") for item in manifest["polish_candidates"]) or "- brak"
    warnings = "\n".join(f"- {item}" for item in manifest["warnings"]) or "- brak"
    if task in {WorkpackTaskType.INSPECT, WorkpackTaskType.INSPECT_SUBTITLES}:
        return (f"# Zadanie: {task.value}\n\n{REQUESTS[task]}\n\nNie generuj ani nie synchronizuj napisów. "
                "Opisz ustalenia na podstawie plików analysis/ i manifest.json.\n\n"
                f"## Ostrzeżenia\n{warnings}\n")
    reference = manifest.get("reference") or {}
    prefix = "selected.eng" if reference.get("language", "eng") in {"eng", "en", "english"} else "selected.ref"
    if task == WorkpackTaskType.PREPARE_SYNC and reference.get("requiresOcr"):
        return (f"# Zadanie: {task.value}\n\n"
                "Brak poprawnej referencji tekstowej. Najpierw wykonaj OCR wybranej ścieżki "
                "graficznej; nie synchronizuj na podstawie technicznych pakietów napisów. "
                "Oryginały graficzne są dołączane tylko przy INCLUDE_GRAPHIC_REFERENCE=true.\n\n"
                f"## Polskie materiały\n{polish}\n\n## Ostrzeżenia\n{warnings}\n")
    if task == WorkpackTaskType.PREPARE_SYNC and reference.get("ocr"):
        return (f"# Zadanie: {task.value}\n\n{REQUESTS[task]}\n\n"
                f"Użyj referencji `reference/selected/{prefix}.ocr.srt`. "
                "Uwzględnij raport `analysis/ocr-quality-report.json` i możliwe błędy rozpoznania tekstu. "
                "Zachowaj polski tekst i skoryguj timing; techniczna oś pakietów graficznych nie jest wzorcem.\n\n"
                f"Zapisz kompletny UTF-8 SRT jako `{manifest['expected_output']['filename']}`.\n\n"
                f"## Polskie materiały\n{polish}\n\n## Ostrzeżenia\n{warnings}\n")
    if task == WorkpackTaskType.PREPARE_TRANSLATION and reference.get("ocr"):
        return (f"# Zadanie: {task.value}\n\n"
                "Referencja graficzna została rozpoznana lokalnie przez OCR i zapisana jako "
                f"`reference/selected/{prefix}.ocr.srt`. Sprawdź oraz popraw błędy OCR, a następnie "
                "wykonaj kompletne profesjonalne tłumaczenie na język polski. Zachowaj timestampy "
                "rozpoznanej referencji.\n\n"
                f"Zapisz wynik jako `{manifest['expected_output']['filename']}`.\n\n"
                f"## Ostrzeżenia\n{warnings}\n")
    if task == WorkpackTaskType.PREPARE_TRANSLATION and reference.get("requiresOcr"):
        codec = reference.get("codec")
        if codec == "dvd_subtitle":
            source_note = ("Referencja jest zapisana jako graficzne napisy VobSub.\n"
                           f"Pliki {prefix}.idx i {prefix}.sub tworzą jedną nierozłączną parę.\n\n")
        else:
            source_note = ("Referencja jest zapisana jako graficzne napisy PGS.\n"
                           f"Plik {prefix}.sup zawiera obrazy napisów w kolejności ich występowania.\n\n")
        return (f"# Zadanie: {task.value}\n\n{source_note}"
                "Wykonaj OCR napisów referencyjnych w kolejności ich występowania, zweryfikuj błędy "
                "rozpoznawania, a następnie przygotuj kompletne polskie tłumaczenie w formacie SRT.\n\n"
                "Zachowaj synchronizację wynikającą z referencji graficznej. Nie tłumacz na podstawie "
                "innych wersji serialu i nie używaj polskich napisów z remake'u HBO.\n\n"
                f"Zapisz wynik jako `{manifest['expected_output']['filename']}`.\n\n"
                f"## Ostrzeżenia\n{warnings}\n")
    return (f"# Zadanie: {task.value}\n\n{REQUESTS[task]}\n\nZwróć kompletny, poprawny plik UTF-8 SRT o nazwie "
            f"`{manifest['expected_output']['filename']}`. "
            + ("Zachowaj tekst i skoryguj timing. " if task == WorkpackTaskType.PREPARE_SYNC
               else "Zachowaj prawidłową numerację i timing. ")
            + "Manifest `manifest.json` jest źródłem danych technicznych.\n\n## Polskie materiały\n"
            f"{polish}\n\n## Ostrzeżenia\n{warnings}\n")


def build_zip(job_dir: Path, media_stem: str, maximum_bytes: int, maximum_files: int,
              include_paths: set[str] | None = None, require_complete: bool = False) -> tuple[Path, int, str, list[str]]:
    version = 1
    while (job_dir / f"{safe_filename(media_stem)}.subtitle-workpack-v{version:03d}.zip").exists():
        version += 1
    archive = job_dir / f"{safe_filename(media_stem)}.subtitle-workpack-v{version:03d}.zip"
    excluded = {archive.name, "checksums.sha256"}
    files = sorted((path for path in job_dir.rglob("*") if path.is_file() and not path.is_symlink()
                    and path.name not in excluded and path.suffix.lower() != ".zip"
                    and (include_paths is None or path.relative_to(job_dir).as_posix() in include_paths)),
                   key=lambda path: path.relative_to(job_dir).as_posix())
    omitted: list[str] = []
    priority = lambda path: (0 if path.name == "manifest.json" else
                             1 if "reference/selected/" in path.relative_to(job_dir).as_posix() else
                             2 if path.relative_to(job_dir).as_posix().startswith("polish/") else
                             3, path.relative_to(job_dir).as_posix())
    if len(files) + 1 > maximum_files:
        ordered = sorted(files, key=priority)
        keep, overflow = ordered[:maximum_files - 1], ordered[maximum_files - 1:]
        files, omitted = sorted(keep, key=lambda path: path.relative_to(job_dir).as_posix()), [
            item.relative_to(job_dir).as_posix() for item in overflow]
    # Use an uncompressed-size budget, which is conservative for deflated ZIPs.
    # Preserve the manifest and selected reference first; omissions are explicit.
    selected_files, used = [], 0
    payload_budget = max(0, maximum_bytes - 4096 - len(files) * 512)
    for path in sorted(files, key=priority):
        size = path.stat().st_size
        if used + size <= payload_budget or priority(path)[0] <= 1:
            selected_files.append(path); used += size
        else:
            omitted.append(path.relative_to(job_dir).as_posix())
    files = sorted(selected_files, key=lambda path: path.relative_to(job_dir).as_posix())
    if require_complete and omitted:
        raise ValueError("Limity archiwum katalogowego przekroczone; nie opublikowano niekompletnego ZIP-a")
    if omitted and (job_dir / "manifest.json") in files:
        manifest = json.loads((job_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest["omitted_files"] = sorted(set(omitted))
        manifest.setdefault("warnings", []).append(f"Pominięto {len(set(omitted))} plików z powodu limitów workpacka")
        def prune(value):
            if isinstance(value, list):
                return [prune(item) for item in value if not (
                    isinstance(item, str) and item in omitted or
                    isinstance(item, dict) and (item.get("archiveName") or item.get("name")) in omitted)]
            if isinstance(value, dict):
                return {key: prune(child) if key != "omitted_files" else child for key, child in value.items()}
            return value
        manifest = prune(manifest)
        write_json(job_dir / "manifest.json", manifest)
    checksums = "".join(f"{sha256_file(path)}  {safe_archive_name(path.relative_to(job_dir).as_posix())}\n" for path in files)
    checksum_path = job_dir / "checksums.sha256"
    checksum_path.write_text(checksums, encoding="utf-8")
    files.append(checksum_path)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(files, key=lambda item: item.relative_to(job_dir).as_posix()):
            name = safe_archive_name(path.relative_to(job_dir).as_posix())
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0)); info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            bundle.writestr(info, path.read_bytes())
            if archive.stat().st_size > maximum_bytes and (require_complete or not any(
                    "reference/selected/" in item.relative_to(job_dir).as_posix() and item.stat().st_size > maximum_bytes
                    for item in files)):
                raise ValueError("WORKPACK_MAX_ARCHIVE_BYTES exceeded")
    try:
        if (job_dir / "manifest.json") in files:
            validate_zip(archive)
    except Exception:
        archive.unlink(missing_ok=True)
        raise
    return archive, version, sha256_file(archive), omitted
