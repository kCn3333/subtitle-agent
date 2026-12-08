"""Content-addressed downloads for recently requested media titles."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
from pathlib import Path
from urllib.parse import urlencode

from app.services.artifact_retention import validated_job_directory
from app.services.ai_usage import UsageStore


def recent_titles(jobs: list[dict], maximum: int) -> dict[str, dict]:
    """One retention position per parent media path, irrespective of versions."""
    titles = {}
    for job in sorted(jobs, key=lambda item: item['created_at'], reverse=True):
        if job.get('batch_parent_id'):
            continue
        titles.setdefault(title_key(job), job)
        if len(titles) >= maximum:
            break
    return titles


def title_key(job: dict) -> str:
    return os.path.normpath(job['media_path'])


def archive_title(key: str) -> str:
    path = Path(key)
    if path.parent.name and re.fullmatch(r'(?:season|sezon|s)[ ._-]*\d+', path.name, re.IGNORECASE):
        return f'{path.parent.name}/{path.name}'
    return path.stem


class ArchiveStore:
    def __init__(self, db_path: Path, data_root: Path):
        self.db_path = db_path
        self.usage = UsageStore(db_path)
        self.root = data_root / 'archive'
        self.jobs_root = data_root / 'work' / 'jobs'
        self.root.mkdir(parents=True, exist_ok=True)
        if self.root.is_symlink():
            raise ValueError('Archive directory must not be a symlink')
        with self.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS archive_files (
                title_key TEXT NOT NULL, sha256 TEXT NOT NULL, kind TEXT NOT NULL,
                filename TEXT NOT NULL, suffix TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY(title_key,sha256,kind))''')
            # Rename existing SRT metadata without changing content-addressed files.
            for row in db.execute("SELECT * FROM archive_files WHERE kind IN ('synchronization','translation') ORDER BY created_at,sha256").fetchall():
                name = self._result_filename(db, row['title_key'], row['kind'], row['sha256'])
                db.execute('UPDATE archive_files SET filename=? WHERE title_key=? AND sha256=? AND kind=?',
                           (name,row['title_key'],row['sha256'],row['kind']))

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _result_filename(db, key, kind, digest):
        label = 'AI-Translated' if kind in {'translation', 'batch-translation'} else 'AI-Synced'
        extension = '.zip' if kind.startswith('batch-') else '.pl.srt'
        prefix = Path(key).stem + '.' + label + '-v'
        pattern = re.compile(re.escape(prefix) + r'(\d{3,})' + re.escape(extension))
        version = 0
        for row in db.execute('SELECT sha256,filename FROM archive_files WHERE title_key=? AND kind=?', (key,kind)):
            match = pattern.fullmatch(row['filename'])
            if match:
                if row['sha256'] == digest:
                    return row['filename']
                version = max(version, int(match[1]))
        return f'{prefix}{version+1:03d}{extension}'

    def result_filename(self, job, kind, digest):
        with self.connect() as db:
            return self._result_filename(db, title_key(job), kind, digest)

    def record(self, job: dict, source: Path, kind: str, expected_sha: str | None = None):
        directory = validated_job_directory(self.jobs_root, self.jobs_root / job['id'])
        if directory is None or not source.is_file() or source.is_symlink():
            return
        if not source.resolve().is_relative_to(directory.resolve()):
            return
        suffix = '.zip' if kind == 'workpack' or kind.startswith('batch-') else '.srt'
        if source.suffix.lower() != suffix:
            return
        if expected_sha and re.fullmatch(r'[a-f0-9]{64}', expected_sha):
            with self.connect() as db:
                known = db.execute('SELECT filename FROM archive_files WHERE title_key=? AND sha256=? AND kind=?',
                                   (title_key(job), expected_sha, kind)).fetchone()
            saved = self.root / (expected_sha + suffix)
            if known and saved.is_file() and not saved.is_symlink():
                return known['filename']
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if expected_sha and digest != expected_sha:
            return
        target = self.root / (digest + suffix)
        if target.is_symlink():
            raise ValueError('Archive file must not be a symlink')
        if not target.exists():
            temporary = self.root / (digest + '.tmp')
            if temporary.is_symlink():
                raise ValueError('Archive temporary file must not be a symlink')
            shutil.copyfile(source, temporary)
            if hashlib.sha256(temporary.read_bytes()).hexdigest() != digest:
                temporary.unlink(missing_ok=True)
                raise ValueError('Artifact changed during archival')
            temporary.replace(target)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            name = (self._result_filename(db, title_key(job), kind, digest)
                    if kind in {'synchronization','translation','batch-synchronization','batch-translation'} else source.name)
            db.execute('INSERT OR IGNORE INTO archive_files VALUES (?,?,?,?,?,?)',
                       (title_key(job), digest, kind, name, suffix, job['created_at']))
        return name

    def capture(self, job: dict):
        report = job.get('report') or {}
        workpack = report.get('workpack') or {}
        if workpack.get('path') and not workpack.get('artifactExpired'):
            self.record(job, Path(workpack['path']), 'workpack', workpack.get('sha256'))
        alignment = report.get('alignment') or {}
        if alignment.get('previewPath') and alignment.get('previewSha256'):
            self.record(job, Path(alignment['previewPath']), 'synchronization', alignment['previewSha256'])
        directory = self.jobs_root / job['id']
        if validated_job_directory(self.jobs_root, directory):
            for stem, kind in [('ai-sync', 'synchronization'), ('ai-translation', 'translation')]:
                summary = directory / (stem + '.json')
                if not summary.is_file() or summary.is_symlink():
                    continue
                try:
                    result = json.loads(summary.read_text())
                    if result.get('sha256'):
                        self.record(job, directory / (stem + '.pl.srt'), kind, result['sha256'])
                except (OSError, ValueError):
                    pass
            for stem, kind in [('ai-sync', 'batch-synchronization'), ('ai-translation', 'batch-translation')]:
                summary = directory / (stem + '-batch.json')
                if not summary.is_file() or summary.is_symlink():
                    continue
                try:
                    result = json.loads(summary.read_text())
                    self.record(job, directory / result['relative_path'], kind, result['sha256'])
                except (OSError, ValueError, KeyError):
                    pass

    def prune(self, keys: set[str]):
        with self.connect() as db:
            for row in db.execute('SELECT DISTINCT title_key FROM archive_files').fetchall():
                if row['title_key'] not in keys:
                    db.execute('DELETE FROM archive_files WHERE title_key=?', (row['title_key'],))
            referenced = {r['sha256'] + r['suffix'] for r in db.execute('SELECT sha256,suffix FROM archive_files')}
        for path in self.root.iterdir():
            if re.fullmatch(r'[a-f0-9]{64}\.(zip|srt|tmp)', path.name) and path.name not in referenced and not path.is_symlink():
                path.unlink()

    def list_titles(self, jobs: list[dict], maximum: int):
        titles = {key: {'date': job['created_at'], 'title': archive_title(key),
                        'workpacks': [], 'subtitles': []}
                  for key, job in recent_titles(jobs, maximum).items()}
        with self.connect() as db:
            for file in db.execute('SELECT * FROM archive_files ORDER BY created_at DESC,filename'):
                if file['title_key'] not in titles:
                    continue
                path = self.root / (file['sha256'] + file['suffix'])
                if not path.is_file() or path.is_symlink():
                    continue
                item = {k: file[k] for k in ('filename', 'sha256', 'kind')}
                item['url'] = '/api/archive/files/' + file['sha256'] + file['suffix']
                if file['suffix'] == '.srt':
                    item['url'] += '?' + urlencode({'filename': file['filename']})
                titles[file['title_key']]['workpacks' if file['kind'] == 'workpack' else 'subtitles'].append(item)
        usage = self.usage.totals()
        for key, title in titles.items():
            title["cost"] = usage.get(key)
        return list(titles.values())

    def download(self, name: str, filename: str | None = None):
        if not re.fullmatch(r'[a-f0-9]{64}\.(zip|srt)', name):
            return None
        with self.connect() as db:
            row = db.execute('''SELECT filename FROM archive_files WHERE sha256=? AND suffix=?
                                AND (? IS NULL OR filename=?) LIMIT 1''',
                             (name[:64], name[64:], filename, filename)).fetchone()
        path = self.root / name
        if row is None or not path.is_file() or path.is_symlink():
            return None
        if hashlib.sha256(path.read_bytes()).hexdigest() != name[:64]:
            return None
        return path, row['filename']
