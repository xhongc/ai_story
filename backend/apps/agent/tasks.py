from celery import shared_task

from .services.generation import execute_generation


@shared_task(name='apps.agent.tasks.generate_workspace_media', acks_late=False,
             soft_time_limit=1200, time_limit=1230)
def generate_workspace_media(job_id):
    execute_generation(job_id)


@shared_task(name='apps.agent.tasks.execute_workspace_agent', acks_late=False,
             soft_time_limit=7100, time_limit=7200, ignore_result=True)
def execute_workspace_agent(user_id, scope_key, run_id):
    from .services.workspace_run import execute_workspace_run
    execute_workspace_run(user_id, scope_key, run_id)
