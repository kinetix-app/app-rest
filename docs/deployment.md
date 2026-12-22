# Production deployment

Run the repository's runtime image with a managed PostgreSQL database and an Azure
Blob Storage account. The image listens on the platform's `PORT` when set and
defaults to 8000. On Render, set the **Health Check Path** to `/health/ready`.
Configure HTTPS at the hosting platform's ingress and route traffic to the
listening port. The checked-in Compose file is for local development and starts
PostgreSQL and Azurite.

## Environment and secrets

Inject these values into the API and catalogue seed jobs using the hosting platform's
secret store. The GitHub migration job only needs database credentials and TLS
configuration. It can use a separate PostgreSQL role with schema-change privileges.

| Secret | Required | Value |
| --- | --- | --- |
| `DATABASE_URL` | Yes | PostgreSQL connection URI, for example `postgresql://USER:ENCODED_PASSWORD@DB_HOST:5432/DB_NAME?sslmode=verify-full`. Percent-encode reserved characters in credentials. For `verify-full`, mount the provider's CA bundle and set `PGSSLROOTCERT` to its readable path in the API and catalogue seed jobs. |
| `AZURE_STORAGE_CONNECTION_STRING` | Yes | Azure Blob SDK connection string, for example `DefaultEndpointsProtocol=https;AccountName=ACCOUNT;AccountKey=KEY;EndpointSuffix=core.windows.net`. |
| `CLERK_SECRET_KEY` | Yes | Backend secret from the production Clerk instance. |
| `OPENAI_API_KEY` | For `trAIner` | OpenAI API key used by `POST /api/v1/me/trainer/analyze`. If omitted, the API boots normally and `trAIner` returns `503 Trainer is not configured`. |
| `FCM_SERVICE_ACCOUNT_JSON` | For Android push | Raw JSON string of the Firebase Cloud Messaging service account (`project_id`, `client_email`, `private_key`). If omitted, push delivery is disabled while in-app notifications still work. |

Set the following regular environment variables.

| Setting | Default | Production value |
| --- | --- | --- |
| `APP_ENV` | `development` | `production` (required; forbids `AUTH_MODE=basic` and public local blobs) |
| `AUTH_MODE` | `clerk` in prod | `clerk` (default when `APP_ENV=production`) |
| `CLERK_ISSUER` | — | HTTPS origin of the production Clerk instance (required in production) |
| `CLERK_AUTHORIZED_PARTIES` | `[]` | Optional JSON array of allowed Clerk `azp` origins |
| `CLERK_AUDIENCE` | — | Optional expected JWT `aud` claim |
| `AZURE_STORAGE_MEDIA_BASE_URL` | — | HTTPS account or delivery root reachable by the client, before the container name (required whenever `AZURE_STORAGE_CONNECTION_STRING` is set) |
| `AZURE_STORAGE_LOCAL_PUBLIC_READ` | `false` | `false` (must be `false` in production) |
| `AZURE_STORAGE_CONTAINER` | `exercises` | Exercise catalogue container |
| `AZURE_STORAGE_PROFILE_CONTAINER` | `profile-pictures` | Private profile, routine and league pictures container |
| `AZURE_STORAGE_POST_CONTAINER` | `post-media` | Private post media container |
| `CORS_ALLOWED_ORIGINS` | `["http://localhost:8081"]` | JSON array of permitted browser origins, when a browser frontend is deployed |
| `OPENAI_MODEL` | `gpt-5.6-luna` | OpenAI model used by `trAIner` |
| `FREE_FORM_CHECKS_PER_30_DAYS` | `3` | Free-tier AI form-check allowance per rolling 30-day window (`0..999`) |
| `FREE_AGENT_ANSWERS_LIFETIME` | `1` | Free-tier `trAIner` lifetime message allowance (`0..999`; Premium is unlimited) |
| `PREMIUM_PRICE_EUR` | `4.99` | Display price in EUR returned by `/api/v1/me/subscription` (`> 0`, max 2 decimals) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL` |
| `DATABASE_TIMEOUT_SECONDS` | `2` | PostgreSQL connect timeout in seconds (`0 < x <= 30`) |
| `PUSH_TIMEOUT_SECONDS` | `10` | FCM HTTP timeout in seconds (`0 < x <= 60`) |

See the [authentication runbook](authentication.md) for Clerk configuration.

For Neon, copy the PostgreSQL connection URI into `DATABASE_URL`, keeping
`sslmode=require&channel_binding=require`. The API and Alembic use Psycopg 3
and pass both parameters to libpq. URLs starting with `postgresql://` work
directly in both Render and the GitHub migration workflow.

## Run production migrations

1. Create a GitHub Actions environment named `production`. Add its `DATABASE_URL`
   secret with a PostgreSQL role that can apply the revisions. For `sslmode=verify-full`,
   add `DATABASE_CA_PEM` containing the provider's PEM CA bundle. The workflow writes
   it to a temporary file and sets `PGSSLROOTCERT`. Configure the environment's
   deployment branch and reviewer rules as appropriate.
2. Once the workflow and release revision are on the default branch, open
   **Actions → Migrate production database → Run workflow**. Run it before routing
   traffic to the new API. The workflow runs `alembic upgrade head` and verifies
   that all head revisions are applied. It serializes production migration runs.
3. The GitHub-hosted runner must be able to reach PostgreSQL. For a private database,
   use a runner with access to that network, or run the same Alembic commands in a
   release job on the hosting platform.

Build the API image from the migrated release revision. Start the API with the
image's default command and check `/health/live` and `/health/ready`. Then verify
authenticated access with a production Clerk session.

## Manually redeploy on Render

1. In the `production` GitHub Actions environment, add the `RENDER_DEPLOY_HOOK_URL`
   secret set to the Render service's deploy hook URL.
2. Open **Actions → Redeploy Render service → Run workflow** on the default branch.
   The workflow sends a `POST` request to the deploy hook without printing the URL
   and checks for a `2xx` HTTP response. It serializes concurrent redeploy requests.
3. Verify the deployment in Render and confirm `/health/live` and `/health/ready`
   report healthy once the rollout finishes.

## Seed production data

Run one-off jobs from the backend runtime image for the deployed release, after
migrations. Inject the production settings above and run the jobs from a network
that can reach PostgreSQL and Azure Blob Storage.

For the shared food catalogue, run:

```sh
python -m app.features.nutrition.seed
```

For the exercise catalogue, mount the approved exercise export read-only at
`/seed`, including its `index.json` and the image and video files. Validate it
first, then import it:

```sh
python -m app.features.training.seed --dataset /seed --validate-only
python -m app.features.training.seed --dataset /seed
```

The validation step checks the local export without contacting either service.
The import uploads media first, then writes catalogue records in one database
transaction. Reruns reuse matching blobs and update the existing imported rows.
Verify a seeded image and video from the deployed client.

### Seed `trAIner` demo accounts (optional)

To demonstrate each `trAIner` coaching use case on designated production or staging demo
accounts (after the food and exercise catalogues are seeded and the demo user(s) have
signed in at least once), you can use the production-flagged mirror of the POC script
against the configured `DATABASE_URL`:

```sh
# 1. Validate connection, user IDs, and catalog prerequisites without writing:
python scripts/seed_trainer_prod_demo.py \
  --weight-loss-user-id <USER_ID_1> \
  --muscle-gain-user-id <USER_ID_2> \
  --dry-run

# 2. Seed one or both demo accounts (requires explicit --production confirmation):
python scripts/seed_trainer_prod_demo.py \
  --weight-loss-user-id <USER_ID_1> \
  --muscle-gain-user-id <USER_ID_2> \
  --production
```

You can also run the individual single-scenario scripts directly with `--database-url`:

```sh
# Weight-loss coaching scenario (calorie surplus, rising weight, sparse workouts)
python scripts/seed_trainer_weight_loss.py \
  --user-id <USER_ID> \
  --database-url "$DATABASE_URL"

# Muscle-gain coaching scenario (calorie/protein deficit, declining weight, low gym volume)
python scripts/seed_trainer_muscle_gain.py \
  --user-id <USER_ID> \
  --database-url "$DATABASE_URL"
```

All scripts read `DATABASE_URL` (or `--database-url`) and only replace the target demo
user's last 30 days of meals, goals, body measurements, and workouts.

## Blob URLs and client access

The connection string sets the Azure endpoint and authorizes the backend. With
`AccountName=kinetixprod` and `EndpointSuffix=core.windows.net` in an HTTPS
connection string, a blob lives at
`https://kinetixprod.blob.core.windows.net/<container>/<blob-path>`.
An explicit `BlobEndpoint` in the connection string sets the origin instead.
[Azure Blob resource URI reference](https://learn.microsoft.com/en-us/rest/api/storageservices/fileservices/naming-and-referencing-containers--blobs--and-metadata)

For exercise images and videos, PostgreSQL stores
`<AZURE_STORAGE_MEDIA_BASE_URL>/<exercise-container>/<encoded-blob-path>`.
For example, with `AZURE_STORAGE_MEDIA_BASE_URL=https://media.example.com` and the
default exercise container, clients receive
`https://media.example.com/exercises/<encoded-blob-path>`. The seed creates a
private exercise container by default. Configure the delivery endpoint to read
from the private Azure origin and serve those paths before seeding. The stored
URLs carry no SAS token and do not grant direct access to private blobs.
Rerun the import if the delivery root changes.

Post images, profile pictures, routine covers and league pictures live in private
Azure containers. Clients fetch them through authenticated backend API routes.
