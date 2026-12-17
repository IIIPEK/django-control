from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator, URLValidator
from django.db import models, transaction
from django.db.models import Max, Q
from django.db.models.functions import Lower


class ParameterCategory(models.Model):
    id = models.BigAutoField(primary_key=True)
    code = models.SlugField(max_length=64)
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ('sort_order', 'name')
        verbose_name = 'parameter category'
        verbose_name_plural = 'parameter categories'
        constraints = [
            models.UniqueConstraint(
                Lower('code'),
                name='uq_parameter_category_code_ci',
            ),
            models.CheckConstraint(
                condition=~Q(code=''),
                name='ck_parameter_category_code_set',
            ),
        ]

    def clean(self) -> None:
        super().clean()
        self.code = self.code.strip().lower()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class ParameterDefinition(models.Model):
    class DataType(models.TextChoices):
        STRING = 'string', 'String'
        INTEGER = 'integer', 'Integer'
        FLOAT = 'float', 'Float'
        BOOLEAN = 'boolean', 'Boolean'
        URL = 'url', 'URL'
        JSON = 'json', 'JSON'

    class Source(models.TextChoices):
        DATABASE = 'database', 'Database'
        ENVIRONMENT = 'env', 'Environment'
        DEFAULT = 'default', 'Default'

    id = models.BigAutoField(primary_key=True)
    category = models.ForeignKey(
        ParameterCategory,
        on_delete=models.PROTECT,
        related_name='definitions',
    )
    service = models.SlugField(max_length=64, db_index=True)
    key = models.CharField(max_length=128, db_index=True)
    label = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    data_type = models.CharField(max_length=16, choices=DataType.choices)
    default_value = models.JSONField(null=True, blank=True)
    validation_rules = models.JSONField(default=dict, blank=True)
    source = models.CharField(
        max_length=16,
        choices=Source.choices,
        default=Source.DATABASE,
    )
    is_secret = models.BooleanField(default=False)
    is_required = models.BooleanField(default=False)
    requires_restart = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True, db_index=True)
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('category__sort_order', 'sort_order', 'service', 'key')
        constraints = [
            models.UniqueConstraint(
                Lower('service'),
                Lower('key'),
                name='uq_parameter_definition_service_key_ci',
            ),
            models.CheckConstraint(
                condition=~Q(service=''),
                name='ck_parameter_definition_service_set',
            ),
            models.CheckConstraint(
                condition=~Q(key=''),
                name='ck_parameter_definition_key_set',
            ),
            models.CheckConstraint(
                condition=Q(is_secret=False) | Q(source='env'),
                name='ck_parameter_secret_uses_env',
            ),
        ]

    def clean(self) -> None:
        super().clean()
        self.service = self.service.strip().lower()
        self.key = self.key.strip().upper()

        errors: dict[str, str] = {}
        if not isinstance(self.validation_rules, dict):
            errors['validation_rules'] = 'Validation rules must be a JSON object.'
        if self.is_secret and self.source != self.Source.ENVIRONMENT:
            errors['source'] = 'Secret parameters must use the environment source.'
        if self.is_secret and self.default_value is not None:
            errors['default_value'] = 'Secret parameters cannot have a default value.'
        if self.source == self.Source.DEFAULT and self.default_value is None:
            errors['default_value'] = 'Default-sourced parameters must have a default value.'
        if self.default_value is not None:
            try:
                validate_parameter_value(
                    self.default_value,
                    self.data_type,
                    self.validation_rules if isinstance(self.validation_rules, dict) else {},
                )
            except ValidationError as exc:
                errors['default_value'] = '; '.join(exc.messages)
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.service}: {self.key}'


class ParameterValue(models.Model):
    class Environment(models.TextChoices):
        DEVELOPMENT = 'development', 'Development'
        STAGING = 'staging', 'Staging'
        PRODUCTION = 'production', 'Production'

    id = models.BigAutoField(primary_key=True)
    definition = models.ForeignKey(
        ParameterDefinition,
        on_delete=models.PROTECT,
        related_name='values',
    )
    environment = models.CharField(
        max_length=16,
        choices=Environment.choices,
        db_index=True,
    )
    value = models.JSONField()
    is_active = models.BooleanField(default=True, db_index=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_parameter_values',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ('definition__service', 'definition__key', 'environment')
        constraints = [
            models.UniqueConstraint(
                fields=('definition', 'environment'),
                name='uq_parameter_value_definition_env',
            ),
        ]

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        if self.definition.source != ParameterDefinition.Source.DATABASE:
            errors['definition'] = 'Only database-sourced parameters can have stored values.'
        if self.definition.is_secret:
            errors['definition'] = 'Secret parameters cannot have stored values.'
        try:
            validate_parameter_value(
                self.value,
                self.definition.data_type,
                self.definition.validation_rules,
            )
        except ValidationError as exc:
            errors['value'] = '; '.join(exc.messages)
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        using = kwargs.get('using') or self._state.db or 'default'

        with transaction.atomic(using=using):
            previous_value: Any = None
            change_comment = ''
            record_change = self._state.adding
            if not self._state.adding:
                previous = (
                    type(self).objects.using(using).select_for_update().get(pk=self.pk)
                )
                identity_errors: dict[str, str] = {}
                if previous.definition_id != self.definition_id:
                    identity_errors['definition'] = 'Definition cannot be changed after creation.'
                if previous.environment != self.environment:
                    identity_errors['environment'] = 'Environment cannot be changed after creation.'
                if identity_errors:
                    raise ValidationError(identity_errors)
                previous_value = previous.value
                record_change = previous.value != self.value or previous.is_active != self.is_active
                if previous.is_active != self.is_active:
                    change_comment = (
                        f'Activation changed from {previous.is_active} to {self.is_active}.'
                    )

            super().save(*args, **kwargs)

            if record_change:
                last_revision = (
                    ParameterChange.objects.using(using)
                    .filter(
                        definition=self.definition,
                        environment=self.environment,
                    )
                    .aggregate(value=Max('revision'))['value']
                    or 0
                )
                ParameterChange.objects.using(using).create(
                    definition=self.definition,
                    environment=self.environment,
                    revision=last_revision + 1,
                    old_value=previous_value,
                    new_value=self.value,
                    changed_by=self.updated_by,
                    comment=change_comment,
                )

    def __str__(self) -> str:
        return f'{self.definition} [{self.environment}]'


class ParameterChange(models.Model):
    id = models.BigAutoField(primary_key=True)
    definition = models.ForeignKey(
        ParameterDefinition,
        on_delete=models.PROTECT,
        related_name='changes',
    )
    environment = models.CharField(
        max_length=16,
        choices=ParameterValue.Environment.choices,
        db_index=True,
    )
    revision = models.PositiveBigIntegerField()
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='parameter_changes',
    )
    changed_at = models.DateTimeField(auto_now_add=True, db_index=True)
    comment = models.TextField(blank=True)

    class Meta:
        ordering = ('-changed_at', '-revision')
        constraints = [
            models.UniqueConstraint(
                fields=('definition', 'environment', 'revision'),
                name='uq_parameter_change_revision',
            ),
        ]
        indexes = [
            models.Index(
                fields=('definition', 'environment', '-changed_at'),
                name='control_chg_history_idx',
            ),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError('Parameter change history is immutable.')
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> None:
        raise ValidationError('Parameter change history cannot be deleted.')

    def __str__(self) -> str:
        return f'{self.definition} [{self.environment}] r{self.revision}'


API_KEY_HASH_ALGORITHM = 'sha256'
API_KEY_MIN_LENGTH = 32
MAIL_AGENT_PERMISSIONS = (
    ('mail.read', 'Read mail'),
    ('mail.mark_read', 'Mark mail as read'),
    ('drafts.create', 'Create drafts'),
    ('mail.send', 'Send mail'),
    ('mail.workflow', 'Run mail workflow'),
)
MAIL_AGENT_PERMISSION_CODES = frozenset(code for code, _label in MAIL_AGENT_PERMISSIONS)
TEAMS_POLICY_LIST_FIELDS = (
    'allowed_user_ids',
    'allowed_user_principals',
    'allowed_team_ids',
    'allowed_channel_ids',
    'allowed_chat_ids',
)
TEAMS_POLICY_FIELDS = frozenset((*TEAMS_POLICY_LIST_FIELDS, 'max_days_back'))


def api_key_digest(raw_key: str) -> str:
    value = raw_key.strip()
    if len(value) < API_KEY_MIN_LENGTH:
        raise ValidationError(
            f'API keys must contain at least {API_KEY_MIN_LENGTH} characters.'
        )
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def generate_api_key() -> str:
    return f'api_{secrets.token_urlsafe(32)}'


class ApiScope(models.Model):
    id = models.BigAutoField(primary_key=True)
    code = models.CharField(max_length=128)
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('code',)
        constraints = [
            models.UniqueConstraint(Lower('code'), name='uq_api_scope_code_ci'),
            models.CheckConstraint(condition=~Q(code=''), name='ck_api_scope_code_set'),
        ]

    def clean(self) -> None:
        super().clean()
        self.code = self.code.strip().lower()
        self.name = self.name.strip()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.code


class AccessRole(models.Model):
    id = models.BigAutoField(primary_key=True)
    code = models.SlugField(max_length=64)
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    scopes = models.ManyToManyField(
        ApiScope,
        through='AccessRoleScope',
        related_name='access_roles',
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('code',)
        constraints = [
            models.UniqueConstraint(Lower('code'), name='uq_access_role_code_ci'),
            models.CheckConstraint(condition=~Q(code=''), name='ck_access_role_code_set'),
        ]

    def clean(self) -> None:
        super().clean()
        self.code = self.code.strip().lower()
        self.name = self.name.strip()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class AccessRoleScope(models.Model):
    id = models.BigAutoField(primary_key=True)
    role = models.ForeignKey(
        AccessRole,
        on_delete=models.CASCADE,
        related_name='scope_links',
    )
    scope = models.ForeignKey(
        ApiScope,
        on_delete=models.PROTECT,
        related_name='role_links',
    )

    class Meta:
        ordering = ('role__code', 'scope__code')
        constraints = [
            models.UniqueConstraint(
                fields=('role', 'scope'),
                name='uq_access_role_scope',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.role.code}: {self.scope.code}'


class ApiCredential(models.Model):
    class Role(models.TextChoices):
        CLIENT = 'client', 'Client'
        AGENT = 'agent', 'Agent'
        ADMIN = 'admin', 'Administrator'

    class Scope:
        MAIL_API = 'mail.api'
        SQL_QUERY = 'sql.query'
        SQL_CATALOG_READ = 'sql.catalog.read'
        SQL_QUERY_EXECUTE = 'sql.query.execute'
        SQL_QUERY_UPLOAD = 'sql.query.upload'
        VOICE_TRANSCRIBE = 'voice.transcribe'
        DIARIZATION_RUN = 'diarization.run'
        TEAMS_MESSAGES_SEARCH = 'teams.messages.search'
        TEAMS_MESSAGES_READ = 'teams.messages.read'
        TEAMS_ATTACHMENTS_READ = 'teams.attachments.read'

    id = models.BigAutoField(primary_key=True)
    environment = models.CharField(
        max_length=16,
        choices=ParameterValue.Environment.choices,
        db_index=True,
    )
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    role = models.CharField(max_length=16, choices=Role.choices, db_index=True)
    access_roles = models.ManyToManyField(
        AccessRole,
        through='ApiCredentialRole',
        related_name='credentials',
        blank=True,
    )
    sql_profiles = models.ManyToManyField(
        'SqlAccessProfile',
        through='SqlCredentialProfile',
        related_name='credentials',
        blank=True,
    )
    policy = models.JSONField(default=dict, blank=True)
    key_id = models.CharField(max_length=12, unique=True, editable=False)
    key_hash = models.CharField(max_length=64, unique=True, editable=False)
    hash_algorithm = models.CharField(
        max_length=16,
        default=API_KEY_HASH_ALGORITHM,
        editable=False,
    )
    is_active = models.BooleanField(default=True, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_api_credentials',
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_api_credentials',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ('environment', 'name')
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                'environment',
                name='uq_api_credential_name_env_ci',
            ),
            models.CheckConstraint(
                condition=~Q(key_id=''),
                name='ck_api_credential_key_id_set',
            ),
            models.CheckConstraint(
                condition=~Q(key_hash=''),
                name='ck_api_credential_hash_set',
            ),
        ]

    def set_key(self, raw_key: str) -> None:
        digest = api_key_digest(raw_key)
        self.key_id = digest[:12]
        self.key_hash = digest
        self.hash_algorithm = API_KEY_HASH_ALGORITHM

    def matches_key(self, raw_key: str) -> bool:
        try:
            digest = api_key_digest(raw_key)
        except ValidationError:
            return False
        return secrets.compare_digest(digest, self.key_hash)

    def effective_scope_codes(self) -> list[str]:
        codes = {
            scope.code
            for role in self.access_roles.all()
            if role.is_active
            for scope in role.scopes.all()
            if scope.is_active
        }
        return sorted(codes)

    @property
    def scopes(self) -> list[str]:
        return self.effective_scope_codes()

    def access_role_codes(self) -> list[str]:
        return sorted(
            role.code for role in self.access_roles.all() if role.is_active
        )

    def sql_profile_codes(self) -> list[str]:
        return sorted(
            profile.code for profile in self.sql_profiles.all() if profile.is_active
        )

    def clean(self) -> None:
        super().clean()
        self.name = self.name.strip()
        errors: dict[str, str] = {}
        if not self.name:
            errors['name'] = 'Credential name cannot be blank.'
        if self.hash_algorithm != API_KEY_HASH_ALGORITHM:
            errors['hash_algorithm'] = 'Unsupported API key hash algorithm.'
        if not self.key_id:
            errors['key_id'] = 'API key is not configured.'
        elif re.fullmatch(r'[0-9a-f]{12}', self.key_id) is None:
            errors['key_id'] = 'Key ID must be a 12-character SHA-256 prefix.'
        if not self.key_hash:
            errors['key_hash'] = 'API key is not configured.'
        elif re.fullmatch(r'[0-9a-f]{64}', self.key_hash) is None:
            errors['key_hash'] = 'Key hash must be a hexadecimal SHA-256 digest.'
        if self.key_hash and self.key_id and not self.key_hash.startswith(self.key_id):
            errors['key_id'] = 'Key ID must match the stored hash prefix.'
        try:
            self.policy = self._normalize_policy(self.policy)
        except ValidationError as exc:
            errors['policy'] = '; '.join(exc.messages)
        if errors:
            raise ValidationError(errors)

    @staticmethod
    def _normalize_policy(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValidationError('Credential policy must be a JSON object.')
        unknown = sorted(set(value) - TEAMS_POLICY_FIELDS)
        if unknown:
            raise ValidationError(
                f'Unknown credential policy fields: {", ".join(unknown)}.'
            )

        normalized: dict[str, Any] = {}
        for field_name in TEAMS_POLICY_LIST_FIELDS:
            items = value.get(field_name, [])
            if not isinstance(items, list):
                raise ValidationError(f'{field_name} must be a JSON array.')
            cleaned: list[str] = []
            for item in items:
                if not isinstance(item, str) or not item.strip():
                    raise ValidationError(
                        f'{field_name} must contain only non-empty strings.'
                    )
                cleaned.append(item.strip())
            if cleaned:
                normalized[field_name] = list(dict.fromkeys(cleaned))

        max_days_back = value.get('max_days_back')
        if max_days_back is not None:
            if (
                isinstance(max_days_back, bool)
                or not isinstance(max_days_back, int)
                or max_days_back <= 0
            ):
                raise ValidationError('max_days_back must be a positive integer or null.')
            normalized['max_days_back'] = max_days_back
        return normalized

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.name} [{self.environment}]'


class ApiCredentialRole(models.Model):
    id = models.BigAutoField(primary_key=True)
    credential = models.ForeignKey(
        ApiCredential,
        on_delete=models.CASCADE,
        related_name='role_links',
    )
    role = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        related_name='credential_links',
    )

    class Meta:
        ordering = ('credential__environment', 'credential__name', 'role__code')
        constraints = [
            models.UniqueConstraint(
                fields=('credential', 'role'),
                name='uq_api_credential_role',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.credential}: {self.role.code}'


class SqlQueryCategory(models.Model):
    id = models.BigAutoField(primary_key=True)
    code = models.SlugField(max_length=64)
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ('sort_order', 'name')
        verbose_name = 'SQL query category'
        verbose_name_plural = 'SQL query categories'
        constraints = [
            models.UniqueConstraint(
                Lower('code'),
                name='uq_sql_query_category_code_ci',
            ),
            models.CheckConstraint(
                condition=~Q(code=''),
                name='ck_sql_query_category_code_set',
            ),
        ]

    def clean(self) -> None:
        super().clean()
        self.code = self.code.strip().lower()
        self.name = self.name.strip()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class SqlAccessProfile(models.Model):
    id = models.BigAutoField(primary_key=True)
    environment = models.CharField(
        max_length=16,
        choices=ParameterValue.Environment.choices,
        db_index=True,
    )
    code = models.SlugField(max_length=64)
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('environment', 'code')
        constraints = [
            models.UniqueConstraint(
                Lower('code'),
                'environment',
                name='uq_sql_access_profile_code_env_ci',
            ),
            models.CheckConstraint(
                condition=~Q(code=''),
                name='ck_sql_access_profile_code_set',
            ),
        ]

    def clean(self) -> None:
        super().clean()
        self.code = self.code.strip().lower()
        self.name = self.name.strip()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.name} [{self.environment}]'


class SqlQuery(models.Model):
    class Kind(models.TextChoices):
        SINGLE = 'single', 'Single query'
        MULTI_STEP = 'multi_step', 'Multi-step query'

    class Status(models.TextChoices):
        ACTIVE = 'active', 'Active'
        DEPRECATED = 'deprecated', 'Deprecated'

    id = models.BigAutoField(primary_key=True)
    key = models.CharField(max_length=16)
    category = models.ForeignKey(
        SqlQueryCategory,
        on_delete=models.PROTECT,
        related_name='queries',
    )
    title = models.CharField(max_length=200)
    description = models.TextField()
    kind = models.CharField(
        max_length=16,
        choices=Kind.choices,
        default=Kind.SINGLE,
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    deprecated_by = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='deprecated_queries',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_sql_queries',
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_sql_queries',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ('key',)
        constraints = [
            models.UniqueConstraint(Lower('key'), name='uq_sql_query_key_ci'),
            models.CheckConstraint(condition=~Q(key=''), name='ck_sql_query_key_set'),
        ]

    def clean(self) -> None:
        super().clean()
        self.key = self.key.strip().upper()
        self.title = self.title.strip()
        errors: dict[str, str] = {}
        if re.fullmatch(r'Q-\d{2}(?:-\d{2})?', self.key) is None:
            errors['key'] = 'SQL query keys must use Q-00 or Q-00-00 format.'
        if not self.title:
            errors['title'] = 'Title cannot be blank.'
        if not self.description.strip():
            errors['description'] = 'Description cannot be blank.'
        if self.status == self.Status.DEPRECATED and self.deprecated_by_id is None:
            errors['deprecated_by'] = 'Deprecated queries require a replacement.'
        if self.deprecated_by_id == self.pk and self.pk is not None:
            errors['deprecated_by'] = 'A query cannot replace itself.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.key}: {self.title}'


class SqlQueryRevision(models.Model):
    id = models.BigAutoField(primary_key=True)
    query = models.ForeignKey(
        SqlQuery,
        on_delete=models.PROTECT,
        related_name='revisions',
    )
    revision = models.PositiveBigIntegerField(default=0, editable=False)
    sql_text = models.TextField('SQL Anywhere', blank=True)
    postgresql_sql = models.TextField('PostgreSQL', blank=True, db_default='', default='')
    parameters = models.JSONField(default=dict, blank=True)
    result_description = models.TextField(blank=True)
    checksum = models.CharField(max_length=64, editable=False)
    comment = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_sql_query_revisions',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ('query__key', '-revision')
        constraints = [
            models.UniqueConstraint(
                fields=('query', 'revision'),
                name='uq_sql_query_revision',
            ),
            models.UniqueConstraint(
                fields=('query', 'checksum'),
                name='uq_sql_query_revision_checksum',
            ),
        ]

    def _checksum(self) -> str:
        canonical = json.dumps(
            {
                **({'postgresql_sql': self.postgresql_sql} if self.postgresql_sql else {}),
                'sql_text': self.sql_text.replace('\r\n', '\n').strip(),
                'parameters': self.parameters,
                'result_description': self.result_description.strip(),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(',', ':'),
        ).encode('utf-8')
        return hashlib.sha256(canonical).hexdigest()

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        self.sql_text = self.sql_text.replace('\r\n', '\n').strip()
        if self.query_id and self.query.kind != SqlQuery.Kind.SINGLE:
            errors['query'] = 'Only single queries can have SQL revisions.'
        self.postgresql_sql = self.postgresql_sql.replace('\r\n', '\n').strip()
        if not self.sql_text and not self.postgresql_sql:
            errors['sql_text'] = 'Provide SQL for at least one engine.'
        if '\x00' in self.postgresql_sql:
            errors['postgresql_sql'] = 'SQL text cannot contain null bytes.'
        if not isinstance(self.parameters, dict):
            errors['parameters'] = 'Parameters must be a JSON object.'
        if '\x00' in self.sql_text:
            errors['sql_text'] = 'SQL text cannot contain null bytes.'
        self.checksum = self._checksum()
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError('SQL query revisions are immutable.')
        using = kwargs.get('using') or self._state.db or 'default'
        with transaction.atomic(using=using):
            SqlQuery.objects.using(using).select_for_update().get(pk=self.query_id)
            if not self.revision:
                last_revision = (
                    type(self).objects.using(using)
                    .filter(query_id=self.query_id)
                    .aggregate(value=Max('revision'))['value']
                    or 0
                )
                self.revision = last_revision + 1
            self.full_clean()
            super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> None:
        raise ValidationError('SQL query revisions cannot be deleted.')

    def __str__(self) -> str:
        return f'{self.query.key} r{self.revision}'


class SqlQueryPublication(models.Model):
    id = models.BigAutoField(primary_key=True)
    query = models.ForeignKey(
        SqlQuery,
        on_delete=models.PROTECT,
        related_name='publications',
    )
    environment = models.CharField(
        max_length=16,
        choices=ParameterValue.Environment.choices,
        db_index=True,
    )
    revision = models.ForeignKey(
        SqlQueryRevision,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='publications',
    )
    is_enabled = models.BooleanField(default=True, db_index=True)
    sqlanywhere_enabled = models.BooleanField(default=True, db_default=True)
    postgresql_enabled = models.BooleanField(default=True, db_default=True)
    default_limit = models.PositiveIntegerField(null=True, blank=True)
    max_limit = models.PositiveIntegerField(default=100000)
    timeout_seconds = models.PositiveIntegerField(default=120)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sql_query_publications',
    )
    published_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ('environment', 'query__key')
        permissions = [('publish_sqlquery', 'Can publish SQL queries')]
        constraints = [
            models.UniqueConstraint(
                fields=('query', 'environment'),
                name='uq_sql_query_publication_env',
            ),
            models.CheckConstraint(
                condition=Q(default_limit__isnull=True) | Q(default_limit__gt=0),
                name='ck_sql_publication_default_limit',
            ),
            models.CheckConstraint(
                condition=Q(max_limit__gt=0),
                name='ck_sql_publication_max_limit',
            ),
            models.CheckConstraint(
                condition=Q(timeout_seconds__gt=0),
                name='ck_sql_publication_timeout',
            ),
        ]

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        if self.query_id:
            if self.query.kind == SqlQuery.Kind.SINGLE and self.revision_id is None:
                errors['revision'] = 'Single queries require a published revision.'
            if self.query.kind == SqlQuery.Kind.MULTI_STEP and self.revision_id is not None:
                errors['revision'] = 'Multi-step queries cannot publish a SQL revision.'
        if self.revision_id and self.revision.query_id != self.query_id:
            errors['revision'] = 'Published revision must belong to the selected query.'
        if self.default_limit is not None and self.default_limit > self.max_limit:
            errors['default_limit'] = 'Default limit cannot exceed maximum limit.'
        if self.default_limit is not None and self.default_limit < 1:
            errors['default_limit'] = 'Default limit must be greater than zero.'
        if self.max_limit < 1:
            errors['max_limit'] = 'Maximum limit must be greater than zero.'
        if self.timeout_seconds < 1:
            errors['timeout_seconds'] = 'Timeout must be greater than zero.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.query.key} [{self.environment}]'


class SqlQueryStep(models.Model):
    id = models.BigAutoField(primary_key=True)
    parent = models.ForeignKey(
        SqlQuery,
        on_delete=models.CASCADE,
        related_name='step_links',
    )
    child = models.ForeignKey(
        SqlQuery,
        on_delete=models.PROTECT,
        related_name='parent_links',
    )
    position = models.PositiveIntegerField()

    class Meta:
        ordering = ('parent__key', 'position')
        constraints = [
            models.UniqueConstraint(
                fields=('parent', 'position'),
                name='uq_sql_query_step_position',
            ),
            models.UniqueConstraint(
                fields=('parent', 'child'),
                name='uq_sql_query_step_child',
            ),
            models.CheckConstraint(
                condition=~Q(parent=models.F('child')),
                name='ck_sql_query_step_not_self',
            ),
            models.CheckConstraint(
                condition=Q(position__gt=0),
                name='ck_sql_query_step_position',
            ),
        ]

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        if self.parent_id and self.parent.kind != SqlQuery.Kind.MULTI_STEP:
            errors['parent'] = 'Only multi-step queries can contain steps.'
        if self.child_id and self.child.kind != SqlQuery.Kind.SINGLE:
            errors['child'] = 'A query step must reference a single query.'
        if self.parent_id == self.child_id and self.parent_id is not None:
            errors['child'] = 'A query cannot contain itself.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.parent.key} #{self.position}: {self.child.key}'


class SqlQueryGrant(models.Model):
    id = models.BigAutoField(primary_key=True)
    profile = models.ForeignKey(
        SqlAccessProfile,
        on_delete=models.CASCADE,
        related_name='query_grants',
    )
    query = models.ForeignKey(
        SqlQuery,
        on_delete=models.CASCADE,
        related_name='profile_grants',
    )
    can_execute = models.BooleanField(default=True)

    class Meta:
        ordering = ('profile__environment', 'profile__code', 'query__key')
        constraints = [
            models.UniqueConstraint(
                fields=('profile', 'query'),
                name='uq_sql_query_profile_grant',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.profile}: {self.query.key}'


class SqlCredentialProfile(models.Model):
    id = models.BigAutoField(primary_key=True)
    credential = models.ForeignKey(
        ApiCredential,
        on_delete=models.CASCADE,
        related_name='sql_profile_links',
    )
    profile = models.ForeignKey(
        SqlAccessProfile,
        on_delete=models.PROTECT,
        related_name='credential_links',
    )

    class Meta:
        ordering = ('credential__environment', 'credential__name', 'profile__code')
        constraints = [
            models.UniqueConstraint(
                fields=('credential', 'profile'),
                name='uq_sql_credential_profile',
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if (
            self.credential_id
            and self.profile_id
            and self.credential.environment != self.profile.environment
        ):
            raise ValidationError(
                {'profile': 'Credential and SQL profile environments must match.'}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'{self.credential}: {self.profile.code}'


class MailAgentPolicy(models.Model):
    id = models.BigAutoField(primary_key=True)
    credential = models.OneToOneField(
        ApiCredential,
        on_delete=models.CASCADE,
        related_name='mail_policy',
    )
    mailboxes = models.JSONField(default=list)
    permissions = models.JSONField(default=list)
    recipient_domains = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('credential__environment', 'credential__name')
        verbose_name = 'mail agent policy'
        verbose_name_plural = 'mail agent policies'

    @staticmethod
    def _string_list(value: Any, field_name: str, *, lower: bool) -> list[str]:
        if not isinstance(value, list):
            raise ValidationError({field_name: 'Value must be a JSON array.'})
        normalized: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValidationError(
                    {field_name: 'Every item must be a non-empty string.'}
                )
            item = item.strip()
            normalized.append(item.lower() if lower else item)
        return list(dict.fromkeys(normalized))

    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        try:
            self.mailboxes = self._string_list(
                self.mailboxes,
                'mailboxes',
                lower=True,
            )
            if not self.mailboxes:
                errors['mailboxes'] = 'At least one mailbox is required.'
            else:
                validator = EmailValidator()
                for mailbox in self.mailboxes:
                    validator(mailbox)
        except ValidationError as exc:
            errors['mailboxes'] = '; '.join(exc.messages)

        try:
            self.permissions = self._string_list(
                self.permissions,
                'permissions',
                lower=False,
            )
            unknown = sorted(set(self.permissions) - MAIL_AGENT_PERMISSION_CODES)
            if not self.permissions:
                errors['permissions'] = 'At least one permission is required.'
            elif unknown:
                errors['permissions'] = f'Unknown permissions: {", ".join(unknown)}.'
        except ValidationError as exc:
            errors['permissions'] = '; '.join(exc.messages)

        try:
            domains = self._string_list(
                self.recipient_domains,
                'recipient_domains',
                lower=True,
            )
            self.recipient_domains = [domain.removeprefix('@') for domain in domains]
            invalid_domains = [
                domain
                for domain in self.recipient_domains
                if domain != '*'
                and re.fullmatch(
                    r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+'
                    r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',
                    domain,
                )
                is None
            ]
            if invalid_domains:
                errors['recipient_domains'] = (
                    f'Invalid recipient domains: {", ".join(invalid_domains)}.'
                )
        except ValidationError as exc:
            errors['recipient_domains'] = '; '.join(exc.messages)

        if self.credential_id:
            if self.credential.role != ApiCredential.Role.AGENT:
                errors['credential'] = (
                    'Mail policies can only be assigned to agent credentials.'
                )
            elif ApiCredential.Scope.MAIL_API not in self.credential.scopes:
                errors['credential'] = 'Mail policies require the mail.api scope.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'Mail policy: {self.credential}'


def validate_parameter_value(value: Any, data_type: str, rules: dict[str, Any]) -> None:
    errors: list[str] = []

    if data_type == ParameterDefinition.DataType.STRING:
        if not isinstance(value, str):
            errors.append('Value must be a string.')
    elif data_type == ParameterDefinition.DataType.INTEGER:
        if not isinstance(value, int) or isinstance(value, bool):
            errors.append('Value must be an integer.')
    elif data_type == ParameterDefinition.DataType.FLOAT:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            errors.append('Value must be a number.')
    elif data_type == ParameterDefinition.DataType.BOOLEAN:
        if not isinstance(value, bool):
            errors.append('Value must be a boolean.')
    elif data_type == ParameterDefinition.DataType.URL:
        if not isinstance(value, str):
            errors.append('Value must be a URL string.')
        else:
            try:
                URLValidator()(value)
            except ValidationError:
                errors.append('Value must be a valid URL.')
    elif data_type != ParameterDefinition.DataType.JSON:
        errors.append(f'Unsupported parameter data type: {data_type}.')

    if errors:
        raise ValidationError(errors)

    allowed_rules = {'choices', 'min', 'max', 'min_length', 'max_length', 'regex'}
    unknown_rules = sorted(set(rules) - allowed_rules)
    if unknown_rules:
        errors.append(f'Unknown validation rule(s): {", ".join(unknown_rules)}.')

    choices = rules.get('choices')
    if choices is not None:
        if not isinstance(choices, list):
            errors.append('The choices validation rule must be a list.')
        elif value not in choices:
            errors.append('Value is not one of the allowed choices.')

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = rules.get('min')
        maximum = rules.get('max')
        if minimum is not None:
            if not isinstance(minimum, (int, float)) or isinstance(minimum, bool):
                errors.append('The min validation rule must be a number.')
            elif value < minimum:
                errors.append(f'Value must be greater than or equal to {minimum}.')
        if maximum is not None:
            if not isinstance(maximum, (int, float)) or isinstance(maximum, bool):
                errors.append('The max validation rule must be a number.')
            elif value > maximum:
                errors.append(f'Value must be less than or equal to {maximum}.')
    elif 'min' in rules or 'max' in rules:
        errors.append('The min and max validation rules require a numeric value.')

    if isinstance(value, (str, list, dict)):
        minimum_length = rules.get('min_length')
        maximum_length = rules.get('max_length')
        if minimum_length is not None:
            if not isinstance(minimum_length, int) or isinstance(minimum_length, bool) or minimum_length < 0:
                errors.append('The min_length validation rule must be a non-negative integer.')
            elif len(value) < minimum_length:
                errors.append(f'Value length must be at least {minimum_length}.')
        if maximum_length is not None:
            if not isinstance(maximum_length, int) or isinstance(maximum_length, bool) or maximum_length < 0:
                errors.append('The max_length validation rule must be a non-negative integer.')
            elif len(value) > maximum_length:
                errors.append(f'Value length must be at most {maximum_length}.')
    elif 'min_length' in rules or 'max_length' in rules:
        errors.append('Length validation rules require a string, list, or object value.')

    pattern = rules.get('regex')
    if pattern is not None:
        if not isinstance(pattern, str):
            errors.append('The regex validation rule must be a string.')
        elif not isinstance(value, str):
            errors.append('The regex validation rule requires a string value.')
        else:
            try:
                if re.fullmatch(pattern, value) is None:
                    errors.append('Value does not match the required pattern.')
            except re.error:
                errors.append('The regex validation rule is invalid.')

    if errors:
        raise ValidationError(errors)
