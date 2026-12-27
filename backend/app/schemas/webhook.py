import uuid
from datetime import date, datetime
from typing import Any, Dict, Optional

from pydantic import BaseModel, EmailStr, Field

from backend.app.models.employee import EmploymentType


class OfferCompensation(BaseModel):
    base_salary: float = Field(..., ge=0.0)
    equity_value_annual: float = Field(default=0.0, ge=0.0)
    bonus_target_annual: float = Field(default=0.0, ge=0.0)
    sign_on_bonus: float = Field(default=0.0, ge=0.0)
    currency: str = Field(default="USD", min_length=3, max_length=3)


class RecruiterCandidate(BaseModel):
    recruiter_candidate_id: str
    first_name: str
    last_name: str
    email: EmailStr
    phone: Optional[str] = None
    job_title: str
    department: str
    hire_date: date
    employment_type: EmploymentType = EmploymentType.FULL_TIME
    manager_email: Optional[EmailStr] = None
    offer_signed_doc_url: Optional[str] = None
    custom_fields: Dict[str, Any] = Field(default_factory=dict)


class RecruiterOfferAcceptedWebhook(BaseModel):
    schema_version: str = "1.0"
    event_id: str
    offer_id: Optional[str] = None
    delivery_id: Optional[str] = None
    event_type: str = "candidate.offer_accepted"
    timestamp: datetime
    organization_id: uuid.UUID
    candidate: RecruiterCandidate
    compensation: Optional[OfferCompensation] = None


class RecruiterWebhookResponse(BaseModel):
    success: bool
    message: str
    employee_id: Optional[uuid.UUID] = None
    onboarding_tasks_created: int = 0
    external_idp_id: Optional[str] = None
    duplicate: bool = False
    offer_id: Optional[str] = None
    delivery_id: Optional[str] = None
