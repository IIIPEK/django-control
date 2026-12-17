from __future__ import annotations

import re

from django.db.models import Prefetch, Q
from django.http import HttpResponseNotModified, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from control.api.auth import require_config_api_key
from control.api.credential_services import build_credentials, build_mail_credentials
from control.api.services import build_effective_config
from control.api.sql_catalog_services import build_sql_catalog
from control.models import (
    ApiCredential,
    ParameterDefinition,
    ParameterValue,
    SqlQuery,
    SqlQueryPublication,
)


SERVICE_RE = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
ENVIRONMENTS = {value for value, _label in ParameterValue.Environment.choices}


def _requested_services(raw_services: list[str]) -> list[str]:
    services = {
        service.strip().lower()
        for raw_service in raw_services
        for service in raw_service.split(',')
        if service.strip()
    }
    if not services:
        raise ValueError('At least one service query parameter is required.')
    if len(services) > 20:
        raise ValueError('No more than 20 services can be requested.')
    invalid = sorted(
        service
        for service in services
        if len(service) > 64 or SERVICE_RE.fullmatch(service) is None
    )
    if invalid:
        raise ValueError('Service names must use lowercase letters, digits, and dashes.')
    return sorted(services)


@require_config_api_key
@require_http_methods(['GET', 'HEAD'])
def effective_config(request, environment: str):
    if environment not in ENVIRONMENTS:
        return JsonResponse({'detail': 'Unknown environment.'}, status=404)

    try:
        services = _requested_services(request.GET.getlist('service'))
    except ValueError as exc:
        return JsonResponse({'detail': str(exc)}, status=400)

    effective_values = ParameterValue.objects.filter(
        environment=environment,
        is_active=True,
    ).only('definition_id', 'value')
    definitions = list(
        ParameterDefinition.objects.filter(
            service__in=services,
            source=ParameterDefinition.Source.DATABASE,
            is_secret=False,
            is_active=True,
        )
        .prefetch_related(
            Prefetch(
                'values',
                queryset=effective_values,
                to_attr='effective_values',
            )
        )
        .order_by('service', 'key')
    )

    known_services = {definition.service for definition in definitions}
    unknown_services = sorted(set(services) - known_services)
    if unknown_services:
        return JsonResponse(
            {
                'detail': 'Unknown or inactive service.',
                'services': unknown_services,
            },
            status=404,
        )

    payload = build_effective_config(
        definitions,
        environment=environment,
        services=services,
    )
    etag = f'"{payload["version"]}"'
    if request.headers.get('If-None-Match') == etag:
        response = HttpResponseNotModified()
    else:
        response = JsonResponse(payload, json_dumps_params={'ensure_ascii': False})

    response['ETag'] = etag
    response['Cache-Control'] = 'private, no-cache'
    response['Vary'] = 'Authorization'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_config_api_key
@require_http_methods(['GET', 'HEAD'])
def credentials(request, environment: str):
    return _credentials_response(request, environment)


@require_config_api_key
@require_http_methods(['GET', 'HEAD'])
def mail_credentials(request, environment: str):
    return _credentials_response(
        request,
        environment,
        required_scope=ApiCredential.Scope.MAIL_API,
    )


@require_config_api_key
@require_http_methods(['GET', 'HEAD'])
def sql_catalog(request, environment: str):
    if environment not in ENVIRONMENTS:
        return JsonResponse({'detail': 'Unknown environment.'}, status=404)

    publications = list(
        SqlQueryPublication.objects.filter(
            environment=environment,
            is_enabled=True,
            query__status=SqlQuery.Status.ACTIVE,
            query__category__is_active=True,
        )
        .select_related(
            'query__category',
            'query__deprecated_by',
            'revision',
        )
        .prefetch_related(
            'query__profile_grants__profile',
            'query__step_links__child',
        )
        .order_by('query__key')
    )
    definitions = ParameterDefinition.objects.filter(
        service='sql-query', key__in=[
            'MONITOR_DEFAULT_ENGINE', 'MONITOR_DEFAULT_DATABASE', 'MONITOR_DATABASES',
            'MONITOR_SQLANY_ENABLED', 'MONITOR_POSTGRES_ENABLED',
        ], is_active=True,
    ).prefetch_related(Prefetch(
        'values', to_attr='effective_values',
        queryset=ParameterValue.objects.filter(environment=environment, is_active=True),
    ))
    settings = build_effective_config(definitions, environment=environment, services=['sql-query'])
    payload = build_sql_catalog(
        publications, environment=environment, monitor=settings['values']['sql-query'],
    )
    etag = f'"{payload["version"]}"'
    if request.headers.get('If-None-Match') == etag:
        response = HttpResponseNotModified()
    else:
        response = JsonResponse(payload, json_dumps_params={'ensure_ascii': False})

    response['ETag'] = etag
    response['Cache-Control'] = 'private, no-cache'
    response['Vary'] = 'Authorization'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _credentials_response(
    request,
    environment: str,
    *,
    required_scope: str | None = None,
):
    if environment not in ENVIRONMENTS:
        return JsonResponse({'detail': 'Unknown environment.'}, status=404)

    credential_values = list(
        ApiCredential.objects.filter(
            environment=environment,
            is_active=True,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .select_related('mail_policy')
        .prefetch_related('access_roles__scopes', 'sql_profiles')
        .order_by('key_id')
    )
    if required_scope is not None:
        credential_values = [
            credential
            for credential in credential_values
            if required_scope in credential.scopes
        ]
    payload = (
        build_mail_credentials(credential_values)
        if required_scope == ApiCredential.Scope.MAIL_API
        else build_credentials(credential_values)
    )
    payload['environment'] = environment
    etag = f'"{payload["version"]}"'
    if request.headers.get('If-None-Match') == etag:
        response = HttpResponseNotModified()
    else:
        response = JsonResponse(payload, json_dumps_params={'ensure_ascii': False})

    response['ETag'] = etag
    response['Cache-Control'] = 'private, no-cache'
    response['Vary'] = 'Authorization'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
