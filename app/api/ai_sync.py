import json
import shutil
from tempfile import TemporaryDirectory
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.services.ai_sync import (ModelConfiguration, ModelLimitError, OutputLimitReached, ProviderRefusal, SubtitleInputError, ApiSettings, AiSyncError, AiSyncNeedsReview, SYNC_INSTRUCTION, chat_request,
                                  read_cues, segments, validate_result, TRANSLATION_INSTRUCTION, validate_translation)
from app.services.alignment import sha256, write_preview
from app.services.ai_console import capture, emit
from app.services.artifact_retention import validated_job_directory
from app.services.operation_queue import JobBusy
from app.services.directory_ai import (DirectoryRequest, describe_inputs, process_directory,
                                        directory_result, result_path, settings_digest)
from app.services.workpack import safe_filename

router = APIRouter(tags=["ai-sync"])


def error(message: str, status: int = 422, elapsed_seconds=None, usage=None):
    detail = {"code": "AI_SYNC_ERROR", "message": message}
    if elapsed_seconds is not None:
        detail['elapsed_seconds'] = elapsed_seconds
    if usage is not None:
        detail['usage'] = usage
        detail['total_cost'] = usage.get('cost')
    return HTTPException(status, detail=detail)


@router.get("/api/settings/ai")
async def get_settings(request: Request):
    return request.app.state.ai_settings.get().public()


def resolve_configuration(request, payload):
    try:
        return request.app.state.ai_settings.resolve(payload)
    except LookupError as exc:
        raise error(str(exc), 404) from exc
    except ValueError as exc:
        raise error(str(exc)) from exc


@router.post('/api/settings/ai/activate')
async def activate_configuration(payload: ModelConfiguration, request: Request):
    return request.app.state.ai_settings.activate(resolve_configuration(request, payload)).public()


@router.post('/api/settings/ai/save')
async def persist_configuration(payload: ModelConfiguration, request: Request):
    settings = resolve_configuration(request, payload)
    return request.app.state.ai_settings.save(settings, preserve_key=False).public()


@router.get('/api/settings/ai/models')
async def saved_models(request: Request):
    return {**request.app.state.ai_settings.models(), 'limit': request.app.state.settings.ai_max_saved_models}


@router.post('/api/settings/ai/models')
async def save_model(payload: ModelConfiguration, request: Request):
    try:
        return request.app.state.ai_settings.save_model(payload, request.app.state.settings.ai_max_saved_models)
    except LookupError as exc:
        raise error(str(exc), 404) from exc
    except ModelLimitError as exc:
        raise error(str(exc), 409) from exc
    except ValueError as exc:
        raise error(str(exc)) from exc


@router.post('/api/settings/ai/models/{model_id}/activate')
async def select_model(model_id: str, request: Request):
    try:
        return request.app.state.ai_settings.select_model(model_id).public()
    except LookupError as exc:
        raise error(str(exc), 404) from exc


@router.delete('/api/settings/ai/models/{model_id}')
async def delete_model(model_id: str, request: Request):
    try:
        request.app.state.ai_settings.delete_model(model_id)
    except LookupError as exc:
        raise error(str(exc), 404) from exc
    return {'deleted': True}


@router.get("/api/settings/ai/health")
async def api_health(request: Request):
    return await request.app.state.ai_health.check(request.app.state.ai_settings.get())


@router.put("/api/settings/ai")
async def save_settings(payload: ApiSettings, request: Request):
    return request.app.state.ai_settings.save(payload).public()


@router.post("/api/settings/ai/test", status_code=202)
async def test_connection(request: Request, payload: ModelConfiguration | None = None):
    settings = resolve_configuration(request, payload) if payload else request.app.state.ai_settings.get().model_copy(deep=True)
    await validate_output_limit(request, settings)
    return request.app.state.ai_queue.submit({'mode':'test', 'title':'Test połączenia API'},
                                           lambda: execute_test(request, settings))


@router.get("/api/ai-operations/{operation_id}")
async def queued_operation(operation_id: str, request: Request):
    state = request.app.state.ai_queue.status(operation_id)
    if state is None:
        raise error('Nie znaleziono operacji AI', 404)
    return state


async def execute_test(request: Request, settings):
    try:
        with capture(request.app.state.ai_console, settings, "TEST"):
            result, elapsed, usage = await chat_request(settings,
                'Return only this JSON object: {"ok":true}', {"test": "connection"})
            if result.get("ok") is not True:
                raise AiSyncError("Model odpowiedział, ale JSON testowy nie zawiera ok: true", elapsed, usage)
            return {"ok": True, "elapsed_seconds": elapsed, "usage": usage}
    except AiSyncError as exc:
        raise error(str(exc), 502, exc.elapsed_seconds, exc.usage) from exc


class SyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    polish_file: str | None = None
    reference_source_id: str


def prepared(request: Request, job_id: str, pipeline: str | None = None, batch_parent: str | None = None):
    job = request.app.state.jobs.get(job_id)
    if not job or job.get("job_type") != "PREPARE_WORKPACK":
        raise error("Nie znaleziono zadania", 404)
    if batch_parent and job.get('batch_parent_id') != batch_parent:
        raise error('Plik nie należy do wybranego katalogu')
    report = job.get("report") or {}
    if (job["status"] != "WORKPACK_READY" or report.get("pipeline") not in {"PREPARE_SYNC", "PREPARE_TRANSLATION"}
            or (pipeline and report.get("pipeline") != pipeline)):
        raise error("Najpierw przygotuj workpack dla wybranego trybu AI")
    if report.get("externalReferenceConfirmationRequired") or report.get("requiresOcr"):
        raise error("Najpierw zatwierdź referencję EN i zakończ ekstrakcję/OCR")
    root = request.app.state.settings.data_root / "work" / "jobs"
    directory = validated_job_directory(root, root / job_id)
    if directory is None or (report.get("workpack") or {}).get("artifactExpired"):
        raise error("Pliki zadania wygasły; przygotuj je ponownie", 410)
    return directory, report


def input_file(directory: Path, entry: dict, name_key: str) -> Path:
    name = entry.get(name_key) or ""
    path = directory / name
    if (not name or Path(name).is_absolute() or ".." in Path(name).parts
            or not path.resolve().is_relative_to(directory.resolve())
            or any(part.is_symlink() for part in (path, *path.parents) if part != directory.parent)
            or path.suffix.lower() not in {".srt", ".ass"} or not path.is_file()
            or sha256(path) != entry.get("sha256")):
        raise error("Plik napisów jest niedostępny lub zmienił się; przygotuj workpack ponownie")
    return path


def manifest(directory: Path):
    path = directory / "manifest.json"
    if not path.is_file() or path.is_symlink():
        raise error("Brak manifestu przygotowanych napisów")
    return json.loads(path.read_text(encoding="utf-8"))


def saved_result(directory: Path, stem="ai-sync"):
    path = directory / f"{stem}.json"
    if not path.is_file() or path.is_symlink():
        return None
    result = json.loads(path.read_text(encoding="utf-8"))
    if result["manifest_sha256"] != sha256(directory / "manifest.json"):
        return None
    for entry in result["inputs"]:
        input_file(directory, entry, "name")
    output = directory / f"{stem}.pl.srt"
    if not output.is_file() or output.is_symlink() or sha256(output) != result["sha256"]:
        return None
    return result


def publish_result(directory, staging, stem):
    names = (f"{stem}.pl.srt", f"{stem}.json")
    # Keep both previous files until the staged SRT and metadata have been published.
    for name in names:
        previous = directory / name
        if previous.is_symlink():
            raise AiSyncError('Nieprawidłowy plik poprzedniego wyniku AI')
        if previous.exists():
            shutil.copyfile(previous, staging / f"{name}.previous")
    replaced = []
    try:
        for name in names:
            (staging / name).replace(directory / name)
            replaced.append(name)
    except BaseException:
        for name in reversed(replaced):
            previous = staging / f"{name}.previous"
            if previous.exists():
                previous.replace(directory / name)
            else:
                (directory / name).unlink(missing_ok=True)
        raise


@router.post("/api/tasks/{job_id}/ai-sync", status_code=202)
async def synchronize(job_id: str, payload: SyncRequest | DirectoryRequest, request: Request):
    return await process(job_id, payload, request, "PREPARE_SYNC")


@router.post("/api/tasks/{job_id}/ai-translate", status_code=202)
async def translate(job_id: str, payload: SyncRequest | DirectoryRequest, request: Request):
    return await process(job_id, payload, request, "PREPARE_TRANSLATION")


class FilmRetry(BaseModel):
    operation_id: str
    film_id: str
    max_output_tokens: int = Field(strict=True, ge=1, le=2000000)


@router.post('/api/tasks/{job_id}/retry-film', status_code=202)
async def retry_film(job_id: str, payload: FilmRetry, request: Request):
    previous = request.app.state.ai_operations.get(job_id)
    if not previous or previous['operation_id'] != payload.operation_id or previous['status'] not in {'failed', 'paused'}:
        raise error('Stan zadania uległ zmianie. Odśwież jego status.', 409)
    retry_error = previous.get('error') or {}
    if previous.get('batch'):
        row = next((row for row in previous['items'] if row['job_id'] == payload.film_id), {})
        retry_error = row.get('limit_error') or {}
    elif payload.film_id != job_id:
        raise error('Film nie należy do tej operacji')
    if retry_error.get('code') != 'OUTPUT_TOKEN_LIMIT':
        raise error('Film nie oczekuje na ponowienie z wyższym limitem')
    if payload.max_output_tokens <= (retry_error.get('max_output_tokens') or 0):
        raise error('Podaj limit większy od użytego w poprzednim żądaniu')
    settings = request.app.state.ai_settings.get().model_copy(update={'max_output_tokens': payload.max_output_tokens})
    await validate_output_limit(request, settings)
    if request.app.state.ai_operations.get(job_id) is not previous:
        raise error('Stan zadania uległ zmianie. Odśwież jego status.', 409)
    original = previous['request']
    pipeline = original['pipeline']
    if previous.get('batch'):
        selection = DirectoryRequest(items=original['items'])
        return await process_directory(request, job_id, selection, pipeline, settings=settings,
                                       retry_film_id=payload.film_id, previous=previous)
    single = SyncRequest.model_validate({key: original[key] for key in SyncRequest.model_fields})
    directory, *_ = validate_inputs(job_id, single, request, pipeline)
    expected = sha256(directory / 'manifest.json')
    state = {key: previous[key] for key in ('job_id', 'mode', 'title', 'polish_file')}
    state['request'] = {**original, 'retry_of': payload.operation_id}
    return request.app.state.ai_queue.submit(state, lambda: execute(job_id, single, request, pipeline, settings, expected))


@router.get("/api/tasks/{job_id}/ai-status")
async def operation_status(job_id: str, request: Request):
    if not request.app.state.jobs.get(job_id):
        raise error("Nie znaleziono zadania", 404)
    state = request.app.state.ai_operations.get(job_id)
    return request.app.state.ai_queue.status(state['operation_id']) if state else {"status":"idle"}


@router.get('/api/tasks/{job_id}/ai-inputs')
async def directory_inputs(job_id: str, request: Request):
    return describe_inputs(request, job_id)


async def validate_output_limit(request, settings):
    if settings.max_output_tokens:
        metadata = await request.app.state.ai_health.check(settings)
        maximum = metadata.get('max_output_tokens')
        if maximum and settings.max_output_tokens > maximum:
            raise error(f'Limit odpowiedzi {settings.max_output_tokens} przekracza maksimum modelu ({maximum} tokenów)')


async def process(job_id, payload, request, pipeline):
    if isinstance(payload, DirectoryRequest):
        return await process_directory(request, job_id, payload, pipeline)
    queue = request.app.state.ai_queue
    intent = {'pipeline':pipeline, **payload.model_dump()}
    duplicate = queue.existing(job_id, intent)
    if duplicate:
        return duplicate
    if job_id in request.app.state.jobs.reserved_jobs:
        raise JobBusy('Zadanie jest już w kolejce lub jest przetwarzane.')
    # Validate before admission, then revalidate when the worker starts.
    directory, *_ = validate_inputs(job_id, payload, request, pipeline)
    expected_manifest = sha256(directory / "manifest.json")
    settings = request.app.state.ai_settings.get().model_copy(deep=True)
    submitted = payload.model_copy(deep=True)
    state = {'job_id':job_id, 'request':intent, 'mode':'translation' if pipeline == 'PREPARE_TRANSLATION' else 'sync',
             'title':request.app.state.jobs.get(job_id)['display_title'], 'polish_file':payload.polish_file}
    return queue.submit(state, lambda: execute(job_id, submitted, request, pipeline, settings, expected_manifest))


def eligible_polish(data):
    return [entry for entry in data.get('polish_candidates', [])
                      if entry.get('eligibleByDefault', True)
                      and Path(entry.get('archiveName', '')).suffix.lower() in {'.srt', '.ass'}]


def validate_inputs(job_id, payload, request, pipeline, batch_parent=None):
    directory, report = prepared(request, job_id, pipeline, batch_parent)
    data = manifest(directory)
    reference = data.get('reference') or {}
    selected = report.get('selectedReference') or report.get('selectedEnglish') or {}
    selected_id = (f"external:{selected.get('name')}" if selected.get('sourceType') == 'external'
                   else f"embedded:{selected.get('streamIndex')}")
    if payload.reference_source_id != selected_id:
        raise error('Wybrano inną referencję; najpierw zbuduj ponownie workpack z tą referencją')
    english_entries = [entry for entry in reference.get('files', [])
                       if Path(entry.get('name', '')).name in {'selected.eng.srt','selected.eng.ocr.srt','selected.ref.srt','selected.ref.ocr.srt'}]
    polish_entries = eligible_polish(data)
    if len(english_entries) != 1:
        raise error('Brak przygotowanej tekstowej referencji; zakończ ekstrakcję/OCR')
    input_file(directory, english_entries[0], 'name')
    if pipeline != 'PREPARE_TRANSLATION':
        candidates = [entry for entry in polish_entries
                      if payload.polish_file is None or entry['archiveName'] == payload.polish_file]
        if not candidates:
            raise error('Wybierz przygotowany polski plik SRT lub ASS')
        for entry in candidates:
            input_file(directory, entry, 'archiveName')
    duration = data.get('media', {}).get('duration_ms')
    if type(duration) is not int or duration <= 0:
        raise error('Brak poprawnego czasu trwania filmu')
    return directory, report, data, reference, selected, english_entries, polish_entries


def choose_polish(directory, entries, requested):
    ordered = sorted(entries, key=lambda e: (requested is not None and e['archiveName'] != requested,
                                             Path(e['archiveName']).suffix.lower() != '.srt'))
    failures = []
    for entry in ordered:
        path = input_file(directory, entry, 'archiveName')
        try:
            cues = read_cues(path, 'pl')
        except SubtitleInputError as exc:
            failures.append(str(exc))
            continue
        if requested is not None and entry['archiveName'] != requested:
            raise SubtitleInputError(f'{failures[0]} · dostępna alternatywa: {path.name}')
        reason = f"{'; '.join(failures)} · automatycznie wybrano {path.name}" if failures else None
        return entry, cues, reason
    raise SubtitleInputError('; '.join(failures))


def set_phase(request, job_id, phase, batch_parent=None):
    state = request.app.state.ai_operations[batch_parent or job_id]
    prefix = f"{state['current_index'] + 1}/{len(state['items'])} · {state['current_item']} · " if batch_parent else ''
    state['phase'] = prefix + phase


async def execute(job_id, payload, request, pipeline, settings, expected_manifest, batch_parent=None):
    if not batch_parent:
        await validate_output_limit(request, settings)
    translation = pipeline == "PREPARE_TRANSLATION"
    stem = "ai-translation" if translation else "ai-sync"
    directory, report, data, reference, selected, english_entries, polish_entries = validate_inputs(job_id, payload, request, pipeline, batch_parent)
    if sha256(directory / 'manifest.json') != expected_manifest:
        raise error('Dane workpacka zmieniły się podczas oczekiwania. Przygotuj go ponownie.', 409)
    english_path = input_file(directory, english_entries[0], "name")
    inputs = [(english_entries[0], "name")]
    digest = sha256(directory / "manifest.json")
    duration = data.get("media", {}).get("duration_ms")
    if type(duration) is not int or duration <= 0:
        raise error("Brak poprawnego czasu trwania filmu")
    elapsed, usage = None, None
    try:
        with capture(request.app.state.ai_console, settings, "TRANSLATE" if translation else "SYNC", batch_parent or job_id,
                     request.app.state.jobs.get(job_id)["display_title"]):
            language = reference.get("language") or selected.get("language") or "eng"
            english = read_cues(english_path, "en" if language in {"eng", "en", "english"} else "ref")
            data = {"duration_ms": duration, "reference_language": language,
                    "english" if english[0].cue_id.startswith("en:") else "reference": segments(english)}
            if not translation:
                entry, polish, selection_reason = choose_polish(directory, polish_entries, payload.polish_file)
                inputs.append((entry, 'archiveName'))
                if batch_parent:
                    state = request.app.state.ai_operations[batch_parent]
                    state['items'][state['current_index']].update(used_polish_file=entry['archiveName'],
                                                                 selection_reason=selection_reason)
                if selection_reason:
                    emit('INFO', f"{request.app.state.jobs.get(job_id)['display_title']} · {selection_reason}")
                data['polish'] = segments(polish)
            set_phase(request, job_id, 'Oczekiwanie na odpowiedź modelu', batch_parent)
            result, elapsed, usage = await chat_request(settings,
                TRANSLATION_INSTRUCTION if translation else SYNC_INSTRUCTION, data)
            set_phase(request, job_id, 'Sprawdzanie odpowiedzi modelu', batch_parent)
            output = (validate_translation(result, english, duration) if translation
                      else validate_result(result, polish, duration, english))
            prepared(request, job_id, pipeline, batch_parent)
            if digest != sha256(directory / "manifest.json"):
                raise AiSyncError("Referencja zmieniła się podczas żądania; przygotuj dane ponownie")
            for entry, name_key in inputs:
                input_file(directory, entry, name_key)
            set_phase(request, job_id, 'Zapisywanie napisów SRT', batch_parent)
            with TemporaryDirectory(prefix=f".{stem}-", dir=directory) as temporary_directory:
                staging = Path(temporary_directory)
                target = staging / f"{stem}.pl.srt"
                write_preview(output, target)
                output_digest = sha256(target)
                if batch_parent:
                    media_name = safe_filename(Path(request.app.state.jobs.get(job_id)['media_path']).stem)
                    filename = f"{media_name}.{'AI-Translated' if translation else 'AI-Synced'}-v001.pl.srt"
                else:
                    with request.app.state.jobs._lock:
                        filename = request.app.state.jobs.archive.record(request.app.state.jobs.get(job_id), target,
                            'translation' if translation else 'synchronization', output_digest)
                if filename is None:
                    raise AiSyncError("Nie udało się zarchiwizować wyniku SRT")
                summary = {"model": settings.model, "elapsed_seconds": elapsed, "usage": usage,
                           "mode": "translation" if translation else "sync",
                           "total_cost": (usage or {}).get("cost"),
                           "cue_count": len(output), "manifest_sha256": digest, "sha256": output_digest,
                           "filename": filename,
                           "inputs": [{"name": entry[name_key], "sha256": entry["sha256"]}
                                      for entry, name_key in inputs]}
                if not translation:
                    summary['selection_reason'] = selection_reason
                    summary['automatic_selection'] = payload.polish_file is None
                if batch_parent:
                    summary['settings_sha256'] = settings_digest(settings)
                temporary = staging / f"{stem}.json"
                temporary.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
                if not batch_parent:
                    with request.app.state.jobs._lock:
                        request.app.state.jobs.archive.capture(request.app.state.jobs.get(job_id))
                publish_result(directory, staging, stem)
            return summary
    except OutputLimitReached as exc:
        failure = error(str(exc), 422, exc.elapsed_seconds, exc.usage)
        metadata = await request.app.state.ai_health.check(settings)
        failure.detail.update(code='OUTPUT_TOKEN_LIMIT', max_output_tokens=settings.max_output_tokens,
                              model_output_limit=metadata.get('max_output_tokens'))
        raise failure from exc
    except SubtitleInputError as exc:
        raise error(f"{request.app.state.jobs.get(job_id)['display_title']} · Nie wysłano — błąd napisów · {exc}") from exc
    except ProviderRefusal as exc:
        refusal = error(str(exc), exc.status, exc.elapsed_seconds)
        refusal.detail.update(provider_status=exc.status, reason=exc.reason, retry_after=exc.retry_after)
        raise refusal from exc
    except AiSyncNeedsReview as exc:
        failure = error(str(exc), 422, elapsed, usage)
        failure.detail.update(exc.review, code='AI_SYNC_NEEDS_REVIEW')
        raise failure from exc
    except AiSyncError as exc:
        raise error(str(exc), 502, exc.elapsed_seconds if exc.elapsed_seconds is not None else elapsed,
                    exc.usage if exc.usage is not None else usage) from exc

@router.get("/api/tasks/{job_id}/ai-sync")
async def result(job_id: str, request: Request):
    if (request.app.state.jobs.get(job_id) or {}).get('job_type') == 'DIRECTORY_WORKPACK':
        return {'result': directory_result(request, job_id, 'PREPARE_SYNC')}
    directory, _ = prepared(request, job_id, "PREPARE_SYNC")
    return {"result": named_result(request, job_id, directory)}


def named_result(request, job_id, directory, stem='ai-sync'):
    result = saved_result(directory, stem)
    if result and not result.get('filename'):
        kind = 'translation' if stem == 'ai-translation' else 'synchronization'
        result['filename'] = request.app.state.jobs.archive.result_filename(
            request.app.state.jobs.get(job_id), kind, result['sha256'])
    return result


@router.get("/api/tasks/{job_id}/ai-sync/download")
async def download(job_id: str, request: Request):
    if (request.app.state.jobs.get(job_id) or {}).get('job_type') == 'DIRECTORY_WORKPACK':
        result = directory_result(request, job_id, 'PREPARE_SYNC')
        if not result:
            raise error('Brak wyniku AI katalogu', 404)
        return FileResponse(result_path(request, job_id, result), media_type='application/zip', filename=result['filename'])
    directory, _ = prepared(request, job_id, "PREPARE_SYNC")
    result = named_result(request, job_id, directory)
    if not result:
        raise error("Brak poprawnego wyniku synchronizacji", 404)
    return FileResponse(directory / "ai-sync.pl.srt", media_type="application/x-subrip",
                        filename=result['filename'])


@router.get("/api/tasks/{job_id}/ai-translate")
async def translation_result(job_id: str, request: Request):
    if (request.app.state.jobs.get(job_id) or {}).get('job_type') == 'DIRECTORY_WORKPACK':
        return {'result': directory_result(request, job_id, 'PREPARE_TRANSLATION')}
    directory, _ = prepared(request, job_id, "PREPARE_TRANSLATION")
    return {"result": named_result(request, job_id, directory, "ai-translation")}


@router.get("/api/tasks/{job_id}/ai-translate/download")
async def translation_download(job_id: str, request: Request):
    if (request.app.state.jobs.get(job_id) or {}).get('job_type') == 'DIRECTORY_WORKPACK':
        result = directory_result(request, job_id, 'PREPARE_TRANSLATION')
        if not result:
            raise error('Brak wyniku AI katalogu', 404)
        return FileResponse(result_path(request, job_id, result), media_type='application/zip', filename=result['filename'])
    directory, _ = prepared(request, job_id, "PREPARE_TRANSLATION")
    result = named_result(request, job_id, directory, "ai-translation")
    if not result:
        raise error("Brak poprawnego wyniku tłumaczenia", 404)
    return FileResponse(directory / "ai-translation.pl.srt", media_type="application/x-subrip",
                        filename=result['filename'])


@router.post('/api/ai-operations/{operation_id}/cancel-wait')
async def cancel_retry(operation_id: str, request: Request):
    if not request.app.state.ai_queue.cancel_wait(operation_id):
        raise error('Operacja nie oczekuje już na ponowienie', 409)
    return {'ok': True}


@router.get("/api/settings/ai/console")
async def ai_console(request: Request):
    return {"entries": request.app.state.ai_console.read()}


@router.delete("/api/settings/ai/console")
async def clear_ai_console(request: Request):
    request.app.state.ai_console.clear()
    return {"ok": True}
