"""Small checks shared by the catalog's request and response models."""

import re
from datetime import datetime, timezone
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from semver import Version

from common.config import get_url


SERVICE_NAME_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
INSTANCE_ID_PATTERN = r"^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?$"
CAPABILITY_PATTERN = r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ContractModel(StrictModel):
    schema_version: int = Field(ge=1, le=1)


def validate_idempotency_key(value: str) -> str:
    if not re.fullmatch(r"[ -~]{8,128}", value):
        raise ValueError("Invalid idempotency key")
    return value


def validate_uuid_id(value: str, prefix: str) -> str:
    expected_prefix = prefix + "_"
    if not value.startswith(expected_prefix):
        raise ValueError("Identifier has the wrong prefix")
    uuid_text = value[len(expected_prefix):]
    parsed = UUID(uuid_text)
    if parsed.version != 4 or str(parsed) != uuid_text:
        raise ValueError("Identifier must contain a canonical lowercase UUIDv4")
    return value


def validate_service_name(value: str) -> str:
    if not 1 <= len(value) <= 63 or not re.fullmatch(SERVICE_NAME_PATTERN, value):
        raise ValueError("Invalid service name")
    return value


def validate_url(value: str) -> str:
    if get_url({"url": value}, "url") != value:
        raise ValueError("URL must not need trimming or a trailing slash")
    return value


def validate_timestamp(value: str) -> str:
    pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z"
    if not re.fullmatch(pattern, value):
        raise ValueError("Expected a UTC timestamp ending in Z")
    datetime.fromisoformat(value)
    return value


def validate_version(value: str) -> str:
    Version.parse(value)
    return value


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
