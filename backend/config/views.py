from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response


_HEALTH_RESPONSE = inline_serializer(
    "HealthResponse",
    {"status": serializers.ChoiceField(choices=["ok"])},
)


@extend_schema(
    operation_id="health_retrieve",
    tags=["Health"],
    summary="Health check",
    description="Report that the API process is running.",
    auth=[],
    responses={200: _HEALTH_RESPONSE},
)
@api_view(["GET"])
@permission_classes([AllowAny])
def health(request):
    """Report that the API process is running."""
    return Response({"status": "ok"})
