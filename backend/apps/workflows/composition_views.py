"""HTTP adapters for server-backed editing documents."""
from rest_framework.response import Response

from .state_views import StateAPIView
from .state_service import owned_canvas
from .composition_service import read_composition, read_composition_history, read_composition_version, save_composition


class CompositionView(StateAPIView):
    def get(self, request, canvas_id):
        return Response(read_composition(request.user, canvas_id))

    def post(self, request, canvas_id):
        return Response(save_composition(request.user, canvas_id, request.data, creating=True), status=201)

    def put(self, request, canvas_id):
        return Response(save_composition(request.user, canvas_id, request.data))


class CompositionVersionsView(StateAPIView):
    def get(self, request, canvas_id, revision=None):
        if revision is None:
            return Response(read_composition_history(request.user, canvas_id, saved_only=True))
        return Response(read_composition_version(request.user, canvas_id, revision))


class CompositionRenderView(StateAPIView):
    def get(self, request, canvas_id):
        from apps.agent.models import WorkspaceSession
        from .composition_render import render_receipt
        from .models import CompositionRender

        canvas = owned_canvas(request.user, canvas_id)
        workspaces = WorkspaceSession.objects.filter(user=request.user, project_id=canvas.project_id)
        latest = CompositionRender.objects.filter(canvas=canvas, workspace__in=workspaces).order_by(
            '-updated_at', '-pk',
        ).first()
        return Response({
            'render': render_receipt(latest) if latest else None,
            'workspace_ids': list(workspaces.order_by('pk').values_list('pk', flat=True)),
        })

    def post(self, request, canvas_id):
        from .composition_render import submit_render
        return Response(submit_render(request.user, canvas_id, request.data), status=202)


class CompositionRenderDetailView(StateAPIView):
    def get(self, request, canvas_id, render_id):
        from .composition_render import read_render
        return Response(read_render(request.user, canvas_id, render_id))


class CompositionRenderCheckView(StateAPIView):
    def post(self, request, canvas_id, render_id):
        from .composition_render import confirm_render_review

        return Response(confirm_render_review(request.user, canvas_id, render_id, request.data))

    def get(self, request, canvas_id, render_id):
        from .composition_render import check_render_artifact
        response = Response(check_render_artifact(request.user, canvas_id, render_id))
        response['Cache-Control'] = 'private, no-store'
        return response


class CompositionHistoryView(StateAPIView):
    def get(self, request, canvas_id):
        return Response(read_composition_history(request.user, canvas_id))


class CompositionAssetsView(StateAPIView):
    def get(self, request, canvas_id):
        from .composition_service import composition_assets
        from .media_facts import verified_asset_facts
        canvas = owned_canvas(request.user, canvas_id)
        assets = composition_assets(canvas)
        return Response({'schema_version': 1, 'assets': assets,
                         'verified_metadata': verified_asset_facts(canvas, assets)})


class CompositionManifestView(StateAPIView):
    def post(self, request, canvas_id):
        from .production_continuity import delivery_manifest
        return Response(delivery_manifest(request.user, canvas_id, request.data.get('base_revision')))


class CompositionMediaFactsView(StateAPIView):
    def post(self, request, canvas_id):
        from .media_facts import inspect_workspace_media
        asset_id = request.data.get('asset_id')
        from rest_framework.exceptions import ValidationError
        if not isinstance(asset_id, str) or len(asset_id) > 200:
            raise ValidationError('需要素材目录中的 asset_id')
        return Response(inspect_workspace_media(request.user, canvas_id, asset_id))


class CompositionMediaFrameView(StateAPIView):
    def post(self, request, canvas_id):
        from django.http import HttpResponse
        from rest_framework.exceptions import ValidationError
        from .media_facts import extract_workspace_frame

        asset_id = request.data.get('asset_id')
        if not isinstance(asset_id, str) or not asset_id or len(asset_id) > 200:
            raise ValidationError('需要素材目录中的 asset_id')
        png, revision = extract_workspace_frame(request.user, canvas_id, asset_id, request.data.get('seconds'))
        response = HttpResponse(png, content_type='image/png')
        response['X-Source-Version'] = revision
        response['Cache-Control'] = 'private, no-store'
        return response


class CompositionTranscriptView(StateAPIView):
    def post(self, request, canvas_id):
        from rest_framework.exceptions import ValidationError
        from .media_facts import transcribe_workspace_media

        asset_id = request.data.get('asset_id')
        if set(request.data) != {'asset_id'} or not isinstance(asset_id, str) or not 1 <= len(asset_id) <= 200:
            raise ValidationError('需要素材目录中的 asset_id。')
        return Response(transcribe_workspace_media(request.user, canvas_id, asset_id))


class StoryboardImpactView(StateAPIView):
    def post(self, request, canvas_id):
        from .production_continuity import storyboard_impact
        return Response(storyboard_impact(request.user, canvas_id, request.data))


class ProductionCatalogView(StateAPIView):
    def get(self, request, canvas_id):
        from apps.projects.production_catalog import read_production_catalog
        response = Response(read_production_catalog(request.user, canvas_id))
        response['Cache-Control'] = 'private, no-store'
        return response


class CompositionAgentView(StateAPIView):
    """Compatibility endpoint: editing is always available to the owner."""
    def get(self, request, canvas_id):
        owned_canvas(request.user, canvas_id)
        return Response({'enabled': True})

    def post(self, request, canvas_id):
        from rest_framework.exceptions import ValidationError
        owned_canvas(request.user, canvas_id)
        if request.data.get('enabled') is not True:
            raise ValidationError('AI 默认可编辑当前剪辑，无需设置授权开关')
        return Response({'enabled': True})
