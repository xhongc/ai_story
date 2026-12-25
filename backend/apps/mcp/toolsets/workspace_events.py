"""Read/replay media events and wait on the tool side, without extending a run grant."""
import time
from rest_framework.exceptions import APIException

from apps.agent.services.generation import authorized_session
from apps.agent.services.media_events import event_page, MediaWakeup
from apps.mcp.errors import MCPToolError


def read(arguments, *, wait=False):
    allowed = {'session_token', 'after'} | ({'wait_seconds'} if wait else set())
    if set(arguments) - allowed:
        raise MCPToolError('事件查询包含未知字段。')
    seconds = arguments.get('wait_seconds', 20) if wait else 0
    if type(seconds) is not int or not 0 <= seconds <= 20:
        raise MCPToolError('wait_seconds 必须为 0 到 20 的整数。')
    token = arguments.get('session_token')
    session, claims = authorized_session(token, submitting=wait)
    run_id = claims.get('run_id')
    if not run_id:
        raise MCPToolError('事件查询需要当前轮次授权。')
    after = arguments.get('after', '0')
    deadline = time.monotonic() + seconds
    try:
        page = event_page(session, after, run_id=run_id)
        if wait and not page['events'] and seconds:
            with MediaWakeup(session.pk) as wakeup:
                while not page['events'] and time.monotonic() < deadline:
                    wakeup.wait(min(5, max(0, deadline - time.monotonic())))
                    session, _ = authorized_session(token, submitting=True)
                    page = event_page(session, after, run_id=run_id)
        return {**page, 'subscription': 'closed', 'guidance': {'next_steps': [
            '按事件 id 去重，并保存 next_cursor 续读；has_more 时立即续页。事件不授予新的执行权限。',
            '无事件仅表示等待窗口内没有新记录，不表示任务完成；查询具体结果使用原 job_id。',
        ]}}
    except APIException as exc:
        raise MCPToolError(str(exc.detail)) from exc


BASE = {'session_token': {'type': 'string', 'description': '本轮 media_session_token。'},
        'after': {'type': 'string', 'description': '上次 next_cursor，首次为0。'}}
TOOL_DEFINITIONS = [{
    'name': 'workspace.' + name, 'description': description,
    'inputSchema': {'type': 'object', 'additionalProperties': False, 'required': ['session_token'],
                    'properties': {**BASE, **({'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 20}} if wait else {})}},
    'handler': lambda arguments, wait=wait: read(arguments, wait=wait),
} for name, description, wait in [
    ('read_media_events', '读取本轮媒体任务的可靠状态事件，支持游标重放；不启动生成。', False),
    ('wait_media_events', '在工具端等待本轮媒体事件，最多20秒；超时、授权结束或断开后释放订阅，不自动重提任务。', True),
]]
