"""Authenticated session filesystem. Files never use the public media URL."""
import fcntl
import hashlib
import heapq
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
FILE_LIMIT = 64 * 1024 * 1024
IMAGE_LIMIT = 5 * 1024 * 1024
IMAGE_FORMATS = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'GIF': 'image/gif', 'WEBP': 'image/webp'}


class WorkspaceConflict(APIException):
    status_code = 409
    default_detail = '文件已变化，请刷新后重试。'


class WorkspaceInventoryLimit(ValidationError):
    default_detail = '工作区文件过多，请按目录浏览。'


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


def file_info(fd, name, path, info=None):
    if info is None:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValidationError('只支持普通文件。')
    return {'path': path, 'name': name, 'kind': 'file', 'size': info.st_size,
            'version': version(info), 'mime': mimetypes.guess_type(name)[0] or 'application/octet-stream'}


def directory_version(info, descendants):
    return hashlib.sha256(json.dumps([version(info), descendants], sort_keys=True).encode()).hexdigest()


def append_directory(entries, fd, name, path, info):
    entry = {'path': path, 'name': name, 'kind': 'directory'}
    entries.append(entry)
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    start = len(entries)
    try:
        walk_entries(entries, child, path)
    finally:
        os.close(child)
    entry['version'] = directory_version(info, entries[start:])
    return entry


def walk_entries(entries, fd, prefix=''):
    for name in sorted(os.listdir(fd)):
        if name.startswith('.'):
            continue
        path = f'{prefix}/{name}' if prefix else name
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            continue
        if len(entries) >= 3000:
            raise WorkspaceInventoryLimit()
        if stat.S_ISDIR(info.st_mode):
            append_directory(entries, fd, name, path, info)
        elif stat.S_ISREG(info.st_mode):
            entries.append(file_info(fd, name, path))


def list_entries(session):
    entries = []
    root_fd = workspace_fd(session)
    try:
        walk_entries(entries, root_fd)
    except OSError as exc:
        raise WorkspaceConflict('目录正在变化，请刷新后重试。') from exc
    finally:
        os.close(root_fd)
    return entries


def target_entry(fd, name, path, *, include_descendants=False):
    """Read only the named entry, optionally with its recursive delete version."""
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None
    if stat.S_ISREG(info.st_mode):
        return file_info(fd, name, path, info), info
    if stat.S_ISDIR(info.st_mode):
        if not include_descendants:
            return {'path': path, 'name': name, 'kind': 'directory'}, info
        entries = []
        result = append_directory(entries, fd, name, path, info)
        result['file_count'] = sum(entry['kind'] == 'file' for entry in entries)
        return result, info
    return None, None


@file_transaction
def entry_metadata(session, path, *, include_descendants=False):
    with parent_fd(session, path) as (fd, name):
        entry, _ = target_entry(fd, name, path, include_descendants=include_descendants)
        return entry


def list_directory_page(session, directory, *, after='', directory_version=None):
    if not isinstance(directory, str) or not isinstance(after, str) or len(after) > 255 or '/' in after:
        raise ValidationError('目录分页参数无效。')
    if after and not isinstance(directory_version, str):
        raise ValidationError('续页需要目录版本。')

    def page(fd):
        current = version(os.fstat(fd))
        if directory_version is not None and directory_version != current:
            raise WorkspaceConflict('目录已变化，请从第一页重新读取。')
        with os.scandir(fd) as children:
            selected = heapq.nsmallest(51, (
                child for child in children
                if child.name > after and not child.name.startswith('.')
                and (child.is_file(follow_symlinks=False) or child.is_dir(follow_symlinks=False))
            ), key=lambda child: child.name)
        entries = []
        for child in selected[:50]:
            name = child.name
            path = f'{directory}/{name}' if directory else name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                entries.append({'path': path, 'name': name, 'kind': 'directory'})
            elif stat.S_ISREG(info.st_mode):
                entries.append(file_info(fd, name, path, info))
        if version(os.fstat(fd)) != current:
            raise WorkspaceConflict('目录已变化，请从第一页重新读取。')
        return {'entries': entries, 'directory_version': current,
                'next_after': selected[49].name if len(selected) > 50 else None}

    try:
        if directory:
            with parent_fd(session, directory) as (fd, name):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    return page(child)
                finally:
                    os.close(child)
        fd = workspace_fd(session)
        try:
            return page(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        raise WorkspaceConflict('目录不可读或正在变化。') from exc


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
                    if size > FILE_LIMIT:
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


def commit_upload(session, path, upload, expected_version, request_id):
    parts(path)
    if not isinstance(expected_version, str):
        raise ValidationError('请提供读取时取得的文件版本。')
    if upload.size > FILE_LIMIT:
        raise ValidationError('单个文件不能超过 64 MB。')
    file_hash = hashlib.sha256()
    for chunk in upload.chunks():
        file_hash.update(chunk)
    upload.seek(0)
    fingerprint = hashlib.sha256(
        json.dumps(['upload', path, expected_version, file_hash.hexdigest()]).encode()
    ).hexdigest()
    return commit_file(session, path, upload.chunks, expected_version, request_id, fingerprint)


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
def rename_file(session, path, name, expected_version, request_id=None, *,
                check_authorization=None, replacement_guard=None):
    from apps.agent.models import WorkspaceFileCommit

    if check_authorization:
        check_authorization()
    if len(parts(name)) != 1:
        raise ValidationError('请输入单个文件名称。')
    legacy = request_id is None
    try:
        identity = uuid.uuid4() if legacy else uuid.UUID(str(request_id))
    except ValueError as exc:
        raise ValidationError('request_id 必须是 UUID。') from exc
    digest = hashlib.sha256(json.dumps(['rename', path, name, expected_version]).encode()).hexdigest()
    with parent_fd(session, path) as (fd, current):
        destination = str(PurePosixPath(path).with_name(name))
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
        if commit.staged and current != name:
            try:
                target = file_info(fd, name, destination)
            except FileNotFoundError:
                target = None
            if target and target['version'] == commit.staged['version']:
                if source:
                    if source['version'] != expected_version:
                        raise WorkspaceConflict()
                    with replacement_guard() if replacement_guard else nullcontext():
                        if check_authorization:
                            check_authorization()
                        if file_info(fd, current, path)['version'] != expected_version:
                            raise WorkspaceConflict()
                        os.unlink(current, dir_fd=fd)
                os.fsync(fd)
                return finalize_file_commit(commit, commit.staged)
        if not source or source['version'] != expected_version:
            raise WorkspaceConflict()
        if current != name:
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
            with replacement_guard() if replacement_guard else nullcontext():
                if check_authorization:
                    check_authorization()
                if file_info(fd, current, path)['version'] != expected_version:
                    raise WorkspaceConflict()
                try:
                    os.link(current, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                except FileExistsError as exc:
                    raise WorkspaceConflict('同名文件或目录已存在。') from exc
                os.unlink(current, dir_fd=fd)
            os.fsync(fd)
        result = file_info(fd, name, destination)
        receipt = finalize_file_commit(commit, {**result, 'previous_path': path, 'operation': 'rename'},
                                       emit=current != name)
        return result if legacy else receipt


def finalize_file_commit(commit, result, *, emit=True):
    from apps.agent.models import WorkspaceFileEvent

    with transaction.atomic():
        commit.receipt = result
        commit.save(update_fields=['receipt'])
        if emit:
            WorkspaceFileEvent.objects.create(commit=commit)
    return result


@file_transaction
def create_directory(session, path, request_id=None, *, check_authorization=None, replacement_guard=None):
    from apps.agent.models import WorkspaceFileCommit

    if check_authorization:
        check_authorization()
    parts(path)
    try:
        identity = uuid.uuid4() if request_id is None else uuid.UUID(str(request_id))
    except ValueError as exc:
        raise ValidationError('request_id 必须是 UUID。') from exc
    digest = hashlib.sha256(json.dumps(['mkdir', path]).encode()).hexdigest()
    commit, _ = WorkspaceFileCommit.objects.get_or_create(
        session=session, request_id=identity, defaults={'fingerprint': digest},
    )
    if commit.fingerprint != digest:
        raise WorkspaceConflict('request_id 已用于不同的文件提交。')
    if commit.receipt:
        return commit.receipt

    marker = f'.mkdir-{session.pk.hex}-{identity.hex}'
    with parent_fd(session, path) as (fd, name):
        def directory_identity(info):
            return {'inode': info.st_ino, 'device': info.st_dev}

        try:
            target = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            target = None
        if target is not None:
            if not stat.S_ISDIR(target.st_mode) or directory_identity(target) != commit.staged.get('identity'):
                raise WorkspaceConflict('同名文件或目录已存在。')
        else:
            if not commit.staged:
                try:
                    os.mkdir(marker, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                staged = os.stat(marker, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(staged.st_mode):
                    raise WorkspaceConflict('目录创建暂存状态无效。')
                receipt = {'created': True, 'operation': 'mkdir', 'path': path,
                           'version': directory_version(staged, [])}
                commit.staged = {'identity': directory_identity(staged), 'receipt': receipt}
                commit.save(update_fields=['staged'])
            else:
                try:
                    staged = os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError as exc:
                    raise WorkspaceConflict('目录创建后的状态已变化，请刷新。') from exc
                if not stat.S_ISDIR(staged.st_mode) or directory_identity(staged) != commit.staged['identity']:
                    raise WorkspaceConflict('目录创建暂存状态无效。')
            with replacement_guard() if replacement_guard else nullcontext():
                if check_authorization:
                    check_authorization()
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise WorkspaceConflict('同名文件或目录已存在。')
                os.rename(marker, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
        return finalize_file_commit(commit, commit.staged['receipt'])


@file_transaction
def delete_entry(session, path, expected_version, request_id=None, *, files_only=False,
                 check_authorization=None, replacement_guard=None):
    import shutil
    from apps.agent.models import WorkspaceFileCommit

    if check_authorization is not None:
        check_authorization()
    parts(path)
    legacy = request_id is None
    try:
        identity = uuid.uuid4() if legacy else uuid.UUID(str(request_id))
    except ValueError as exc:
        raise ValidationError('request_id 必须是 UUID。') from exc
    operation = 'delete_file' if files_only else 'delete'
    digest = hashlib.sha256(json.dumps([operation, path, expected_version]).encode()).hexdigest()
    commit, _ = WorkspaceFileCommit.objects.get_or_create(
        session=session, request_id=identity, defaults={'fingerprint': digest},
    )
    if commit.fingerprint != digest:
        raise WorkspaceConflict('request_id 已用于不同的文件提交。')
    if not commit.staged or commit.staged.get('trash_format') == 1 or commit.receipt.get('recoverable'):
        from .workspace_operations import recycle_entry
        result = recycle_entry(session, path, expected_version, commit, files_only=files_only,
                               check_authorization=check_authorization, replacement_guard=replacement_guard)
        return {'deleted': True} if legacy else result
    marker = f'.delete-{session.pk.hex}-{identity.hex}'
    try:
        with parent_fd(session, path) as (fd, name):
            try:
                moved = os.stat(marker, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                moved = None
            if moved is None and not commit.receipt:
                entry, info = target_entry(fd, name, path, include_descendants=True)
                if not entry and legacy:
                    raise ValidationError('文件或目录不存在。')
                if not entry or entry['version'] != expected_version:
                    raise WorkspaceConflict()
                if files_only and entry['kind'] != 'file':
                    raise ValidationError('此工具只能删除单个文件，不能删除目录。')
                if entry['kind'] == 'directory' and not shutil.rmtree.avoids_symlink_attacks:
                    raise ValidationError('当前平台不支持安全删除目录。')
                if check_authorization is not None:
                    check_authorization()
                commit.staged = {'inode': info.st_ino, 'device': info.st_dev}
                commit.save(update_fields=['staged'])
                with replacement_guard() if replacement_guard else nullcontext():
                    if files_only and file_info(fd, name, path)['version'] != expected_version:
                        raise WorkspaceConflict()
                    os.rename(name, marker, src_dir_fd=fd, dst_dir_fd=fd)
                moved = os.stat(marker, dir_fd=fd, follow_symlinks=False)
            if moved is not None and files_only and not stat.S_ISREG(moved.st_mode):
                raise ValidationError('此工具只能删除单个文件，不能删除目录。')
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
    return {'deleted': True} if legacy else commit.receipt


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


def patch_text(session, path, edits, expected_version, request_id, *,
               check_authorization=None, replacement_guard=None):
    """Apply unique literal anchors, then use the existing versioned file commit path."""
    parts(path)
    if not isinstance(expected_version, str) or not expected_version:
        raise ValidationError('局部编辑需要已有文件的版本。')
    if not isinstance(edits, list) or not 1 <= len(edits) <= 50:
        raise ValidationError('edits 必须包含 1 到 50 项。')
    for edit in edits:
        if (not isinstance(edit, dict) or set(edit) != {'old', 'new'} or
                not isinstance(edit['old'], str) or not edit['old'] or
                not isinstance(edit['new'], str) or '\x00' in edit['old'] + edit['new']):
            raise ValidationError('每项编辑必须提供非空 old 锚点和 new 替换文本。')
    try:
        raw = json.dumps(['patch_text', path, expected_version, edits], ensure_ascii=True).encode()
    except (UnicodeError, ValueError, TypeError) as exc:
        raise ValidationError('局部编辑参数无效。') from exc
    if len(raw) > 4 * TEXT_LIMIT:
        raise ValidationError('局部编辑参数过大。')
    digest = hashlib.sha256(raw).hexdigest()

    def chunks():
        handle, current_version = open_file(session, path)
        with handle:
            if current_version != expected_version:
                raise WorkspaceConflict('文件版本已变化，请重读后核对。')
            data = handle.read(TEXT_LIMIT + 1)
        if len(data) > TEXT_LIMIT:
            raise ValidationError('文本不能超过 2 MB。')
        try:
            content = data.decode('utf-8')
            if '\x00' in content:
                raise ValidationError('工作区文本无效。')
            # Every anchor refers to the original version, avoiding chained replacements.
            replacements = []
            for edit in edits:
                start = content.find(edit['old'])
                if start < 0 or content.find(edit['old'], start + 1) >= 0:
                    raise WorkspaceConflict('局部编辑锚点不存在或不唯一，请补充上下文并重新读取。')
                replacements.append((start, start + len(edit['old']), edit['new']))
            replacements.sort(key=lambda item: item[0])
            if any(left[1] > right[0] for left, right in zip(replacements, replacements[1:])):
                raise ValidationError('局部编辑锚点不能重叠。')
            for start, end, replacement in reversed(replacements):
                content = content[:start] + replacement + content[end:]
            result = content.encode('utf-8')
        except UnicodeError as exc:
            raise ValidationError('工作区文本必须是有效 UTF-8。') from exc
        if len(result) > TEXT_LIMIT:
            raise ValidationError('文本不能超过 2 MB。')
        yield result

    return commit_file(session, path, chunks, expected_version, request_id, digest,
                       check_authorization=check_authorization, replacement_guard=replacement_guard)
