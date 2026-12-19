# BAROGROOVE — Engineering Learnings & Operational Gotchas

## 1. Security & Multi-Tenancy Learnings

### 1.1 Never Derive Stateless OAuth State Keys from Public Project Identifiers
- **Gotcha**: `_StateStore._get_state_fernet()` in `backend/app/routes/pairing.py` originally fell back through `settings.firebase_project_id` (`"barogroove-project"`) and the literal `"barogroove-oauth-state-default-key"` when `BG_TOKEN_ENCRYPTION_KEY` was unset. Because `_decode_token()` accepted any validly encrypted `bg1.<fernet>` token on a memory/Firestore miss, knowing the public Firebase project ID was sufficient to forge an OAuth state token for any `user_id` and `return_to` redirect target.
- **Pattern**: Unwrap explicit `SecretStr` values via `.get_secret_value()`, reject masked placeholders (`"**********"`), and when no explicit secret is configured, generate and cache a 256-bit per-process CSPRNG secret via `secrets.token_bytes(32)`.

### 1.2 Order of Operations on Provider Configuration Endpoints
- **Gotcha**: On `/api/pair/{provider}/configure`, checking admin/IAP credentials before validating the submitted `state` parameter caused unissued or forged `state` strings to return `401 Unauthorized` instead of `400 bad_state`, masking state-fixation probing and breaking the tenancy invariant (`TestUnknownStateWritesNothing`).
- **Pattern**: Validate and consume `_states.take(state)` first (`400 bad_state` on miss or provider mismatch), then enforce environment/admin/IAP authorization before mutating Secret Manager or `os.environ`.

### 1.3 Strict Environment Gating for Developer Identity Headers
- **Gotcha**: `X-Barogroove-User` is essential for zero-credential local development and deterministic `pytest` fixtures, but honoring it unconditionally in `current_user_id()` allows unauthenticated header spoofing if exposed in `prod`.
- **Pattern**: Gate `X-Barogroove-User` strictly to `settings.environment in ("local", "test")`.

---

## 2. Backend Performance & Concurrency Learnings

### 2.1 Avoid Per-Request `gcloud` Subprocess Spawns on Single-Worker Uvicorn
- **Gotcha**: Calling `subprocess.run(["gcloud", "auth", "print-access-token"])` inside synchronous BigQuery or Gemini Data Analytics helpers blocks the single-worker Uvicorn event loop for `450–8,000 ms` on every cache miss, stalling concurrent SSE streams and `/healthz` probes.
- **Pattern**: Cache the GCP bearer token in memory with a `threading.Lock` and a 50-minute (`3,000 s`) TTL, resolving `google.auth.default()` (ADC) and the Cloud Run metadata server (`169.254.169.254`) before falling back to the `gcloud` CLI. Always invalidate the cached token if `urllib.request.urlopen` is monkeypatched in tests so offline test suites remain hermetic.

### 2.2 Dict-Compatible Bounded LRU + TTL Caches
- **Gotcha**: Module-level dict caches (`_QNA_MEM_CACHE`, `_BQ_MEM_CACHE`) grow without bound in long-lived containers, but replacing them with a custom class breaks tests that call `_QNA_MEM_CACHE.clear()` or index into the cache directly.
- **Pattern**: Subclass `collections.OrderedDict` (`_BoundedLRUTTLCache`) with a `threading.RLock`, `maxsize=256`, and `ttl_seconds=3600.0` so standard `dict` methods (`[]`, `.get()`, `.clear()`, `in`, `len()`) continue to work seamlessly while enforcing both LRU eviction and TTL expiry.

---

## 3. UX, A2UI v1.0 & Flutter Web Learnings

### 3.1 `RepaintBoundary` Isolation Around High-Frequency `CustomPaint` Canvases
- **Gotcha**: In `dataviz_screen.dart`, `almanac_screen.dart`, and `sky_dial.dart`, typing or dictating into `DataVizQuestionField` or scrolling parent views triggered parent widget rebuilds that cascaded into redundant canvas repaints across the `260×260` 9-spoke `SkyDial`, the `180×180` Cohort Donut chart, and the standing Data Viz charts.
- **Pattern**: Wrap each `CustomPaint` widget (and self-contained chart card) in a `RepaintBoundary` and ensure `CustomPainter.shouldRepaint` performs structural value comparisons rather than returning `true` or relying on reference identity of freshly allocated lists.

### 3.2 Enforcing the 3-Rung Disclosure Budget (`≤ 1.25×` Viewport Height at `390×844`)
- **Gotcha**: Rendering the 4-pill KPI summary strip unconditionally above the Almanac and Telemetry Inspector views pushed Rung-0 vertical height to `1.34×` on a `390×844` mobile viewport.
- **Pattern**: Collapse secondary KPI summary strips into a Rung-1 `ExpansionTile` on compact viewports (`< 900 px` in Almanac, `< 600 px` in Telemetry Inspector) and omit redundant global KPI strips when a task-specific mode (such as Cohort Paste/Check) is active.

---

## 4. Deployment & Infrastructure Learnings

### 4.1 Bridging `firebase-tools` (Node 25 `fetch`) with `gcloud` Legacy ADC
- **Gotcha**: When running `deploy/deploy.sh` under `CLOUDSDK_ACTIVE_CONFIG_NAME=netdev`, `firebase-tools` fails with `HTTP 403: The firebase.googleapis.com API requires a quota project` if it falls back to `gcloud` user Application Default Credentials (`~/.config/gcloud/legacy_credentials/<account>/adc.json`) because Node 25's native `globalThis.fetch` inside `firebase-tools/lib/apiv2.js` does not attach the `x-goog-user-project` header.
- **Pattern**: `deploy/deploy.sh` now automatically bridges the active `gcloud` account's `adc.json` and injects `x-goog-user-project: ${PROJECT_ID}` via an ephemeral Node preload (`NODE_OPTIONS="--require ..."`) whenever `firebase projects:list` detects an unauthenticated or stale `firebase-tools` configstore.


### 4.2 Delimited Placeholders in Knative Manifest Substitution
- **Gotcha**: Substituting bare `PROJECT_ID` via `sed -e "s|PROJECT_ID|${PROJECT_ID}|g"` in `deploy/cloudbuild.yaml` matched the substring inside `name: BG_FIREBASE_PROJECT_ID` in `deploy/cloudrun.yaml`, rewriting the live Cloud Run env var name into `BG_FIREBASE_barogroove-project`.
- **Pattern**: Wrap template placeholders in explicit double-underscore sentinels (`__PROJECT_ID__`, `__PROJECT_NUMBER__`, `__IMAGE_URL__`) and pin a regression test that renders the manifest and verifies env var names survive intact.

### 4.3 Router-Level Fail-Closed Auth Outside `local`/`test`
- **Gotcha**: Attaching `Depends(_resolve_user)` per-endpoint left analytics/cache/telemetry endpoints exposed when omitted, and falling back to `"demo"` or honoring `X-Barogroove-User` outside `local`/`test` leaked the 15-year scrobble corpus and AI telemetry in `prod`.
- **Pattern**: Attach `dependencies=[Depends(_resolve_user)]` at the `APIRouter` level on `/api/almanac`, enforce `401` + strict self-only `uid` scoping on `/api/telemetry` / `/api/observability` / `/api/dataviz` / live `/api/advisor` mutations whenever `environment not in ("local", "test")`, and hide `/api/docs`, `/api/openapi.json`, localhost CORS origins, and health telemetry counters in `prod`.


---

## 5. Gemini 4 Hydrogen & Neon + Mobile-First Upgrade Learnings (2026-12-01)

### 5.1 Gemini 4 API Contract: `thinkingConfig`, Thought-Part Filtering & Prefix Caching
- **Gotcha**: Gemini 4 Hydrogen (`gemini-4-hydrogen`) and Gemini 4 Neon (`gemini-4-neon`) deprecate sampling parameters (`temperature`, `top_p`, `top_k`, `candidate_count`), share a single `maxOutputTokens` budget across thinking + output tokens, and prepend `{"thought": true, "text": "..."}` parts ahead of the JSON answer in `candidates[0].content.parts`. Reading `parts[0]["text"]` crashes `json.loads()`.
- **Pattern**: Centralize calls in `backend/app/gemini_client.py`: strip custom sampling fields, emit `thinkingConfig: {"thinkingLevel": ...}` + explicit `responseSchema` with `maxOutputTokens: 8192`, filter `[p for p in parts if not p.get("thought")]`, record `thoughtsTokenCount` / `cachedContentTokenCount` in `TokenUsageMetrics`, and place static instructions/registries before dynamic scrobble state to maximize Gemini 4's automatic 95% implicit prefix cache.

### 5.2 Dual-Model Routing, Connection Pooling & Input Bounds
- **Pattern**: Route interactive voice/tap Forge turns to `gemini-4-hydrogen` (`low` thinking) for sub-second response and analytical DataViz/Almanac QnA + multi-constraint synthesis to `gemini-4-neon` (`medium`/`high` thinking) with automatic failover (`Neon -> Hydrogen -> deterministic agent`) across `global` and `europe-west1` Vertex endpoints. Reuse a module-pooled `httpx.Client`, offload sync engine calls via `asyncio.to_thread` / `run_in_threadpool`, cap `audio_base64` (`5.6M` chars, allowlisted audio MIMEs) and prompt lengths, and sanitize untrusted scrobble metadata against prompt injection.

### 5.3 Mobile-First PWA Ergonomics & Dart 3 `dart:js_interop`
- **Pattern**: Enforce `100dvh` + dual Light/Dark `theme-color` meta tags in `web/index.html`, combine `viewInsets.bottom + viewPadding.bottom` on mobile bottom-sheet composers so virtual keyboards and home indicators never clip inputs, guarantee `>= 48x48dp` touch targets with tactile haptics on `<600dp` screens, and use `dart:js_interop` / `dart:js_interop_unsafe` in `voice_io_web.dart` and `pwa_install_web.dart` (replacing removed `dart:js` `allowInterop`).

---

## 6. CI/CD, Ruff Python 3.13 & Public Mirror Guardrails (2026-12-18)

### 6.1 Duplicate YAML Key Parse Failure in `subosito/flutter-action`
- **Gotcha**: `.github/workflows/ci.yml` carried two `channel:` keys (`channel: 'stable'` + `channel: stable`) under `subosito/flutter-action@v2`, causing GitHub Actions to fail workflow parsing in `0s` before spinning up any job.
- **Pattern**: Pin `flutter-version: 3.47.3` alongside `channel: stable`, include `master` in `pull_request.branches`, and keep `actions/checkout@v7` / `actions/setup-python@v7` on Node 24-native majors.

### 6.2 Full Ruff Python 3.13 (`UP` / `SIM` / `B905` / `ANN`) Alignment
- **Gotcha**: `pyproject.toml` targets `py313` with `E, F, I, UP, B, SIM, ANN`, which flagged 380 lint violations (`UP017`, `UP035`, `UP037`, `UP047`, `B905`, `SIM105`, `ANN*`) and 89 unformatted files across `backend/`, `scripts/`, and `tests/`.
- **Pattern**: Run `ruff check` + `ruff format --check` cleanly with explicit `strict=` on every `zip()` call (`strict=False` for sliding windows like `zip(points, points[1:])` and external API responses; `strict=True` for fixed-length domain vectors) and PEP 695 generic type parameters (`def run[T](...)`).

### 6.3 Isolating Public Mirror `deploy.yml` from Live Production
- **Gotcha**: `jpaquay/myshippedpy` is the public open-source mirror, whereas live `bg.netdev.be` / `barogroove-api` in `barogroove-project` runs the private `jpaquay/barogroove` image (`bridge.py`, private IAM allowlist) and `myshippedpy` intentionally lacks WIF secrets and production approval reviewers.
- **Pattern**: Keep `.github/workflows/deploy.yml` restricted to `workflow_dispatch:` (with `barogroove-project` default and `hosting:barogroove` multisite scoping in `deploy/deploy.sh`) so `push` events never overwrite live production or fail on missing credentials.
