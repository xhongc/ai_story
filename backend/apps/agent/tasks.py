from celery import shared_task

from .services.canvas_run import RUN_HARD_LIMIT_SECONDS
from .services.generation import execute_generation, reconcile_media_generations


@shared_task(name='apps.agent.tasks.generate_workspace_media', acks_late=False,
             soft_time_limit=1200, time_limit=1230)
def generate_workspace_media(job_id):
    execute_generation(job_id)


@shared_task(ignore_result=True)
def reconcile_workspace_media():
    reconcile_media_generations()


@shared_task(name='apps.agent.tasks.execute_workspace_agent', acks_late=False,
             soft_time_limit=7100, time_limit=7200, ignore_result=True)
def execute_workspace_agent(user_id, scope_key, run_id):
    from .services.workspace_run import execute_workspace_run
    execute_workspace_run(user_id, scope_key, run_id)


@shared_task(name='apps.agent.tasks.execute_canvas_agent', ignore_result=True,
             soft_time_limit=3500, time_limit=RUN_HARD_LIMIT_SECONDS)
def execute_canvas_agent(run_id):
    from .services.canvas_run import execute_background_run
    execute_background_run(run_id)


@shared_task(ignore_result=True)
def expire_canvas_agent_runs():
    from .services.canvas_run import expire_background_runs
    expire_background_runs()


@shared_task(ignore_result=True)
def prune_canvas_agent_events():
    from django.conf import settings
    from django.core.management import call_command

    if settings.AGENT_EVENT_PRUNE_ENABLED:
        call_command('prune_agent_events', days=30, limit=5000, apply=True)
