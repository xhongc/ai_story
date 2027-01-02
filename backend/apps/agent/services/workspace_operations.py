"""Shared, journaled workspace organization and bounded read services."""
import hashlib
import json
import os
import uuid
from contextlib import contextmanager, nullcontext

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.agent.models import WorkspaceFileCommit
from . import workspace as fs


def commits(session):
    rows = WorkspaceFileCommit.objects.filter(session__user_id=session.user_id)
    return rows.filter(session__project_id=session.project_id) if session.project_id else rows.filter(session=session)


def operation_receipt(session, request_id):
    try:
        identity = uuid.UUID(str(request_id))
    except ValueError as exc:
        raise ValidationError('request_id 必须是 UUID。') from exc
    rows = list(commits(session).filter(request_id=identity)[:2])
    if len(rows) > 1:
        raise fs.WorkspaceConflict('多个会话使用了相同请求 ID，请在原会话查询。')
    if not rows:
        return {'request_id': str(identity), 'status': 'not_found', 'receipt': None}
    return {'request_id': str(identity), 'status': 'committed' if rows[0].receipt else 'pending',
            'receipt': rows[0].receipt or None}


def journal(session, request_id, fields):
    try:
        identity = uuid.UUID(str(request_id))
    except ValueError as exc:
        raise ValidationError('request_id 必须是 UUID。') from exc
    digest = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
    row, _ = WorkspaceFileCommit.objects.get_or_create(session=session, request_id=identity,
                                                       defaults={'fingerprint': digest})
    if row.fingerprint != digest:
        raise fs.WorkspaceConflict('request_id 已用于不同的文件提交。')
    return row


@contextmanager
def trash_fd(session):
    root = fs.workspace_fd(session)
    try:
        try:
            os.mkdir('.recycle-bin', 0o700, dir_fd=root)
        except FileExistsError:
            pass
        child = os.open('.recycle-bin', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            yield child
        finally:
            os.close(child)
    finally:
        os.close(root)


def identity(info):
    return {'inode': info.st_ino, 'device': info.st_dev}


def rename_without_overwrite(source, name, destination, target):
    """Linux no-replace rename preserves directories and closes the preflight race."""
    import ctypes
    import errno

    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, 'renameat2', None)
    if rename is None:
        raise ValidationError('当前平台不支持安全恢复文件。')
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(source, os.fsencode(name), destination, os.fsencode(target), 1) != 0:
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise fs.WorkspaceConflict('目标位置已有同名文件或目录。')
        raise OSError(code, os.strerror(code))


def recycle_entry(session, path, expected_version, commit, *, files_only=False,
                  check_authorization=None, replacement_guard=None):
    """Caller owns filesystem lock. Legacy deletion journals remain on their old path."""
    if commit.receipt:
        return commit.receipt
    marker = str(commit.pk)
    with trash_fd(session) as trash:
        try:
            moved = os.stat(marker, dir_fd=trash, follow_symlinks=False)
        except FileNotFoundError:
            moved = None
        if moved is None:
            with fs.parent_fd(session, path) as (parent, name):
                entry, info = fs.target_entry(parent, name, path, include_descendants=True)
                if not entry or entry['version'] != expected_version:
                    raise fs.WorkspaceConflict()
                if files_only and entry['kind'] != 'file':
                    raise ValidationError('此工具只能删除单个文件，不能删除目录。')
                if check_authorization:
                    check_authorization()
                commit.staged = {'trash_format': 1, 'identity': identity(info), 'entry': entry,
                                 'deleted_at': timezone.now().isoformat()}
                commit.save(update_fields=['staged'])
                with replacement_guard() if replacement_guard else nullcontext():
                    current, info = fs.target_entry(parent, name, path, include_descendants=True)
                    if not current or current['version'] != expected_version:
                        raise fs.WorkspaceConflict()
                    os.rename(name, marker, src_dir_fd=parent, dst_dir_fd=trash)
                    os.fsync(parent)
                moved = os.stat(marker, dir_fd=trash, follow_symlinks=False)
        if identity(moved) != commit.staged.get('identity'):
            raise fs.WorkspaceConflict('回收站文件已变化。')
        os.fsync(trash)
        return fs.finalize_file_commit(commit, {
            'deleted': True, 'operation': 'delete', 'path': path, 'version': expected_version,
            'trash_id': str(commit.pk), 'recoverable': True,
            'deleted_at': commit.staged['deleted_at'], 'kind': commit.staged['entry']['kind'],
        })


def list_trash(session, before=None):
    rows = commits(session).filter(receipt__recoverable=True)
    if before is not None:
        try:
            before = int(before)
            if before < 1:
                raise ValueError()
        except (ValueError, TypeError) as exc:
            raise ValidationError('无效的回收站分页位置。') from exc
        rows = rows.filter(pk__lt=before)
    rows = list(rows.order_by('-pk')[:51])
    entries = []
    with trash_fd(session) as fd:
        for row in rows[:50]:
            try:
                current = os.stat(str(row.pk), dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if identity(current) == row.staged.get('identity'):
                entries.append(row.receipt)
    return {'entries': entries, 'next_before': str(rows[49].pk) if len(rows) > 50 else None}


@fs.file_transaction
def restore_entry(session, trash_id, request_id, destination=None, *,
                  check_authorization=None, replacement_guard=None):
    if check_authorization:
        check_authorization()
    try:
        deleted = commits(session).get(pk=int(trash_id), receipt__recoverable=True)
    except (ValueError, TypeError, WorkspaceFileCommit.DoesNotExist) as exc:
        raise ValidationError('回收站文件不存在。') from exc
    path = destination if destination is not None else deleted.receipt['path']
    fs.parts(path)
    row = journal(session, request_id, ['restore', str(deleted.pk), path])
    if row.receipt:
        return row.receipt
    with trash_fd(session) as trash, fs.parent_fd(session, path) as (parent, name):
        try:
            current = os.stat(str(deleted.pk), dir_fd=trash, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        try:
            target = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            target = None
        if current is None:
            if not row.staged or target is None or identity(target) != row.staged.get('identity'):
                raise fs.WorkspaceConflict('该文件已恢复或不可用，请刷新回收站。')
        else:
            if identity(current) != deleted.staged.get('identity'):
                raise fs.WorkspaceConflict('回收站文件已变化。')
            if target is not None:
                raise fs.WorkspaceConflict('原位置已有同名文件；请指定其他恢复路径。')
            row.staged = {'identity': identity(current)}
            row.save(update_fields=['staged'])
            with replacement_guard() if replacement_guard else nullcontext():
                if check_authorization:
                    check_authorization()
                rename_without_overwrite(trash, str(deleted.pk), parent, name)
        os.fsync(trash)
        os.fsync(parent)
        entry, _ = fs.target_entry(parent, name, path, include_descendants=True)
        return fs.finalize_file_commit(row, {**entry, 'operation': 'restore', 'restored': True,
                                             'trash_id': str(deleted.pk)})


@fs.file_transaction
def move_file(session, path, destination, expected_version, request_id, *,
              check_authorization=None, replacement_guard=None):
    fs.parts(path)
    fs.parts(destination)
    if not isinstance(expected_version, str) or not expected_version:
        raise ValidationError('移动文件需要当前版本。')
    if check_authorization:
        check_authorization()
    row = journal(session, request_id, ['move', path, destination, expected_version])
    if row.receipt:
        return row.receipt
    with fs.parent_fd(session, path) as (source, name), fs.parent_fd(session, destination) as (target, new_name):
        try:
            original = fs.file_info(source, name, path)
        except FileNotFoundError:
            original = None
        try:
            existing = fs.file_info(target, new_name, destination)
        except FileNotFoundError:
            existing = None
        if existing and row.staged and existing['version'] == row.staged['version']:
            if original and path != destination:
                if original['version'] != expected_version:
                    raise fs.WorkspaceConflict()
                with replacement_guard() if replacement_guard else nullcontext():
                    if check_authorization:
                        check_authorization()
                    os.unlink(name, dir_fd=source)
        else:
            if not original or original['version'] != expected_version or (existing and path != destination):
                raise fs.WorkspaceConflict('文件已变化或目标名称已存在。')
            row.staged = {**original, 'path': destination, 'name': new_name,
                          'previous_path': path, 'operation': 'rename'}
            row.save(update_fields=['staged'])
            with replacement_guard() if replacement_guard else nullcontext():
                if check_authorization:
                    check_authorization()
                if fs.file_info(source, name, path)['version'] != expected_version:
                    raise fs.WorkspaceConflict()
                if path != destination:
                    try:
                        os.link(name, new_name, src_dir_fd=source, dst_dir_fd=target, follow_symlinks=False)
                    except FileExistsError as exc:
                        raise fs.WorkspaceConflict('目标名称已存在。') from exc
                    os.unlink(name, dir_fd=source)
        os.fsync(source)
        os.fsync(target)
        result = {**fs.file_info(target, new_name, destination), 'previous_path': path, 'operation': 'rename'}
        return fs.finalize_file_commit(row, result, emit=path != destination)


def search_files(session, query, directory='', after=''):
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 200:
        raise ValidationError('搜索词长度应为 1 到 200 个字符。')
    fs.parts(directory, allow_root=True)
    fs.parts(after, allow_root=True)
    matches = []
    # Directory listing already enforces hidden-file exclusion and no symlink traversal.
    pending = [directory]
    scanned = 0
    while pending:
        current = pending.pop()
        cursor = None
        while True:
            page = fs.list_directory_page(session, current, after=cursor['next_after'] if cursor else '',
                                          directory_version=cursor['directory_version'] if cursor else None)
            for entry in page['entries']:
                scanned += 1
                if scanned > 10000:
                    raise ValidationError('搜索范围超过 10000 项，请指定更小目录。')
                if entry['kind'] == 'directory':
                    pending.append(entry['path'])
                if query.casefold() in entry['path'].casefold() and entry['path'] > after:
                    matches.append(entry)
            if not page['next_after']:
                break
            cursor = page
    matches.sort(key=lambda entry: entry['path'])
    return {'entries': matches[:50], 'next_after': matches[49]['path'] if len(matches) > 50 else None,
            'scanned': scanned}


def read_text_page(session, path, expected_version, offset=0, limit=16384):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 4 <= limit <= 65536:
        raise ValidationError('offset 必须为非负字节位置，limit 应为 4 到 65536。')
    handle, revision = fs.open_file(session, path)
    with handle:
        if revision != expected_version:
            raise fs.WorkspaceConflict()
        size = os.fstat(handle.fileno()).st_size
        if offset > size:
            raise ValidationError('读取位置超过文件末尾。')
        handle.seek(offset)
        raw = handle.read(limit + 1)
        data = raw[:limit]
        try:
            # A page never splits a UTF-8 code point; only our returned offset is a valid continuation.
            import codecs
            decoder = codecs.getincrementaldecoder('utf-8')()
            text = decoder.decode(data, final=offset + len(data) == size)
            buffered, _ = decoder.getstate()
            consumed = len(data) - len(buffered)
        except UnicodeError as exc:
            raise ValidationError('文件不是 UTF-8 文本或 offset 不是字符边界。') from exc
        if '\x00' in text:
            raise ValidationError('文件不是可读取的文本。')
        if fs.version(os.fstat(handle.fileno())) != revision:
            raise fs.WorkspaceConflict()
    next_offset = offset + consumed
    return {'path': path, 'version': revision, 'content': text, 'offset': offset,
            'next_offset': next_offset if next_offset < size else None, 'eof': next_offset == size}
