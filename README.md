# pool-on-solar

Automate the activation / deactivation of a Jandy iAquaLink pool cleaning system and lights using live Tesla Energy solar surplus, deployed on **Vercel** (Python 3.14 on Fluid Compute + Vercel Schedules + Vercel Runtime Cache + Private Vercel Blob + BigQuery).

## Architecture

| Path | Vercel Primitive | Purpose |
| :--- | :--- | :--- |
| [public/](public/) | Static CDN Assets | Client-side Tesla Energy & iAquaLink dashboard (`/`) calling the FastAPI JSON endpoints. |
| [app.py](app.py) | FastAPI Function | Pure JSON/PEM API: `/api/status`, `/api/scheduler/{pause,resume}`, `/api/oauth/{register,login,callback}`, `/api/healthz`, and `/.well-known/appspecific/com.tesla.3p.public-key.pem`. |
| [jobs.py](jobs.py) | Vercel Schedules (`@schedule`) | Code-declared Python schedules registered via `vercel-schedules`: `pool-on-solar.automation` (every 15 min, `America/Los_Angeles`) controls iAquaLink pool pumps & lights, and `pool-on-solar.analysis` (daily at `04:00`, `America/Los_Angeles`) pushes yesterday's power & energy history to BigQuery. |
| [pool_on_solar/](pool_on_solar/) | Shared Python package | Config ([config.json](config.json)), Private Vercel Blob token store (`vercel.blob` for rotating Tesla OAuth tokens), Vercel Runtime Cache wrapper (`vercel.cache.RuntimeCache` for status snapshots, Tesla site ID, schedule idempotency, and last-run status), official `vercel.schedules.sync` adapter, Tesla Fleet API client, automation, BigQuery analysis, and status collector. |

## Requirements

* [Tesla Energy system](https://www.tesla.com/energy) (solar panels, and optionally Powerwall) via the **Tesla Fleet API**
* [Jandy iAquaLink](https://www.jandy.com/en/products/controls/system-components/interfaces/iaqualink) (pool pump controls)
* [Vercel](https://vercel.com) project with a **Private Vercel Blob** store
* Google Cloud **BigQuery** tables (`POWER_TABLE_ID` and `ENERGY_TABLE_ID`) for daily energy history

## Setup & Deployment

### 1. Link the project & create a Private Vercel Blob store

```bash
vercel link
vercel blob create-store pool-on-solar --access private
```

Connect the Blob store to the project so `BLOB_STORE_ID` (with automatic Vercel OIDC) or `BLOB_READ_WRITE_TOKEN` is injected. This stores only the rotating Tesla OAuth token (`tesla/token.json`).

### 2. Generate a Tesla Fleet API EC key pair & attach domain

```bash
openssl ecparam -name prime256v1 -genkey -noout -out private-key.pem
openssl ec -in private-key.pem -pubout -out public-key.pem

vercel env add TESLA_PUBLIC_KEY_PEM production --type config < public-key.pem
vercel domains add <your-domain>
vercel deploy --prod
```

This publishes `https://<your-domain>/.well-known/appspecific/com.tesla.3p.public-key.pem`.

### 3. Register your Tesla Developer App & authorize

1. Create an app at [developer.tesla.com](https://developer.tesla.com):
   - **Allowed Origin:** `https://<your-domain>`
   - **Allowed Redirect URI:** `https://<your-domain>/api/oauth/callback`
   - **Scope:** enable **Energy Product Information** (`energy_device_data`)
2. Set the required Production environment variables (each command prompts for its value so secrets stay out of shell history):
   ```bash
   vercel env add TESLA_CLIENT_ID production --type config
   vercel env add TESLA_CLIENT_SECRET production --type secret
   vercel env add IAQUALINK_USER_ID production --type config
   vercel env add IAQUALINK_PASSWORD production --type secret
   printf 'true' | vercel env add OAUTH_ENABLED production --type config
   # Optional (saves one /api/1/products call per run):
   vercel env add ENERGY_SITE_ID production --type config
   ```
3. Deploy, register your partner domain, and complete Tesla login:
   ```bash
   vercel deploy --prod
   curl -X POST https://<your-domain>/api/oauth/register
   ```
   Then open `https://<your-domain>/api/oauth/login` in your browser. On callback, the rotating OAuth tokens are saved to Private Vercel Blob and your `energy_site_id` is returned in JSON.
4. Disable the OAuth endpoints and redeploy:
   ```bash
   vercel env rm OAUTH_ENABLED production
   vercel deploy --prod
   ```

### 4. Configure BigQuery credentials for daily analysis

Set the target BigQuery tables:

```bash
printf 'pool-on-solar.hilo_tesla.power' | vercel env add POWER_TABLE_ID production --type config
printf 'pool-on-solar.hilo_tesla.energy' | vercel env add ENERGY_TABLE_ID production --type config
```

Then configure **one** GCP authentication method and redeploy (`vercel deploy --prod`):

- **Option A — Keyless Vercel OIDC → GCP Workload Identity Federation (recommended):**
  Create a [GCP Workload Identity Pool & OIDC provider](https://cloud.google.com/iam/docs/workload-identity-federation-with-other-clouds#oidc) (see also [Vercel's GCP OIDC guide](https://vercel.com/docs/oidc/gcp)) trusting Vercel and grant `roles/bigquery.dataEditor` + `roles/iam.workloadIdentityUser` to your BigQuery service account:
  ```bash
  gcloud iam workload-identity-pools create vercel \
    --project="<GCP_PROJECT_ID>" \
    --location="global" \
    --display-name="Vercel"

  gcloud iam workload-identity-pools providers create-oidc vercel-oidc \
    --project="<GCP_PROJECT_ID>" \
    --location="global" \
    --workload-identity-pool="vercel" \
    --issuer-uri="https://oidc.vercel.com/<VERCEL_TEAM_SLUG>" \
    --allowed-audiences="https://vercel.com/<VERCEL_TEAM_SLUG>" \
    --attribute-mapping="google.subject=assertion.sub"

  gcloud iam service-accounts add-iam-policy-binding "<GCP_SERVICE_ACCOUNT_EMAIL>" \
    --project="<GCP_PROJECT_ID>" \
    --role="roles/iam.workloadIdentityUser" \
    --member="principal://iam.googleapis.com/projects/<GCP_PROJECT_NUMBER>/locations/global/workloadIdentityPools/vercel/subject/owner:<VERCEL_TEAM_SLUG>:project:pool-on-solar:environment:production"
  ```
  Then set the Vercel config variables and redeploy:
  ```bash
  vercel env add GCP_PROJECT_ID production --type config
  vercel env add GCP_PROJECT_NUMBER production --type config
  printf 'vercel' | vercel env add GCP_WORKLOAD_IDENTITY_POOL_ID production --type config
  printf 'vercel-oidc' | vercel env add GCP_WORKLOAD_IDENTITY_POOL_PROVIDER_ID production --type config
  vercel env add GCP_SERVICE_ACCOUNT_EMAIL production --type config
  vercel deploy --prod
  ```
- **Option B — Service Account JSON secret:**
  Store a JSON key for a least-privilege BigQuery service account (`roles/bigquery.dataEditor`) and redeploy:
  ```bash
  vercel env add GOOGLE_SERVICE_ACCOUNT_JSON production --type secret < service-account-key.json
  vercel deploy --prod
  ```

### 5. Protecting the deployment

Enable **Vercel Deployment Protection** (Vercel Authentication) on all deployments (including Production) via CLI:

```bash
printf '{"ssoProtection":{"deploymentType":"all"}}' \
  | vercel api /v9/projects/pool-on-solar -X PATCH --input -
```

*(Complete step 3 before enabling Production Deployment Protection so Tesla can fetch `/.well-known/appspecific/com.tesla.3p.public-key.pem` during partner registration.)*

## Configuration Reference

Edit [config.json](config.json) (or pass a JSON string in `POOL_CONFIG_JSON`) to adjust pool/light devices, power thresholds (`activation_excess_power`, `deactivation_excess_power`), operating windows, and location (`timezone`, `latitude`, `longitude`).

### Environment Variables

| Variable | Required | Description |
| :--- | :--- | :--- |
| `TESLA_CLIENT_ID` | Yes | Tesla Fleet API OAuth Client ID |
| `TESLA_CLIENT_SECRET` | Setup only | Required for `/api/oauth/register` and `/api/oauth/callback` |
| `TESLA_PUBLIC_KEY_PEM` | Yes | PEM public key served at `/.well-known/appspecific/com.tesla.3p.public-key.pem` |
| `TESLA_API_BASE_URL` | No | Regional Fleet API base URL (default NA: `https://fleet-api.prd.na.vn.cloud.tesla.com`) |
| `ENERGY_SITE_ID` | No | Tesla Energy site ID (auto-discovered if omitted) |
| `IAQUALINK_USER_ID` | Yes | iAquaLink account email |
| `IAQUALINK_PASSWORD` | Yes | iAquaLink account password |
| `BLOB_STORE_ID` / `BLOB_READ_WRITE_TOKEN` | Yes | Private Vercel Blob store credentials |
| `POWER_TABLE_ID` / `ENERGY_TABLE_ID` | Yes (analysis) | BigQuery target tables (`<project>.<dataset>.<table>`) |
| `GCP_PROJECT_ID`, `GCP_PROJECT_NUMBER`, `GCP_WORKLOAD_IDENTITY_POOL_ID`, `GCP_WORKLOAD_IDENTITY_POOL_PROVIDER_ID`, `GCP_SERVICE_ACCOUNT_EMAIL` | For OIDC WIF | Keyless Vercel OIDC authentication to BigQuery |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Alternative to WIF | GCP service account JSON key for BigQuery |
| `OAUTH_ENABLED` | No | Set `true` temporarily to enable `/api/oauth/*` setup routes |
| `DRY_RUN` | No | Set `true` to log pool/light actions without switching devices |
| `STATUS_CACHE_TTL_SECONDS` | No | Dashboard Vercel Runtime Cache TTL in seconds (default `60`) |
| `POOL_CONFIG_JSON` | No | Optional JSON override for [config.json](config.json) |

## Local Development & Tests

```bash
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/python -m unittest discover -s tests -v
vercel env pull .env.local
vercel dev
```
