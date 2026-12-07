# AlgoBounty + KYA — OCI Always-Free `VM.Standard.E2.1.Micro` Runbook

Co-host `algo-bounty-gateway` (`algo-bounty.duckdns.org`) and `kya-service` (`kya-service.duckdns.org`) on the **2nd Always-Free `VM.Standard.E2.1.Micro`** (1 GB RAM + 2 GB swap, 47 GB boot volume in `us-ashburn-1`), keeping VM #1 (`157.151.148.61`) dedicated to `inkpanel`.

## 1. Architecture & Memory Budget

| Service | Image | Mem Limit | Role |
| :--- | :--- | :--- | :--- |
| `gateway` | `ghcr.io/icanbenchurcat/algo-bounty-gateway` | `320m` | FastAPI API + singleton embedded indexer (`-w 1`) |
| `kya` | `ghcr.io/icanbenchurcat/kya` | `192m` | Node.js KYA screening/VC microservice (`http://kya:3000`) |
| `caddy` | `caddy:2-alpine` | `64m` | Auto-TLS (Let's Encrypt) + reverse proxy (`admin off`) |
| `watchtower` | `containrrr/watchtower` | `32m` | Optional auto-update polling (`--label-enable`) |

Total container caps: `608 MiB` inside 1 GiB RAM + 2 GiB swap.

### Single-Instance Embedded Indexer Constraint
`gateway/main.py` starts `indexer_worker()` inside the FastAPI lifespan when `RUN_INDEXER=true`. `docker-compose.yml` pins Gunicorn to **`-w 1`** (`1` worker) so only a single `indexer_worker()` loop polls Algorand and database state. Never scale `gateway` to multiple workers or multiple containers while `RUN_INDEXER=true`.

## 2. Shared Supabase Project Setup

`algo-bounty` and `kya` share a single Supabase project (`https://psbglalqguywiiqikrvw.supabase.co`):
- **AlgoBounty Gateway** uses `DATABASE_URL` (Supabase Postgres URI) for SQLAlchemy/Alembic tables, plus `SUPABASE_URL` (used dynamically by `SecurityHeadersMiddleware` in `gateway/middleware/middleware.py` to populate the CSP `connect-src` origin), `SUPABASE_PUBLISHABLE_KEY`, and `SUPABASE_SERVICE_ROLE_KEY`.
- **KYA Service** uses `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` (or `SUPABASE_KEY` mapped via `docker-compose.yml`).

Both repositories already have `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` configured in GitHub Secrets (`DATABASE_URL` and `SUPABASE_PUBLISHABLE_KEY` in `algo-bounty`; `SUPABASE_KEY` in `kya`).

## 3. Host Provisioning (2 GB Swap, Docker, Firewall)

Provision the 2nd `VM.Standard.E2.1.Micro` using the `cloud-init.yaml` in `IcanBENCHurCAT/kya` (`deploy/oci-e2-micro/cloud-init.yaml`), or run manually on Ubuntu 24.04:

```bash
# 1. Create 2 GB swapfile (essential on 1 GB RAM E2.1.Micro)
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo 'vm.swappiness=20' | sudo tee /etc/sysctl.d/99-swap.conf
sudo sysctl -p /etc/sysctl.d/99-swap.conf

# 2. Install Docker Engine & Compose plugin
sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"

# 3. Open OCI Security List + host firewall for HTTP/HTTPS and SSH
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw --force enable
```

Copy `deploy/oci-e2-micro/docker-compose.yml`, `deploy/oci-e2-micro/Caddyfile`, `.env.gateway` (from `.env.gateway.example`), and `.env.kya` (from `IcanBENCHurCAT/kya`'s `.env.kya.example`) into `/opt/services/` on the VM, then start the stack:

```bash
cd /opt/services
docker compose pull
docker compose up -d
```

## 4. DuckDNS Sync Cron

Keep your `DUCKDNS_TOKEN` outside Git in `/opt/services/.env.duckdns` (`chmod 600`):

```bash
cat <<'EOF' | sudo tee /opt/services/.env.duckdns
DUCKDNS_TOKEN=<your-duckdns-token>
EOF
sudo chmod 600 /opt/services/.env.duckdns
```

Add a 5-minute cron entry (`crontab -e`) updating both subdomains:

```cron
*/5 * * * * . /opt/services/.env.duckdns && curl -fsS "https://www.duckdns.org/update?domains=algo-bounty,kya-service&token=${DUCKDNS_TOKEN}&ip=" >/dev/null 2>&1
```

## 5. GitHub Actions Secrets (Auto-Deploy)

`.github/workflows/deploy-oci.yml` builds `linux/amd64` images to `ghcr.io/icanbenchurcat/algo-bounty-gateway` on every push to `main`. The SSH deploy job skips gracefully until these standardized secrets are set in repository Settings -> Secrets:

- `DEPLOY_HOST`: Public IP of the 2nd `VM.Standard.E2.1.Micro`
- `DEPLOY_SSH_KEY`: Private SSH key for the VM user
- `DEPLOY_USER`: SSH username (defaults to `ubuntu` if unset)
- `DUCKDNS_TOKEN`: DuckDNS token (if managed via CI/VM sync)

Set repository variable `DEPLOY_PAUSED=true` to trigger the emergency deploy killswitch.

## 6. Verification & Rollback

```bash
# Public health checks
curl -fsS https://algo-bounty.duckdns.org/health
curl -fsS https://kya-service.duckdns.org/api/v1/health

# Roll back gateway to a known-good immutable SHA tag
cd /opt/services
GATEWAY_IMAGE=ghcr.io/icanbenchurcat/algo-bounty-gateway:sha-<previous7> docker compose up -d --no-deps gateway
```

> **Constitution §9.3 Guardrail**: Never switch `ALGORAND_NETWORK=mainnet` or deploy MainNet contracts without explicit human review, key ceremony sign-off, and legal/compliance approval (#319).
