# Combined `ai-recruiter` + `ai-hr-platform` Demo Guide

This guide launches **`ai-recruiter`** (upstream candidate offer acceptance dispatcher) and **`ai-hr-platform`** (downstream HMAC-verifying employee onboarding intake) together on a shared Docker bridge network (`hr_recruiter_mesh`) backed by shared PostgreSQL 16 (`pgvector`) and Redis 7 services.

## Architecture & HMAC Handoff Flow

```text
┌────────────────────────────┐   POST /api/v1/webhooks/recruiter/offer-accepted   ┌────────────────────────────┐
│  ai-recruiter Backend      │ ─────────────────────────────────────────────────▶ │  ai-hr-platform Backend    │
│  (host :8000 / mesh :8000) │   Headers:                                         │  (host :8001 / mesh :8000) │
│                            │    • X-Recruiter-Signature: sha256=<hmac_sha256>   │                            │
│  POST /api/v1/offers/accept│    • X-Recruiter-Timestamp: <unix_epoch_seconds>   │  Verifies:                 │
│  Signs "{ts}.{raw_body}"   │    • X-Recruiter-Delivery-Id: <delivery_id>        │   1. Replay window (±300s) │
│  with HR_WEBHOOK_HMAC_SECRET    • X-Contract-Version: 1.0                       │   2. HMAC-SHA256 digest    │
└─────────────┬──────────────┘                                                    │   3. Offer/delivery idemp. │
              │                                                                   │  Creates:                  │
              │                      Shared Network: hr_recruiter_mesh            │   • Employee (ONBOARDING)  │
              ▼                                                                   │   • 4 OnboardingTask items │
┌───────────────────────────────────────────────────────────────────────────────┐ │   • IdP account stub       │
│  PostgreSQL 16 (ai_recruiter + ai_hr_db)  •  Redis 7 (DB 0 HR / DB 1-3 Recr.) │ │   • PII-redacted AuditLog  │
└───────────────────────────────────────────────────────────────────────────────┘ └────────────────────────────┘
```

Canonical wire contract: [`contracts/offer_accepted.v1.json`](../contracts/offer_accepted.v1.json) (kept in sync with `ai-recruiter/contracts/offer_accepted.v1.json`).

---

## Prerequisites

1. Docker Engine + Docker Compose v2 (`docker compose version`)
2. Both repositories cloned side-by-side (or set `AI_RECRUITER_PATH` in `.env.combined`):
   ```bash
   git clone https://github.com/adamblansett/ai-hr-platform.git
   git clone https://github.com/adamblansett/ai-recruiter.git
   ```

---

## One-Command Startup

From the `ai-hr-platform` repository root:

```bash
cp .env.combined.example .env.combined && \
docker compose --env-file .env.combined -f docker-compose.combined.yml up --build -d
```

To include the optional local Ollama LLM container (`--profile ai`):

```bash
docker compose --env-file .env.combined -f docker-compose.combined.yml --profile ai up --build -d
```

Validate the compose configuration without starting containers:

```bash
docker compose -f docker-compose.combined.yml config
```

---

## Service Port Map

| Service | Host URL | Mesh Address | Notes |
| --- | --- | --- | --- |
| `recruiter_frontend` | `http://localhost:3000` | `http://recruiter_frontend:80` | `ai-recruiter` UI |
| `recruiter_backend` | `http://localhost:8000` | `http://recruiter_backend:8000` | FastAPI + `/api/v1/offers/accept` |
| `hr_frontend` | `http://localhost:3001` | `http://hr_frontend:8080` | `ai-hr-platform` UI |
| `hr_backend` | `http://localhost:8001` | `http://hr_backend:8000` | FastAPI + `/api/v1/webhooks/recruiter/offer-accepted` |
| `postgres` | `localhost:5432` | `postgres:5432` | Hosts `ai_hr_db` (pgvector) & `ai_recruiter` |
| `redis` | `localhost:6379` | `redis:6379` | DB 0 (`ai-hr-platform`), DB 1-3 (`ai-recruiter`) |

---

## Initialize HR Demo Tenant & Trigger Live Offer-to-Onboarding Handoff

1. **Run HR database migrations and seed the demo tenant (`11111111-1111-1111-1111-111111111111`):**
   ```bash
   docker compose --env-file .env.combined -f docker-compose.combined.yml exec hr_backend \
     sh -c "alembic -c alembic.ini upgrade head && python -m backend.app.scripts.seed"
   ```

2. **Dispatch a signed offer-acceptance event from `ai-recruiter` to `ai-hr-platform`:**
   ```bash
   curl -sS -X POST http://localhost:8000/api/v1/offers/accept \
     -H "Content-Type: application/json" \
     -d '{
       "offer_id": "off_demo_2026_001",
       "organization_id": "11111111-1111-1111-1111-111111111111",
       "candidate": {
         "recruiter_candidate_id": "cand_demo_001",
         "first_name": "Elena",
         "last_name": "Rostova",
         "email": "elena.rostova@example.com",
         "job_title": "Staff Distributed Systems Engineer",
         "department": "Engineering",
         "hire_date": "2027-01-15",
         "employment_type": "FULL_TIME"
       },
       "compensation": {
         "base_salary": 215000,
         "equity_value_annual": 60000,
         "bonus_target_annual": 25000,
         "sign_on_bonus": 20000,
         "currency": "USD"
       }
     }' | jq .
   ```

   Expected response:
   - `"dispatched": true`, `"status_code": 200`
   - `hr_response.success == true`, `hr_response.duplicate == false`, `hr_response.onboarding_tasks_created == 4`
   - Re-sending the exact same `offer_id` returns HTTP 200 with `"duplicate": true` and `"onboarding_tasks_created": 0` (idempotent).

3. **Or run the standalone handoff simulator script directly against `hr_backend`:**
   ```bash
   python backend/scripts/simulate_recruiter_handoff.py \
     --url http://localhost:8001/api/v1/webhooks/recruiter/offer-accepted \
     --secret demo-shared-hmac-secret-change-in-prod-32chars
   ```

---

## Running Contract Tests Locally

```bash
# In ai-hr-platform (exercises real ai-recruiter payload generator + ai-hr-platform intake)
PYTHONPATH=. pytest backend/tests/test_offer_onboarding_contracts.py -v

# In ai-recruiter (validates sender payload generation, HMAC signing, and contract parity)
pytest backend/tests/test_hr_webhook_contract.py -v
```

---

## Tear Down

```bash
docker compose --env-file .env.combined -f docker-compose.combined.yml down -v
```
