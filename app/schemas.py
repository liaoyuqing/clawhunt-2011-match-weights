"""Request and response payloads.

Request bodies are deliberately thin: the semantic validation of weights and
penalties lives in the scoring kernel so the HTTP interface, the seeding script
and the tests all reject the same inputs with the same message.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class WeightVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=32, description="human handle such as w1")
    weights: dict[str, Any] | None = Field(default=None, description="six factor weights")
    penalties: dict[str, Any] | None = Field(default=None, description="penalty parameters")
    note: str | None = Field(default=None, max_length=2000)


class WeightVersionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    weights: dict[str, Any] | None = None
    penalties: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=2000)


class WeightVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    org_id: str
    site_id: str
    code: str
    weights: dict[str, str]
    penalties: dict[str, Any]
    status: str
    activated_at: str | None
    activated_by: str | None
    note: str | None
    created_at: str
    created_by: str
    updated_at: str
    deleted_at: str | None


class ActivationOut(BaseModel):
    changed: bool
    retired_version_id: str | None
    retired_code: str | None
    version: WeightVersionOut


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request: dict[str, Any] | None = Field(default=None, description="demand side summary")
    candidates: list[dict[str, Any]] = Field(min_length=1)
    request_key: str | None = Field(default=None, max_length=128)
    weight_version_id: str | None = None


class RunItemOut(BaseModel):
    candidate_id: str
    position: int
    score_text: str
    factors: dict[str, Any]


class RunOut(BaseModel):
    id: str
    weight_version_id: str
    weight_code: str
    algo_version: str
    candidate_count: int
    request_key: str | None
    created_at: str
    created_by: str
    items: list[RunItemOut]


class ReplayIn(BaseModel):
    """Optional body of POST /runs/{id}/replay.

    allow_missing_features is the explicit escape hatch for a snapshot that
    predates a factor; the default is fail closed.
    """

    allow_missing_features: bool = False


class ReplayOut(BaseModel):
    run_id: str
    identical: bool
    compared: int
    algo_version: str
    recorded_algo_version: str
    weight_version_id: str
    weight_code: str
    recorded_digest: str
    replayed_digest: str
    mismatches: list[dict[str, str]]
    relaxed: bool
    relaxed_keys: list[str]
