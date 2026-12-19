"""Authenticated session filesystem. Files never use the public media URL."""
import fcntl
import hashlib
import json
import mimetypes
import os
import stat
import uuid
from contextlib import contextmanager
from functools import wraps
from pathlib import Path, PurePosixPath

from django.conf import settings
from rest_framework.exceptions import APIException, ValidationError


class WorkspaceConflict(APIException):
    status_code = 409
    default_detail = '文件已变化，请刷新后重试。'


def scope_session_id(scope_key):
    prefix = 'linknow:comic:'
    if not scope_key.startswith(prefix):
        return None
    try:
        return uuid.UUID(scope_key[len(prefix):])
    except ValueError as exc:
        raise ValidationError('无效的创作会话。') from exc


def workspace_fd(session):
    base = Path(settings.AGENT_WORKSPACE_ROOT)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in (str(session.user_id), str(session.project_id or session.id)):
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError as exc:
        os.close(fd)
        raise ValidationError('工作区目录不可访问。') from exc


def workspace_root(session):
    fd = workspace_fd(session)
    os.close(fd)
    return Path(settings.AGENT_WORKSPACE_ROOT) / str(session.user_id) / str(session.project_id or session.id)


def file_transaction(function):
    @wraps(function)
    def wrapped(session, *args, **kwargs):
        root = workspace_fd(session)
        try:
            lock = os.open('.workspace-lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=root)
        except OSError as exc:
            raise ValidationError('工作区文件锁不可访问。') from exc
        finally:
            os.close(root)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return function(session, *args, **kwargs)
        finally:
            os.close(lock)
    return wrapped


def runtime_directory(session):
    return str(Path(settings.AGENT_RUNTIME_WORKSPACE_ROOT) / str(session.user_id) / str(session.project_id or session.id))


def parts(path, allow_root=False):
    if not isinstance(path, str) or len(path) > 1024 or '\\' in path or '\x00' in path:
        raise ValidationError('无效的文件路径。')
    if not path and allow_root:
        return []
    if not path or path.startswith('/') or any(p in ('', '.', '..') for p in path.split('/')):
        raise ValidationError('文件路径必须位于工作区内。')
    if any(p.startswith('.') for p in path.split('/')):
        raise ValidationError('不能访问隐藏文件或运行时配置。')
    return list(PurePosixPath(path).parts)


@contextmanager
def parent_fd(session, path):
    """Pin each directory with O_NOFOLLOW, including when the agent edits concurrently."""
    segments = parts(path)
    fd = workspace_fd(session)
    try:
        for segment in segments[:-1]:
            child = os.open(segment, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, segments[-1]
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ValidationError('文件或目录不存在。') from exc
    except OSError as exc:
        raise ValidationError('无法访问此文件或目录。') from exc
    finally:
        os.close(fd)


def version(info):
    return f'{info.st_ino:x}-{info.st_mtime_ns:x}-{info.st_size:x}'


def file_info(fd, name, path):
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValidationError('只支持普通文件。')
    return {'path': path, 'name': name, 'kind': 'file', 'size': info.st_size,
            'version': version(info), 'mime': mimetypes.guess_type(name)[0] or 'application/octet-stream'}


def list_entries(session):
    entries = []

    def walk(fd, prefix=''):
        for name in sorted(os.listdir(fd)):
            if name.startswith('.'):
                continue
            path = f'{prefix}/{name}' if prefix else name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                continue
            if len(entries) >= 3000:
                raise ValidationError('工作区文件过多，请整理后重试。')
            if stat.S_ISDIR(info.st_mode):
                entry = {'path': path, 'name': name, 'kind': 'directory'}
                entries.append(entry)
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                start = len(entries)
                try:
                    walk(child, path)
                finally:
                    os.close(child)
                entry['version'] = hashlib.sha256(json.dumps([version(info), entries[start:]], sort_keys=True).encode()).hexdigest()
            elif stat.S_ISREG(info.st_mode):
                entries.append(file_info(fd, name, path))
    root_fd = workspace_fd(session)
    try:
        walk(root_fd)
    except OSError as exc:
        raise WorkspaceConflict('目录正在变化，请刷新后重试。') from exc
    finally:
        os.close(root_fd)
    return entries


def open_file(session, path):
    with parent_fd(session, path) as (fd, name):
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            os.close(handle)
            raise ValidationError('只支持普通文件。')
        return os.fdopen(handle, 'rb'), version(info)


@file_transaction
def write_file(session, path, chunks, expected_version):
    with parent_fd(session, path) as (fd, name):
        try:
            current = file_info(fd, name, path)['version']
        except FileNotFoundError:
            current = ''
        if current != expected_version:
            raise WorkspaceConflict()
        temporary = f'.upload-{uuid.uuid4().hex}'
        try:
            out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            with os.fdopen(out, 'wb') as handle:
                size = 0
                for chunk in chunks:
                    size += len(chunk)
                    if size > 64 * 1024 * 1024:
                        raise ValidationError('单个文件不能超过 64 MB。')
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            # Check again after reading an uploaded stream; never silently overwrite a newer result.
            try:
                latest = file_info(fd, name, path)['version']
            except FileNotFoundError:
                latest = ''
            if latest != expected_version:
                raise WorkspaceConflict()
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
            return file_info(fd, name, path)
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass


@file_transaction
def rename_file(session, path, name, expected_version):
    if len(parts(name)) != 1:
        raise ValidationError('请输入单个文件名称。')
    with parent_fd(session, path) as (fd, current):
        if file_info(fd, current, path)['version'] != expected_version:
            raise WorkspaceConflict()
        destination = str(PurePosixPath(path).with_name(name))
        if current != name:
            try:
                # Linking first refuses existing destinations without overwriting their data.
                os.link(current, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise WorkspaceConflict('同名文件或目录已存在。') from exc
            os.unlink(current, dir_fd=fd)
        return file_info(fd, name, destination)


@file_transaction
def create_directory(session, path):
    with parent_fd(session, path) as (fd, name):
        try:
            os.mkdir(name, 0o700, dir_fd=fd)
        except FileExistsError as exc:
            raise WorkspaceConflict('同名文件或目录已存在。') from exc


@file_transaction
def delete_entry(session, path, expected_version):
    import shutil
    entry = next((entry for entry in list_entries(session) if entry['path'] == path), None)
    if not entry:
        raise ValidationError('文件或目录不存在。')
    if entry['version'] != expected_version:
        raise WorkspaceConflict()
    with parent_fd(session, path) as (fd, name):
        if entry['kind'] == 'directory':
            if not shutil.rmtree.avoids_symlink_attacks:
                raise ValidationError('当前平台不支持安全删除目录。')
            shutil.rmtree(name, dir_fd=fd)
        else:
            if file_info(fd, name, path)['version'] != expected_version:
                raise WorkspaceConflict()
            os.unlink(name, dir_fd=fd)


def reference_context(session, references):
    """Resolve explicitly attached files inside the caller's workspace."""
    if not isinstance(references, list) or len(references) > 20:
        raise ValidationError('引用应为最多 20 个工作区文件。')
    resolved = []
    for reference in references:
        if not isinstance(reference, dict):
            raise ValidationError('引用文件格式无效。')
        path = reference.get('path')
        try:
            handle, revision = open_file(session, path)
        except FileNotFoundError as exc:
            raise ValidationError('引用文件不存在，请重新选择。') from exc
        handle.close()
        if reference.get('version') and reference['version'] != revision:
            raise WorkspaceConflict('引用文件已更新，请重新选择后发送。')
        resolved.append({'path': path, 'absolute_path': str(Path(runtime_directory(session)) / path),
                         'mime': mimetypes.guess_type(path)[0] or 'application/octet-stream',
                         'version': revision})
    return resolved
