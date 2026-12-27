import hashlib
import hmac
import time
import uuid
from datetime import datetime, timezone
from typing import Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import settings
from backend.app.core.security import get_password_hash
from backend.app.models.audit import AuditLog
from backend.app.models.employee import Employee, EmployeeRole, EmploymentStatus
from backend.app.models.onboarding import (
    OnboardingCategory,
    OnboardingStatus,
    OnboardingTask,
)
from backend.app.models.organization import Organization
from backend.app.schemas.webhook import (
    RecruiterOfferAcceptedWebhook,
    RecruiterWebhookResponse,
)
from backend.app.services.provisioning import get_provisioning_adapter


class WebhookService:
    @staticmethod
    def _resolve_secret(secret: Optional[str] = None) -> str:
        if secret is not None:
            return secret
        return settings.HR_WEBHOOK_HMAC_SECRET or settings.RECRUITER_WEBHOOK_SECRET

    @staticmethod
    def parse_and_validate_timestamp(
        timestamp_header: Optional[str],
        max_age_seconds: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Validate X-Recruiter-Timestamp header against the configured replay window.
        Accepts Unix epoch seconds (int/float string) or ISO-8601 UTC datetime strings.
        """
        if not timestamp_header or not timestamp_header.strip():
            return False, "Missing X-Recruiter-Timestamp header"

        raw_ts = timestamp_header.strip()
        parsed_epoch: Optional[float] = None
        try:
            parsed_epoch = float(raw_ts)
        except ValueError:
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                parsed_epoch = dt.timestamp()
            except ValueError:
                return False, "Malformed X-Recruiter-Timestamp header"

        window = (
            max_age_seconds
            if max_age_seconds is not None
            else settings.WEBHOOK_REPLAY_WINDOW_SECONDS
        )
        current_epoch = now if now is not None else time.time()
        if abs(current_epoch - parsed_epoch) > window:
            return False, f"X-Recruiter-Timestamp outside allowed +/-{window}s replay window"

        return True, None

    @classmethod
    def compute_signature(
        cls,
        raw_body: bytes,
        secret: Optional[str] = None,
        timestamp_header: Optional[str] = None,
    ) -> str:
        """
        Compute HMAC-SHA256 hex digest.
        When timestamp_header is provided, binds '{timestamp}.{raw_body}' to prevent replay tampering.
        """
        shared_secret = cls._resolve_secret(secret)
        signing_input = (
            f"{timestamp_header}.".encode("utf-8") + raw_body
            if timestamp_header is not None
            else raw_body
        )
        return hmac.new(
            shared_secret.encode("utf-8"),
            signing_input,
            hashlib.sha256,
        ).hexdigest()

    @classmethod
    def verify_signature(
        cls,
        raw_body: bytes,
        signature_header: Optional[str],
        secret: Optional[str] = None,
        timestamp_header: Optional[str] = None,
    ) -> bool:
        """
        Validates HMAC-SHA256 signature from X-Recruiter-Signature header.
        Format expected: 'sha256=<hex_digest>' or bare hex digest.
        """
        if not signature_header:
            return False

        expected_sig = cls.compute_signature(
            raw_body,
            secret=secret,
            timestamp_header=timestamp_header,
        )

        provided_sig = signature_header
        if signature_header.startswith("sha256="):
            provided_sig = signature_header.split("sha256=", 1)[1]

        return hmac.compare_digest(expected_sig, provided_sig)

    @staticmethod
    async def process_offer_accepted(
        db: AsyncSession,
        payload: RecruiterOfferAcceptedWebhook,
        ip_address: Optional[str] = None,
        delivery_id_header: Optional[str] = None,
    ) -> RecruiterWebhookResponse:
        cand = payload.candidate
        org_id = payload.organization_id
        effective_offer_id = payload.offer_id or payload.event_id
        effective_delivery_id = delivery_id_header or payload.delivery_id or payload.event_id

        # 1. Validate Organization exists
        org_stmt = select(Organization).where(Organization.id == org_id)
        org = (await db.execute(org_stmt)).scalar_one_or_none()
        if not org:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Organization {org_id} not found",
            )

        # 2. Idempotency check across offer_id, delivery_id, event_id, and candidate email
        idempotency_refs = list({ref for ref in (effective_offer_id, payload.event_id, effective_delivery_id) if ref})
        task_ref_stmt = select(OnboardingTask).where(
            OnboardingTask.organization_id == org_id,
            OnboardingTask.offer_acceptance_reference.in_(idempotency_refs),
        )
        existing_task = (await db.execute(task_ref_stmt)).scalars().first()
        if existing_task:
            return RecruiterWebhookResponse(
                success=True,
                duplicate=True,
                message=f"Duplicate offer/delivery ({effective_offer_id}) already processed",
                employee_id=existing_task.employee_id,
                onboarding_tasks_created=0,
                offer_id=effective_offer_id,
                delivery_id=effective_delivery_id,
            )

        audit_stmt = select(AuditLog).where(
            AuditLog.organization_id == org_id,
            AuditLog.action == "ONBOARDING_OFFER_ACCEPTED_WEBHOOK",
        )
        existing_audits = (await db.execute(audit_stmt)).scalars().all()
        for existing_audit in existing_audits:
            details = existing_audit.details or {}
            if (
                details.get("delivery_id") == effective_delivery_id
                or details.get("offer_id") == effective_offer_id
                or details.get("event_id") == payload.event_id
            ):
                existing_emp_uuid: Optional[uuid.UUID] = None
                if existing_audit.entity_id:
                    try:
                        existing_emp_uuid = uuid.UUID(existing_audit.entity_id)
                    except ValueError:
                        existing_emp_uuid = None
                return RecruiterWebhookResponse(
                    success=True,
                    duplicate=True,
                    message=f"Duplicate delivery ({effective_delivery_id}) already processed",
                    employee_id=existing_emp_uuid,
                    onboarding_tasks_created=0,
                    offer_id=effective_offer_id,
                    delivery_id=effective_delivery_id,
                )

        emp_stmt = select(Employee).where(Employee.email == cand.email)
        existing_emp = (await db.execute(emp_stmt)).scalar_one_or_none()
        if existing_emp:
            return RecruiterWebhookResponse(
                success=True,
                duplicate=True,
                message=f"Candidate with email {cand.email} already exists in organization",
                employee_id=existing_emp.id,
                onboarding_tasks_created=0,
                offer_id=effective_offer_id,
                delivery_id=effective_delivery_id,
            )

        # 3. Look up Manager if manager_email supplied
        manager_id: Optional[uuid.UUID] = None
        if cand.manager_email:
            mgr_stmt = select(Employee).where(
                Employee.email == cand.manager_email,
                Employee.organization_id == org_id,
            )
            manager = (await db.execute(mgr_stmt)).scalar_one_or_none()
            if manager:
                manager_id = manager.id

        # 4. Provision Employee Record in status ONBOARDING
        temp_pass = f"Welcome!{uuid.uuid4().hex[:8]}"
        custom_attrs = {
            "recruiter_candidate_id": cand.recruiter_candidate_id,
            "offer_id": effective_offer_id,
            "delivery_id": effective_delivery_id,
            "event_id": payload.event_id,
            "offer_signed_doc_url": cand.offer_signed_doc_url,
            **cand.custom_fields,
        }
        if payload.compensation is not None:
            custom_attrs["compensation"] = payload.compensation.model_dump(mode="json")

        new_employee = Employee(
            organization_id=org_id,
            email=cand.email,
            hashed_password=get_password_hash(temp_pass),
            first_name=cand.first_name,
            last_name=cand.last_name,
            phone_number=cand.phone,
            role=EmployeeRole.EMPLOYEE,
            status=EmploymentStatus.ONBOARDING,
            employment_type=cand.employment_type,
            department=cand.department,
            job_title=cand.job_title,
            manager_id=manager_id,
            hire_date=cand.hire_date,
            custom_attributes=custom_attrs,
        )
        db.add(new_employee)
        await db.flush()  # Populate new_employee.id

        # 5. Generate Standard Onboarding Tasks Checklist
        task_trace_payload = {
            "offer_id": effective_offer_id,
            "delivery_id": effective_delivery_id,
            "event_id": payload.event_id,
            "schema_version": payload.schema_version,
        }
        default_tasks = [
            OnboardingTask(
                organization_id=org_id,
                employee_id=new_employee.id,
                recruiter_candidate_id=cand.recruiter_candidate_id,
                offer_acceptance_reference=effective_offer_id,
                title="Submit I-9 and W-4 Tax Documentation",
                description="Upload government ID and federal withholding forms for compliance verification.",
                category=OnboardingCategory.DOCUMENTATION,
                status=OnboardingStatus.PENDING,
                due_date=cand.hire_date,
                assigned_to_role="EMPLOYEE",
                document_url=cand.offer_signed_doc_url,
                external_system_payload=task_trace_payload,
            ),
            OnboardingTask(
                organization_id=org_id,
                employee_id=new_employee.id,
                recruiter_candidate_id=cand.recruiter_candidate_id,
                offer_acceptance_reference=effective_offer_id,
                title="Complete Emergency Contacts & Profile Details",
                description="Fill in emergency contacts, preferred name, and personal communications info.",
                category=OnboardingCategory.DOCUMENTATION,
                status=OnboardingStatus.PENDING,
                due_date=cand.hire_date,
                assigned_to_role="EMPLOYEE",
                external_system_payload=task_trace_payload,
            ),
            OnboardingTask(
                organization_id=org_id,
                employee_id=new_employee.id,
                recruiter_candidate_id=cand.recruiter_candidate_id,
                offer_acceptance_reference=effective_offer_id,
                title="Provision Corporate Laptop & Hardware Dispatch",
                description="Configure workstation image, security keys, and arrange courier dispatch.",
                category=OnboardingCategory.EQUIPMENT,
                status=OnboardingStatus.PENDING,
                due_date=cand.hire_date,
                assigned_to_role="IT_ADMIN",
                external_system_payload=task_trace_payload,
            ),
            OnboardingTask(
                organization_id=org_id,
                employee_id=new_employee.id,
                recruiter_candidate_id=cand.recruiter_candidate_id,
                offer_acceptance_reference=effective_offer_id,
                title="Review & Acknowledge Employee Handbook & Code of Conduct",
                description=(
                    "Read corporate policies, information security guidelines, "
                    "and electronically sign acknowledgment."
                ),
                category=OnboardingCategory.COMPLIANCE,
                status=OnboardingStatus.PENDING,
                due_date=cand.hire_date,
                assigned_to_role="EMPLOYEE",
                external_system_payload=task_trace_payload,
            ),
        ]
        db.add_all(default_tasks)

        # 6. Dispatch IdP Provisioning via configured adapter (Mock by default)
        idp_adapter_type = (org.settings or {}).get("idp_provider", "mock")
        idp_config = (org.settings or {}).get("idp_config", {})
        adapter = get_provisioning_adapter(idp_adapter_type, idp_config)

        prov_result = await adapter.provision_employee({
            "email": cand.email,
            "first_name": cand.first_name,
            "last_name": cand.last_name,
            "department": cand.department,
            "job_title": cand.job_title,
            "phone_number": cand.phone,
        })

        # 7. Record Immutable Audit Log (with PII Redacted)
        audit_details = {
            "schema_version": payload.schema_version,
            "event_id": payload.event_id,
            "offer_id": effective_offer_id,
            "delivery_id": effective_delivery_id,
            "event_type": payload.event_type,
            "recruiter_candidate_id": cand.recruiter_candidate_id,
            "email_masked": f"{cand.email[:2]}***@{cand.email.split('@')[-1]}",
            "department": cand.department,
            "job_title": cand.job_title,
            "tasks_seeded": len(default_tasks),
            "idp_provider": idp_adapter_type,
            "idp_status": prov_result.status.value,
            "external_idp_id": prov_result.external_id,
        }

        audit_log = AuditLog(
            organization_id=org_id,
            actor_id=None,  # System / webhook triggered
            action="ONBOARDING_OFFER_ACCEPTED_WEBHOOK",
            entity_type="Employee",
            entity_id=str(new_employee.id),
            details=audit_details,
            ip_address=ip_address,
            pii_redacted=True,
        )
        db.add(audit_log)

        # Commit atomic transaction
        await db.commit()
        await db.refresh(new_employee)

        return RecruiterWebhookResponse(
            success=True,
            duplicate=False,
            message="Candidate successfully transitioned into employee onboarding workflow",
            employee_id=new_employee.id,
            onboarding_tasks_created=len(default_tasks),
            external_idp_id=prov_result.external_id,
            offer_id=effective_offer_id,
            delivery_id=effective_delivery_id,
        )


webhook_service = WebhookService()
