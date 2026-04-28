"""Centralized Secrets Manager configuration loader for VCOMM.

Secrets Manager is the single source of truth for all application
configuration. There is no fallback to local files. If SM is unreachable
or a secret is missing, the system fails explicitly with a
``ConfigurationError``.

Three application secrets:

- ``vcomm/app-config``  -- model params, pool sizes, cost limits,
                           pricing, out-of-scope patterns, DynamoDB config
- ``vcomm/playbook``    -- the 5 playbook sections (table_definitions,
                           driver_behavior_model, correlation_rules,
                           analytics_rules, limitations)
- ``vcomm/prompts``     -- prompt section texts and refusal template

Ported from Alidade's ``alidade.config.config_loader``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger("vcomm.config")

_DEFAULT_REGION = os.getenv("CONFIG_SECRET_REGION", "us-east-1")

_SECRET_APP_CONFIG = os.getenv("SECRET_APP_CONFIG", "vcomm/app-config")
_SECRET_PLAYBOOK = os.getenv("SECRET_PLAYBOOK", "vcomm/playbook")
_SECRET_PROMPTS = os.getenv("SECRET_PROMPTS", "vcomm/prompts")

_REQUIRED_APP_CONFIG_KEYS = {"version", "model", "mcp_pool", "dynamodb"}
_REQUIRED_PLAYBOOK_KEYS = {
    "version",
    "table_definitions",
    "driver_behavior_model",
    "correlation_rules",
    "analytics_rules",
    "limitations",
}
_REQUIRED_PROMPTS_KEYS = {"version", "sections", "refusal_template"}


class ConfigurationError(Exception):
    """Raised when configuration cannot be loaded from Secrets Manager.

    This is a fatal error -- the system must not start or serve requests
    with missing or invalid configuration.
    """


class ConfigLoader:
    """Thread-safe, TTL-cached loader for Secrets Manager configuration.

    Instantiate once at module level via ``config = ConfigLoader()``.
    All access goes through the ``app_config``, ``playbook``, and
    ``prompts`` properties which handle caching and validation.
    """

    def __init__(
        self,
        region: str = _DEFAULT_REGION,
        cache_ttl: int = 300,
    ) -> None:
        self._region = region
        self._ttl = cache_ttl
        self._cache: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()
        self._client: Any | None = None

    def _get_client(self) -> Any:
        if self._client is None:
            profile = os.getenv("AWS_PROFILE")
            session_kwargs: dict = {"region_name": self._region}
            if profile:
                session_kwargs["profile_name"] = profile
            session = boto3.Session(**session_kwargs)
            self._client = session.client(
                "secretsmanager",
                region_name=self._region,
            )
        return self._client

    def _fetch(self, secret_name: str) -> dict:
        """Fetch a secret from SM. Raises ``ConfigurationError`` on failure."""
        client = self._get_client()
        try:
            response = client.get_secret_value(SecretId=secret_name)
            data = json.loads(response["SecretString"])
            logger.info(
                "Loaded secret '%s' (version=%s)",
                secret_name,
                data.get("version", "?"),
            )
            return data
        except (ClientError, json.JSONDecodeError, KeyError) as exc:
            raise ConfigurationError(
                f"Cannot load config from Secrets Manager "
                f"(secret={secret_name}, region={self._region}): {exc}"
            ) from exc

    def get(self, secret_name: str) -> dict:
        """Return parsed secret value, cached with TTL."""
        now = time.time()
        with self._lock:
            if secret_name in self._cache:
                cached_at, value = self._cache[secret_name]
                if now - cached_at < self._ttl:
                    return value

        value = self._fetch(secret_name)

        with self._lock:
            self._cache[secret_name] = (now, value)
        return value

    def force_refresh(self) -> None:
        """Clear all cached values. Next access re-fetches from SM."""
        with self._lock:
            self._cache.clear()
        logger.info("Config cache cleared -- next access will re-fetch")

    @staticmethod
    def _validate(data: dict, required_keys: set[str], name: str) -> None:
        missing = required_keys - data.keys()
        if missing:
            raise ConfigurationError(
                f"Secret '{name}' is missing required keys: {missing}"
            )

    @property
    def app_config(self) -> dict:
        data = self.get(_SECRET_APP_CONFIG)
        self._validate(data, _REQUIRED_APP_CONFIG_KEYS, _SECRET_APP_CONFIG)
        return data

    @property
    def playbook(self) -> dict:
        data = self.get(_SECRET_PLAYBOOK)
        self._validate(data, _REQUIRED_PLAYBOOK_KEYS, _SECRET_PLAYBOOK)
        return data

    @property
    def prompts(self) -> dict:
        data = self.get(_SECRET_PROMPTS)
        self._validate(data, _REQUIRED_PROMPTS_KEYS, _SECRET_PROMPTS)
        return data

    def validate_startup(self) -> None:
        """Force-load and validate all three secrets.

        Call this once at startup. Raises ``ConfigurationError`` if any
        secret is missing, unreachable, or fails schema validation.
        """
        _ = self.app_config
        _ = self.playbook
        _ = self.prompts
        logger.info(
            "All config secrets validated successfully (%s)",
            self.config_versions,
        )

    @property
    def config_versions(self) -> str:
        """Composite version string for audit logging."""
        try:
            ac = self.get(_SECRET_APP_CONFIG).get("version", "?")
            pb = self.get(_SECRET_PLAYBOOK).get("version", "?")
            pr = self.get(_SECRET_PROMPTS).get("version", "?")
            return f"app={ac},playbook={pb},prompts={pr}"
        except ConfigurationError:
            return "unavailable"


config = ConfigLoader()
"""Module-level singleton. Import as ``from vcomm.config import config``."""
