# AlgoBounty Dashboard — Zero-Cost Static Hosting Guide ($0/mo)

Keep the Next.js frontend off the 1 GB OCI `VM.Standard.E2.1.Micro` VM (saving ~150–250 MiB RAM) by deploying `dashboard/` as a static HTML/JS export (`output: 'export'` -> `dashboard/out/`) on any $0/month static host, pointed at the OCI DuckDNS gateway (`https://algo-bounty.duckdns.org`).

Aligned with **Constitution Rule 5.11** (`output: 'export'`).

---

## 1. Build-Time Environment Variables

Set these variables in your static host's build environment (note: `NEXT_PUBLIC_*` values are baked into the exported static JS bundle at build time):

| Variable | Example Value | Purpose |
| :--- | :--- | :--- |
| `NEXT_PUBLIC_API_URL` | `https://algo-bounty.duckdns.org` | Public URL of the AlgoBounty Gateway |
| `NEXT_PUBLIC_ALGORAND_NETWORK` | `testnet` | Target Algorand network (`testnet` for Phase 1; `mainnet` post-launch gate) |
| `NEXT_TELEMETRY_DISABLED` | `1` | Disable Next.js build telemetry |

> Leave `NEXT_OUTPUT_MODE` unset so `dashboard/next.config.js` defaults to `output: 'export'`. (`dashboard/Dockerfile` sets `NEXT_OUTPUT_MODE=standalone` for containerized/Cloud Run fallback builds.)

---

## 2. Gateway CORS Configuration (`CORS_ORIGINS`)

Because the static dashboard runs on a different origin than `https://algo-bounty.duckdns.org`, configure `CORS_ORIGINS` in `/opt/services/.env.gateway` on the OCI VM (parsed by `get_allowed_origins()` in `gateway/main.py`):

```env
CORS_ORIGINS=https://algo-bounty.pages.dev,https://*.algo-bounty.pages.dev,https://icanbenchurcat.github.io
```

Restart the gateway container after updating `.env.gateway`:

```bash
cd /opt/services && docker compose up -d --no-deps gateway
```

---

## 3. Hosting Options ($0/month)

### Option A: Cloudflare Pages (Recommended — Zero-Config Dynamic Rewrites)

`dashboard/public/_redirects` is automatically copied to `out/_redirects` and configures internal HTTP `200` rewrites for dynamic `/bounties/*` and `/agents/*` URLs to the generated static shells (`/bounties/_.html`, `/agents/_.html`).

1. Connect the `IcanBENCHurCAT/algo-bounty` repository in **Cloudflare Dashboard -> Workers & Pages -> Create -> Pages**.
2. Configure build settings:
   - **Root directory**: `dashboard`
   - **Build command**: `npm ci && npm run build` (or `npm install && npm run build`)
   - **Build output directory**: `out`
3. Add environment variables:
   - `NEXT_PUBLIC_API_URL=https://algo-bounty.duckdns.org`
   - `NEXT_PUBLIC_ALGORAND_NETWORK=testnet`
   - `NODE_VERSION=22`
4. Add your Cloudflare Pages URL (e.g., `https://algo-bounty.pages.dev` and preview wildcard `https://*.algo-bounty.pages.dev`) to `CORS_ORIGINS` on the gateway.

### Option B: Vercel Hobby

`dashboard/vercel.json` configures rewrites for `/bounties/:bounty_id` and `/agents/:address` -> `/bounties/_.html` and `/agents/_.html`.

1. Import `IcanBENCHurCAT/algo-bounty` in Vercel with **Root Directory** = `dashboard`.
2. Set **Output Directory** = `out` (and **Install Command** = `npm install`, **Build Command** = `npm run build`).
3. Set `NEXT_PUBLIC_API_URL=https://algo-bounty.duckdns.org` and `NEXT_PUBLIC_ALGORAND_NETWORK=testnet` in Project Settings -> Environment Variables.
4. Add your `https://<project>.vercel.app` origin to `CORS_ORIGINS` on the gateway.

### Option C: GitHub Pages

1. Build locally or in GitHub Actions with `working-directory: dashboard`:
   ```bash
   NEXT_PUBLIC_API_URL=https://algo-bounty.duckdns.org \
   NEXT_PUBLIC_ALGORAND_NETWORK=testnet \
   npm run build
   ```
2. Publish the `dashboard/out/` directory (include a `.nojekyll` file in `out/` so `_next/` assets are served without Jekyll filtering).
3. Add `https://icanbenchurcat.github.io` to `CORS_ORIGINS` on the gateway.
   *(Note: GitHub Pages is static-file only without `_redirects`; direct deep-links to arbitrary `/bounties/<id>` without a pre-rendered HTML file will hit `404.html` unless fronted by Cloudflare/Vercel rewrites.)*

---

## 4. Legacy Cloud Run Option

`.github/workflows/deploy-frontend.yaml` and `dashboard/Dockerfile` remain intact for Cloud Run standalone container deployments (`NEXT_OUTPUT_MODE=standalone`).
