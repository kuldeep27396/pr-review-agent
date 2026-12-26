(function () {
  "use strict";

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Scroll progress rail (throttled with requestAnimationFrame)
  const progressBar = document.getElementById("scroll-progress");
  if (progressBar) {
    let ticking = false;
    window.addEventListener(
      "scroll",
      () => {
        if (ticking) return;
        ticking = true;
        window.requestAnimationFrame(() => {
          const doc = document.documentElement;
          const max = Math.max(1, doc.scrollHeight - window.innerHeight);
          const pct = Math.min(100, Math.max(0, (window.scrollY / max) * 100));
          progressBar.style.width = `${pct}%`;
          ticking = false;
        });
      },
      { passive: true }
    );
  }

  // Real PR demo switcher (PR #31 vs PR #32)
  const prData = {
    pr31: {
      url: "https://github.com/kuldeep27396/pr-review-agent/pull/31",
      label: "PR #31 — Live demo review (5 files, 12 issues found, 8 inline)",
      badgeClass: "verdict-coral",
      badgeText: "REQUEST_CHANGES",
      items: [
        {
          file: "demo_showcase/auth_demo.py:10",
          severity: "high security",
          sevClass: "verdict-coral",
          codeClass: "add",
          code: "+ ADMIN_PASSWORD = \"super-secret-admin\"",
          note: "Hard-coded admin password exposes credentials and cannot rotate without a code change. Load from a secret store and compare in constant time.",
        },
        {
          file: "demo_showcase/auth_demo.py:15",
          severity: "high security",
          sevClass: "verdict-coral",
          codeClass: "add",
          code: "+ return hashlib.md5(f\"{user}:{random.random()}\".encode()).hexdigest()",
          note: "Low-entropy random number and MD5 produce predictable tokens. Use secrets.token_urlsafe() with strong hashing.",
        },
        {
          file: "demo_showcase/auth_demo.py:11",
          severity: "medium maintainability",
          sevClass: "verdict-amber",
          codeClass: "add",
          code: "+ SESSIONS = {}",
          note: "Session tokens live indefinitely in a global dict with no TTL, causing unbounded memory growth and stale sessions.",
        },
      ],
    },
    pr32: {
      url: "https://github.com/kuldeep27396/pr-review-agent/pull/32",
      label: "PR #32 — StaffReview reviewing its own upgrade (4 passes)",
      badgeClass: "verdict-emerald",
      badgeText: "APPROVED in 10s",
      items: [
        {
          file: "commit 74be38b (07:22:41Z)",
          severity: "REQUEST_CHANGES",
          sevClass: "verdict-coral",
          codeClass: "del",
          code: "- evals.yml:23  reports/ directory check & test.yml Postgres Python 3.11 matrix",
          note: "Caught missing Python 3.11 PostgreSQL matrix coverage and flagged CI workflow risks automatically.",
        },
        {
          file: "commit 9316ac2 (08:18:59Z)",
          severity: "COMMENTED",
          sevClass: "verdict-amber",
          codeClass: "ctx",
          code: "  Re-reviewed incremental push after F1-F10 reliability & recovery fixes",
          note: "Tracked changed hunks only without spamming duplicate threads across previously resolved lines.",
        },
        {
          file: "commit c656f78 (08:21:22Z)",
          severity: "APPROVED",
          sevClass: "verdict-emerald",
          codeClass: "add",
          code: "+ compile(checkpointer=False) — pushed 08:21:12Z, reviewed 08:21:22Z",
          note: "Verified the subgraph checkpoint isolation fix and outer-COMMIT FK test alongside 10/10 green CI checks.",
        },
      ],
    },
  };

  const prBody = document.getElementById("pr-showcase-body");
  const prButtons = document.querySelectorAll("[data-pr-tab]");

  function renderPR(key) {
    const data = prData[key];
    if (!data || !prBody) return;
    prBody.innerHTML = `
      <div class="pr-header-meta">
        <a href="${escapeHtml(data.url)}" target="_blank" rel="noreferrer"><strong>${escapeHtml(data.label)}</strong></a>
        <span class="verdict-pill ${escapeHtml(data.badgeClass)}">${escapeHtml(data.badgeText)}</span>
      </div>
      ${data.items
        .map(
          (item) => `
        <div class="diff-finding">
          <div class="diff-file-head">
            <span>${escapeHtml(item.file)}</span>
            <span class="verdict-pill ${escapeHtml(item.sevClass)}">${escapeHtml(item.severity)}</span>
          </div>
          <div class="diff-line ${escapeHtml(item.codeClass)}">${escapeHtml(item.code)}</div>
          <div class="diff-comment-body">
            <p>${escapeHtml(item.note)}</p>
          </div>
        </div>`
        )
        .join("")}
    `;
  }

  prButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      prButtons.forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      renderPR(btn.dataset.prTab);
    });
  });
  renderPR("pr31");

  // Commit & duplicate lifecycle simulator
  const simScenarios = {
    open: {
      file: "auth/tokens.py · commit a1b2c3d",
      badge: "New finding opened",
      badgeClass: "verdict-coral",
      code: `@@ -12,1 +12,4 @@
 def create_session(user_id: str):
-    return issue_signed_token(user_id)
+    raw = f"{user_id}:{random.random()}"
+    return hashlib.md5(raw.encode()).hexdigest()`,
      title: "1. Pinned snapshot analyzed, blocker pinned inline",
      summary:
        "StaffReview verifies the webhook signature, pins base_sha and head_sha, runs diff-aware analysis, and writes one inline comment anchored directly to the added line with an embedded operation marker.",
      facts: [
        ["Job state", "succeeded (attempt 1)"],
        ["Operation marker", "op=8f3c...a91d"],
        ["Finding status", "open (high, verified)"],
        ["GitHub write", "1 inline + 1 summary"],
      ],
    },
    unrelated: {
      file: "docs/changelog.md · commit d4e5f6a",
      badge: "No duplicate spam",
      badgeClass: "verdict-amber",
      code: `@@ -4,1 +4,2 @@
 # Release notes
+- Clarified onboarding steps`,
      title: "2. Unrelated push carries prior findings silently",
      summary:
        "Only changed files are re-analyzed. The open blocker in auth/tokens.py stays tracked in the decision summary so it never disappears on a clean unrelated commit — and zero duplicate inline comments are posted.",
      facts: [
        ["Incremental scope", "docs/changelog.md only"],
        ["Prior auth finding", "still_present (carried)"],
        ["Inline spam", "0 repeated comments"],
        ["Recommendation", "blocked / attention"],
      ],
    },
    duplicate: {
      file: "POST /webhook · redelivery d-9021",
      badge: "Deduplicated",
      badgeClass: "verdict-cobalt",
      code: `X-GitHub-Delivery: d-9021 (retry after network timeout)
<!-- pr-review-agent:op=8f3c...a91d -->

lookup_remote() -> 1 matching Bot comment found
remote_id = 70412981 -> reconcile, skip POST`,
      title: "3. Webhook retry or lost ack never double-posts",
      summary:
        "Every review and reply carries a deterministic operation marker derived from installation, repo, PR, and revision. On redelivery or timeout, StaffReview looks up the existing Bot comment first and reconciles without re-posting.",
      facts: [
        ["Delivery key", "(inst_id, d-9021)"],
        ["Ambiguous write rule", "lookup-only, never re-POST"],
        ["Remote matches", "1 Bot match (reconciled)"],
        ["Extra GitHub writes", "0 duplicates"],
      ],
    },
    fix: {
      file: "auth/tokens.py · commit e7f8a9b",
      badge: "Evidence-verified fix",
      badgeClass: "verdict-emerald",
      code: `@@ -12,4 +12,2 @@
 def create_session(user_id: str):
-    raw = f"{user_id}:{random.random()}"
-    return hashlib.md5(raw.encode()).hexdigest()
+    return secrets.token_urlsafe(32)`,
      title: "4. Resolved only when current code proves the fix",
      summary:
        "Model silence alone never closes a prior high-severity finding (it stays needs_verification). When StaffReview checks the pinned head lines and verifies a matching fix quote, it closes the finding once with commit evidence.",
      facts: [
        ["Verification check", "fixed (line 13 verified)"],
        ["Stored resolution", "commit e7f8a9b"],
        ["Source quote saved?", "No — metadata only"],
        ["Coverage", "complete"],
      ],
    },
  };

  const simSteps = document.querySelectorAll("[data-sim-step]");
  const simOut = document.getElementById("sim-stage");

  function renderSim(key) {
    const s = simScenarios[key];
    if (!s || !simOut) return;
    simOut.innerHTML = `
      <div class="sim-code">
        <div class="sim-code-bar">
          <span>${escapeHtml(s.file)}</span>
          <span class="verdict-pill ${escapeHtml(s.badgeClass)}">${escapeHtml(s.badge)}</span>
        </div>
        <pre>${escapeHtml(s.code)}</pre>
      </div>
      <div class="sim-outcome">
        <h3>${escapeHtml(s.title)}</h3>
        <p>${escapeHtml(s.summary)}</p>
        <div class="sim-facts">
          ${s.facts
            .map(
              ([k, v]) => `
            <div class="sim-fact">
              <span class="sim-fact-label">${escapeHtml(k)}</span>
              <span class="sim-fact-val">${escapeHtml(v)}</span>
            </div>`
            )
            .join("")}
        </div>
      </div>
    `;
  }

  simSteps.forEach((btn) => {
    btn.addEventListener("click", () => {
      simSteps.forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-pressed", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-pressed", "true");
      renderSim(btn.dataset.simStep);
    });
  });
  renderSim("open");

  // Architecture layer explorer
  const archLayers = {
    ingress: {
      title: "Webhook ingress (FastAPI on Vercel)",
      desc: "Validates HMAC-SHA256 signatures, requires x-github-delivery, routes pull_request, review comment, and /staff-review events, and returns 202 Accepted in durable mode without blocking on LLM latency. Inline mode runs directly when DATABASE_URL is unset.",
      rows: [
        ["Web runtime", "FastAPI + Python 3.11/3.12"],
        ["Liveness / readiness", "GET /health · GET /ready"],
        ["Kill switch", "PUBLICATION_MODE=off"],
      ],
    },
    queue: {
      title: "Durable queue & leased worker (PostgreSQL)",
      desc: "Stores deliveries, pinned review_runs, task results, publication intents, findings, and audit events across additive migrations (001-005.sql). Workers claim with SELECT ... FOR UPDATE SKIP LOCKED, send heartbeats, and fence stale leases so crashed workers never overwrite newer work.",
      rows: [
        ["Queue store", "Postgres (Neon ready)"],
        ["Per-tenant cap", "MAX_CONCURRENT_PER_INSTALLATION=2"],
        ["Checkpoints", "AsyncPostgresSaver (no secrets)"],
      ],
    },
    engine: {
      title: "Dual engines: legacy & Pydantic AI specialists",
      desc: "Default legacy mode runs fast diff-aware analysis. Opt-in pydantic_ai mode plans mandatory functional reviews, cross-file caller checks when interfaces change, and optional testing reviews — plus an independent adversarial verifier that validates quotes against pinned SHAs.",
      rows: [
        ["Primary provider", "Groq (OpenAI supported)"],
        ["Review model", "openai/gpt-oss-120b"],
        ["Summary / fallback", "llama-3.3-70b-versatile"],
      ],
    },
    publisher: {
      title: "Idempotent publisher & policy gate",
      desc: "Enforces off, shadow, advisory, blocking, and approval modes in Python before any GitHub write. Never approves incomplete, failed, stale, or unverified high-impact reviews. Reconciles paginated reviews, thread replies, and issue comments via bot-only operation markers.",
      rows: [
        ["Default mode", "advisory (comment-only)"],
        ["Auto-approve", "disabled by default"],
        ["Idempotency", "operation marker + Bot check"],
      ],
    },
  };

  const archBtns = document.querySelectorAll("[data-arch-layer]");
  const archDetail = document.getElementById("arch-detail");

  function renderArch(key) {
    const l = archLayers[key];
    if (!l || !archDetail) return;
    archDetail.innerHTML = `
      <div>
        <h3>${escapeHtml(l.title)}</h3>
        <p>${escapeHtml(l.desc)}</p>
      </div>
      <div class="model-strip">
        ${l.rows.map(([k, v]) => `<div class="model-row"><span>${escapeHtml(k)}</span><span>${escapeHtml(v)}</span></div>`).join("")}
      </div>
    `;
  }

  archBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      archBtns.forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-pressed", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-pressed", "true");
      renderArch(btn.dataset.archLayer);
    });
  });
  renderArch("ingress");

  // Install vs self-host switcher
  const modeButtons = document.querySelectorAll("[data-setup-mode]");
  const panels = {
    hosted: document.getElementById("panel-hosted"),
    selfhost: document.getElementById("panel-selfhost"),
  };
  modeButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      modeButtons.forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      const target = btn.dataset.setupMode;
      Object.entries(panels).forEach(([k, el]) => {
        if (el) el.classList.toggle("hidden", k !== target);
      });
    });
  });

  // Copy buttons
  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const targetId = btn.dataset.copy;
      const source = document.getElementById(targetId);
      if (!source) return;
      try {
        await navigator.clipboard.writeText(source.textContent.trim());
        const prev = btn.textContent;
        btn.textContent = "Copied";
        setTimeout(() => {
          btn.textContent = prev;
        }, 1400);
      } catch {
        btn.textContent = "Select";
      }
    });
  });
})();
