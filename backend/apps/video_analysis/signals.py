import shutil

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from . import media
from .models import VideoAnalysisJob


@receiver(post_delete, sender=VideoAnalysisJob)
def remove_private_files(sender, instance, **kwargs):
    directory = media.root() / str(instance.pk)
    transaction.on_commit(lambda: shutil.rmtree(directory, ignore_errors=True))
