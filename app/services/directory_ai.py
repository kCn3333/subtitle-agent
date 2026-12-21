"""One AI queue operation per directory; each item retains isolated inputs and output."""
import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services.alignment import sha256
from app.services.artifact_retention import validated_job_directory
from app.services.operation_queue import JobBusy
from app.services.workpack import build_zip, eligible_for_ai, safe_filename, write_json


class ItemRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    job_id: str
    reference_source_id: str
    polish_file: str | None = None


class DirectoryRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[ItemRequest] = Field(min_length=1, max_length=10000)


def settings_digest(settings):
    data = settings.model_dump(mode='json', exclude={'api_key', 'timeout_seconds'})
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def prepared_directory(request, job_id, pipeline=None):
    from app.api.ai_sync import error
    manager = request.app.state.jobs
    job = manager.get(job_id)
    if not job or job['job_type'] != 'DIRECTORY_WORKPACK':
        raise error('Nie znaleziono zadania katalogowego', 404)
    report = job.get('report') or {}
    if (job['status'] not in {'WORKPACK_READY', 'WORKPACK_INCOMPLETE'}
            or report.get('mode') not in {'PREPARE_SYNC', 'PREPARE_TRANSLATION'}
            or (pipeline and report['mode'] != pipeline) or not report.get('workpack')):
        raise error('Najpierw zakończ przygotowanie workpacka katalogu')
    root = manager.settings.data_root / 'work' / 'jobs'
    directory = validated_job_directory(root, root / job_id)
    if directory is None or not (directory / 'manifest.json').is_file():
        raise error('Materiały katalogu wygasły; przygotuj je ponownie', 410)
    return directory, report


def describe_inputs(request, job_id):
    _, report = prepared_directory(request, job_id)
    translation = report['mode'] == 'PREPARE_TRANSLATION'
    rows = []
    for item in report['batch']['items']:
        child = request.app.state.jobs.get(item['jobId']) if item.get('jobId') else None
        data = (child or {}).get('report') or {}
        selected = data.get('selectedReference') or data.get('selectedEnglish') or {}
        candidates = [{'archiveName': entry['archiveName'], 'originalName': entry.get('originalName') or entry['archiveName'],
                       'compatibilityWarnings': entry.get('compatibilityWarnings', [])}
                      for entry in data.get('polishCandidates', []) if eligible_for_ai(entry)]
        reference = (f"external:{selected.get('name')}" if selected.get('sourceType') == 'external'
                     else f"embedded:{selected.get('streamIndex')}")
        available = (item['state'] == 'ready' and child and child['status'] == 'WORKPACK_READY'
                     and data.get('pipeline') == report['mode'] and bool(selected)
                     and not data.get('requiresOcr') and not data.get('externalReferenceConfirmationRequired')
                     and (translation or bool(candidates)))
        reason = ('Pominięty przez użytkownika' if item['state'] == 'skipped' else
                  'Materiały nie są gotowe do AI — sprawdź raport pliku') if not available else None
        rows.append({'job_id': item.get('jobId'), 'name': item['name'], 'available': bool(available),
                     'reference_source_id': reference, 'polish_candidates': candidates, 'reason': reason,
                     'synchronizationHypotheses': [
                         {key: row.get(key) for key in ('candidate', 'englishSegments', 'polishSegments')}
                         for row in data.get('synchronizationHypotheses', [])]})
    limit = request.app.state.ai_settings.get().max_output_tokens
    return {'mode': report['mode'], 'items': rows,
            'limit_warning': (f'Wysoki limit odpowiedzi: {limit} tokenów na każde żądanie. Sprawdź ustawienia AI przed uruchomieniem katalogu.'
                              if limit and limit > 131072 else None)}


def validate_directory(request, job_id, payload, pipeline):
    from app.api.ai_sync import error, validate_inputs, SyncRequest
    directory, _ = prepared_directory(request, job_id, pipeline)
    described = describe_inputs(request, job_id)
    expected = {row['job_id']: row for row in described['items'] if row['available']}
    ids = [item.job_id for item in payload.items]
    if not expected or len(ids) != len(set(ids)) or set(ids) != set(expected):
        raise error('Wybierz dane dla wszystkich gotowych plików katalogu, bez duplikatów ani obcych zadań')
    fingerprints = {}
    for item in payload.items:
        if item.reference_source_id != expected[item.job_id]['reference_source_id']:
            raise error('Referencja pliku nie zgadza się z przygotowanym katalogiem')
        single = SyncRequest(reference_source_id=item.reference_source_id, polish_file=item.polish_file)
        child_dir, *_ = validate_inputs(item.job_id, single, request, pipeline, batch_parent=job_id)
        fingerprints[item.job_id] = sha256(child_dir / 'manifest.json')
    return directory, described, fingerprints


async def process_directory(request, job_id, payload, pipeline, *, settings=None, retry_film_id=None, previous=None):
    queue = request.app.state.ai_queue
    intent = {'pipeline': pipeline, **payload.model_dump()}
    if previous:
        intent.update(retry_of=previous['operation_id'], film_id=retry_film_id)
    duplicate = queue.existing(job_id, intent)
    if duplicate:
        return duplicate
    if job_id in request.app.state.jobs.reserved_jobs:
        raise JobBusy('Katalog jest już używany przez operację w kolejce lub w toku.')
    directory, described, fingerprints = validate_directory(request, job_id, payload, pipeline)
    digest = sha256(directory / 'manifest.json')
    settings = settings or request.app.state.ai_settings.get().model_copy(deep=True)
    submitted = payload.model_copy(deep=True)
    # Preserve episode order even if the client sends selections in a different order.
    order = {row['job_id']: index for index, row in enumerate(described['items'])}
    submitted.items.sort(key=lambda entry: order[entry.job_id])
    selections = {item.job_id: item for item in submitted.items}
    state = {'job_id': job_id, 'request': intent, 'batch': True,
             'mode': 'translation' if pipeline == 'PREPARE_TRANSLATION' else 'sync',
             'title': request.app.state.jobs.get(job_id)['display_title'],
             'items': [{'job_id': row['job_id'], 'name': row['name'],
                        'status': 'pending' if row['available'] else 'skipped', 'error': row['reason'],
                        'polish_file': selections[row['job_id']].polish_file if row['available'] else None,
                        'reference_source_id': row['reference_source_id']} for row in described['items']]}
    if previous:
        from app.api.ai_sync import error
        result = directory_result(request, job_id, pipeline)
        if not result or result['sha256'] != previous.get('result', {}).get('sha256'):
            raise error('Wyniki katalogu zmieniły się. Przygotuj zadanie ponownie.', 409)
        state['items'] = [dict(row) for row in previous['items']]
    return queue.submit(state, lambda: execute_directory(request, job_id, submitted, pipeline, settings,
                                                         digest, fingerprints, retry_film_id))



def sum_usage(metrics):
    result = {}
    if not metrics:
        return {}
    for key in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
        if all(type(metric.get(key)) is int for metric in metrics):
            result[key] = sum(metric[key] for metric in metrics)
    currencies = {metric.get('cost_currency', '(jednostki API)') for metric in metrics}
    if len(currencies) == 1 and all(type(metric.get('cost')) in (int, float) for metric in metrics):
        result.update(cost=float(sum(Decimal(str(metric['cost'])) for metric in metrics)),
                      cost_currency=currencies.pop())
    return result


async def run_with_budget_wait(request, state, row, run_episode):
    queue = request.app.state.ai_queue
    elapsed = 0
    for attempt in range(3):
        try:
            return await run_episode(), None, elapsed
        except HTTPException as exc:
            detail = exc.detail
            if not isinstance(detail, dict) or detail.get('provider_status') != 402:
                raise
            elapsed += detail.get('elapsed_seconds') or 0
            row['refusal'] = detail
            if detail.get('reason') != 'in_flight_budget_exhausted' or attempt == 2:
                return None, detail['message'], elapsed
            delay = detail['retry_after'] if detail.get('retry_after') is not None else 30 * (2 ** attempt)
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
        phase = f"{row['name']} · HTTP 402 · następna próba za {delay} s ({retry_at:%H:%M:%S} UTC)"
        state.update(retry_at=retry_at.isoformat(), phase=phase)
        operation = 'SYNC' if state['mode'] == 'sync' else 'TRANSLATE'
        request.app.state.ai_console.append(operation, state['job_id'], 'WARNING', phase)
        queue.save(state)
        try:
            if await queue.wait_retry(state['operation_id'], delay):
                return None, 'Anulowano oczekiwanie na ponowienie', elapsed
        finally:
            state.pop('retry_at', None)


async def execute_directory(request, job_id, payload, pipeline, settings, digest, fingerprints, retry_film_id=None):
    from app.api.ai_sync import choose_polish, eligible_polish, error, execute, manifest, saved_result, SyncRequest, validate_output_limit
    manager, queue = request.app.state.jobs, request.app.state.ai_queue
    await validate_output_limit(request, settings)
    app_settings = manager.settings.model_copy(deep=True)
    directory, _, current = validate_directory(request, job_id, payload, pipeline)
    if sha256(directory / 'manifest.json') != digest or current != fingerprints:
        raise error('Dane katalogu zmieniły się podczas oczekiwania; przygotuj je ponownie.', 409)
    stem = 'ai-translation' if pipeline == 'PREPARE_TRANSLATION' else 'ai-sync'
    if not retry_film_id:
        (directory / f'{stem}-batch.json').unlink(missing_ok=True)
    state = request.app.state.ai_operations[job_id]
    metrics, elapsed, outputs = [], 0, []
    paused = None
    positions = {row['job_id']: i for i, row in enumerate(state['items'])}
    if retry_film_id:
        for row in state['items']:
            if row['status'] == 'completed':
                summary = saved_result(directory.parent / row['job_id'], stem)
                if not summary:
                    raise error('Zapisany wynik jest niedostępny', 409)
                outputs.append({'job_id': row['job_id'], 'name': row['name'], 'summary': summary})
                row['reused'] = True
    for item in payload.items:
        if retry_film_id and item.job_id != retry_film_id:
            continue
        index = positions[item.job_id]
        if sha256(directory / 'manifest.json') != digest:
            raise error('Workpack katalogu zmienił się podczas pracy AI', 409)
        row = state['items'][index]
        row.pop('limit_error', None)
        row.update(status='running', error=None)
        state.update(current_index=index, current_item=row['name'],
                     phase=f"{index + 1}/{len(state['items'])} · {row['name']} · Przygotowanie danych")
        queue.save(state)
        child_dir = directory.parent / item.job_id
        try:
            cached = saved_result(child_dir, stem)
            reuse = bool(not retry_film_id and cached and cached.get('settings_sha256') == settings_digest(settings))
            if reuse and pipeline == 'PREPARE_SYNC':
                expected_polish = item.polish_file
                if expected_polish is None and not cached.get('automatic_selection'):
                    chosen, _, _ = choose_polish(child_dir, eligible_polish(manifest(child_dir)), None)
                    expected_polish = chosen['archiveName']
                reuse = expected_polish is None or cached['inputs'][1]['name'] == expected_polish
            if reuse:
                summary = cached
            else:
                single = SyncRequest(reference_source_id=item.reference_source_id, polish_file=item.polish_file)
                async def run_episode():
                    return await execute(item.job_id, single, request, pipeline, settings,
                                         fingerprints[item.job_id], batch_parent=job_id)

                summary, refusal, refused_seconds = await run_with_budget_wait(request, state, row, run_episode)
                elapsed += refused_seconds
                if row.get('refusal'):
                    metrics.append({})
                if refusal:
                    paused = refusal
                    row.update(status='pending', error=paused)
                    break
                metrics.append(summary.get('usage') or {})
                elapsed += summary.get('elapsed_seconds') or 0
            row.update(status='completed', reused=reuse, cue_count=summary['cue_count'])
            if stem == 'ai-sync':
                row.update(used_polish_file=summary['inputs'][1]['name'], selection_reason=summary.get('selection_reason'))
            outputs.append({'job_id': item.job_id, 'name': row['name'], 'summary': summary})
        except asyncio.CancelledError:
            raise
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {'message': str(exc.detail)}
            row.update(status='failed', error=detail.get('message', 'Przetwarzanie AI nie powiodło się'))
            if detail.get('code') == 'OUTPUT_TOKEN_LIMIT':
                row['limit_error'] = detail
            metrics.append(detail.get('usage') or {})
            elapsed += detail.get('elapsed_seconds') or 0
        except Exception:
            row.update(status='failed', error='Przetwarzanie AI nie powiodło się; sprawdź logi serwera')
            metrics.append({})
        queue.save(state)
    state['phase'] = 'Pakowanie wyników AI katalogu'
    queue.save(state)
    result = await asyncio.to_thread(build_results, request, job_id, stem, outputs, state['items'], digest, app_settings)
    result.update(model=settings.model, elapsed_seconds=elapsed, usage=sum_usage(metrics),
                  reused_count=sum(row.get('reused', False) for row in state['items']))
    if paused:
        result['pause_reason'] = paused
    elif retry_film_id and any(row['status'] == 'pending' for row in state['items']):
        result['pause_reason'] = 'Pozostałe odcinki oczekują na ręczne wznowienie katalogu'
    result['total_cost'] = result['usage'].get('cost')
    temporary = directory / f'.{stem}-batch.json.tmp'
    write_json(temporary, result)
    temporary.replace(directory / f'{stem}-batch.json')
    return result


def build_results(request, job_id, stem, outputs, rows, digest, app_settings):
    from app.api.ai_sync import saved_result
    manager = request.app.state.jobs
    parent = manager.get(job_id)
    directory = manager.settings.data_root / 'work' / 'jobs' / job_id
    target = directory / 'ai-results' / stem
    target.mkdir(parents=True, exist_ok=True)
    files, items, bindings = {'manifest.json'}, [], []
    by_id = {output['job_id']: output for output in outputs}
    for index, row in enumerate(rows, 1):
        item = {'source': row['name'], 'status': row['status'], 'error': row.get('error')}
        item['polish_file'] = row.get('used_polish_file')
        if row.get('selection_reason'):
            item['selection_reason'] = row['selection_reason']
        items.append(item)
        if row['status'] != 'completed':
            continue
        output = by_id[row['job_id']]
        child_dir = directory.parent / row['job_id']
        saved = saved_result(child_dir, stem)
        if not saved or saved['sha256'] != output['summary']['sha256']:
            raise ValueError('Wynik AI zmienił się podczas pakowania')
        basename = safe_filename(Path(saved['filename']).name.removesuffix('.pl.srt'))[:160]
        name = f"items/{index:03d}-{basename}.pl.srt"
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((child_dir / f'{stem}.pl.srt').read_bytes())
        item['output'] = {'name': name, 'sha256': sha256(destination)}
        bindings.append({'job_id': row['job_id'], 'manifest_sha256': saved['manifest_sha256'], 'sha256': saved['sha256'],
                         'polish_file': saved['inputs'][1]['name'] if stem == 'ai-sync' else None})
        files.add(name)
    failed = sum(row['status'] == 'failed' for row in rows)
    write_json(target / 'manifest.json', {'schema_version': 'subtitle-ai-results-v1', 'kind': 'DIRECTORY_AI',
               'sourceManifestSha256': digest, 'complete': all(row['status'] == 'completed' for row in rows), 'items': items,
               'files': sorted(files | {'checksums.sha256'})})
    archive, _, output_digest, _ = build_zip(target, Path(parent['media_path']).name,
                app_settings.directory_max_archive_bytes, app_settings.directory_max_files, files, require_complete=True)
    kind = 'batch-translation' if stem == 'ai-translation' else 'batch-synchronization'
    with manager._lock:
        filename = manager.archive.record(parent, archive, kind, output_digest)
    if not filename:
        raise ValueError('Nie udało się zarchiwizować wyników AI katalogu')
    return {'batch': True, 'mode': 'translation' if stem == 'ai-translation' else 'sync',
            'filename': filename, 'relative_path': archive.relative_to(directory).as_posix(),
            'sha256': output_digest, 'manifest_sha256': digest, 'outputs': bindings,
            'file_count': len(outputs), 'failed_count': failed,
            'cue_count': sum(output['summary']['cue_count'] for output in outputs)}


def result_path(request, job_id, result):
    from app.api.ai_sync import error
    directory = request.app.state.settings.data_root / 'work' / 'jobs' / job_id
    relative = result.get('relative_path') or ''
    path = directory / relative
    if (not relative or Path(relative).is_absolute() or '..' in Path(relative).parts
            or not path.resolve().is_relative_to(directory.resolve()) or path.suffix != '.zip'
            or any(part.is_symlink() for part in (path, *path.parents) if part != directory.parent)
            or not path.is_file() or sha256(path) != result.get('sha256')):
        raise error('Wynik AI katalogu jest niedostępny lub zmienił się', 410)
    return path


def directory_result(request, job_id, pipeline):
    from app.api.ai_sync import error, saved_result
    directory, _ = prepared_directory(request, job_id, pipeline)
    stem = 'ai-translation' if pipeline == 'PREPARE_TRANSLATION' else 'ai-sync'
    pointer = directory / f'{stem}-batch.json'
    if not pointer.is_file() or pointer.is_symlink():
        return None
    try:
        result = json.loads(pointer.read_text())
    except (OSError, ValueError):
        return None
    if result.get('manifest_sha256') != sha256(directory / 'manifest.json'):
        return None
    for output in result.get('outputs', []):
        child = request.app.state.jobs.get(output['job_id'])
        if not child or child.get('batch_parent_id') != job_id:
            raise error('Wynik nie należy do tego katalogu')
        saved = saved_result(directory.parent / child['id'], stem)
        if not saved or saved['sha256'] != output['sha256'] or saved['manifest_sha256'] != output['manifest_sha256']:
            return None
    result_path(request, job_id, result)
    return result
