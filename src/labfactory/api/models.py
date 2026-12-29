import re
from datetime import datetime, timezone
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator


Amount = Annotated[FiniteFloat, Field(ge=0)]
Nonempty = Annotated[str, Field(min_length=1)]
Envelope = Literal["tokens", "compute"]
Timestamp = FiniteFloat | datetime


def timestamp(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return value


class ProviderWrite(BaseModel):
    kind: Literal["model", "compute", "tracking"]
    doc: str = ""
    env: dict[str, str] = Field(default_factory=dict)
    prices: dict[str, dict[str, Amount]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_environment(self):
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in self.env):
            raise ValueError("Invalid environment variable name")
        if any("\x00" in value for value in self.env.values()):
            raise ValueError("Invalid environment variable value")
        return self


class LabCreate(BaseModel):
    name: Nonempty
    harness: str = "claude"
    tokens: Amount | None = None
    compute: Amount | None = None


class LabPatch(BaseModel):
    state: Literal["active", "paused", "stopped"]


class GrantCreate(BaseModel):
    envelope: Envelope
    amount_usd: Amount
    starts_at: Timestamp | None = None
    rate_usd_per_day: Amount | None = None


class AgentCreate(BaseModel):
    kind: Literal["bot", "session"]
    name: Nonempty | None = None
    harness: str | None = None
    role: str = ""
    task: Nonempty | None = None

    @model_validator(mode="after")
    def check_kind(self):
        if self.kind == "session" and not self.task:
            raise ValueError("A Session needs a task")
        if self.kind == "bot" and not self.name:
            raise ValueError("A Bot needs a name")
        return self


class MessageCreate(BaseModel):
    body: Nonempty
    deliver_at: Timestamp | None = None
    delay_seconds: Amount | None = None

    @model_validator(mode="after")
    def check_delivery(self):
        if self.deliver_at is not None and self.delay_seconds is not None:
            raise ValueError("Choose deliver_at or delay_seconds, not both")
        return self


class ModuleCreate(BaseModel):
    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
    title: Nonempty | None = None
    kind: Literal["static", "url"]
    entry: str | None = None
    url: str | None = None
    description: str | None = None

    @model_validator(mode="after")
    def check_url(self):
        if self.kind == "url":
            parsed = urlsplit(self.url or "")
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("Use an absolute HTTP(S) URL")
        return self


class PreviewCreate(BaseModel):
    # Previews are always on 127.0.0.1: reject a host or URL instead of ignoring it.
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=64)]
    port: Annotated[int, Field(ge=1, le=65535, strict=True)]
    keep_prefix: bool = False


class RequestCreate(BaseModel):
    kind: Envelope
    amount: Amount
    reason: Nonempty


class RequestDecision(BaseModel):
    status: Literal["approved", "denied"]
    note: str | None = None


class ComputeUsageCreate(BaseModel):
    provider: Nonempty
    amount_usd: Amount
