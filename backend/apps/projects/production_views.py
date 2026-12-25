from rest_framework.response import Response

from apps.workflows.state_views import StateAPIView
from . import production_service as service


class ProductionView(StateAPIView):
    def get(self, request, canvas_id):
        response = Response(service.read_production(request.user, canvas_id))
        response["Cache-Control"] = "private, no-store"
        return response


class ProductionBriefView(StateAPIView):
    def put(self, request, canvas_id):
        return Response(service.save_brief(request.user, canvas_id, request.data))


class ProductionBriefValidateView(StateAPIView):
    def post(self, request, canvas_id):
        return Response(
            service.save_brief(request.user, canvas_id, request.data, validate=True)
        )


class ProductionReviewView(StateAPIView):
    def post(self, request, canvas_id):
        return Response(service.review(request.user, canvas_id, request.data))


class ProductionAssessmentView(StateAPIView):
    def post(self, request, canvas_id):
        return Response(service.assess(request.user, canvas_id, request.data))


class ProductionAcceptanceView(StateAPIView):
    def post(self, request, canvas_id):
        return Response(service.accept_delivery(request.user, canvas_id, request.data))
