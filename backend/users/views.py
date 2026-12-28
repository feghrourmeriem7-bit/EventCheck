from django.db import IntegrityError
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers as drf_serializers
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView

from users.serializers import LoginSerializer, RegisterSerializer, UserSerializer


_AUTH_ERROR_RESPONSE = inline_serializer(
    "AuthErrorDetail",
    {"detail": drf_serializers.CharField()},
)

_JWT_AUTH_ERROR_SCHEMA = {
    "type": "object",
    "description": (
        "Missing credentials return only detail. Invalid or malformed Bearer "
        "tokens also include code, and invalid tokens may include messages."
    ),
    "properties": {
        "detail": {"type": "string"},
        "code": {"type": "string"},
        "messages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "token_class": {"type": "string"},
                    "token_type": {"type": "string"},
                    "message": {"type": "string"},
                },
                "required": ["token_class", "token_type", "message"],
            },
        },
    },
    "required": ["detail"],
}

_TOKEN_REFRESH_ERROR_SCHEMA = {
    "type": "object",
    "description": (
        "HTTP 401 responses include both detail and code for inactive "
        "accounts, invalid refresh tokens, and expired refresh tokens."
    ),
    "properties": {
        "detail": {"type": "string"},
        "code": {"type": "string"},
    },
    "required": ["detail"],
}

_LOGIN_RESPONSE = inline_serializer(
    "LoginResponse",
    {
        "access": drf_serializers.CharField(),
        "refresh": drf_serializers.CharField(),
        "user": UserSerializer(),
    },
)

_TOKEN_REFRESH_REQUEST = inline_serializer(
    "TokenRefreshRequest",
    {"refresh": drf_serializers.CharField()},
)

_TOKEN_REFRESH_RESPONSE = inline_serializer(
    "TokenRefreshResponse",
    {"access": drf_serializers.CharField()},
)


def _validation_error_response(description):
    return OpenApiResponse(
        description=description,
        response=OpenApiTypes.OBJECT,
    )


@extend_schema(
    operation_id="auth_register",
    tags=["Auth"],
    summary="Register a student account",
    description=(
        "Register a new STUDENT account with email and password. "
        "The role and staff flags are assigned by the server and are never "
        "taken from the request."
    ),
    auth=[],
    request=RegisterSerializer,
    responses={
        201: UserSerializer,
        400: _validation_error_response(
            description=(
                "Invalid registration data, duplicate email, weak password, "
                "or malformed request body."
            )
        ),
    },
)
@api_view(["POST"])
@permission_classes([AllowAny])
def register(request):
    """Register a new STUDENT account with email and password."""
    serializer = RegisterSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        user = serializer.save()
    except IntegrityError:
        return Response(
            {"email": ["A user with this email already exists."]},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return Response(UserSerializer(user).data, status=status.HTTP_201_CREATED)


@extend_schema(
    operation_id="auth_login",
    tags=["Auth"],
    summary="Log in with email and password",
    description=(
        "Authenticate with email and password and return a JWT access token, "
        "a JWT refresh token, and the safe user profile."
    ),
    auth=[],
    request=LoginSerializer,
    responses={
        200: _LOGIN_RESPONSE,
        400: _validation_error_response(
            description=(
                "Missing or invalid email or password field, or malformed "
                "request body."
            )
        ),
        401: OpenApiResponse(
            description="Invalid email or password, or inactive account.",
            response=_AUTH_ERROR_RESPONSE,
        ),
    },
)
@api_view(["POST"])
@permission_classes([AllowAny])
def login(request):
    """Authenticate with email and password and return JWT tokens plus safe user info."""
    serializer = LoginSerializer(data=request.data, context={"request": request})
    serializer.is_valid(raise_exception=True)
    user = serializer.validated_data["user"]
    refresh = RefreshToken.for_user(user)
    return Response(
        {
            "access": str(refresh.access_token),
            "refresh": str(refresh),
            "user": UserSerializer(user).data,
        },
        status=status.HTTP_200_OK,
    )


@extend_schema(
    operation_id="auth_me_retrieve",
    tags=["Auth"],
    summary="Retrieve the authenticated user",
    description="Return the safe profile of the authenticated user.",
    responses={
        200: UserSerializer,
        401: OpenApiResponse(
            description=(
                "Authentication credentials were not provided or are invalid."
            ),
            response=_JWT_AUTH_ERROR_SCHEMA,
        ),
    },
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def me(request):
    """Return the authenticated user's safe profile."""
    return Response(UserSerializer(request.user).data, status=status.HTTP_200_OK)


class EventCheckTokenRefreshView(TokenRefreshView):
    """Refresh an access token using the existing SimpleJWT behavior."""

    @extend_schema(
        operation_id="auth_token_refresh",
        tags=["Auth"],
        summary="Refresh an access token",
        description=(
            "Exchange a valid refresh token for a new access token. "
            "Refresh token rotation is disabled, so the response contains "
            "only a new access token."
        ),
        auth=[],
        request=_TOKEN_REFRESH_REQUEST,
        responses={
            200: _TOKEN_REFRESH_RESPONSE,
            400: _validation_error_response(
                description=(
                    "The refresh field is missing or not a string, or the "
                    "request body is malformed."
                )
            ),
            401: OpenApiResponse(
                description=(
                    "The refresh token is invalid or expired, or the account "
                    "is inactive."
                ),
                response=_TOKEN_REFRESH_ERROR_SCHEMA,
            ),
        },
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)
