from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from overbae.api.scoping import project_ids_for
from overbae.models import Project
from overbae.services import project_setup


class ProjectSetupSerializer(serializers.Serializer):
    scanned = serializers.BooleanField()
    dataset = serializers.BooleanField()
    eval_set = serializers.BooleanField()
    trained = serializers.BooleanField()
    deployed = serializers.BooleanField()


class ProjectSetupView(APIView):
    @extend_schema(
        summary="Get the project's setup stage for Home",
        parameters=[
            OpenApiParameter(
                name="project", location=OpenApiParameter.QUERY, type=str, required=True
            )
        ],
        responses={200: ProjectSetupSerializer},
    )
    def get(self, request):
        project_id = str(request.query_params.get("project") or "")
        if project_id not in {str(p) for p in project_ids_for(request.user, request.auth)}:
            raise NotFound
        found = project_setup.setup(Project.objects.get(pk=project_id))
        return Response(ProjectSetupSerializer(found).data)
