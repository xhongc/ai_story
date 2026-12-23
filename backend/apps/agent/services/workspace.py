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
from django.db import transaction
from contextlib import nullcontext
from rest_framework.exceptions import APIException, ValidationError

TEXT_LIMIT = 2 * 1024 * 1024
IMAGE_LIMIT = 5 * 1024 * 1024
IMAGE_FORMATS = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'GIF': 'image/gif', 'WEBP': 'image/webp'}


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


def read_image(session, path, expected_version):
    from io import BytesIO
    from PIL import Image

    if not isinstance(expected_version, str) or not expected_version:
        raise ValidationError('请提供目录或用户引用中的图片版本。')
    handle, revision = open_file(session, path)
    with handle:
        if revision != expected_version:
            raise WorkspaceConflict()
        data = handle.read(IMAGE_LIMIT + 1)
    if len(data) > IMAGE_LIMIT:
        raise ValidationError('原图超过 5 MB。')
    try:
        with Image.open(BytesIO(data), formats=list(IMAGE_FORMATS)) as image:
            mime = IMAGE_FORMATS[image.format]
            if image.width * image.height > 20_000_000:
                raise ValidationError('原图超过 2000 万像素。')
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValidationError('无法读取有效的工作区图片。') from exc
    return data, mime


@file_transaction
def write_file(session, path, chunks, expected_version):
    return _write_file(session, path, chunks, expected_version)


def _write_file(session, path, chunks, expected_version, before_replace=None, replacement_guard=None):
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
            result = {**file_info(fd, temporary, path), 'name': name,
                      'mime': mimetypes.guess_type(name)[0] or 'application/octet-stream'}
            if before_replace:
                before_replace(result)
            with replacement_guard() if replacement_guard else nullcontext():
                os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            return result
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass


def commit_text(session, path, content, expected_version, request_id, *,
                check_authorization=None, replacement_guard=None):
    if check_authorization is not None:
        check_authorization()
    parts(path)
    if not isinstance(content, str) or '\x00' in content:
        raise ValidationError('工作区文本无效。')
    try:
        data = content.encode('utf-8')
    except UnicodeError as exc:
        raise ValidationError('工作区文本必须是有效 UTF-8。') from exc
    if len(data) > TEXT_LIMIT:
        raise ValidationError('文本不能超过 2 MB。')
    if not isinstance(expected_version, str):
        raise ValidationError('请提供读取时取得的文件版本。')
    digest = hashlib.sha256(json.dumps([path, expected_version, content], ensure_ascii=True).encode()).hexdigest()
    return commit_file(session, path, lambda: [data], expected_version, request_id, digest,
                       check_authorization=check_authorization, replacement_guard=replacement_guard)


@file_transaction
def commit_file(session, path, chunks, expected_version, request_id, digest, *,
                check_authorization=None, replacement_guard=None):
    from apps.agent.models import WorkspaceFileCommit

    if check_authorization is not None:
        check_authorization()
    try:
        request_id = uuid.UUID(str(request_id))
    except ValueError as exc:
        raise ValidationError('request_id 必须是 UUID。') from exc
    commit, _ = WorkspaceFileCommit.objects.get_or_create(
        session=session, request_id=request_id, defaults={'fingerprint': digest},
    )
    if commit.fingerprint != digest:
        raise WorkspaceConflict('request_id 已用于不同的文件提交。')
    if commit.receipt:
        return commit.receipt

    if commit.staged:
        with parent_fd(session, path) as (fd, name):
            try:
                current = file_info(fd, name, path)['version']
            except FileNotFoundError:
                current = ''
            if current == commit.staged['version']:
                os.fsync(fd)
                return finalize_file_commit(commit, commit.staged)

    def record_staged(result):
        if check_authorization is not None:
            check_authorization()
        commit.staged = result
        commit.save(update_fields=['staged'])

    result = _write_file(session, path, chunks(), expected_version, before_replace=record_staged,
                         replacement_guard=replacement_guard)
    return finalize_file_commit(commit, result)


@file_transaction
def rename_file(session, path, name, expected_version, request_id=None):
    if len(parts(name)) != 1:
        raise ValidationError('请输入单个文件名称。')
    with parent_fd(session, path) as (fd, current):
        destination = str(PurePosixPath(path).with_name(name))
        commit = None
        if request_id is not None:
            from apps.agent.models import WorkspaceFileCommit
            try:
                identity = uuid.UUID(str(request_id))
            except ValueError as exc:
                raise ValidationError('request_id 必须是 UUID。') from exc
            digest = hashlib.sha256(json.dumps(['rename', path, name, expected_version]).encode()).hexdigest()
            commit, _ = WorkspaceFileCommit.objects.get_or_create(
                session=session, request_id=identity, defaults={'fingerprint': digest},
            )
            if commit.fingerprint != digest:
                raise WorkspaceConflict('request_id 已用于不同的文件提交。')
            if commit.receipt:
                return commit.receipt
        try:
            source = file_info(fd, current, path)
        except FileNotFoundError:
            source = None
        if commit and commit.staged and current != name:
            try:
                target = file_info(fd, name, destination)
            except FileNotFoundError:
                target = None
            if target and target['version'] == commit.staged['version']:
                if source:
                    if source['version'] != expected_version:
                        raise WorkspaceConflict()
                    os.unlink(current, dir_fd=fd)
                os.fsync(fd)
                return finalize_file_commit(commit, commit.staged)
        if not source or source['version'] != expected_version:
            raise WorkspaceConflict()
        if current != name:
            if commit:
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise WorkspaceConflict('同名文件或目录已存在。')
                commit.staged = {**source, 'path': destination, 'name': name, 'previous_path': path,
                                 'kind': 'file', 'operation': 'rename',
                                 'mime': mimetypes.guess_type(name)[0] or 'application/octet-stream'}
                commit.save(update_fields=['staged'])
            try:
                # Linking first refuses existing destinations without overwriting their data.
                os.link(current, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise WorkspaceConflict('同名文件或目录已存在。') from exc
            os.unlink(current, dir_fd=fd)
            os.fsync(fd)
        result = file_info(fd, name, destination)
        if commit:
            return finalize_file_commit(commit, {**result, 'previous_path': path, 'operation': 'rename'},
                                        emit=current != name)
        return result


def finalize_file_commit(commit, result, *, emit=True):
    from apps.agent.models import WorkspaceFileEvent

    with transaction.atomic():
        commit.receipt = result
        commit.save(update_fields=['receipt'])
        if emit:
            WorkspaceFileEvent.objects.create(commit=commit)
    return result


@file_transaction
def create_directory(session, path):
    with parent_fd(session, path) as (fd, name):
        try:
            os.mkdir(name, 0o700, dir_fd=fd)
        except FileExistsError as exc:
            raise WorkspaceConflict('同名文件或目录已存在。') from exc


@file_transaction
def delete_entry(session, path, expected_version, request_id=None):
    import shutil
    if request_id is not None:
        return _commit_delete(session, path, expected_version, request_id)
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


def _commit_delete(session, path, expected_version, request_id):
    import shutil
    from apps.agent.models import WorkspaceFileCommit

    parts(path)
    try:
        identity = uuid.UUID(str(request_id))
    except ValueError as exc:
        raise ValidationError('request_id 必须是 UUID。') from exc
    digest = hashlib.sha256(json.dumps(['delete', path, expected_version]).encode()).hexdigest()
    commit, _ = WorkspaceFileCommit.objects.get_or_create(
        session=session, request_id=identity, defaults={'fingerprint': digest},
    )
    if commit.fingerprint != digest:
        raise WorkspaceConflict('request_id 已用于不同的文件提交。')
    marker = f'.delete-{session.pk.hex}-{identity.hex}'
    try:
        with parent_fd(session, path) as (fd, name):
            try:
                moved = os.stat(marker, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                moved = None
            if moved is None and not commit.receipt:
                entry = next((row for row in list_entries(session) if row['path'] == path), None)
                if not entry or entry['version'] != expected_version:
                    raise WorkspaceConflict()
                if entry['kind'] == 'directory' and not shutil.rmtree.avoids_symlink_attacks:
                    raise ValidationError('当前平台不支持安全删除目录。')
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise WorkspaceConflict()
                if entry['kind'] == 'file' and version(info) != expected_version:
                    raise WorkspaceConflict()
                commit.staged = {'inode': info.st_ino, 'device': info.st_dev}
                commit.save(update_fields=['staged'])
                os.rename(name, marker, src_dir_fd=fd, dst_dir_fd=fd)
                moved = os.stat(marker, dir_fd=fd, follow_symlinks=False)
            if moved is not None and commit.staged != {'inode': moved.st_ino, 'device': moved.st_dev}:
                raise WorkspaceConflict()
            if not commit.receipt:
                os.fsync(fd)
                finalize_file_commit(commit, {'deleted': True, 'operation': 'delete',
                                              'path': path, 'version': expected_version})
            if moved is not None:
                if stat.S_ISDIR(moved.st_mode):
                    shutil.rmtree(marker, dir_fd=fd)
                else:
                    os.unlink(marker, dir_fd=fd)
                os.fsync(fd)
    except FileNotFoundError:
        if not commit.receipt:
            raise WorkspaceConflict()
    return commit.receipt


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
        item = {'path': path, 'mime': mimetypes.guess_type(path)[0] or 'application/octet-stream',
                'version': revision}
        if settings.AGENT_RUNTIME_MOUNT_WORKSPACES:
            item['absolute_path'] = str(Path(runtime_directory(session)) / path)
        resolved.append(item)
    return resolved
