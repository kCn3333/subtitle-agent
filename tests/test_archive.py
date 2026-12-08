import hashlib
import json

from app.services.job_manager import JobManager
from tests.helpers import add_job, manager_at


def test_archive_keeps_versions_deduplicates_sha_and_preserves_srt_on_retry(tmp_path):
    manager = manager_at(tmp_path)
    job, directory = add_job(manager, 'Film')
    manager.archive.capture(manager.get(job))
    # Repeated identical workpack is not added twice, nor copied twice.
    second, _ = add_job(manager, 'Film', 1)
    manager.archive.capture(manager.get(second))
    different = directory / 'version2.zip'; different.write_bytes(b'new zip')
    manager.archive.record(manager.get(job), different, 'workpack')
    output = directory / 'ai-sync.pl.srt'; output.write_text('1\n00:00:01,000 --> 00:00:02,000\nPL\n')
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    (directory / 'ai-sync.json').write_text(json.dumps({'sha256': digest}))
    manager.archive.capture(manager.get(job))
    output.unlink(); (directory / 'ai-sync.json').unlink()
    manager.cleanup_expired_artifacts()
    entries = manager.archive.list_titles(manager.list_jobs(limit=None), manager.settings.archive_max_titles)
    assert len(entries) == 1 and len(entries[0]['workpacks']) == 2
    assert len(entries[0]['subtitles']) == 1
    assert len(list(manager.archive.root.glob('*.zip'))) == 2
    assert manager.archive.download(digest + '.srt')
    restarted = JobManager(manager.db_path, manager.settings)
    assert restarted.archive.list_titles(restarted.list_jobs(), restarted.settings.archive_max_titles)[0]['subtitles'] == entries[0]['subtitles']


def test_retention_removes_old_title_jobs_events_files_and_unreferenced_blobs(tmp_path):
    manager = manager_at(tmp_path)
    old, old_dir = add_job(manager, 'Old', payload=b'old unique')
    duplicate, duplicate_dir = add_job(manager, 'Old', 1, payload=b'old version')
    with manager._connect() as db:
        db.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?)', (old, 1, '2025', 'INFO', 'WORKPACK_READY', 'ready', 100))
    manager.archive.capture(manager.get(old))
    for index in range(30):
        add_job(manager, f'Film{index}', index + 2, payload=f'zip{index}'.encode())
    assert manager.cleanup_expired_artifacts() == 2
    assert manager.get(old) is None and manager.get(duplicate) is None
    assert not old_dir.exists() and not duplicate_dir.exists()
    assert manager.events(old) == []
    assert len(manager.archive.list_titles(manager.list_jobs(limit=None), manager.settings.archive_max_titles)) == 30
    assert len(list(manager.archive.root.glob('*.zip'))) == 30
    assert len({j['media_path'] for j in manager.list_jobs(limit=None)}) == 30


def test_active_ai_is_pinned_until_finished_and_shared_sha_survives_pruning(tmp_path):
    manager = manager_at(tmp_path)
    old, directory = add_job(manager, 'Old')
    manager.artifact_users.add(old)
    for index in range(30):
        add_job(manager, f'New{index}', index + 1)
    manager.cleanup_expired_artifacts()
    assert directory.exists()
    manager.artifact_users.discard(old)
    manager.cleanup_expired_artifacts()
    assert not directory.exists()
    assert len(list(manager.archive.root.glob('*.zip'))) == 1


def test_sha_validation_and_path_boundaries(tmp_path):
    manager = manager_at(tmp_path)
    job, directory = add_job(manager, 'Film')
    manager.archive.capture(manager.get(job))
    external = tmp_path / 'outside.srt'; external.write_text('private')
    manager.archive.record(manager.get(job), external, 'translation')
    linked = directory / 'link.srt'; linked.symlink_to(external)
    manager.archive.record(manager.get(job), linked, 'translation')
    assert not list(manager.archive.root.glob('*.srt'))
    assert manager.archive.download('../subtitle-agent.db') is None
    name = next(manager.archive.root.glob('*.zip'))
    name.write_bytes(b'corrupted')
    assert manager.archive.download(name.name) is None


def test_archive_api_and_page(client):
    manager = client.app.state.jobs
    job, directory = add_job(manager, '<film>')
    manager.archive.capture(manager.get(job))
    assert client.get('/archive').status_code == 200
    entries = client.get('/api/archive').json()['titles']
    assert entries[0]['title'] == '<film>'
    assert '/media/' not in json.dumps(entries)
    download = client.get(entries[0]['workpacks'][0]['url'])
    assert download.status_code == 200 and download.content == b'zip'
    assert client.get('/api/archive/files/not-a-hash.zip').status_code == 404


def test_archive_distinguishes_seasons_by_series(tmp_path):
    archive = manager_at(tmp_path).archive
    jobs = [{'media_path': f'/media/anime/{series}/Season 01/', 'created_at': '2026-01-01'}
            for series in ['Dragon Ball Super (2015) [tvdbid-295068]', 'Inny serial']]
    titles = archive.list_titles(jobs, 30)
    assert [entry['title'] for entry in titles] == [
        'Dragon Ball Super (2015) [tvdbid-295068]/Season 01', 'Inny serial/Season 01']


def test_migration_reads_more_than_public_job_list_limit(tmp_path):
    manager = manager_at(tmp_path)
    oldest, directory = add_job(manager, 'Old')
    for i in range(501):
        add_job(manager, 'Repeated', i + 1)
    for i in range(29):
        add_job(manager, f'New{i}', i + 502)
    manager.cleanup_expired_artifacts()
    assert not directory.exists()
    assert len(manager.archive.list_titles(manager.list_jobs(limit=None), manager.settings.archive_max_titles)) == 30


def test_live_limit_controls_api_and_cleanup_while_protecting_ai_and_all_title_versions(client):
    manager = client.app.state.jobs
    old, old_dir = add_job(manager, 'Old', payload=b'old')
    version, version_dir = add_job(manager, 'Old', 1, payload=b'old version')
    pinned, pinned_dir = add_job(manager, 'Pinned', 2, payload=b'pinned')
    add_job(manager, 'Recent', 3, payload=b'recent')
    for job in manager.list_jobs(limit=None):
        manager.archive.capture(job)
    manager.reserve_job(pinned, 'ai')
    values = client.get('/api/settings/app').json()
    values['archive_max_titles'] = 1
    assert client.put('/api/settings/app', json=values).status_code == 200
    assert [item['title'] for item in client.get('/api/archive').json()['titles']] == ['Recent']
    # Retention uses the live policy even inside an older processing snapshot.
    snapshot = manager.settings.model_copy(update={'archive_max_titles': 30})
    token = manager._settings_context.set(snapshot)
    try:
        assert manager.cleanup_expired_artifacts() == 2
    finally:
        manager._settings_context.reset(token)
    assert not old_dir.exists() and not version_dir.exists()
    assert manager.get(old) is None and manager.get(version) is None
    assert pinned_dir.exists()
    assert len(list(manager.archive.root.glob('*.zip'))) == 2
    manager.release_job(pinned)
    manager.cleanup_expired_artifacts()
    assert not pinned_dir.exists()
    assert len(list(manager.archive.root.glob('*.zip'))) == 1
    remaining = manager.list_jobs(limit=None)[0]
    more, _ = add_job(manager, 'Recent', 4, payload=b'new version')
    manager.cleanup_expired_artifacts()
    titles = client.get('/api/archive').json()['titles']
    assert len(titles) == 1 and len(titles[0]['workpacks']) == 2
    assert manager.get(remaining['id']) and manager.get(more)
    # Raising the limit makes further retained titles visible without restarting.
    values['archive_max_titles'] = 2
    assert client.put('/api/settings/app', json=values).status_code == 200
    add_job(manager, 'Another', 5, payload=b'another')
    manager.cleanup_expired_artifacts()
    assert len(client.get('/api/archive').json()['titles']) == 2
