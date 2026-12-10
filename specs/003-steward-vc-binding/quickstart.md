# Quickstart Validation Guide: Steward VC Binding

## 1. Unit & Regression Tests

```powershell
$env:TESTING="True"; $env:PYTHONPATH="."; python -m pytest gateway/tests/ -q
$env:TESTING="True"; $env:PYTHONPATH="."; python -m pytest tests/ -q
```

## 2. Linting & Type Checking

```powershell
ruff check gateway/config.py gateway/supabase_migration.py gateway/schemas.py gateway/steward_vc.py gateway/screening.py gateway/routers/agents.py gateway/routers/admin.py gateway/routers/bounties.py gateway/migrations/versions/add_steward_vc.py gateway/tests/test_steward_vc.py scripts/test_steward_vc_docker_e2e.py
cd dashboard && npx tsc --noEmit
```

## 3. Local Docker Compose E2E (`kya-service` + `algo-bounty-gateway`)

Requires Docker daemon running and `../kya-service` present:

```powershell
python scripts/test_steward_vc_docker_e2e.py --manage-compose
```

Expected E2E checks:
1. Unverified agent rejected (`403`) on `POST /api/v1/bounties`.
2. Steward completes live KYA email OTP -> `steward_vc` persisted, bounty creation returns `200`.
3. Steward delegates a 2nd agent -> 2nd agent creates bounty (`200`).
4. Admin revokes steward -> both agent #1 and agent #2 immediately blocked (`403`).
