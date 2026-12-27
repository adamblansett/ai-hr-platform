import hashlib
import hmac
import json
import operator
import os
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList

from backend.app.api.deps import get_db
from backend.app.core.config import settings
from backend.app.core.security import get_password_hash
from backend.app.main import app as hr_app
from backend.app.models.audit import AuditLog
from backend.app.models.employee import (
    Employee,
    EmployeeRole,
    EmploymentStatus,
    EmploymentType,
)
from backend.app.models.onboarding import (
    OnboardingCategory,
    OnboardingStatus,
    OnboardingTask,
)
from backend.app.models.organization import Organization
from backend.app.schemas.webhook import RecruiterOfferAcceptedWebhook
from backend.app.services.webhook_service import webhook_service

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CONTRACT_PATH = REPO_ROOT / "contracts" / "offer_accepted.v1.json"
SIBLING_RECRUITER_ROOT = REPO_ROOT.parent / "ai-recruiter"
SIBLING_RECRUITER_BACKEND = SIBLING_RECRUITER_ROOT / "backend"
SIBLING_RECRUITER_CONTRACT_PATH = SIBLING_RECRUITER_ROOT / "contracts" / "offer_accepted.v1.json"

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
WEBHOOK_ENDPOINT = "/api/v1/webhooks/recruiter/offer-accepted"


# ---------------------------------------------------------------------------
# Cross-Repo Payload Generator Loader (Real ai-recruiter when cloned nearby)
# ---------------------------------------------------------------------------
def _load_recruiter_sender():
    """Load the real HRWebhookService from sibling ai-recruiter repo if present."""
    if not SIBLING_RECRUITER_BACKEND.exists():
        return None
    backend_str = str(SIBLING_RECRUITER_BACKEND)
    if backend_str not in sys.path:
        sys.path.insert(0, backend_str)
    try:
        from app.schemas.offer import (  # type: ignore[import-not-found]
            OfferAcceptedCandidatePayload,
            OfferAcceptRequest,
            OfferCompensationPayload,
        )
        from app.services.hr_webhook_service import (  # type: ignore[import-not-found]
            HRWebhookService,
        )

        return (
            HRWebhookService,
            OfferAcceptRequest,
            OfferAcceptedCandidatePayload,
            OfferCompensationPayload,
        )
    except Exception:
        return None


RECRUITER_SENDER = _load_recruiter_sender()


def build_signed_offer_request(
    *,
    org_id: uuid.UUID,
    email: str,
    offer_id: str,
    delivery_id: str,
    event_id: Optional[str] = None,
    candidate_id: Optional[str] = None,
    manager_email: Optional[str] = None,
    secret: Optional[str] = None,
    timestamp: Optional[int] = None,
) -> Tuple[bytes, Dict[str, str], Dict[str, Any]]:
    """
    Generate a canonical offer_accepted.v1 payload and signed headers using the real
    ai-recruiter HRWebhookService when available, falling back to the contract spec in standalone CI.
    """
    effective_secret = secret if secret is not None else settings.RECRUITER_WEBHOOK_SECRET
    effective_ts = int(timestamp if timestamp is not None else time.time())
    effective_event_id = event_id or f"evt_{uuid.uuid4().hex[:10]}"
    effective_cand_id = candidate_id or f"cand_{uuid.uuid4().hex[:8]}"

    if RECRUITER_SENDER is not None:
        (
            hr_webhook_cls,
            offer_accept_req_cls,
            candidate_payload_cls,
            comp_payload_cls,
        ) = RECRUITER_SENDER
        req = offer_accept_req_cls(
            offer_id=offer_id,
            event_id=effective_event_id,
            delivery_id=delivery_id,
            organization_id=org_id,
            candidate=candidate_payload_cls(
                recruiter_candidate_id=effective_cand_id,
                first_name="Elena",
                last_name="Rostova",
                email=email,
                phone="+1-555-019-4410",
                job_title="Staff Distributed Systems Engineer",
                department="Engineering",
                hire_date=date(2027, 1, 15),
                employment_type="FULL_TIME",
                manager_email=manager_email,
                offer_signed_doc_url=f"https://storage.internal/recruiter/offers/{offer_id}_signed.pdf",
                custom_fields={"source": "ai-recruiter", "work_mode": "remote"},
            ),
            compensation=comp_payload_cls(
                base_salary=215000.0,
                equity_value_annual=60000.0,
                bonus_target_annual=25000.0,
                sign_on_bonus=20000.0,
                currency="USD",
            ),
        )
        payload_obj = hr_webhook_cls.build_offer_accepted_payload(req)
        raw_body, headers = hr_webhook_cls.build_signed_request(
            payload_obj,
            secret=effective_secret,
            timestamp=effective_ts,
        )
        return raw_body, headers, payload_obj.model_dump(mode="json")

    payload_dict: Dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": effective_event_id,
        "offer_id": offer_id,
        "delivery_id": delivery_id,
        "event_type": "candidate.offer_accepted",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "organization_id": str(org_id),
        "candidate": {
            "recruiter_candidate_id": effective_cand_id,
            "first_name": "Elena",
            "last_name": "Rostova",
            "email": email,
            "phone": "+1-555-019-4410",
            "job_title": "Staff Distributed Systems Engineer",
            "department": "Engineering",
            "hire_date": "2027-01-15",
            "employment_type": "FULL_TIME",
            "manager_email": manager_email,
            "offer_signed_doc_url": f"https://storage.internal/recruiter/offers/{offer_id}_signed.pdf",
            "custom_fields": {"source": "ai-recruiter", "work_mode": "remote"},
        },
        "compensation": {
            "base_salary": 215000.0,
            "equity_value_annual": 60000.0,
            "bonus_target_annual": 25000.0,
            "sign_on_bonus": 20000.0,
            "currency": "USD",
        },
    }
    raw_body = json.dumps(payload_dict, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ts_str = str(effective_ts)
    sig = hmac.new(
        effective_secret.encode("utf-8"),
        f"{ts_str}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Recruiter-Signature": f"sha256={sig}",
        "X-Recruiter-Timestamp": ts_str,
        "X-Recruiter-Delivery-Id": delivery_id,
        "X-Contract-Version": "1.0",
        "User-Agent": "ai-recruiter-webhook-dispatch/1.0",
    }
    return raw_body, headers, payload_dict


# ---------------------------------------------------------------------------
# Zero-Dependency JSON Schema Validator for contracts/offer_accepted.v1.json
# ---------------------------------------------------------------------------
def validate_against_contract_schema(
    instance: Any, schema: Dict[str, Any], path: str = "$"
) -> None:
    expected_type = schema.get("type")
    if expected_type is not None:
        allowed_types = expected_type if isinstance(expected_type, list) else [expected_type]
        type_matches = any(
            (t == "null" and instance is None)
            or (t == "object" and isinstance(instance, dict))
            or (t == "string" and isinstance(instance, str))
            or (
                t == "number"
                and isinstance(instance, (int, float))
                and not isinstance(instance, bool)
            )
            or (t == "integer" and isinstance(instance, int) and not isinstance(instance, bool))
            or (t == "boolean" and isinstance(instance, bool))
            or (t == "array" and isinstance(instance, list))
            for t in allowed_types
        )
        assert type_matches, f"{path}: expected {allowed_types}, got {type(instance).__name__}"

    if instance is None:
        return

    if "const" in schema:
        assert instance == schema["const"], (
            f"{path}: expected const {schema['const']!r}, got {instance!r}"
        )
    if "enum" in schema:
        assert instance in schema["enum"], f"{path}: {instance!r} not in {schema['enum']!r}"

    if isinstance(instance, str):
        if "minLength" in schema:
            assert len(instance) >= schema["minLength"], f"{path}: length < {schema['minLength']}"
        if "maxLength" in schema:
            assert len(instance) <= schema["maxLength"], f"{path}: length > {schema['maxLength']}"
        fmt = schema.get("format")
        if fmt == "uuid":
            uuid.UUID(instance)
        elif fmt == "email":
            assert EMAIL_RE.match(instance), f"{path}: invalid email {instance!r}"
        elif fmt == "date":
            date.fromisoformat(instance)
        elif fmt == "date-time":
            datetime.fromisoformat(instance.replace("Z", "+00:00"))

    if (
        isinstance(instance, (int, float))
        and not isinstance(instance, bool)
        and "minimum" in schema
    ):
        assert instance >= schema["minimum"], f"{path}: {instance} < minimum {schema['minimum']}"

    if isinstance(instance, dict):
        for req_key in schema.get("required", []):
            assert req_key in instance, f"{path}: missing required key {req_key!r}"
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(instance.keys()) - set(props.keys())
            assert not extra, f"{path}: unexpected additional properties {sorted(extra)}"
        for key, val in instance.items():
            if key in props:
                validate_against_contract_schema(val, props[key], f"{path}.{key}")


# ---------------------------------------------------------------------------
# Portable Async DB Harness (Real PostgreSQL in CI, In-Memory ORM Locally)
# ---------------------------------------------------------------------------
class _InMemoryScalarResult:
    def __init__(self, items: List[Any]):
        self._items = items

    def all(self) -> List[Any]:
        return list(self._items)

    def first(self) -> Any:
        return self._items[0] if self._items else None


class _InMemoryResult:
    def __init__(self, items: List[Any]):
        self._items = items

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None

    def scalars(self) -> _InMemoryScalarResult:
        return _InMemoryScalarResult(self._items)


class _InMemoryStore:
    def __init__(self):
        self.tables: Dict[type, List[Any]] = {
            Organization: [],
            Employee: [],
            OnboardingTask: [],
            AuditLog: [],
        }

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        bucket = self.tables.setdefault(type(obj), [])
        if obj not in bucket:
            bucket.append(obj)

    @staticmethod
    def _matches_clause(obj: Any, clause: Any) -> bool:
        if isinstance(clause, BooleanClauseList):
            if clause.operator is operator.and_:
                return all(_InMemoryStore._matches_clause(obj, sub) for sub in clause.clauses)
            return any(_InMemoryStore._matches_clause(obj, sub) for sub in clause.clauses)
        if isinstance(clause, BinaryExpression):
            col_name = getattr(clause.left, "key", None) or getattr(clause.left, "name", None)
            if not isinstance(col_name, str):
                return True
            actual = getattr(obj, col_name, None)
            expected = getattr(clause.right, "value", None)
            op_name = getattr(clause.operator, "__name__", "")
            if clause.operator is operator.eq or op_name == "eq":
                return actual == expected
            if op_name in ("in_op", "in_"):
                return actual in (expected or ())
        return True

    def query(self, stmt: Any) -> List[Any]:
        model_cls = stmt.column_descriptions[0]["entity"]
        rows = list(self.tables.get(model_cls, []))
        for criterion in getattr(stmt, "_where_criteria", ()):
            rows = [r for r in rows if self._matches_clause(r, criterion)]
        return rows


class _InMemoryAsyncSession:
    def __init__(self, store: _InMemoryStore):
        self._store = store

    async def execute(self, stmt: Any) -> _InMemoryResult:
        return _InMemoryResult(self._store.query(stmt))

    def add(self, obj: Any) -> None:
        self._store.add(obj)

    def add_all(self, objs: List[Any]) -> None:
        for obj in objs:
            self._store.add(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def refresh(self, obj: Any) -> None:
        return None


class _ContractEnv:
    def __init__(
        self,
        *,
        org_id: uuid.UUID,
        manager_id: uuid.UUID,
        manager_email: str,
        use_live_db: bool,
        store: Optional[_InMemoryStore] = None,
    ):
        self.org_id = org_id
        self.manager_id = manager_id
        self.manager_email = manager_email
        self.use_live_db = use_live_db
        self._store = store

    async def fetch_employees(self) -> List[Employee]:
        if self.use_live_db:
            from backend.app.core.database import AsyncSessionLocal

            async with AsyncSessionLocal() as session:
                res = await session.execute(
                    select(Employee).where(Employee.organization_id == self.org_id)
                )
                return list(res.scalars().all())
        assert self._store is not None
        return [e for e in self._store.tables[Employee] if e.organization_id == self.org_id]

    async def fetch_onboarding_tasks(self, employee_id: uuid.UUID) -> List[OnboardingTask]:
        if self.use_live_db:
            from backend.app.core.database import AsyncSessionLocal

            async with AsyncSessionLocal() as session:
                res = await session.execute(
                    select(OnboardingTask).where(
                        OnboardingTask.organization_id == self.org_id,
                        OnboardingTask.employee_id == employee_id,
                    )
                )
                return list(res.scalars().all())
        assert self._store is not None
        return [
            t
            for t in self._store.tables[OnboardingTask]
            if t.organization_id == self.org_id and t.employee_id == employee_id
        ]

    async def fetch_audit_logs(self) -> List[AuditLog]:
        if self.use_live_db:
            from backend.app.core.database import AsyncSessionLocal

            async with AsyncSessionLocal() as session:
                res = await session.execute(
                    select(AuditLog).where(
                        AuditLog.organization_id == self.org_id,
                        AuditLog.action == "ONBOARDING_OFFER_ACCEPTED_WEBHOOK",
                    )
                )
                return list(res.scalars().all())
        assert self._store is not None
        return [
            a
            for a in self._store.tables[AuditLog]
            if a.organization_id == self.org_id and a.action == "ONBOARDING_OFFER_ACCEPTED_WEBHOOK"
        ]


@asynccontextmanager
async def contract_test_env():
    """
    Provision an isolated tenant organization and manager for contract tests
    (live PostgreSQL in CI or in-memory ORM locally).
    """
    use_live_db = os.getenv("RUN_DB_INTEGRATION_TESTS") == "true"
    org_id = uuid.uuid4()
    suffix = uuid.uuid4().hex[:8]
    manager_email = f"manager.{suffix}@example.com"

    if use_live_db:
        from backend.app.core.database import AsyncSessionLocal, engine

        try:
            async with AsyncSessionLocal() as session:
                org = Organization(
                    id=org_id,
                    name=f"Contract Org {suffix}",
                    slug=f"contract-{suffix}",
                    domain=f"contract-{suffix}.example.com",
                    settings={"idp_provider": "mock"},
                )
                session.add(org)
                await session.flush()

                manager = Employee(
                    organization_id=org_id,
                    email=manager_email,
                    hashed_password=get_password_hash("ManagerPass123!"),
                    first_name="Sarah",
                    last_name="Connor",
                    role=EmployeeRole.PEOPLE_MANAGER,
                    status=EmploymentStatus.ACTIVE,
                    employment_type=EmploymentType.FULL_TIME,
                    department="Engineering",
                    job_title="VP Engineering",
                    hire_date=date(2024, 1, 15),
                )
                session.add(manager)
                await session.commit()
                await session.refresh(manager)
                manager_id = manager.id

            yield _ContractEnv(
                org_id=org_id,
                manager_id=manager_id,
                manager_email=manager_email,
                use_live_db=True,
            )
        finally:
            await engine.dispose()
    else:
        store = _InMemoryStore()
        org = Organization(
            id=org_id,
            name=f"Contract Org {suffix}",
            slug=f"contract-{suffix}",
            domain=f"contract-{suffix}.example.com",
            settings={"idp_provider": "mock"},
        )
        store.add(org)
        manager = Employee(
            organization_id=org_id,
            email=manager_email,
            hashed_password=get_password_hash("ManagerPass123!"),
            first_name="Sarah",
            last_name="Connor",
            role=EmployeeRole.PEOPLE_MANAGER,
            status=EmploymentStatus.ACTIVE,
            employment_type=EmploymentType.FULL_TIME,
            department="Engineering",
            job_title="VP Engineering",
            hire_date=date(2024, 1, 15),
        )
        store.add(manager)

        async def _override_get_db():
            yield _InMemoryAsyncSession(store)

        hr_app.dependency_overrides[get_db] = _override_get_db
        try:
            yield _ContractEnv(
                org_id=org_id,
                manager_id=manager.id,
                manager_email=manager_email,
                use_live_db=False,
                store=store,
            )
        finally:
            hr_app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# 1. Cross-Repo JSON Schema Contract Fixture & Parity Tests
# ---------------------------------------------------------------------------
def test_offer_accepted_v1_contract_schema_and_pydantic_compatibility():
    assert CONTRACT_PATH.exists(), f"Missing contract fixture: {CONTRACT_PATH}"
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

    assert contract["title"] == "OfferAcceptedWebhookV1"
    assert contract["properties"]["schema_version"]["const"] == "1.0"
    assert contract["x-webhook-protocol"]["endpoint"] == WEBHOOK_ENDPOINT
    assert contract["x-webhook-protocol"]["signature_algorithm"] == "HMAC-SHA256"

    example = contract["examples"][0]
    validate_against_contract_schema(example, contract)

    try:
        import jsonschema  # type: ignore[import-untyped]

        jsonschema.validate(instance=example, schema=contract)
    except ImportError:
        pass

    parsed = RecruiterOfferAcceptedWebhook.model_validate(example)
    assert parsed.schema_version == "1.0"
    assert parsed.offer_id == example["offer_id"]
    assert parsed.delivery_id == example["delivery_id"]
    assert parsed.compensation is not None
    assert parsed.compensation.base_salary == 215000.0


def test_cross_repo_contract_fixture_in_sync_with_ai_recruiter():
    if not SIBLING_RECRUITER_CONTRACT_PATH.exists():
        pytest.skip("Sibling ai-recruiter checkout not present in standalone CI")
    assert CONTRACT_PATH.read_text(encoding="utf-8") == SIBLING_RECRUITER_CONTRACT_PATH.read_text(
        encoding="utf-8"
    ), "contracts/offer_accepted.v1.json drifted between ai-hr-platform and ai-recruiter"


def test_timestamp_replay_window_validator_unit():
    now = 1_750_000_000.0
    ok, err = webhook_service.parse_and_validate_timestamp(
        str(int(now - 30)), max_age_seconds=300, now=now
    )
    assert ok is True and err is None

    # ISO-8601 UTC timestamp within window also accepted
    iso_ts = datetime.fromtimestamp(now - 10, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    ok_iso, err_iso = webhook_service.parse_and_validate_timestamp(
        iso_ts, max_age_seconds=300, now=now
    )
    assert ok_iso is True and err_iso is None

    # Missing, malformed, stale, and far-future timestamps must fail
    for bad_ts in (None, "", "not-a-timestamp", str(int(now - 301)), str(int(now + 301))):
        valid, reason = webhook_service.parse_and_validate_timestamp(
            bad_ts, max_age_seconds=300, now=now
        )
        assert valid is False
        assert reason


# ---------------------------------------------------------------------------
# 2. End-to-End ASGI Contract Tests (ai-recruiter Sender -> ai-hr-platform Intake)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_valid_hmac_offer_creates_employee_onboarding_checklist_and_audit_log():
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

    async with contract_test_env() as env:
        candidate_email = f"elena.{uuid.uuid4().hex[:6]}@example.com"
        offer_id = f"off_{uuid.uuid4().hex[:8]}"
        delivery_id = f"dlv_{uuid.uuid4().hex[:8]}"
        raw_body, headers, payload_dict = build_signed_offer_request(
            org_id=env.org_id,
            email=candidate_email,
            offer_id=offer_id,
            delivery_id=delivery_id,
            manager_email=env.manager_email,
        )
        validate_against_contract_schema(payload_dict, contract)

        async with AsyncClient(
            transport=ASGITransport(app=hr_app), base_url="http://hr-platform"
        ) as client:
            resp = await client.post(WEBHOOK_ENDPOINT, content=raw_body, headers=headers)

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["success"] is True
        assert data["duplicate"] is False
        assert data["onboarding_tasks_created"] == 4
        assert data["offer_id"] == offer_id
        assert data["delivery_id"] == delivery_id
        assert data["external_idp_id"] is not None
        emp_id = uuid.UUID(data["employee_id"])

        # Verify persisted Employee record
        employees = await env.fetch_employees()
        created_emp = next(e for e in employees if e.id == emp_id)
        assert created_emp.email == candidate_email
        assert created_emp.status == EmploymentStatus.ONBOARDING
        assert created_emp.manager_id == env.manager_id
        assert created_emp.job_title == "Staff Distributed Systems Engineer"
        assert created_emp.custom_attributes["offer_id"] == offer_id
        assert created_emp.custom_attributes["delivery_id"] == delivery_id
        assert created_emp.custom_attributes["compensation"]["base_salary"] == 215000.0

        # Verify 4 onboarding checklist tasks generated & linked to offer_id
        tasks = await env.fetch_onboarding_tasks(emp_id)
        assert len(tasks) == 4
        assert all(t.offer_acceptance_reference == offer_id for t in tasks)
        assert all(t.status == OnboardingStatus.PENDING for t in tasks)
        categories = {t.category for t in tasks}
        assert {
            OnboardingCategory.DOCUMENTATION,
            OnboardingCategory.EQUIPMENT,
            OnboardingCategory.COMPLIANCE,
        }.issubset(categories)

        # Verify PII-redacted AuditLog recorded
        audits = await env.fetch_audit_logs()
        assert len(audits) == 1
        audit = audits[0]
        assert audit.pii_redacted is True
        assert audit.entity_type == "Employee"
        assert audit.entity_id == str(emp_id)
        assert audit.details["offer_id"] == offer_id
        assert audit.details["delivery_id"] == delivery_id
        assert audit.details["tasks_seeded"] == 4
        assert candidate_email not in json.dumps(audit.details)
        assert audit.details["email_masked"].startswith(candidate_email[:2])


@pytest.mark.asyncio
async def test_tampered_payload_wrong_secret_and_missing_signature_rejected():
    async with contract_test_env() as env:
        candidate_email = f"tamper.{uuid.uuid4().hex[:6]}@example.com"
        raw_body, headers, payload_dict = build_signed_offer_request(
            org_id=env.org_id,
            email=candidate_email,
            offer_id=f"off_{uuid.uuid4().hex[:8]}",
            delivery_id=f"dlv_{uuid.uuid4().hex[:8]}",
        )

        # Tamper with compensation after signing
        tampered_dict = json.loads(raw_body.decode("utf-8"))
        tampered_dict["compensation"]["base_salary"] = 999999.0
        tampered_body = json.dumps(tampered_dict, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )

        # Sign with wrong secret
        wrong_secret_body, wrong_secret_headers, _ = build_signed_offer_request(
            org_id=env.org_id,
            email=candidate_email,
            offer_id=payload_dict["offer_id"],
            delivery_id=payload_dict["delivery_id"],
            secret="completely-wrong-hmac-secret",
        )

        # Missing signature header
        no_sig_headers = {k: v for k, v in headers.items() if k != "X-Recruiter-Signature"}

        async with AsyncClient(
            transport=ASGITransport(app=hr_app), base_url="http://hr-platform"
        ) as client:
            tampered_res = await client.post(
                WEBHOOK_ENDPOINT, content=tampered_body, headers=headers
            )
            assert tampered_res.status_code == 401

            wrong_secret_res = await client.post(
                WEBHOOK_ENDPOINT, content=wrong_secret_body, headers=wrong_secret_headers
            )
            assert wrong_secret_res.status_code == 401

            no_sig_res = await client.post(
                WEBHOOK_ENDPOINT, content=raw_body, headers=no_sig_headers
            )
            assert no_sig_res.status_code == 401

        # Confirm zero employees or audit logs were created
        employees = await env.fetch_employees()
        assert all(e.email != candidate_email for e in employees)
        assert len(await env.fetch_audit_logs()) == 0


@pytest.mark.asyncio
async def test_missing_malformed_stale_and_replayed_timestamp_rejected():
    async with contract_test_env() as env:
        candidate_email = f"replay.{uuid.uuid4().hex[:6]}@example.com"
        now_ts = int(time.time())

        # 1. Stale timestamp (> 300s old, even with valid HMAC for that stale ts)
        stale_body, stale_headers, _ = build_signed_offer_request(
            org_id=env.org_id,
            email=candidate_email,
            offer_id=f"off_{uuid.uuid4().hex[:8]}",
            delivery_id=f"dlv_{uuid.uuid4().hex[:8]}",
            timestamp=now_ts - 3600,
        )

        # 2. Future-skewed timestamp (> 300s in future)
        future_body, future_headers, _ = build_signed_offer_request(
            org_id=env.org_id,
            email=candidate_email,
            offer_id=f"off_{uuid.uuid4().hex[:8]}",
            delivery_id=f"dlv_{uuid.uuid4().hex[:8]}",
            timestamp=now_ts + 3600,
        )

        # 3. Missing timestamp header
        valid_body, valid_headers, _ = build_signed_offer_request(
            org_id=env.org_id,
            email=candidate_email,
            offer_id=f"off_{uuid.uuid4().hex[:8]}",
            delivery_id=f"dlv_{uuid.uuid4().hex[:8]}",
            timestamp=now_ts,
        )
        missing_ts_headers = {
            k: v for k, v in valid_headers.items() if k != "X-Recruiter-Timestamp"
        }

        # 4. Malformed timestamp header
        malformed_ts_headers = dict(valid_headers, **{"X-Recruiter-Timestamp": "not-a-date"})

        # 5. Timestamp swap attack (old signature reused with a freshly swapped timestamp header)
        swapped_ts_headers = dict(stale_headers, **{"X-Recruiter-Timestamp": str(now_ts)})

        async with AsyncClient(
            transport=ASGITransport(app=hr_app), base_url="http://hr-platform"
        ) as client:
            for req_body, req_headers in (
                (stale_body, stale_headers),
                (future_body, future_headers),
                (valid_body, missing_ts_headers),
                (valid_body, malformed_ts_headers),
                (stale_body, swapped_ts_headers),
            ):
                res = await client.post(WEBHOOK_ENDPOINT, content=req_body, headers=req_headers)
                assert res.status_code == 401, f"Expected 401, got {res.status_code}: {res.text}"

        assert len(await env.fetch_audit_logs()) == 0


@pytest.mark.asyncio
async def test_duplicate_offer_id_and_delivery_id_idempotency():
    async with contract_test_env() as env:
        candidate_email = f"idemp.{uuid.uuid4().hex[:6]}@example.com"
        offer_id = f"off_idemp_{uuid.uuid4().hex[:8]}"
        delivery_id = f"dlv_idemp_{uuid.uuid4().hex[:8]}"

        raw_body, headers, _ = build_signed_offer_request(
            org_id=env.org_id,
            email=candidate_email,
            offer_id=offer_id,
            delivery_id=delivery_id,
        )

        async with AsyncClient(
            transport=ASGITransport(app=hr_app), base_url="http://hr-platform"
        ) as client:
            # First delivery creates employee + 4 onboarding tasks + 1 audit log
            first = await client.post(WEBHOOK_ENDPOINT, content=raw_body, headers=headers)
            assert first.status_code == 200
            first_json = first.json()
            assert first_json["success"] is True
            assert first_json["duplicate"] is False
            assert first_json["onboarding_tasks_created"] == 4
            emp_id = uuid.UUID(first_json["employee_id"])

            # Exact duplicate delivery (same offer_id + same delivery_id)
            second = await client.post(WEBHOOK_ENDPOINT, content=raw_body, headers=headers)
            assert second.status_code == 200
            second_json = second.json()
            assert second_json["success"] is True
            assert second_json["duplicate"] is True
            assert second_json["onboarding_tasks_created"] == 0
            assert uuid.UUID(second_json["employee_id"]) == emp_id

            # Retry with SAME offer_id, new delivery_id, and even a modified email
            retry_offer_body, retry_offer_headers, _ = build_signed_offer_request(
                org_id=env.org_id,
                email=f"alias.{uuid.uuid4().hex[:6]}@example.com",
                offer_id=offer_id,
                delivery_id=f"dlv_retry_{uuid.uuid4().hex[:8]}",
            )
            third = await client.post(
                WEBHOOK_ENDPOINT, content=retry_offer_body, headers=retry_offer_headers
            )
            assert third.status_code == 200
            third_json = third.json()
            assert third_json["duplicate"] is True
            assert third_json["onboarding_tasks_created"] == 0
            assert uuid.UUID(third_json["employee_id"]) == emp_id

            # Retry with SAME delivery_id header but different offer_id/email
            retry_dlv_body, retry_dlv_headers, _ = build_signed_offer_request(
                org_id=env.org_id,
                email=f"other.{uuid.uuid4().hex[:6]}@example.com",
                offer_id=f"off_other_{uuid.uuid4().hex[:8]}",
                delivery_id=delivery_id,
            )
            fourth = await client.post(
                WEBHOOK_ENDPOINT, content=retry_dlv_body, headers=retry_dlv_headers
            )
            assert fourth.status_code == 200
            fourth_json = fourth.json()
            assert fourth_json["duplicate"] is True
            assert fourth_json["onboarding_tasks_created"] == 0
            assert uuid.UUID(fourth_json["employee_id"]) == emp_id

        # Database invariants: still exactly 1 new employee (plus seeded manager), 4 tasks, 1 audit log
        employees = await env.fetch_employees()
        non_manager_employees = [e for e in employees if e.id != env.manager_id]
        assert len(non_manager_employees) == 1
        assert len(await env.fetch_onboarding_tasks(emp_id)) == 4
        assert len(await env.fetch_audit_logs()) == 1


@pytest.mark.asyncio
async def test_live_cross_repo_recruiter_dispatch_to_hr_platform_asgi():
    """
    When sibling ai-recruiter repo is checked out locally, invoke the real
    HRWebhookService.dispatch_offer_accepted() directly against ai-hr-platform's ASGI app.
    """
    if RECRUITER_SENDER is None:
        pytest.skip("Sibling ai-recruiter checkout not present in standalone CI")

    (
        hr_webhook_cls,
        offer_accept_req_cls,
        candidate_payload_cls,
        comp_payload_cls,
    ) = RECRUITER_SENDER

    async with contract_test_env() as env:
        candidate_email = f"crossrepo.{uuid.uuid4().hex[:6]}@example.com"
        offer_id = f"off_cross_{uuid.uuid4().hex[:8]}"
        delivery_id = f"dlv_cross_{uuid.uuid4().hex[:8]}"

        req = offer_accept_req_cls(
            offer_id=offer_id,
            delivery_id=delivery_id,
            organization_id=env.org_id,
            candidate=candidate_payload_cls(
                recruiter_candidate_id="cand_cross_001",
                first_name="Ada",
                last_name="Lovelace",
                email=candidate_email,
                job_title="Principal ML Systems Engineer",
                department="Engineering",
                hire_date=date(2027, 3, 1),
                employment_type="FULL_TIME",
                manager_email=env.manager_email,
            ),
            compensation=comp_payload_cls(
                base_salary=250000.0,
                equity_value_annual=80000.0,
                bonus_target_annual=30000.0,
                sign_on_bonus=25000.0,
                currency="USD",
            ),
        )

        async with AsyncClient(
            transport=ASGITransport(app=hr_app), base_url="http://hr-backend"
        ) as hr_client:
            dispatch_res = await hr_webhook_cls.dispatch_offer_accepted(
                req,
                webhook_url=WEBHOOK_ENDPOINT,
                secret=settings.RECRUITER_WEBHOOK_SECRET,
                http_client=hr_client,
            )
            assert dispatch_res.dispatched is True
            assert dispatch_res.status_code == 200
            assert dispatch_res.hr_response is not None
            assert dispatch_res.hr_response["success"] is True
            assert dispatch_res.hr_response["duplicate"] is False
            assert dispatch_res.hr_response["onboarding_tasks_created"] == 4

            # Replay exact same request via real ai-recruiter dispatcher -> idempotent duplicate=True
            replay_res = await hr_webhook_cls.dispatch_offer_accepted(
                req,
                webhook_url=WEBHOOK_ENDPOINT,
                secret=settings.RECRUITER_WEBHOOK_SECRET,
                http_client=hr_client,
            )
            assert replay_res.dispatched is True
            assert replay_res.status_code == 200
            assert replay_res.hr_response is not None
            assert replay_res.hr_response["duplicate"] is True
            assert replay_res.hr_response["employee_id"] == dispatch_res.hr_response["employee_id"]


@pytest.mark.asyncio
async def test_unknown_organization_returns_404_and_malformed_payload_returns_422():
    async with contract_test_env():
        unknown_org_id = uuid.uuid4()
        raw_body, headers, _ = build_signed_offer_request(
            org_id=unknown_org_id,
            email=f"ghost.{uuid.uuid4().hex[:6]}@example.com",
            offer_id=f"off_404_{uuid.uuid4().hex[:8]}",
            delivery_id=f"dlv_404_{uuid.uuid4().hex[:8]}",
        )

        malformed_body = b'{"event_type":"candidate.offer_accepted","candidate":"not-an-object"}'
        ts_str = str(int(time.time()))
        malformed_sig = hmac.new(
            settings.RECRUITER_WEBHOOK_SECRET.encode("utf-8"),
            f"{ts_str}.".encode("utf-8") + malformed_body,
            hashlib.sha256,
        ).hexdigest()
        malformed_headers = {
            "Content-Type": "application/json",
            "X-Recruiter-Signature": f"sha256={malformed_sig}",
            "X-Recruiter-Timestamp": ts_str,
            "X-Recruiter-Delivery-Id": f"dlv_422_{uuid.uuid4().hex[:8]}",
        }

        async with AsyncClient(
            transport=ASGITransport(app=hr_app), base_url="http://hr-platform"
        ) as client:
            not_found_res = await client.post(WEBHOOK_ENDPOINT, content=raw_body, headers=headers)
            assert not_found_res.status_code == 404

            malformed_res = await client.post(
                WEBHOOK_ENDPOINT, content=malformed_body, headers=malformed_headers
            )
            assert malformed_res.status_code == 422
