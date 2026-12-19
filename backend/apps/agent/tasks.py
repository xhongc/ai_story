from celery import shared_task

from .services.generation import execute_generation


@shared_task(name='apps.agent.tasks.generate_workspace_media', acks_late=False,
             soft_time_limit=1200, time_limit=1230)
def generate_workspace_media(job_id):
    execute_generation(job_id)
