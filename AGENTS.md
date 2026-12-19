# BAROGROOVE — Agentic Engineering Guide (`Apps/bgwork/BGgroove`)

| Field | Value |
| :--- | :--- |
| **Service / Domain** | `barogroove-api` · `https://bg.netdev.be` |
| **GCP Project / Region** | `barogroove-project` · `europe-west1` (Belgium) |
| **Git Author Identity** | `jpaquay+github@gmail.com` (`~/.gitconfig-personal`) |
| **Preferred AI Models** | `gemini-4-hydrogen` (Fast Forge) · `gemini-4-neon` (Deep Analytics) |

## 1. Security & Operational Guardrails
1. **Zero Hardcoded Secrets**: Resolve all secrets via Google Cloud Secret Manager (`sm://` / `secretKeyRef`) or runtime env vars. Never commit `.env`, `*.pem`, `*.key`, or `frontend/build/web/` artifacts.
2. **Fail-Closed Production Auth**: Outside `local`/`test`, every user-scoped route (`/api/almanac/*`, `/api/telemetry/*`, `/api/dataviz/*`, live `/api/advisor/*`) must require a verified token and reject `X-Barogroove-User`.
3. **Delimited Manifest Placeholders**: Use `__PROJECT_ID__`, `__PROJECT_NUMBER__`, and `__IMAGE_URL__` in `deploy/cloudrun.yaml` so `sed` never rewrites `BG_FIREBASE_PROJECT_ID`.
4. **3-Tier Documentation**:
   - Overview & quickstart: [`README.md`](README.md)
   - Architecture review: [`docs/ARCHITECTURE_REVIEW.md`](docs/ARCHITECTURE_REVIEW.md)
   - Engineering learnings: [`docs/LEARNINGS.md`](docs/LEARNINGS.md)
