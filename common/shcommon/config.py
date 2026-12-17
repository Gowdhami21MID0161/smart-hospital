"""Configuration loader. Every value comes from the environment (in Azure, from
Container Apps secrets that reference Key Vault). Nothing secret is hard-coded."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name, default)


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    service_name: str = field(default_factory=lambda: env("SERVICE_NAME", "unknown-service"))
    log_level: str = field(default_factory=lambda: env("LOG_LEVEL", "INFO"))
    database_url: str | None = field(default_factory=lambda: env("DATABASE_URL"))
    # event bus: memory | local | servicebus
    event_bus: str = field(default_factory=lambda: env("EVENT_BUS", "local"))
    broker_url: str = field(default_factory=lambda: env("BROKER_URL", "http://127.0.0.1:8090"))
    servicebus_namespace: str | None = field(default_factory=lambda: env("SERVICEBUS_NAMESPACE"))
    servicebus_connection_string: str | None = field(
        default_factory=lambda: env("SERVICEBUS_CONNECTION_STRING"))
    jwt_issuer: str = field(default_factory=lambda: env("JWT_ISSUER", "smarthospital-identity"))
    jwt_audience: str = field(default_factory=lambda: env("JWT_AUDIENCE", "smarthospital"))
    jwt_public_key_url: str = field(
        default_factory=lambda: env("JWT_PUBLIC_KEY_URL", "http://127.0.0.1:8001/.well-known/jwks.json"))
    patient_ref_hmac_key: str = field(
        default_factory=lambda: env("PATIENT_REF_HMAC_KEY", "dev-only-hmac-key-change-me"))
    service_client_id: str = field(default_factory=lambda: env("SERVICE_CLIENT_ID", "internal-services"))
    service_client_secret: str = field(
        default_factory=lambda: env("SERVICE_CLIENT_SECRET", "dev-only-service-secret"))
    identity_url: str = field(default_factory=lambda: env("IDENTITY_URL", "http://127.0.0.1:8001"))


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    global _settings
    _settings = None


SERVICE_URLS = {
    "identity": ("IDENTITY_URL", "http://127.0.0.1:8001"),
    "patient": ("PATIENT_URL", "http://127.0.0.1:8002"),
    "doctor_staff": ("DOCTOR_STAFF_URL", "http://127.0.0.1:8003"),
    "appointment": ("APPOINTMENT_URL", "http://127.0.0.1:8004"),
    "emr": ("EMR_URL", "http://127.0.0.1:8005"),
    "lab": ("LAB_URL", "http://127.0.0.1:8006"),
    "pharmacy": ("PHARMACY_URL", "http://127.0.0.1:8007"),
    "billing": ("BILLING_URL", "http://127.0.0.1:8008"),
    "bed_ward": ("BED_WARD_URL", "http://127.0.0.1:8009"),
    "notification": ("NOTIFICATION_URL", "http://127.0.0.1:8010"),
}


def service_url(name: str) -> str:
    var, default = SERVICE_URLS[name]
    return os.environ.get(var, default)
