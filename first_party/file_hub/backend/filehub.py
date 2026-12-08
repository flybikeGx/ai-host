"""Durable, content-addressed file storage with quotas and scoped grants.

The module is the single storage kernel behind both the MCP control plane and
the human HTTP API: metadata lives in SQLite (WAL, foreign keys), bytes live in
``blobs/<sha256[:2]>/<sha256>`` and are shared by identical content. Every size
or offset is a Python int, so 10 GiB files and >4 GiB ranges never truncate.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat as filemode
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path


GIB = 1024 ** 3
MAX_FILE_SIZE = 10 * GIB
DEFAULT_QUOTA = 100 * GIB
UPLOAD_TTL = 7 * 24 * 60 * 60
# Human single-shot uploads must stay small; anything larger uses a session.
INLINE_PUT_LIMIT = 32 * 1024 * 1024
CHUNK = 1024 * 1024
# One copy/move/delete of a folder runs in a single transaction; past this many
# files the caller must split the request so the database is never locked long.
BULK_LIMIT = 50000
LIST_FOLDER_LIMIT = 2000
FILE_SELECT = 'SELECT f.*,s.slug AS space FROM files f JOIN spaces s ON s.id=f.space_id '
UPLOAD_SELECT = 'SELECT u.*,s.slug AS space FROM uploads u JOIN spaces s ON s.id=u.space_id '
SCHEMA = '''
    CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
    INSERT OR IGNORE INTO schema_version VALUES(1);
    CREATE TABLE IF NOT EXISTS spaces(
        id TEXT PRIMARY KEY,slug TEXT UNIQUE NOT NULL,name TEXT NOT NULL,
        description TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,
        quota_bytes INTEGER NOT NULL DEFAULT 107374182400,
        created REAL NOT NULL,updated REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS files(
        id TEXT PRIMARY KEY,space_id TEXT NOT NULL REFERENCES spaces(id),
        path TEXT NOT NULL,name TEXT NOT NULL,mime TEXT NOT NULL,
        size INTEGER NOT NULL,sha256 TEXT NOT NULL,revision INTEGER NOT NULL,
        uploader TEXT NOT NULL,uploader_kind TEXT NOT NULL,
        created REAL NOT NULL,updated REAL NOT NULL,UNIQUE(space_id,path));
    CREATE TABLE IF NOT EXISTS uploads(
        id TEXT PRIMARY KEY,space_id TEXT NOT NULL REFERENCES spaces(id),
        path TEXT NOT NULL,mime TEXT NOT NULL,size INTEGER NOT NULL,
        sha256 TEXT,received INTEGER NOT NULL,state TEXT NOT NULL,
        uploader TEXT NOT NULL,uploader_kind TEXT NOT NULL,
        created REAL NOT NULL,updated REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS blobs(
        sha256 TEXT PRIMARY KEY,size INTEGER NOT NULL,created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS idempotency(
        uploader TEXT NOT NULL,space_id TEXT NOT NULL,operation TEXT NOT NULL,
        key TEXT NOT NULL,request_hash TEXT NOT NULL,response TEXT NOT NULL,
        created REAL NOT NULL,
        PRIMARY KEY(uploader,space_id,operation,key));
    CREATE TABLE IF NOT EXISTS grants(
        hash TEXT PRIMARY KEY,kind TEXT NOT NULL,definition TEXT NOT NULL,
        expires REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT,at REAL NOT NULL,action TEXT NOT NULL,
        actor TEXT NOT NULL,actor_kind TEXT NOT NULL,space_id TEXT,
        object_id TEXT NOT NULL,data TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS folders(
        space_id TEXT NOT NULL REFERENCES spaces(id),path TEXT NOT NULL,
        creator TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(space_id,path));
    CREATE INDEX IF NOT EXISTS files_space_path ON files(space_id,path);
    CREATE INDEX IF NOT EXISTS files_blob ON files(sha256);
    CREATE INDEX IF NOT EXISTS uploads_space_state ON uploads(space_id,state);
    CREATE INDEX IF NOT EXISTS audit_object ON audit(object_id,id);
'''


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class FileHubError(ValueError):
    def __init__(self, message, status=400, code=None, data=None):
        super().__init__(message)
        self.status = status
        self.code = code or {
            400: 'bad_request', 401: 'unauthorized', 403: 'forbidden',
            404: 'not_found', 409: 'conflict', 413: 'payload_too_large',
            416: 'range_not_satisfiable', 507: 'insufficient_storage',
            500: 'internal_error',
        }.get(status, 'file_hub_error')
        self.data = data if data is not None else {}


class UploadAppend:
    """One streaming append into an upload session's staging file.

    Bytes are written and fsynced before the metadata row is advanced, so a
    crashed request can only leave *extra* bytes behind; the next append
    truncates the staging file back to the recorded ``received`` offset.
    """

    def __init__(self, hub, upload_id, row, fd, received):
        self.hub, self.upload_id, self.row = hub, upload_id, row
        self.fd, self.received = fd, received
        self.finished = False
        self.hasher = None

    def track_digest(self):
        """Hash while streaming a whole file so the commit need not re-read it."""
        if self.received == 0:
            self.hasher = hashlib.sha256()

    def digest(self):
        return self.hasher.hexdigest() if self.hasher is not None else None

    def write(self, data):
        if self.hasher is not None:
            self.hasher.update(data)
        view = memoryview(data)
        while view:
            written = os.write(self.fd, view)
            if written <= 0:
                raise OSError('short write')
            view = view[written:]
        self.received += len(data)

    def finish(self):
        os.fsync(self.fd)
        os.close(self.fd)
        self.fd = -1
        self.finished = True
        with self.hub.connection(True) as c:
            now = time.time()
            c.execute('UPDATE uploads SET received=?,updated=? WHERE id=?',
                      (self.received, now, self.upload_id))
            self.hub._audit(c, 'upload.chunk', self.row['uploader'], self.row['uploader_kind'],
                            self.row['space_id'], self.upload_id, {
                                'path': self.row['path'], 'received': self.received,
                            })
            return self.hub._public_upload(self.hub._upload(c, self.upload_id))

    def abort(self, error=None):
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1
        if not self.finished and error is not None:
            # Restore the staging file to the durable metadata offset.
            try:
                fd = os.open(self.hub.uploads / (self.upload_id + '.part'),
                             os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0))
                try:
                    os.ftruncate(fd, self.row['received'])
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        if self.fd >= 0:
            self.abort(value)
        return False


class FileHub:
    def __init__(self, config, root=None):
        self.config = config
        selected = Path(root) if root is not None else Path(config.data) / 'file-hub'
        self.root = Path(os.path.abspath(selected.expanduser()))
        self.db = self.root / 'file-hub.sqlite'
        self.blobs = self.root / 'blobs'
        self.uploads = self.root / 'uploads'
        settings = getattr(config, 'file_hub', None) or {}
        self.upload_ttl = int(settings.get('upload_ttl_seconds', UPLOAD_TTL))
        for directory in (self.root, self.blobs, self.uploads):
            self._secure_directory(directory)
        try:
            conn = sqlite3.connect(self.db, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA busy_timeout=30000')
            mode = conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]
            if str(mode).lower() != 'wal':
                raise sqlite3.OperationalError('WAL unavailable')
            conn.executescript(SCHEMA)
            conn.close()
        except sqlite3.Error:
            try:
                conn.close()
            except (sqlite3.Error, UnboundLocalError):
                pass
            raise FileHubError('Unable to initialize file storage', 500, 'database_error') from None
        self._chmod_db_files()
        with self.connection(True) as c:
            columns = {row['name'] for row in c.execute('PRAGMA table_info(spaces)')}
            if 'namespace_id' not in columns:
                # Additive: NULL means "not yet assigned"; assign_namespaces maps
                # it to the default domain without moving any data.
                c.execute('ALTER TABLE spaces ADD COLUMN namespace_id TEXT')
            now = time.time()
            created = c.execute(
                "INSERT OR IGNORE INTO spaces(id,slug,name,description,enabled,quota_bytes,created,updated) "
                "VALUES(?,'default','Default','',1,?,?,?)",
                (uuid.uuid4().hex, DEFAULT_QUOTA, now, now)).rowcount
            if created:
                space = self._space(c, 'default')
                self._audit(c, 'space.create', 'system', 'system', space['id'], space['id'],
                            {'slug': 'default', 'quota_bytes': DEFAULT_QUOTA})
        self._cleanup_uploads()

    @contextmanager
    def connection(self, write=False):
        try:
            c = sqlite3.connect(self.db, timeout=30, isolation_level=None)
        except sqlite3.Error:
            raise FileHubError('Unable to open file storage', 500, 'database_error') from None
        try:
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA foreign_keys=ON')
            c.execute('PRAGMA busy_timeout=30000')
            self._chmod_db_files()
            if write:
                c.execute('BEGIN IMMEDIATE')
            yield c
            c.commit()
            self._chmod_db_files()
        except FileHubError:
            c.rollback()
            raise
        except sqlite3.IntegrityError:
            c.rollback()
            raise FileHubError('The requested resource already exists', 409, 'conflict') from None
        except sqlite3.Error:
            c.rollback()
            raise FileHubError('File storage database operation failed', 500, 'database_error') from None
        except BaseException:
            c.rollback()
            raise
        finally:
            try:
                c.close()
            except sqlite3.Error:
                pass

    def _secure_directory(self, path):
        try:
            try:
                info = path.lstat()
                if filemode.S_ISLNK(info.st_mode) or not filemode.S_ISDIR(info.st_mode):
                    raise OSError('unsafe directory')
            except FileNotFoundError:
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.chmod(0o700)
        except OSError:
            raise FileHubError('Unable to secure file storage directory', 500, 'storage_error') from None

    def _chmod_db_files(self):
        try:
            for suffix in ('', '-wal', '-shm', '-journal'):
                path = Path(str(self.db) + suffix)
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if filemode.S_ISLNK(info.st_mode) or not filemode.S_ISREG(info.st_mode):
                    raise OSError('unsafe database file')
                try:
                    path.chmod(0o600)
                except FileNotFoundError:
                    # SQLite removes the -wal/-shm/-journal sidecars when another
                    # connection closes; one that vanished needs no permissions.
                    if suffix:
                        continue
                    raise
        except OSError:
            raise FileHubError('Unable to secure file storage database', 500, 'storage_error') from None

    def _fsync_directory(self, path):
        flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
        try:
            fd = os.open(path, flags)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            if os.name != 'nt':
                raise FileHubError('Unable to synchronize file storage', 500, 'storage_error') from None

    def _remove_file(self, path, missing_ok=True, sync=False):
        try:
            path.unlink()
        except FileNotFoundError:
            if not missing_ok:
                raise FileHubError('Stored data is missing', 500, 'storage_error') from None
        except OSError:
            raise FileHubError('Unable to remove stored data', 500, 'storage_error') from None
        else:
            if sync:
                self._fsync_directory(path.parent)

    def _cleanup_uploads(self):
        cutoff = time.time() - self.upload_ttl
        with self.connection(True) as c:
            rows = c.execute("SELECT * FROM uploads WHERE state='active' AND updated<?", (cutoff,)).fetchall()
            now = time.time()
            for row in rows:
                c.execute("UPDATE uploads SET state='expired',updated=? WHERE id=?", (now, row['id']))
                self._audit(c, 'upload.expire', 'system', 'system', row['space_id'], row['id'],
                            {'path': row['path'], 'received': row['received']})
        for row in rows:
            self._remove_file(self.uploads / (row['id'] + '.part'))
        try:
            entries = list(self.uploads.iterdir())
        except OSError:
            raise FileHubError('Unable to inspect incomplete uploads', 500, 'storage_error') from None
        for path in entries:
            if not path.name.endswith('.part'):
                continue
            try:
                info = path.lstat()
                if info.st_mtime < cutoff and not filemode.S_ISDIR(info.st_mode):
                    path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                raise FileHubError('Unable to clean incomplete uploads', 500, 'storage_error') from None
        self._fsync_directory(self.uploads)

    @staticmethod
    def _path(value):
        if not isinstance(value, str) or not value or len(value) > 512:
            raise FileHubError('Invalid file path', 400, 'invalid_path')
        if value.startswith('/') or '\\' in value or re.match(r'^[A-Za-z]:($|/)', value):
            raise FileHubError('File path must be relative and use forward slashes', 400, 'invalid_path')
        if any(unicodedata.category(ch) in {'Cc', 'Cs'} for ch in value):
            raise FileHubError('File path contains control characters', 400, 'invalid_path')
        segments = value.split('/')
        if any(not segment or segment in {'.', '..'} or len(segment) > 128 for segment in segments):
            raise FileHubError('File path contains an invalid segment', 400, 'invalid_path')
        return value

    @staticmethod
    def _slug(value):
        if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', value):
            raise FileHubError('Invalid space slug', 400, 'invalid_slug')
        return value

    @staticmethod
    def _mime(value):
        if value is None:
            return 'application/octet-stream'
        if not isinstance(value, str) or not 1 <= len(value) <= 255 or any(
                unicodedata.category(ch) in {'Cc', 'Cs'} for ch in value):
            raise FileHubError('Invalid MIME type', 400, 'invalid_mime')
        return value

    @staticmethod
    def _sha(value, label='sha256'):
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r'[a-fA-F0-9]{64}', value):
            raise FileHubError('Invalid SHA-256 digest', 400, 'invalid_sha256')
        return value.lower()

    @staticmethod
    def _key(value):
        if value is None:
            return None
        if not isinstance(value, str) or not 1 <= len(value) <= 200 or any(
                unicodedata.category(ch) in {'Cc', 'Cs'} for ch in value):
            raise FileHubError('Invalid idempotency key', 400, 'invalid_idempotency_key')
        return value

    @staticmethod
    def _identity(actor, actor_kind):
        if not isinstance(actor, str) or not 1 <= len(actor) <= 200 or not isinstance(actor_kind, str) \
                or not 1 <= len(actor_kind) <= 32 or any(
                    unicodedata.category(ch) in {'Cc', 'Cs'} for ch in actor + actor_kind):
            raise FileHubError('Invalid actor identity', 400, 'invalid_actor')
        return actor, actor_kind

    @staticmethod
    def _integer(value, label, minimum=0, maximum=None):
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum \
                or (maximum is not None and value > maximum):
            raise FileHubError('Invalid ' + label, 400, 'invalid_' + label.replace(' ', '_'))
        return value

    @staticmethod
    def _bytes(value):
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise FileHubError('File content must be bytes', 400, 'invalid_content')
        return bytes(value)

    def _space(self, c, value, active=False):
        if not isinstance(value, str) or not value:
            raise FileHubError('Space is required', 400, 'invalid_space')
        # A space is addressed by id, slug or the domain namespace that owns it
        # (one space per domain); an exact id/slug match wins.
        row = c.execute('SELECT * FROM spaces WHERE id=? OR slug=? OR namespace_id=? '
                        'ORDER BY (id=?) DESC,(slug=?) DESC,created LIMIT 1',
                        (value, value, value, value, value)).fetchone()
        if not row or (active and not row['enabled']):
            raise FileHubError('Space does not exist or is disabled', 404, 'space_not_found')
        return row

    def _file(self, c, file_id):
        row = c.execute(FILE_SELECT + 'WHERE f.id=?', (file_id,)).fetchone()
        if not row:
            raise FileHubError('File does not exist', 404, 'file_not_found')
        return row

    def _upload(self, c, upload_id, uploader=None):
        if not isinstance(upload_id, str) or not upload_id:
            raise FileHubError('Upload does not exist', 404, 'upload_not_found')
        row = c.execute(UPLOAD_SELECT + 'WHERE u.id=?', (upload_id,)).fetchone()
        if not row or (uploader is not None and row['uploader'] != uploader):
            raise FileHubError('Upload does not exist', 404, 'upload_not_found')
        return row

    @staticmethod
    def _public_upload(row):
        keys = ('id', 'space_id', 'space', 'path', 'mime', 'size', 'sha256', 'received',
                'state', 'uploader', 'uploader_kind', 'created', 'updated')
        return {key: row[key] for key in keys}

    def _audit(self, c, action, actor, actor_kind, space_id, object_id, data):
        c.execute(
            'INSERT INTO audit(at,action,actor,actor_kind,space_id,object_id,data) VALUES(?,?,?,?,?,?,?)',
            (time.time(), action, actor, actor_kind, space_id, object_id, encoded(data)))

    def _idempotent(self, c, uploader, space_id, operation, key, request_hash):
        if key is None:
            return None
        row = c.execute(
            'SELECT request_hash,response FROM idempotency WHERE uploader=? AND space_id=? AND operation=? AND key=?',
            (uploader, space_id, operation, key)).fetchone()
        if not row:
            return None
        if row['request_hash'] != request_hash:
            raise FileHubError('Idempotency key was used for a different request', 409, 'idempotency_conflict')
        try:
            return json.loads(row['response'])
        except (TypeError, ValueError):
            raise FileHubError('Stored idempotency response is invalid', 500, 'database_error') from None

    def _record_idempotent(self, c, uploader, space_id, operation, key, request_hash, response):
        if key is not None:
            c.execute(
                'INSERT INTO idempotency(uploader,space_id,operation,key,request_hash,response,created) VALUES(?,?,?,?,?,?,?)',
                (uploader, space_id, operation, key, request_hash, encoded(response), time.time()))

    def _usage(self, c, space_id, exclude_upload=None):
        used = c.execute('SELECT COALESCE(sum(size),0) FROM files WHERE space_id=?', (space_id,)).fetchone()[0]
        sql = "SELECT COALESCE(sum(CASE WHEN size>=0 THEN size ELSE received END),0) FROM uploads WHERE space_id=? AND state='active'"
        args = [space_id]
        if exclude_upload is not None:
            sql += ' AND id<>?'
            args.append(exclude_upload)
        reserved = c.execute(sql, args).fetchone()[0]
        return used, reserved

    def _check_quota(self, c, space_id, path, incoming, exclude_upload=None):
        space = self._space(c, space_id)
        if space['quota_bytes'] == 0:
            return
        used, reserved = self._usage(c, space_id, exclude_upload)
        previous = c.execute('SELECT size FROM files WHERE space_id=? AND path=?', (space_id, path)).fetchone()
        previous_size = previous[0] if previous else 0
        projected = used + reserved + incoming - previous_size
        if projected > space['quota_bytes']:
            raise FileHubError('Space quota would be exceeded', 413, 'quota_exceeded', {
                'quota_bytes': space['quota_bytes'], 'used_bytes': used,
                'reserved_bytes': reserved, 'requested_bytes': incoming,
            })

    def _check_disk(self, incoming):
        try:
            free = shutil.disk_usage(str(self.root)).free
        except OSError:
            raise FileHubError('Unable to inspect storage capacity', 500, 'storage_error') from None
        if incoming > free:
            raise FileHubError('Not enough free storage for this upload', 507, 'insufficient_storage', {
                'free_bytes': free, 'requested_bytes': incoming,
            })

    def _blob_path(self, sha256):
        return self.blobs / sha256[:2] / sha256

    def _regular_file(self, path, code, status=500):
        try:
            info = path.lstat()
        except FileNotFoundError:
            raise FileHubError('Stored data is missing or corrupt', status, code) from None
        except OSError:
            raise FileHubError('Unable to inspect stored data', 500, 'storage_error') from None
        if filemode.S_ISLNK(info.st_mode) or not filemode.S_ISREG(info.st_mode):
            raise FileHubError('Stored data is missing or corrupt', status, code)
        return info

    def _open_regular(self, path, flags, code, status=500):
        info = self._regular_file(path, code, status)
        try:
            fd = os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0))
            opened = os.fstat(fd)
        except OSError:
            raise FileHubError('Stored data is missing or corrupt', status, code) from None
        if not filemode.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            os.close(fd)
            raise FileHubError('Stored data is missing or corrupt', status, code)
        return fd, opened

    def _blob_matches(self, path, sha256, size):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            raise FileHubError('Unable to inspect stored data', 500, 'storage_error') from None
        if filemode.S_ISLNK(info.st_mode) or not filemode.S_ISREG(info.st_mode):
            raise FileHubError('Stored data is missing or corrupt', 500, 'blob_corrupt')
        if info.st_size != size:
            return False
        fd, opened = self._open_regular(path, os.O_RDONLY, 'blob_corrupt')
        try:
            if opened.st_size != size:
                return False
            value = hashlib.sha256()
            while True:
                chunk = os.read(fd, CHUNK)
                if not chunk:
                    break
                value.update(chunk)
            return value.hexdigest() == sha256
        except OSError:
            raise FileHubError('Unable to verify stored data', 500, 'storage_error') from None
        finally:
            os.close(fd)

    def _install_bytes(self, data, sha256):
        target = self._blob_path(sha256)
        self._secure_directory(target.parent)
        if self._blob_matches(target, sha256, len(data)):
            try:
                target.chmod(0o600)
            except OSError:
                raise FileHubError('Unable to secure stored data', 500, 'storage_error') from None
            return target
        temp = target.parent / ('.' + sha256 + '.' + uuid.uuid4().hex + '.tmp')
        fd = None
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError('short write')
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(temp, target)
            self._fsync_directory(target.parent)
            return target
        except OSError:
            raise FileHubError('Unable to store file content', 500, 'storage_error') from None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _install_part(self, upload_id, expected_size, expected_sha=None, streamed_sha=None):
        """Verify the staging file, then promote it into the blob store.

        The data plane already fsynced the staging bytes, so the commit reads
        them once (size and SHA-256) and atomically renames the file instead of
        copying it; a 10 GiB upload therefore needs no second temporary copy.
        """
        source = self.uploads / (upload_id + '.part')
        source_fd, opened = self._open_regular(source, os.O_RDONLY, 'upload_corrupt', 409)
        value = hashlib.sha256()
        count = 0
        try:
            if streamed_sha is not None:
                # This process hashed every byte as it wrote and fsynced them.
                count = opened.st_size
            else:
                while True:
                    chunk = os.read(source_fd, CHUNK)
                    if not chunk:
                        break
                    value.update(chunk)
                    count += len(chunk)
        except OSError:
            raise FileHubError('Unable to read uploaded content', 500, 'storage_error') from None
        finally:
            os.close(source_fd)
        if count != expected_size or opened.st_size != expected_size:
            raise FileHubError('Upload data size does not match its record', 409, 'upload_corrupt')
        actual = streamed_sha if streamed_sha is not None else value.hexdigest()
        if expected_sha is not None and actual != expected_sha:
            raise FileHubError('Upload SHA-256 does not match', 409, 'checksum_mismatch')
        target = self._blob_path(actual)
        self._secure_directory(target.parent)
        if self._blob_matches(target, actual, expected_size):
            try:
                target.chmod(0o600)
            except OSError:
                pass
            self._remove_file(source)
            return actual, target
        try:
            os.replace(source, target)
            self._fsync_directory(target.parent)
        except OSError:
            raise FileHubError('Unable to install uploaded content', 500, 'storage_error') from None
        return actual, target

    def _check_blob(self, metadata, verify_sha256=False):
        path = self._blob_path(metadata['sha256'])
        fd, opened = self._open_regular(path, os.O_RDONLY, 'blob_corrupt')
        try:
            if opened.st_size != metadata['size']:
                raise FileHubError('Stored blob size does not match metadata', 500, 'blob_corrupt')
            if verify_sha256:
                value = hashlib.sha256()
                while True:
                    chunk = os.read(fd, CHUNK)
                    if not chunk:
                        break
                    value.update(chunk)
                if value.hexdigest() != metadata['sha256']:
                    raise FileHubError('Stored blob SHA-256 does not match metadata', 500, 'blob_corrupt')
                os.lseek(fd, 0, os.SEEK_SET)
            return path, fd
        except OSError:
            os.close(fd)
            raise FileHubError('Unable to read stored data', 500, 'storage_error') from None
        except BaseException:
            os.close(fd)
            raise

    def _gc(self, candidates):
        """Remove blobs no file references any more, in batches of one transaction."""
        pending = sorted({value for value in candidates if value})
        for start in range(0, len(pending), 500):
            batch = pending[start:start + 500]
            try:
                with self.connection(True) as c:
                    marks = ','.join('?' * len(batch))
                    referenced = {row[0] for row in c.execute(
                        f'SELECT DISTINCT sha256 FROM files WHERE sha256 IN ({marks})', batch)}
                    orphans = [sha for sha in batch if sha not in referenced]
                    removed = []
                    for sha256 in orphans:
                        try:
                            self._blob_path(sha256).unlink()
                        except FileNotFoundError:
                            pass
                        except OSError:
                            continue
                        removed.append(sha256)
                    for sha256 in removed:
                        c.execute('DELETE FROM blobs WHERE sha256=?', (sha256,))
                for parent in {self._blob_path(sha).parent for sha in removed}:
                    try:
                        self._fsync_directory(parent)
                    except FileHubError:
                        pass
            except FileHubError:
                continue

    def _audit_download(self, metadata, actor, actor_kind, offset=None, count=None):
        actor, actor_kind = self._identity(actor, actor_kind)
        data = {'path': metadata['path'], 'size': metadata['size'], 'sha256': metadata['sha256']}
        if offset is not None:
            data.update(offset=offset, count=count)
        with self.connection(True) as c:
            self._audit(c, 'file.download', actor, actor_kind, metadata['space_id'], metadata['id'], data)

    def spaces(self):
        with self.connection() as c:
            rows = c.execute('''
                SELECT s.*,
                    (SELECT COALESCE(sum(f.size),0) FROM files f WHERE f.space_id=s.id) AS used_bytes,
                    (SELECT COALESCE(sum(CASE WHEN u.size>=0 THEN u.size ELSE u.received END),0)
                     FROM uploads u WHERE u.space_id=s.id AND u.state='active') AS reserved_bytes,
                    (SELECT count(*) FROM files f WHERE f.space_id=s.id) AS file_count
                FROM spaces s ORDER BY s.slug
            ''').fetchall()
            return [dict(row) for row in rows]

    # -- namespaces (docs/McpNamespaceDesign.md §5.1) -------------------------
    def assign_namespaces(self, default_namespace):
        """Tag spaces that predate namespaces with the default domain (audited)."""
        if not default_namespace:
            return 0
        with self.connection(True) as c:
            rows = c.execute('SELECT id,slug FROM spaces WHERE namespace_id IS NULL').fetchall()
            for row in rows:
                c.execute('UPDATE spaces SET namespace_id=? WHERE id=?', (default_namespace, row['id']))
                self._audit(c, 'space.namespace', 'system', 'system', row['id'], row['id'],
                            {'namespace_id': default_namespace, 'reason': 'legacy-default-domain'})
        return len(rows)

    def ensure_namespace_spaces(self, registry):
        """Give every active domain namespace one space (slug = domain code)."""
        created = []
        with self.connection(True) as c:
            owned = {row[0] for row in c.execute('SELECT DISTINCT namespace_id FROM spaces')}
            for item in registry.get('namespaces', []):
                if item.get('domain_id') is None or item['id'] in owned or item.get('state') != 'active':
                    continue
                slug = re.sub(r'[^a-z0-9_-]', '-', str(item['code']).lower())[:48].strip('-') or 'space'
                if not re.match(r'[a-z0-9]', slug):
                    slug = 'ns-' + slug
                if c.execute('SELECT 1 FROM spaces WHERE slug=?', (slug,)).fetchone():
                    slug = f"{slug}-{item['id'][:8]}"
                now = time.time()
                object_id = uuid.uuid4().hex
                c.execute('INSERT INTO spaces(id,slug,name,description,enabled,quota_bytes,created,updated,'
                          'namespace_id) VALUES(?,?,?,?,?,?,?,?,?)',
                          (object_id, slug, str(item.get('name') or slug)[:100], '', 1, DEFAULT_QUOTA,
                           now, now, item['id']))
                self._audit(c, 'space.create', 'system', 'system', object_id, object_id,
                            {'slug': slug, 'namespace_id': item['id'], 'reason': 'namespace'})
                created.append(slug)
        return created

    def namespace_of(self, *, space=None, file_id=None, upload_id=None):
        """Namespace that owns a space, file or upload (None for an unknown object)."""
        with self.connection() as c:
            if space is not None:
                row = c.execute('SELECT namespace_id FROM spaces WHERE id=? OR slug=? OR namespace_id=? '
                                'ORDER BY (id=?) DESC,(slug=?) DESC LIMIT 1', (space,) * 5).fetchone()
            elif file_id is not None:
                row = c.execute('SELECT s.namespace_id FROM files f JOIN spaces s ON s.id=f.space_id '
                                'WHERE f.id=?', (file_id,)).fetchone()
            else:
                row = c.execute('SELECT s.namespace_id FROM uploads u JOIN spaces s ON s.id=u.space_id '
                                'WHERE u.id=?', (upload_id,)).fetchone()
        return row[0] if row else None

    def audit_event(self, action, actor, actor_kind, space_id, object_id, data):
        with self.connection(True) as c:
            self._audit(c, action, actor, actor_kind, space_id, object_id, data)

    def save_space(self, value, space_id=None, actor='local-admin', actor_kind='human', namespace_id=None):
        actor, actor_kind = self._identity(actor, actor_kind)
        if not isinstance(value, dict) or set(value) - {'slug', 'name', 'description', 'enabled', 'quota_bytes'}:
            raise FileHubError('Invalid space fields', 400, 'invalid_space_fields')
        with self.connection(True) as c:
            old = self._space(c, space_id) if space_id is not None else None
            slug = self._slug(value.get('slug', old['slug'] if old else ''))
            name = value.get('name', old['name'] if old else slug)
            description = value.get('description', old['description'] if old else '')
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100 \
                    or not isinstance(description, str) or len(description) > 1000:
                raise FileHubError('Invalid space name or description', 400, 'invalid_space_fields')
            enabled = int(bool(value.get('enabled', old['enabled'] if old else True)))
            quota = value.get('quota_bytes', old['quota_bytes'] if old else DEFAULT_QUOTA)
            self._integer(quota, 'quota_bytes', 0, 2**63 - 1)
            used, reserved = self._usage(c, old['id']) if old else (0, 0)
            if quota and used + reserved > quota:
                raise FileHubError('Quota is below current usage and reservations', 409, 'quota_exceeded')
            now = time.time()
            if old:
                object_id = old['id']
                action = 'space.quota' if quota != old['quota_bytes'] else 'space.update'
                try:
                    c.execute(
                        'UPDATE spaces SET slug=?,name=?,description=?,enabled=?,quota_bytes=?,updated=? WHERE id=?',
                        (slug, name.strip(), description, enabled, quota, now, object_id))
                except sqlite3.IntegrityError:
                    raise FileHubError('Space slug already exists', 409, 'space_conflict') from None
            else:
                object_id = uuid.uuid4().hex
                action = 'space.create'
                try:
                    c.execute(
                        'INSERT INTO spaces(id,slug,name,description,enabled,quota_bytes,created,updated,namespace_id)'
                        ' VALUES(?,?,?,?,?,?,?,?,?)',
                        (object_id, slug, name.strip(), description, enabled, quota, now, now, namespace_id))
                except sqlite3.IntegrityError:
                    raise FileHubError('Space slug already exists', 409, 'space_conflict') from None
            self._audit(c, action, actor, actor_kind, object_id, object_id, {
                'slug': slug, 'name': name.strip(), 'description': description,
                'enabled': enabled, 'quota_bytes': quota,
                **({'namespace_id': namespace_id} if not old and namespace_id else {}),
            })
        return next(item for item in self.spaces() if item['id'] == object_id)

    def list_files(self, space, query='', prefix='', offset=0, limit=50):
        self._integer(offset, 'offset', 0)
        self._integer(limit, 'limit', 1)
        limit = min(limit, 200)
        if not isinstance(query, str) or not isinstance(prefix, str) or len(query) > 200 or len(prefix) > 512:
            raise FileHubError('Invalid file list filter', 400, 'invalid_filter')
        query, prefix = query.strip(), prefix

        def escaped(value):
            return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')

        with self.connection() as c:
            ns = self._space(c, space)
            where, args = ['f.space_id=?'], [ns['id']]
            if query:
                where.append("(f.path LIKE ? ESCAPE '\\' OR f.name LIKE ? ESCAPE '\\')")
                args.extend(['%' + escaped(query) + '%'] * 2)
            if prefix:
                where.append("f.path LIKE ? ESCAPE '\\'")
                args.append(escaped(prefix) + '%')
            condition = ' AND '.join(where)
            total = c.execute('SELECT count(*) FROM files f WHERE ' + condition, args).fetchone()[0]
            rows = c.execute(
                FILE_SELECT + 'WHERE ' + condition + ' ORDER BY f.path,f.id LIMIT ? OFFSET ?',
                (*args, limit + 1, offset)).fetchall()
            return {'items': [dict(row) for row in rows[:limit]],
                    'next_offset': offset + limit if len(rows) > limit else None, 'total': total}

    # -- folders ------------------------------------------------------------
    # Folders are path prefixes. A ``folders`` row only keeps an empty folder
    # visible; a folder that holds files exists without one. Every bulk change
    # is one transaction over an index range, so moving or copying a folder
    # costs metadata writes only: content is never copied (blobs are shared
    # and immutable, so a later write to either side installs a new blob).
    @classmethod
    def _folder(cls, value):
        """Normalize a folder path: '' is the root, others end with '/'."""
        if value is None:
            return ''
        if not isinstance(value, str):
            raise FileHubError('Invalid folder path', 400, 'invalid_path')
        value = value.strip('/')
        return cls._path(value) + '/' if value else ''

    @staticmethod
    def _bounds(prefix):
        """Index range covering every path under ``prefix`` ('/' + 1 == '0')."""
        return prefix, prefix[:-1] + '0'

    def _under(self, column, prefix):
        if not prefix:
            return '1=1', []
        low, high = self._bounds(prefix)
        return f'{column}>=? AND {column}<?', [low, high]

    def _folder_exists(self, c, space_id, prefix):
        if not prefix:
            return True
        low, high = self._bounds(prefix)
        return bool(c.execute('SELECT 1 FROM files WHERE space_id=? AND path>=? AND path<? LIMIT 1',
                              (space_id, low, high)).fetchone()
                    or c.execute('SELECT 1 FROM folders WHERE space_id=? AND (path=? OR (path>=? AND path<?)) LIMIT 1',
                                 (space_id, prefix[:-1], low, high)).fetchone())

    def list_folder(self, space, folder='', offset=0, limit=50, query=''):
        """Direct child folders plus one page of the files directly in ``folder``.

        With ``query`` the files are searched recursively below ``folder`` and
        no child folders are returned.
        """
        self._integer(offset, 'offset', 0)
        self._integer(limit, 'limit', 1)
        limit = min(limit, 200)
        prefix = self._folder(folder)
        if not isinstance(query, str) or len(query) > 200:
            raise FileHubError('Invalid file list filter', 400, 'invalid_filter')
        query = query.strip()
        size = len(prefix)
        with self.connection() as c:
            ns = self._space(c, space)
            if prefix and not self._folder_exists(c, ns['id'], prefix):
                raise FileHubError('Folder does not exist', 404, 'folder_not_found')
            within, args = self._under('f.path', prefix)
            where, values = [f'f.space_id=?', within], [ns['id'], *args]
            folders = []
            if query:
                escaped = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                where.append("(f.path LIKE ? ESCAPE '\\' OR f.name LIKE ? ESCAPE '\\')")
                values.extend(['%' + escaped + '%'] * 2)
            else:
                where.append('instr(substr(f.path,?),\'/\')=0')
                values.append(size + 1)
                low_high = self._under('path', prefix)
                rows = c.execute(f'''
                    SELECT name FROM (
                        SELECT substr(path,?,instr(substr(path,?),'/')-1) AS name FROM files
                        WHERE space_id=? AND {low_high[0]} AND instr(substr(path,?),'/')>0
                        UNION
                        SELECT CASE WHEN instr(substr(path,?),'/')>0
                                    THEN substr(path,?,instr(substr(path,?),'/')-1)
                                    ELSE substr(path,?) END AS name FROM folders
                        WHERE space_id=? AND {low_high[0]})
                    ORDER BY name LIMIT ?''',
                    (size + 1, size + 1, ns['id'], *low_high[1], size + 1,
                     size + 1, size + 1, size + 1, size + 1, ns['id'], *low_high[1],
                     LIST_FOLDER_LIMIT + 1)).fetchall()
                folders = [{'name': row[0], 'path': prefix + row[0]} for row in rows[:LIST_FOLDER_LIMIT] if row[0]]
            condition = ' AND '.join(where)
            total = c.execute('SELECT count(*) FROM files f WHERE ' + condition, values).fetchone()[0]
            files = c.execute(FILE_SELECT + 'WHERE ' + condition + ' ORDER BY f.path,f.id LIMIT ? OFFSET ?',
                              (*values, limit + 1, offset)).fetchall()
            return {'space': ns['slug'], 'space_id': ns['id'], 'namespace_id': ns['namespace_id'],
                    'folder': prefix, 'folders': folders,
                    'folders_truncated': not query and len(rows) > LIST_FOLDER_LIMIT,
                    'items': [dict(row) for row in files[:limit]],
                    'next_offset': offset + limit if len(files) > limit else None, 'total': total}

    def make_folder(self, space, path, actor='local-admin', actor_kind='human'):
        actor, actor_kind = self._identity(actor, actor_kind)
        prefix = self._folder(path)
        if not prefix:
            raise FileHubError('The root folder always exists', 400, 'invalid_path')
        with self.connection(True) as c:
            ns = self._space(c, space, True)
            if c.execute('SELECT 1 FROM files WHERE space_id=? AND path=?', (ns['id'], prefix[:-1])).fetchone():
                raise FileHubError('A file already uses this path', 409, 'file_conflict')
            created = c.execute('INSERT OR IGNORE INTO folders(space_id,path,creator,created) VALUES(?,?,?,?)',
                                (ns['id'], prefix[:-1], actor, time.time())).rowcount
            if created:
                self._audit(c, 'folder.create', actor, actor_kind, ns['id'], prefix[:-1], {'path': prefix[:-1]})
        return {'space': ns['slug'], 'namespace_id': ns['namespace_id'], 'path': prefix[:-1], 'created': bool(created)}

    def _bulk_count(self, c, space_id, prefix):
        within, args = self._under('path', prefix)
        count = c.execute(f'SELECT count(*) FROM files WHERE space_id=? AND {within}', (space_id, *args)).fetchone()[0]
        if count > BULK_LIMIT:
            raise FileHubError(f'Folder holds more than {BULK_LIMIT} files; split the request', 413,
                               'too_many_files', {'file_count': count, 'limit': BULK_LIMIT})
        return count

    def move_folder(self, space, source, target, actor='local-admin', actor_kind='human'):
        """Rename/move a folder inside one space (metadata only)."""
        actor, actor_kind = self._identity(actor, actor_kind)
        src, dst = self._folder(source), self._folder(target)
        if not src or not dst:
            raise FileHubError('The root folder cannot be moved', 400, 'invalid_path')
        if dst.startswith(src):
            raise FileHubError('A folder cannot move into itself', 400, 'invalid_path')
        with self.connection(True) as c:
            ns = self._space(c, space, True)
            if not self._folder_exists(c, ns['id'], src):
                raise FileHubError('Folder does not exist', 404, 'folder_not_found')
            count = self._bulk_count(c, ns['id'], src)
            low, high = self._bounds(src)
            longest = c.execute('SELECT COALESCE(max(length(path)),0) FROM files WHERE space_id=? AND path>=? AND path<?',
                                (ns['id'], low, high)).fetchone()[0]
            if longest - len(src) + len(dst) > 512:
                raise FileHubError('A moved path would exceed 512 characters', 400, 'invalid_path')
            if c.execute('SELECT 1 FROM files WHERE space_id=? AND path=?', (ns['id'], dst[:-1])).fetchone():
                raise FileHubError('A file already uses the target path', 409, 'file_conflict')
            # A target row that is itself moving (moving a folder up into its
            # parent) is not a conflict.
            clash = c.execute('''SELECT count(*) FROM files a JOIN files b ON b.space_id=a.space_id
                                 AND b.path=?||substr(a.path,?) WHERE a.space_id=? AND a.path>=? AND a.path<?
                                 AND NOT (b.path>=? AND b.path<?)''',
                              (dst, len(src) + 1, ns['id'], low, high, low, high)).fetchone()[0]
            if clash:
                raise FileHubError('Target folder already holds files with the same paths', 409, 'file_conflict',
                                   {'conflicts': clash})
            # Two phases so a row never collides with a sibling that has not moved yet.
            stage = '\x01' + uuid.uuid4().hex + '/'
            now = time.time()
            for table, extra in (('files', ',updated=?'), ('uploads', ',updated=?')):
                c.execute(f"UPDATE {table} SET path=?||substr(path,?){extra} WHERE space_id=? AND path>=? AND path<?"
                          + (" AND state='active'" if table == 'uploads' else ''),
                          (stage, len(src) + 1, now, ns['id'], low, high))
                c.execute(f"UPDATE {table} SET path=?||substr(path,?) WHERE space_id=? AND substr(path,1,?)=?",
                          (dst, len(stage) + 1, ns['id'], len(stage), stage))
            kept = c.execute('SELECT path,creator,created FROM folders WHERE space_id=? AND (path=? OR (path>=? AND path<?))',
                             (ns['id'], src[:-1], low, high)).fetchall()
            c.execute('DELETE FROM folders WHERE space_id=? AND (path=? OR (path>=? AND path<?))',
                      (ns['id'], src[:-1], low, high))
            for row in kept:
                c.execute('INSERT OR IGNORE INTO folders(space_id,path,creator,created) VALUES(?,?,?,?)',
                          (ns['id'], dst[:-1] + row['path'][len(src) - 1:], row['creator'], row['created']))
            c.execute('INSERT OR IGNORE INTO folders(space_id,path,creator,created) VALUES(?,?,?,?)',
                      (ns['id'], dst[:-1], actor, now))
            self._audit(c, 'folder.move', actor, actor_kind, ns['id'], dst[:-1],
                        {'from': src[:-1], 'to': dst[:-1], 'files': count})
        return {'space': ns['slug'], 'namespace_id': ns['namespace_id'], 'from': src[:-1], 'to': dst[:-1],
                'files': count}

    def delete_folder(self, space, path, actor='local-admin', actor_kind='human'):
        """Delete a folder and everything below it."""
        actor, actor_kind = self._identity(actor, actor_kind)
        prefix = self._folder(path)
        if not prefix:
            raise FileHubError('The root folder cannot be deleted', 400, 'invalid_path')
        low, high = self._bounds(prefix)
        with self.connection(True) as c:
            ns = self._space(c, space, True)
            if not self._folder_exists(c, ns['id'], prefix):
                raise FileHubError('Folder does not exist', 404, 'folder_not_found')
            count = self._bulk_count(c, ns['id'], prefix)
            shas = [row[0] for row in c.execute(
                'SELECT DISTINCT sha256 FROM files WHERE space_id=? AND path>=? AND path<?', (ns['id'], low, high))]
            size = c.execute('SELECT COALESCE(sum(size),0) FROM files WHERE space_id=? AND path>=? AND path<?',
                             (ns['id'], low, high)).fetchone()[0]
            uploads = [row[0] for row in c.execute(
                "SELECT id FROM uploads WHERE space_id=? AND state='active' AND path>=? AND path<?",
                (ns['id'], low, high))]
            now = time.time()
            c.execute('DELETE FROM files WHERE space_id=? AND path>=? AND path<?', (ns['id'], low, high))
            c.execute('DELETE FROM folders WHERE space_id=? AND (path=? OR (path>=? AND path<?))',
                      (ns['id'], prefix[:-1], low, high))
            for upload_id in uploads:
                c.execute("UPDATE uploads SET state='aborted',updated=? WHERE id=?", (now, upload_id))
            self._audit(c, 'folder.delete', actor, actor_kind, ns['id'], prefix[:-1],
                        {'path': prefix[:-1], 'files': count, 'bytes': size, 'aborted_uploads': len(uploads)})
        for upload_id in uploads:
            self._remove_file(self.uploads / (upload_id + '.part'))
        self._gc(shas)
        return {'space': ns['slug'], 'namespace_id': ns['namespace_id'], 'path': prefix[:-1],
                'files': count, 'bytes': size}

    def copy(self, target_space, target_path, *, file_id=None, source_space=None, source_folder=None,
             overwrite=False, actor='local-admin', actor_kind='human'):
        """Copy a file or a folder, possibly into another space (domain).

        Copies share the stored blob, so no bytes move: the copy is a new file
        record with its own path and revision history. A later write to either
        side installs a new blob and leaves the other untouched (copy on
        write). The copy counts against the target space's quota.
        """
        actor, actor_kind = self._identity(actor, actor_kind)
        old_shas = []
        with self.connection(True) as c:
            target = self._space(c, target_space, True)
            if file_id is not None:
                if source_folder is not None:
                    raise FileHubError('Copy either a file or a folder', 400, 'invalid_file_selector')
                source = dict(self._file(c, file_id))
                source_ns = self._space(c, source['space_id'])
                destination = target_path if isinstance(target_path, str) else ''
                if not destination or destination.endswith('/'):
                    destination = self._folder(destination) + source['name']
                destination = self._path(destination)
                plan = [(source, destination)]
                folder_rows = []
                label = {'file_id': file_id, 'from': source['path'], 'to': destination}
            else:
                src = self._folder(source_folder)
                dst = self._folder(target_path)
                source_ns = self._space(c, source_space if source_space is not None else target_space)
                if source_ns['id'] == target['id'] and src and dst.startswith(src):
                    raise FileHubError('A folder cannot be copied into itself', 400, 'invalid_path')
                if src and not self._folder_exists(c, source_ns['id'], src):
                    raise FileHubError('Folder does not exist', 404, 'folder_not_found')
                self._bulk_count(c, source_ns['id'], src)
                within, args = self._under('path', src)
                rows = [dict(row) for row in c.execute(
                    f'SELECT * FROM files WHERE space_id=? AND {within} ORDER BY path', (source_ns['id'], *args))]
                plan = [(row, dst + row['path'][len(src):]) for row in rows]
                if any(len(path) > 512 for _, path in plan):
                    raise FileHubError('A copied path would exceed 512 characters', 400, 'invalid_path')
                folder_rows = [dst + row[0][len(src):] for row in c.execute(
                    f'SELECT path || \'/\' FROM folders WHERE space_id=? AND {within}', (source_ns['id'], *args))]
                if dst:
                    folder_rows.append(dst)
                label = {'from': src[:-1], 'to': dst[:-1]}
            existing = {}
            paths = [path for _, path in plan]
            for start in range(0, len(paths), 500):
                batch = paths[start:start + 500]
                marks = ','.join('?' * len(batch))
                for row in c.execute(f'SELECT * FROM files WHERE space_id=? AND path IN ({marks})',
                                     (target['id'], *batch)):
                    existing[row['path']] = dict(row)
            if existing and not overwrite:
                raise FileHubError('Target already holds files with the same paths', 409, 'file_conflict',
                                   {'conflicts': len(existing), 'sample': sorted(existing)[:5]})
            incoming = sum(row['size'] for row, _ in plan)
            replaced = sum(item['size'] for item in existing.values())
            if target['quota_bytes']:
                used, reserved = self._usage(c, target['id'])
                if used + reserved + incoming - replaced > target['quota_bytes']:
                    raise FileHubError('Space quota would be exceeded', 413, 'quota_exceeded', {
                        'quota_bytes': target['quota_bytes'], 'used_bytes': used,
                        'reserved_bytes': reserved, 'requested_bytes': incoming - replaced})
            now = time.time()
            results = []
            for row, path in plan:
                current = existing.get(path)
                if current:
                    if current['id'] == row['id']:
                        continue
                    if current['sha256'] != row['sha256']:
                        old_shas.append(current['sha256'])
                    c.execute('''UPDATE files SET mime=?,size=?,sha256=?,revision=revision+1,uploader=?,
                                 uploader_kind=?,updated=? WHERE id=?''',
                              (row['mime'], row['size'], row['sha256'], actor, actor_kind, now, current['id']))
                    results.append(current['id'])
                else:
                    new_id = uuid.uuid4().hex
                    c.execute('''INSERT INTO files(id,space_id,path,name,mime,size,sha256,revision,
                                 uploader,uploader_kind,created,updated) VALUES(?,?,?,?,?,?,?,1,?,?,?,?)''',
                              (new_id, target['id'], path, path.rsplit('/', 1)[-1], row['mime'], row['size'],
                               row['sha256'], actor, actor_kind, now, now))
                    results.append(new_id)
            for folder in folder_rows:
                c.execute('INSERT OR IGNORE INTO folders(space_id,path,creator,created) VALUES(?,?,?,?)',
                          (target['id'], folder[:-1], actor, now))
            self._audit(c, 'file.copy', actor, actor_kind, target['id'], results[0] if len(results) == 1 else
                        (label.get('to') or target['id']), {
                            **label, 'source_space_id': source_ns['id'],
                            'source_namespace_id': source_ns['namespace_id'],
                            'target_namespace_id': target['namespace_id'], 'files': len(results),
                            'bytes': incoming, 'overwritten': len(existing)})
            single = dict(self._file(c, results[0])) if file_id is not None and results else None
        if old_shas:
            self._gc(old_shas)
        result = {'space': target['slug'], 'namespace_id': target['namespace_id'], 'files': len(results),
                  'bytes': incoming, 'overwritten': len(existing)}
        if single is not None:
            result['file'] = single
        return result

    def consolidate_spaces(self, registry):
        """Fold extra spaces of one domain into folders of its canonical space.

        Each domain owns exactly one space. A space created by hand before that
        rule becomes the folder ``<slug>/`` of its domain's space; file ids,
        revisions and blobs are kept, and the merge is audited.
        """
        codes = {item['id']: item.get('code') for item in registry.get('namespaces', [])}
        merged = []
        with self.connection(True) as c:
            groups = {}
            for row in c.execute('SELECT * FROM spaces WHERE namespace_id IS NOT NULL ORDER BY created,id'):
                groups.setdefault(row['namespace_id'], []).append(dict(row))
            for namespace, spaces in groups.items():
                if len(spaces) < 2:
                    continue
                canonical = next((row for row in spaces if row['slug'] == codes.get(namespace)), None) \
                    or next((row for row in spaces if row['slug'] == 'default'), None) or spaces[0]
                for space in spaces:
                    if space['id'] == canonical['id']:
                        continue
                    base, folder, index = space['slug'], space['slug'] + '/', 1
                    while self._folder_exists(c, canonical['id'], folder) or c.execute(
                            'SELECT 1 FROM files WHERE space_id=? AND path=?', (canonical['id'], folder[:-1])).fetchone():
                        index += 1
                        folder = f'{base}-{index}/'
                    longest = c.execute('SELECT COALESCE(max(length(path)),0) FROM files WHERE space_id=?',
                                        (space['id'],)).fetchone()[0]
                    if longest + len(folder) > 512:
                        self._audit(c, 'space.merge_skipped', 'system', 'system', space['id'], space['id'],
                                    {'reason': 'path_too_long', 'into': canonical['id']})
                        continue
                    count = c.execute('SELECT count(*) FROM files WHERE space_id=?', (space['id'],)).fetchone()[0]
                    c.execute('UPDATE files SET space_id=?,path=?||path WHERE space_id=?',
                              (canonical['id'], folder, space['id']))
                    c.execute('UPDATE uploads SET space_id=?,path=?||path WHERE space_id=?',
                              (canonical['id'], folder, space['id']))
                    c.execute('UPDATE folders SET space_id=?,path=?||path WHERE space_id=?',
                              (canonical['id'], folder, space['id']))
                    c.execute('INSERT OR IGNORE INTO folders(space_id,path,creator,created) VALUES(?,?,?,?)',
                              (canonical['id'], folder[:-1], 'system', time.time()))
                    c.execute('DELETE FROM idempotency WHERE space_id=?', (space['id'],))
                    c.execute('DELETE FROM spaces WHERE id=?', (space['id'],))
                    self._audit(c, 'space.merge', 'system', 'system', canonical['id'], space['id'], {
                        'slug': space['slug'], 'name': space['name'], 'into': canonical['slug'],
                        'folder': folder[:-1], 'files': count, 'namespace_id': namespace})
                    merged.append({'slug': space['slug'], 'into': canonical['slug'], 'folder': folder[:-1],
                                   'files': count})
        return merged

    def stat(self, file_id=None, space=None, path=None):
        if file_id is not None:
            if space is not None or path is not None:
                raise FileHubError('Use either file id or space and path', 400, 'invalid_file_selector')
            if not isinstance(file_id, str) or not file_id:
                raise FileHubError('File does not exist', 404, 'file_not_found')
            with self.connection() as c:
                return dict(self._file(c, file_id))
        if space is None or path is None:
            raise FileHubError('Space and path are required', 400, 'invalid_file_selector')
        path = self._path(path)
        with self.connection() as c:
            ns = self._space(c, space)
            row = c.execute(FILE_SELECT + 'WHERE f.space_id=? AND f.path=?', (ns['id'], path)).fetchone()
            if not row:
                raise FileHubError('File does not exist', 404, 'file_not_found')
            return dict(row)

    def put(self, space, path, data: bytes, mime=None, if_match_sha256=None, idempotency_key=None,
            uploader='local-admin', uploader_kind='human'):
        path, mime = self._path(path), self._mime(mime)
        data = self._bytes(data)
        uploader, uploader_kind = self._identity(uploader, uploader_kind)
        if len(data) > MAX_FILE_SIZE:
            raise FileHubError('File exceeds the 10 GiB limit', 413, 'file_too_large')
        expected = self._sha(if_match_sha256)
        key = self._key(idempotency_key)
        sha256 = hashlib.sha256(data).hexdigest()
        request = {'path': path, 'mime': mime, 'size': len(data), 'sha256': sha256,
                   'if_match_sha256': expected}
        request_hash = digest(encoded(request))
        with self.connection() as c:
            ns = self._space(c, space)
            previous = self._idempotent(c, uploader, ns['id'], 'put', key, request_hash)
            if previous is not None:
                return previous
        installed = False
        old_sha = None
        try:
            with self.connection(True) as c:
                ns = self._space(c, ns['id'])
                previous = self._idempotent(c, uploader, ns['id'], 'put', key, request_hash)
                if previous is not None:
                    return previous
                self._space(c, ns['id'], True)
                current = c.execute('SELECT * FROM files WHERE space_id=? AND path=?', (ns['id'], path)).fetchone()
                if expected is not None and (not current or current['sha256'] != expected):
                    raise FileHubError('Current file SHA-256 does not match if_match_sha256', 409,
                                       'if_match_mismatch', {'current_sha256': current['sha256'] if current else None})
                self._check_quota(c, ns['id'], path, len(data))
                self._install_bytes(data, sha256)
                installed = True
                now = time.time()
                c.execute('INSERT OR IGNORE INTO blobs(sha256,size,created) VALUES(?,?,?)',
                          (sha256, len(data), now))
                if current:
                    file_id, revision = current['id'], current['revision'] + 1
                    old_sha = current['sha256']
                    c.execute('''
                        UPDATE files SET name=?,mime=?,size=?,sha256=?,revision=?,uploader=?,
                            uploader_kind=?,updated=? WHERE id=?
                    ''', (path.rsplit('/', 1)[-1], mime, len(data), sha256, revision,
                          uploader, uploader_kind, now, file_id))
                else:
                    file_id, revision = uuid.uuid4().hex, 1
                    try:
                        c.execute('''
                            INSERT INTO files(id,space_id,path,name,mime,size,sha256,revision,
                                uploader,uploader_kind,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                        ''', (file_id, ns['id'], path, path.rsplit('/', 1)[-1], mime, len(data),
                              sha256, revision, uploader, uploader_kind, now, now))
                    except sqlite3.IntegrityError:
                        raise FileHubError('File path already exists', 409, 'file_conflict') from None
                result = dict(self._file(c, file_id))
                self._audit(c, 'file.put', uploader, uploader_kind, ns['id'], file_id, {
                    'path': path, 'mime': mime, 'size': len(data), 'sha256': sha256, 'revision': revision,
                })
                self._record_idempotent(c, uploader, ns['id'], 'put', key, request_hash, result)
            if old_sha and old_sha != sha256:
                self._gc([old_sha])
            return result
        except BaseException:
            if installed:
                self._gc([sha256])
            raise

    def read(self, file_id, offset=0, max_bytes=4096, verify_sha256=False,
             actor='local-admin', actor_kind='human', audit=True):
        self._integer(offset, 'offset', 0)
        self._integer(max_bytes, 'max_bytes', 1, MAX_FILE_SIZE)
        metadata = self.stat(file_id=file_id)
        if offset > metadata['size']:
            raise FileHubError('Read offset exceeds file size', 400, 'invalid_offset')
        path, fd = self._check_blob(metadata, bool(verify_sha256))
        try:
            if os.lseek(fd, offset, os.SEEK_SET) != offset:
                raise FileHubError('Unable to seek stored data', 500, 'storage_error')
            expected = min(max_bytes, metadata['size'] - offset)
            chunks, remaining = [], expected
            while remaining:
                chunk = os.read(fd, remaining)
                if not chunk:
                    raise FileHubError('Stored blob ended before its recorded size', 500, 'blob_corrupt')
                chunks.append(chunk)
                remaining -= len(chunk)
            content = b''.join(chunks)
        except OSError:
            raise FileHubError('Unable to read stored data', 500, 'storage_error') from None
        finally:
            os.close(fd)
        if audit:
            self._audit_download(metadata, actor, actor_kind, offset, len(content))
        return {'file_id': file_id, 'offset': offset, 'content': content,
                'next_offset': offset + len(content) if offset + len(content) < metadata['size'] else None,
                'size': metadata['size'], 'sha256': metadata['sha256']}

    def open_blob(self, file_id, verify_sha256=False, actor='local-admin', actor_kind='human', audit=True):
        """Return verified metadata plus an open read-only descriptor.

        Callers stream from the descriptor and must close it; the inode and size
        are re-checked when it is opened, so a swapped path cannot serve other
        content and a corrupted blob never yields a partially valid body.
        """
        metadata = self.stat(file_id=file_id)
        path, fd = self._check_blob(metadata, bool(verify_sha256))
        if audit:
            self._audit_download(metadata, actor, actor_kind)
        return metadata, fd

    def move(self, file_id, path, uploader='local-admin', uploader_kind='human'):
        path = self._path(path)
        uploader, uploader_kind = self._identity(uploader, uploader_kind)
        with self.connection(True) as c:
            current = self._file(c, file_id)
            self._space(c, current['space_id'], True)
            if current['path'] != path:
                try:
                    c.execute('UPDATE files SET path=?,name=?,uploader=?,uploader_kind=?,updated=? WHERE id=?',
                              (path, path.rsplit('/', 1)[-1], uploader, uploader_kind, time.time(), file_id))
                except sqlite3.IntegrityError:
                    raise FileHubError('Destination file path already exists', 409, 'file_conflict') from None
                self._keep_parent(c, current['space_id'], current['path'], uploader)
            result = dict(self._file(c, file_id))
            self._audit(c, 'file.move', uploader, uploader_kind, current['space_id'], file_id, {
                'from': current['path'], 'to': path, 'revision': result['revision'],
            })
            return result

    @staticmethod
    def _keep_parent(c, space_id, path, actor):
        """A folder emptied by a move or delete stays visible until removed."""
        if '/' in path:
            c.execute('INSERT OR IGNORE INTO folders(space_id,path,creator,created) VALUES(?,?,?,?)',
                      (space_id, path.rsplit('/', 1)[0], actor, time.time()))

    def delete(self, file_id, uploader='local-admin', uploader_kind='human'):
        uploader, uploader_kind = self._identity(uploader, uploader_kind)
        with self.connection(True) as c:
            current = self._file(c, file_id)
            result = dict(current)
            c.execute('DELETE FROM files WHERE id=?', (file_id,))
            self._keep_parent(c, current['space_id'], current['path'], uploader)
            self._audit(c, 'file.delete', uploader, uploader_kind, current['space_id'], file_id, {
                'path': current['path'], 'size': current['size'], 'sha256': current['sha256'],
                'revision': current['revision'],
            })
        self._gc([result['sha256']])
        return result

    def upload_start(self, space, path, size, mime=None, sha256=None, idempotency_key=None,
                     uploader='local-admin', uploader_kind='human'):
        path, mime = self._path(path), self._mime(mime)
        uploader, uploader_kind = self._identity(uploader, uploader_kind)
        if size is not None:
            self._integer(size, 'size', 0)
            if size > MAX_FILE_SIZE:
                raise FileHubError('File exceeds the 10 GiB limit', 413, 'file_too_large', {
                    'max_file_bytes': MAX_FILE_SIZE})
        expected = self._sha(sha256)
        key = self._key(idempotency_key)
        request = {'path': path, 'mime': mime, 'size': -1 if size is None else size, 'sha256': expected}
        request_hash = digest(encoded(request))
        upload_id = uuid.uuid4().hex
        part = self.uploads / (upload_id + '.part')
        with self.connection(True) as c:
            ns = self._space(c, space)
            previous = self._idempotent(c, uploader, ns['id'], 'upload_start', key, request_hash)
            if previous is not None:
                return previous
            self._space(c, ns['id'], True)
            self._check_quota(c, ns['id'], path, 0 if size is None else size)
            self._check_disk(0 if size is None else size)
            now = time.time()
            c.execute('''
                INSERT INTO uploads(id,space_id,path,mime,size,sha256,received,state,
                    uploader,uploader_kind,created,updated) VALUES(?,?,?,?,?,?,0,'active',?,?,?,?)
            ''', (upload_id, ns['id'], path, mime, -1 if size is None else size, expected,
                  uploader, uploader_kind, now, now))
            fd = None
            try:
                fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                os.fsync(fd)
                os.close(fd)
                fd = None
                self._fsync_directory(self.uploads)
            except (OSError, FileHubError) as error:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    part.unlink()
                except OSError:
                    pass
                if isinstance(error, FileHubError):
                    raise
                raise FileHubError('Unable to create upload', 500, 'storage_error') from None
            row = self._upload(c, upload_id)
            result = self._public_upload(row)
            self._audit(c, 'upload.start', uploader, uploader_kind, ns['id'], upload_id, {
                'path': path, 'mime': mime, 'size': result['size'], 'sha256': expected,
            })
            self._record_idempotent(c, uploader, ns['id'], 'upload_start', key, request_hash, result)
            return result

    def upload_expires_at(self, upload_id):
        with self.connection() as c:
            return self._upload(c, upload_id)['updated'] + self.upload_ttl

    def begin_append(self, upload_id, offset, uploader=None):
        """Validate an append against the durable offset and open the staging file."""
        self._integer(offset, 'offset', 0)
        with self.connection() as c:
            row = self._upload(c, upload_id, uploader)
            if row['state'] != 'active':
                raise FileHubError('Upload is not active', 409, 'upload_not_active')
            self._space(c, row['space_id'], True)
            if offset != row['received']:
                raise FileHubError('Chunk offset does not match received bytes', 409,
                                   'upload_offset_mismatch', {'received': row['received']})
            declared = row['size']
        part = self.uploads / (upload_id + '.part')
        fd, opened = self._open_regular(part, os.O_WRONLY, 'upload_corrupt', 409)
        try:
            # A crashed request may have left unrecorded bytes behind.
            if opened.st_size != offset:
                os.ftruncate(fd, offset)
            os.lseek(fd, offset, os.SEEK_SET)
        except OSError:
            os.close(fd)
            raise FileHubError('Unable to prepare upload staging file', 500, 'storage_error') from None
        return UploadAppend(self, upload_id, dict(row), fd, offset), declared

    def upload_chunk(self, upload_id, offset, data: bytes, uploader=None):
        data = self._bytes(data)
        writer, declared = self.begin_append(upload_id, offset, uploader)
        try:
            new_received = offset + len(data)
            if new_received > MAX_FILE_SIZE or (declared >= 0 and new_received > declared):
                raise FileHubError('Chunk exceeds the declared or maximum file size', 413, 'file_too_large')
            if declared < 0:
                with self.connection() as c:
                    self._check_quota(c, writer.row['space_id'], writer.row['path'],
                                      new_received, upload_id)
            writer.write(data)
            return writer.finish()
        except BaseException:
            writer.abort(True)
            raise

    def reserve_check(self, upload_id, incoming):
        """Quota pre-check for an append whose final size is not declared yet."""
        self._integer(incoming, 'incoming', 0)
        with self.connection() as c:
            row = self._upload(c, upload_id)
            self._check_quota(c, row['space_id'], row['path'], incoming, upload_id)
            return incoming

    def upload_status(self, upload_id, uploader=None):
        with self.connection() as c:
            return self._public_upload(self._upload(c, upload_id, uploader))

    def upload_commit(self, upload_id, uploader=None, streamed_sha256=None):
        old_sha = None
        with self.connection(True) as c:
            row = self._upload(c, upload_id, uploader)
            self._space(c, row['space_id'], True)
            if row['state'] != 'active':
                raise FileHubError('Upload is not active', 409, 'upload_not_active')
            if row['size'] >= 0 and row['received'] != row['size']:
                raise FileHubError('Upload has not received its declared size', 409, 'upload_incomplete', {
                    'received': row['received'], 'size': row['size'],
                })
            if row['received'] > MAX_FILE_SIZE:
                raise FileHubError('File exceeds the 10 GiB limit', 413, 'file_too_large')
            self._check_quota(c, row['space_id'], row['path'], row['received'], upload_id)
            actual_sha, _ = self._install_part(upload_id, row['received'], row['sha256'], streamed_sha256)
            now = time.time()
            c.execute('INSERT OR IGNORE INTO blobs(sha256,size,created) VALUES(?,?,?)',
                      (actual_sha, row['received'], now))
            current = c.execute('SELECT * FROM files WHERE space_id=? AND path=?',
                                (row['space_id'], row['path'])).fetchone()
            if current:
                file_id, revision, created = current['id'], current['revision'] + 1, current['created']
                old_sha = current['sha256']
                c.execute('''
                    UPDATE files SET name=?,mime=?,size=?,sha256=?,revision=?,uploader=?,
                        uploader_kind=?,updated=? WHERE id=?
                ''', (row['path'].rsplit('/', 1)[-1], row['mime'], row['received'], actual_sha,
                      revision, row['uploader'], row['uploader_kind'], now, file_id))
            else:
                file_id, revision, created = uuid.uuid4().hex, 1, now
                try:
                    c.execute('''
                        INSERT INTO files(id,space_id,path,name,mime,size,sha256,revision,
                            uploader,uploader_kind,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    ''', (file_id, row['space_id'], row['path'], row['path'].rsplit('/', 1)[-1],
                          row['mime'], row['received'], actual_sha, revision, row['uploader'],
                          row['uploader_kind'], created, now))
                except sqlite3.IntegrityError:
                    raise FileHubError('File path already exists', 409, 'file_conflict') from None
            c.execute("UPDATE uploads SET state='committed',sha256=?,updated=? WHERE id=?",
                      (actual_sha, now, upload_id))
            result = dict(self._file(c, file_id))
            self._audit(c, 'upload.commit', row['uploader'], row['uploader_kind'], row['space_id'], upload_id, {
                'file_id': file_id, 'path': row['path'], 'size': row['received'],
                'sha256': actual_sha, 'revision': revision,
            })
        self._remove_file(self.uploads / (upload_id + '.part'), sync=True)
        if old_sha and old_sha != actual_sha:
            self._gc([old_sha])
        return result

    def upload_abort(self, upload_id, uploader=None):
        with self.connection(True) as c:
            row = self._upload(c, upload_id, uploader)
            if row['state'] == 'committed':
                raise FileHubError('Committed upload cannot be aborted', 409, 'upload_not_active')
            if row['state'] == 'active':
                c.execute("UPDATE uploads SET state='aborted',updated=? WHERE id=?", (time.time(), upload_id))
                self._audit(c, 'upload.abort', row['uploader'], row['uploader_kind'], row['space_id'], upload_id, {
                    'path': row['path'], 'received': row['received'],
                })
            result = self._public_upload(self._upload(c, upload_id))
        self._remove_file(self.uploads / (upload_id + '.part'), sync=True)
        return result

    def issue(self, kind, definition, seconds):
        if kind not in {'agent', 'admin', 'bootstrap', 'upload', 'file'}:
            raise FileHubError('Unsupported grant kind', 400, 'invalid_grant_kind')
        if not isinstance(definition, dict) or not isinstance(seconds, (int, float)) or isinstance(seconds, bool) \
                or not math.isfinite(seconds):
            raise FileHubError('Invalid grant definition or lifetime', 400, 'invalid_grant')
        try:
            definition_json = encoded(definition)
            expires = time.time() + float(seconds)
        except (TypeError, ValueError, OverflowError):
            raise FileHubError('Invalid grant definition or lifetime', 400, 'invalid_grant') from None
        token = secrets.token_urlsafe(32)
        with self.connection(True) as c:
            c.execute('DELETE FROM grants WHERE expires<?', (time.time(),))
            c.execute('INSERT INTO grants(hash,kind,definition,expires) VALUES(?,?,?,?)',
                      (digest(token), kind, definition_json, expires))
        return token

    def grant(self, token, kind='agent', consume=False):
        token_hash = digest(token if isinstance(token, str) else '')
        with self.connection(bool(consume)) as c:
            row = c.execute('SELECT * FROM grants WHERE hash=? AND kind=? AND expires>?',
                            (token_hash, kind, time.time())).fetchone()
            if not row:
                raise FileHubError('Grant is invalid or expired', 401, 'grant_invalid')
            try:
                value = json.loads(row['definition'])
            except (TypeError, ValueError):
                raise FileHubError('Grant definition is invalid', 401, 'grant_invalid') from None
            if consume:
                c.execute('DELETE FROM grants WHERE hash=?', (token_hash,))
        if kind in {'upload', 'file'}:
            return value
        if kind == 'agent':
            if value.get('pid'):
                from agent_base import processes
                if not processes.alive(value['pid'], value.get('birth')):
                    raise FileHubError('Owning process has exited', 403, 'grant_forbidden')
            if value.get('run_id'):
                from agent_base.store import Store
                try:
                    job = Store(self.config.data).get(value['run_id'])
                except (ValueError, OSError, sqlite3.Error):
                    raise FileHubError('Owning run is unavailable', 403, 'grant_forbidden') from None
                if job['status'] not in {'preparing', 'running', 'verifying'} or job['cancel_requested'] \
                        or (job.get('deadline') and time.time() >= job['deadline']):
                    raise FileHubError('Owning run has ended, been cancelled, or reached its deadline', 403,
                                       'grant_forbidden')
            if value.get('turn_id') and not value.get('admin_session'):
                from agent_base.store import Store
                try:
                    with Store(self.config.data).connection() as c:
                        turn = c.execute('SELECT status,cancel_requested FROM conversation_turns WHERE id=?',
                                         (value['turn_id'],)).fetchone()
                except (ValueError, OSError, sqlite3.Error):
                    raise FileHubError('Owning conversation turn is unavailable', 403, 'grant_forbidden') from None
                if not turn or turn['status'] != 'running' or turn['cancel_requested']:
                    raise FileHubError('Owning conversation turn has ended or been cancelled', 403, 'grant_forbidden')
        return value

    def stats(self):
        spaces = self.spaces()
        with self.connection() as c:
            blobs = c.execute('SELECT count(*),COALESCE(sum(size),0) FROM blobs').fetchone()
            uploads = c.execute("SELECT count(*) FROM uploads WHERE state='active'").fetchone()[0]
        files = sum(item['file_count'] for item in spaces)
        used = sum(item['used_bytes'] for item in spaces)
        reserved = sum(item['reserved_bytes'] for item in spaces)
        return {'space_count': len(spaces), 'file_count': files, 'files': files,
                'used_bytes': used, 'reserved_bytes': reserved, 'active_uploads': uploads,
                'blob_count': blobs[0], 'blob_bytes': blobs[1], 'spaces': spaces}

    def audit_rows(self, limit=100):
        self._integer(limit, 'limit', 1)
        limit = min(limit, 1000)
        with self.connection() as c:
            rows = c.execute('SELECT * FROM audit ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
            return [dict(row) | {'data': json.loads(row['data'])} for row in rows]
