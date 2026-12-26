<p align="center">
  <img src="pr_review_agent/static/assets/staffreview-logo.png" alt="StaffReview logo" width="88" />
</p>

<h1 align="center">StaffReview</h1>

<p align="center">
  Open-source, diff-aware AI pull request review agent for GitHub Apps — built in pure Python with FastAPI, LangGraph, Pydantic AI, and Groq/OpenAI.
</p>

<p align="center">
  <a href="https://staffreview-ai.vercel.app/">Live Showcase</a> ·
  <a href="https://github.com/apps/staffreview">Install GitHub App</a> ·
  <a href="https://github.com/kuldeep27396/pr-review-agent/pull/34">PR #34 Smoke Demo</a> ·
  <a href="https://github.com/kuldeep27396/pr-review-agent/pull/31">PR #31 Demo</a> ·
  <a href="https://kuldeep-pal.in">Built by Kuldeep Pal</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/LangGraph-Orchestration-1C3C3C?style=flat-square" alt="LangGraph" />
  <img src="https://img.shields.io/badge/Pydantic_AI-Engine-E92063?style=flat-square&logo=pydantic&logoColor=white" alt="Pydantic AI" />
  <img src="https://img.shields.io/badge/Groq-openai%2Fgpt--oss--120b-F55036?style=flat-square" alt="Groq" />
  <img src="https://img.shields.io/badge/OpenAI-Fallback-412991?style=flat-square&logo=openai&logoColor=white" alt="OpenAI" />
  <img src="https://img.shields.io/badge/PostgreSQL-Queue_%26_Checkpoints-4169E1?style=flat-square&logo=postgresql&logoColor=white" alt="PostgreSQL" />
  <img src="https://img.shields.io/badge/Vercel-Hosted-000000?style=flat-square&logo=vercel&logoColor=white" alt="Vercel" />
  <img src="https://img.shields.io/badge/GitHub_App-StaffReview-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub App" />
  <img src="https://img.shields.io/badge/License-MIT-059669?style=flat-square" alt="MIT License" />
</p>

<p align="center">
  <img src="pr_review_agent/static/assets/hero-studio.jpg" alt="StaffReview diff-aware AI pull request analysis illustration" width="760" />
</p>

---

StaffReview catches security flaws, logic bugs, and cross-file regressions directly on the lines you changed — with deterministic policy gates that never auto-approve failed, capped, or incomplete reviews. Install the hosted GitHub App in two minutes, or fork and self-host on your own keys and database.

## Why StaffReview

- **Honest coverage & verdict gating**: Timeouts, truncated diffs, skipped/deferred files, or unverified high/critical claims block `APPROVE` automatically in code (`pr_review_agent/policy.py`).
- **Snapshot pinning & idempotency**: Reviews pin base/head SHAs, embed operation markers (`<!-- pr-review-agent:op=... -->`), and reconcile ambiguous publishes via lookup instead of blind retries ([PR #32](https://github.com/kuldeep27396/pr-review-agent/pull/32)).
- **Dual review engines**: Run either the `legacy` LangGraph pipeline or the `pydantic_ai` engine with bounded verification passes and specialist checks, both validated by the same offline replay suite.
- **Interactive PR commands**: Mention `@agent` / `@pr-review-agent` on review threads, or run `/staff-review [focus]` on a PR conversation comment to trigger a targeted follow-up review.
- **Open source & BYOK**: MIT-licensed software supporting Groq and OpenAI with configurable fallback providers and zero vendor lock-in.

## StaffReview vs CodeRabbit

| Dimension | StaffReview | CodeRabbit (commercial positioning) |
| --- | --- | --- |
| **License & transparency** | MIT open source — inspect prompts, policy gates, and retry logic | Closed-source SaaS platform |
| **Cost model** | Free software — pay only your own LLM tokens and hosting | Free for public repos; per-seat paid plans for private teams |
| **Self-hosting & VPC** | Docker Compose, Render, Railway, or Vercel configs included | Managed cloud (dedicated options on enterprise tiers) |
| **Model & provider choice** | BYOK — Groq (`openai/gpt-oss-120b`, Llama) or OpenAI with fallbacks | Vendor-managed model routing |
| **Failure & coverage honesty** | Hard-enforced in code — incomplete/failed checks never auto-approve | Vendor-controlled summary behavior |
| **Duplicate & retry safety** | Operation markers, lookup-only ambiguous recovery, lease fencing | Managed internally |
| **Ecosystem polish** | GitHub PRs, inline threads, and `/staff-review` | Broader ecosystem (IDE plugins, Jira/Linear links, analytics) |

## Live Snapshot

Measured from `kuldeep27396/pr-review-agent`:

- **Live smoke review ([PR #34](https://github.com/kuldeep27396/pr-review-agent/pull/34))**: Opened `08:44:55Z` → posted review `08:45:01Z` (**~6s end to end**), catching an intentional SQL injection and empty-list `ZeroDivisionError` with zero false positives on the clean helper.
- **Offline regression evals**: `18/18` passing on both `--engine legacy` and `--engine pydantic_ai` with `0` forbidden approvals.
- **Coverage**: `31` reviewable file extensions (`DEFAULT_REVIEWABLE_EXTENSIONS` in `pr_review_agent/config.py`).
- **History**: `34` PRs, `82` commits on `main`, `14` automated StaffReview reviews recorded across repo PRs, and `5` additive SQL migrations (`migrations/001–005.sql`).

## Architecture (HLD)

<p align="center">
  <img src="pr_review_agent/static/assets/architecture-hld.jpg" alt="StaffReview High-Level Architecture Diagram: GitHub App Webhook, FastAPI /webhook, Inline vs PostgreSQL + Worker Durable Queue, LangGraph & Pydantic AI engines with Groq/OpenAI, Policy Gate, and Idempotent Publisher" width="100%" />
</p>

### Mermaid Component Diagram

```mermaid
flowchart LR
  GH["GitHub App\n(PR & Comment Webhooks)"] -->|"HMAC-SHA256"| API["FastAPI\nPOST /webhook"]
  API --> DEDUPE["Dedupe + Pin\nbase SHA / head SHA\nBase-Branch TOML"]

  DEDUPE -->|"No DATABASE_URL\n(Inline — Vercel)"| ENGINE
  DEDUPE -.->|"DATABASE_URL set\n(202 Accepted)"| PG[("PostgreSQL Queue\nmigrations 001-005")]
  PG -.->|"Leased + Heartbeat"| WRK["Worker\npython -m pr_review_agent.worker"]
  WRK -.-> ENGINE

  subgraph ENGINE["Analysis & Verification"]
    direction TB
    LG["LangGraph Engine\n(legacy)"]
    PA["Pydantic AI Engine\n(pydantic_ai)"]
    LLM["Groq / OpenAI\n(+ optional fallback)"]
    LG --> LLM
    PA --> LLM
  end

  ENGINE --> GATE["Policy Gate\nNo APPROVE on failures,\ncaps, or unverified highs"]
  GATE --> PUB["Idempotent Publisher\nop= marker + lookup retry"]
  PUB --> OUT["GitHub PR Review\nSummary + Inline Comments"]
```

### End-to-End Request & Recovery Flow

```mermaid
sequenceDiagram
  autonumber
  participant GH as GitHub
  participant API as FastAPI /webhook
  participant Q as PostgreSQL + Worker
  participant ENG as Review Engine + LLM
  participant PUB as Policy Gate & Publisher

  GH->>API: pull_request / issue_comment / review_comment
  API->>API: Verify HMAC signature & deduplicate delivery
  alt DATABASE_URL configured (durable mode)
    API->>Q: Persist job + pinned SHAs (202 Accepted)
    Q->>ENG: Worker claims lease + heartbeat
  else Inline mode (current Vercel deploy)
    API->>ENG: Run review directly
  end
  ENG->>GH: Fetch PR files & base-branch .pr_review_agent.toml
  ENG->>ENG: Diff planner + AST impact + specialist & claim checks
  ENG->>PUB: Findings + coverage facts + limitations
  PUB->>PUB: Enforce deterministic verdict gate
  alt First publish attempt
    PUB->>GH: POST /pulls/{pr}/reviews (with op= marker)
  else Ambiguous prior attempt (timeout / crash)
    PUB->>GH: Lookup existing op= marker before retrying
  end
  PUB->>GH: Record publication state (published / skipped)
```

### Real Production Log Trace (PR #34 Smoke Test)

Sanitized excerpt from live Vercel production logs (`pr-review-agent-4neq`, `2026-12-26`, `~6s` total from PR creation at `08:44:55Z` to posted review at `08:45:01Z`; timestamps converted from IST `+05:30` to UTC):

```text
08:44:57.609Z [INFO]    Received GitHub event=pull_request delivery=a0586dc4-0108-11f2-9789-efafc0041bfb
08:44:57.797Z [INFO]    HTTP Request: POST https://api.github.com/app/installations/115367907/access_tokens "HTTP/1.1 201 Created"
08:44:58.042Z [INFO]    HTTP Request: GET  https://api.github.com/repos/kuldeep27396/pr-review-agent/pulls/34 "HTTP/1.1 200 OK"
08:44:58.139Z [INFO]    HTTP Request: GET  https://api.github.com/repos/kuldeep27396/pr-review-agent/contents/.pr_review_agent.toml?ref=446ba957... "HTTP/1.1 404 Not Found"
08:44:58.449Z [INFO]    HTTP Request: GET  https://api.github.com/repos/kuldeep27396/pr-review-agent/pulls/34/reviews?per_page=100&page=1 "HTTP/1.1 200 OK"
08:44:58.768Z [INFO]    HTTP Request: GET  https://api.github.com/repos/kuldeep27396/pr-review-agent/pulls/34/files?per_page=100&page=1 "HTTP/1.1 200 OK"
08:44:59.164Z [INFO]    HTTP Request: GET  https://api.github.com/repos/kuldeep27396/pr-review-agent/contents/smoke_demo/order_service.py?ref=e6a65c60... "HTTP/1.1 200 OK"
08:45:00.202Z [INFO]    HTTP Request: POST https://api.groq.com/openai/v1/chat/completions "HTTP/1.1 200 OK"
08:45:00.243Z [ERROR]   LLM request failed provider=groq model=llama-3.3-70b-versatile status=404 request_id=req_01marrcmy0ene9ze8y21b8s1av
08:45:00.243Z [WARNING] LLM provider failed provider=groq model=llama-3.3-70b-versatile fallback=False
08:45:00.247Z [ERROR]   Falling back to local summary generation
08:45:02.213Z [INFO]    HTTP Request: POST https://api.github.com/repos/kuldeep27396/pr-review-agent/pulls/34/reviews "HTTP/1.1 200 OK"
08:45:02.413Z [INFO]    Publication intent finished owner=kuldeep27396 repo=pr-review-agent pr=34 op=dce507ac5b9c25bcd7c401b5 state=published
08:45:03.620Z [INFO]    Received GitHub event=pull_request_review delivery=a410d898-0108-11f2-8648-b494a5e2ed6d
```

> **Note on the trace:** The `404` on `.pr_review_agent.toml` is normal when a repo has no TOML config. The `404` on `llama-3.3-70b-versatile` triggers clean degradation to the local summary when `FALLBACK_LLM_PROVIDER` is unset — see the **Model note** under Self-Hosting.

<details>
<summary>Pipeline visual artwork (from the live showcase page)</summary>
<p align="center">
  <img src="pr_review_agent/static/assets/architecture-flow.jpg" alt="Stylized 4-stage StaffReview pipeline illustration: ingest, durable storage, dual engine analysis, and verified shield" width="840" />
</p>
</details>

### HTTP Endpoints

| Route | Purpose |
| --- | --- |
| `GET /` | Serves the StaffReview landing page for `Accept: text/html`; returns JSON service status for API clients |
| `GET /showcase` | Always serves the interactive StaffReview showcase page |
| `GET /health` | Liveness check (`200` when running) |
| `GET /ready` | Readiness check (`database_ready`, `durable_queue`, `missing_configuration`) |
| `POST /webhook` | Signed GitHub App webhook receiver (`pull_request`, `pull_request_review_comment`, `issue_comment`) |

## Quickstart: Hosted GitHub App

1. Install **[StaffReview on GitHub](https://github.com/apps/staffreview)** on one test repo or all repos.
2. Open or update a pull request (`opened`, `synchronize`, `reopened`, or `ready_for_review`).
3. Optionally interact via comments:
   - `@agent why is this risky?` on a PR review thread
   - `/staff-review focus on auth` on a PR conversation comment
   - `@agent ignore` or `@agent summary-only` in the PR title or body

### Optional Repo Config (`.pr_review_agent.toml`)

Place `.pr_review_agent.toml` at the repository root. It is read **strictly from the merge base SHA**, so untrusted PR branches cannot weaken rules or alter bot aliases (and `PUBLICATION_MODE` can only be set by the deployment environment).

```toml
[review]
exclude_patterns = ["docs/**", "vendor/**"]
max_files_to_review = 10
max_comments_per_review = 10
review_simple_changes = false
enable_incremental_reviews = true
enable_test_plan = true
enable_conversation = true
ignore_keywords = ["@agent ignore"]
summary_only_keywords = ["@agent summary-only"]
staff_review_commands = ["/staff-review"]
bot_aliases = ["@agent", "@pr-review-agent"]
```

## Self-Hosting

### GitHub App Permissions & Events

Configure your GitHub App with webhook URL `https://your-domain/webhook` and:

- **Repository permissions**:
  - `Contents: Read`
  - `Metadata: Read`
  - `Pull requests: Write`
  - `Issues: Write` (only needed if you want `/staff-review` replies on PR conversation comments)
- **Subscribed webhook events**:
  - `Pull request`
  - `Pull request review comment`
  - `Issue comment`

### Environment Variables

Required:

```env
GITHUB_APP_ID=123456
GITHUB_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\n..."
GITHUB_WEBHOOK_SECRET=your_webhook_secret
GROQ_API_KEY=gsk_...                  # required when LLM_PROVIDER=groq
```

Common optional settings (exact defaults from `pr_review_agent/config.py`):

```env
OPENAI_API_KEY=sk-...                 # required when LLM_PROVIDER=openai
LLM_PROVIDER=groq                     # groq | openai
FALLBACK_LLM_PROVIDER=                # optional: groq | openai
FALLBACK_GROQ_API_KEY=                # defaults to GROQ_API_KEY
FALLBACK_OPENAI_API_KEY=              # defaults to OPENAI_API_KEY
ALLOWED_FALLBACK_PROVIDERS=           # optional allowlist (e.g. openai,groq)

REVIEW_MODEL=openai/gpt-oss-120b
SUMMARY_MODEL=llama-3.3-70b-versatile
FALLBACK_REVIEW_MODEL=llama-3.3-70b-versatile
FALLBACK_SUMMARY_MODEL=llama-3.1-8b-instant

PUBLICATION_MODE=advisory             # deployment-only: off | shadow | advisory | blocking | approval
REVIEW_ENGINE=legacy                  # legacy | pydantic_ai
PORT=3000
NODE_ENV=production
LOG_LEVEL=INFO
LOG_FORMAT=plain                      # plain | json

# Optional durable queue (requires a running worker process)
# DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pr_review_agent
WORKER_LEASE_SECONDS=60
WORKER_HEARTBEAT_SECONDS=20
WORKER_MAX_ATTEMPTS=3
MAX_CONCURRENT_PER_INSTALLATION=2

MAX_FILES_TO_REVIEW=10
MAX_FILE_SIZE_KB=100
REVIEW_TIMEOUT_MS=30000
MAX_PATCH_CHARS=12000
MAX_FILE_CONTEXT_CHARS=8000
MAX_COMMENTS_PER_REVIEW=20
REVIEW_SIMPLE_CHANGES=false
POST_REVIEW_SUMMARY=true
ENABLE_INCREMENTAL_REVIEWS=true
ENABLE_CONVERSATION=true
ENABLE_TEST_PLAN=true
REQUEST_PARALLELISM=3
WEBHOOK_ACTIONS=opened,synchronize,reopened,ready_for_review
DELIVERY_TTL_SECONDS=900
CONFIG_FILE_PATH=.pr_review_agent.toml
INCLUDE_PATTERNS=
EXCLUDE_PATTERNS=*.lock,package-lock.json,pnpm-lock.yaml,yarn.lock
BOT_ALIASES=@pr-review-agent,@agent
IGNORE_KEYWORDS=@agent ignore,@pr-review-agent ignore
SUMMARY_ONLY_KEYWORDS=@agent summary-only,@pr-review-agent summary-only
STAFF_REVIEW_COMMANDS=/staff-review
AUTHORIZED_RERUN_ASSOCIATIONS=OWNER,MEMBER,COLLABORATOR
GENERATED_MARKERS=@generated,generated by,auto-generated,automatically generated,do not edit
```

> **Model note:** If your Groq organization does not have access to `llama-3.3-70b-versatile` (HTTP `404 model_not_found`), set `SUMMARY_MODEL` to an available model (or configure `FALLBACK_LLM_PROVIDER=openai` with `OPENAI_API_KEY`). Without a fallback, `_build_summary` degrades cleanly to a deterministic local summary.

### Local Run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn pr_review_agent.main:app --host 0.0.0.0 --port 3000
```

### Docker Compose (Web + PostgreSQL + Leased Worker)

`docker-compose.yml` applies `migrations/001–005.sql` on startup and launches both the FastAPI webhook server and `python -m pr_review_agent.worker` (defaulting the worker to `PUBLICATION_MODE=shadow` until recovery checks pass):

```bash
cp .env.example .env
docker compose up --build
```

### Render, Railway & Vercel

- **Render (`render.yaml`)**: Includes both a `web` service and a `worker` service (`python -m pr_review_agent.worker`). Update `REVIEW_MODEL` / `SUMMARY_MODEL` if you want to override the defaults.
- **Railway / Nixpacks (`railway.json`, `nixpacks.toml`)**: Deploy web and worker processes separately when setting `DATABASE_URL`.
- **Vercel (`app.py`)**: Currently hosts the live webhook endpoint and the showcase page (`https://staffreview-ai.vercel.app/`). **Do not set `DATABASE_URL` on Vercel alone** — when `DATABASE_URL` is configured, `POST /webhook` enqueues to PostgreSQL and returns `202 Accepted`, which requires a persistent worker (`python -m pr_review_agent.worker`) running on another host (Docker, Render, Railway, or Fly) to process jobs.

## Data Privacy & Security

<p align="center">
  <img src="pr_review_agent/static/assets/privacy-vault.jpg" alt="Isolated repository folders protected by a shield, lock, and pause toggle" width="600" />
</p>

- **Minimal scopes**: Requests only repository permissions required to read diffs and post reviews/replies.
- **Base-branch config pinning**: `.pr_review_agent.toml` is never loaded from untrusted fork/PR head commits.
- **No tokens or source code in graph checkpoints**: Installation tokens, raw patches, and source excerpts remain out of LangGraph `checkpoint_blobs` (verified in `tests/test_postgres_recovery.py`).
- **Emergency pause**: Set `PUBLICATION_MODE=off` to halt all GitHub writes immediately without losing receipts.
- **Transient LLM handling**: On the hosted app, diffs are sent transiently to the configured LLM provider solely to produce the review. Self-host to enforce your own provider accounts, regions, and retention policies.

## Verification & Evaluation

```bash
# Syntax & unit tests (no database required)
python3 -m compileall pr_review_agent tests
python3 -m unittest discover -s tests

# Offline deterministic replay suites (zero network, zero token spend)
python3 -m evals.replay --suite regression --offline --engine legacy
python3 -m evals.replay --suite regression --offline --engine pydantic_ai

# Live PostgreSQL queue & crash-recovery tests (set TEST_DATABASE_URL first)
REQUIRE_TEST_DATABASE=1 python3 -m unittest -v tests/test_jobs.py tests/test_postgres_recovery.py
```

See [docs/operations.md](docs/operations.md) and [docs/release-gates.md](docs/release-gates.md) for deployment runbooks and release checks.

## Project Structure

- `pr_review_agent/main.py` — FastAPI entrypoint (`/` HTML/JSON negotiation, `/showcase`, `/health`, `/ready`, `/webhook`)
- `pr_review_agent/static/` — StaffReview showcase site (`index.html`, `styles.css`, `app.js`, generated visual assets)
- `pr_review_agent/app_context.py` — Runtime wiring for settings, stores, clients, and graphs
- `pr_review_agent/webhook_handler.py` — Signature validation, routing, deduplication, and inline/queue dispatch
- `pr_review_agent/worker.py` — Leased PostgreSQL job worker with heartbeats and retries
- `pr_review_agent/pr_review_graph.py` — LangGraph review orchestration
- `pr_review_agent/agents/` — `pydantic_ai` review engine, specialist tools, and claim verifier
- `pr_review_agent/planning.py`, `impact.py`, `verification.py` — Diff planning, AST behavior-change detection, and verification
- `pr_review_agent/policy.py`, `publication.py` — Deterministic verdict gates and idempotent GitHub publisher
- `pr_review_agent/jobs.py`, `findings.py`, `memory.py` — Durable job, finding lifecycle, and memory stores
- `pr_review_agent/config.py`, `llm.py`, `github.py` — Typed settings, provider client, and GitHub App client
- `migrations/001–005.sql` — Additive PostgreSQL schema migrations
- `evals/` — Deterministic offline replay harness and regression cases

## License

MIT — see [LICENSE](LICENSE). Built by [Kuldeep Pal](https://kuldeep-pal.in).
