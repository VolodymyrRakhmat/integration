from datetime import datetime

from pydantic import BaseModel, Field, field_validator, model_validator


class OrderCreate(BaseModel):
    """Request schema for creating a new order."""

    client_name: str = Field(
        min_length=2,
        max_length=120,
        description="Client name.",
    )

    gr_liv_area: float = Field(
        gt=0,
        le=10_000,
        description="Above-ground living area in square feet.",
    )

    total_bsmt_sf: float = Field(
        ge=0,
        le=10_000,
        description="Total basement area in square feet.",
    )

    garage_area: float = Field(
        ge=0,
        le=2_000,
        description="Garage area in square feet.",
    )

    year_built: int = Field(
        ge=1872,
        le=2010,
        description="Original construction year.",
    )

    overall_qual: int = Field(
        ge=1,
        le=10,
        description="Overall material and finish quality, rated from 1 to 10.",
    )

    ms_zoning: str = Field(
        min_length=1,
        max_length=10,
        description="General zoning classification.",
    )


class OrderUpdate(BaseModel):
    """Request schema for updating an existing order."""

    client_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Updated client name.",
    )

    gr_liv_area: float | None = Field(
        default=None,
        gt=0,
        le=10_000,
        description="Updated above-ground living area in square feet.",
    )

    total_bsmt_sf: float | None = Field(
        default=None,
        ge=0,
        le=10_000,
        description="Updated total basement area in square feet.",
    )

    garage_area: float | None = Field(
        default=None,
        ge=0,
        le=2_000,
        description="Updated garage area in square feet.",
    )

    year_built: int | None = Field(
        default=None,
        ge=1872,
        le=2010,
        description="Updated construction year.",
    )

    overall_qual: int | None = Field(
        default=None,
        ge=1,
        le=10,
        description="Updated overall quality, rated from 1 to 10.",
    )

    ms_zoning: str | None = Field(
        default=None,
        min_length=1,
        max_length=10,
        description="Updated zoning classification.",
    )

    @model_validator(mode="after")
    def _no_explicit_nulls(self):
        """Omit a field to keep it; explicit null is not allowed."""
        for name in self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f"{name} must not be null.")
        return self


class OrderRead(BaseModel):
    """Response schema representing an order."""

    model_config = {"from_attributes": True}

    id: int
    client_name: str

    gr_liv_area: float
    total_bsmt_sf: float
    garage_area: float
    year_built: int
    overall_qual: int
    ms_zoning: str

    status: str
    predicted_price: float | None
    model_version: str | None = None
    created_at: datetime


class UserCreate(BaseModel):
    """Registration input. Accepts no privilege-related fields."""

    model_config = {"extra": "forbid"}

    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def _password_bytes(cls, v: str) -> str:
        if not 8 <= len(v.encode()) <= 72:
            raise ValueError("Password must be 8-72 bytes long.")
        return v


class UserOut(BaseModel):
    """Public user representation; never exposes the password hash."""

    model_config = {"from_attributes": True}

    id: int
    username: str
    is_active: bool
    created_at: datetime


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class BatchItemResult(BaseModel):
    """Processing result of one element of a batch request."""

    index: int
    order_id: int
    status: str
    predicted_price: float | None = None
    model_version: str | None = None
    error: str | None = None


class BatchResponse(BaseModel):
    total: int
    results: list[BatchItemResult]
