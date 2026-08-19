/* ==========================================================================
   OdooShift frontend

   Alpine.js component driving the whole SPA. Three responsibilities:
     1. talk to the REST API (jobs, files, diffs, report)
     2. consume the SSE event stream and render it as a live terminal
     3. compute and render side-by-side diffs client-side (jsdiff + highlight.js)

   The server is kept a dumb content source: it hands over old/new file text and
   the frontend decides how to present it, so diff rendering can change without
   touching the backend.
   ========================================================================== */

/** Pipeline stages, in the order the state machine visits them. */
const STAGE_ORDER = [
  "QUEUED",
  "ANALYZING",
  "TRANSFORMING",
  "VALIDATING",
  "SELF_CORRECTING",
  "REPORTING",
  "DONE",
];

const STAGE_META = {
  QUEUED: { label: "Queued", hint: "accepted" },
  ANALYZING: { label: "Analyze", hint: "ast + lxml" },
  TRANSFORMING: { label: "Transform", hint: "rules, then AI" },
  VALIDATING: { label: "Validate", hint: "docker install" },
  SELF_CORRECTING: { label: "Self-correct", hint: "max 3 rounds" },
  REPORTING: { label: "Report", hint: "diffs + zip" },
  DONE: { label: "Done", hint: "verified" },
};

/** Map a file extension to a highlight.js language id. */
function languageFor(path) {
  if (path.endsWith(".py")) return "python";
  if (path.endsWith(".xml")) return "xml";
  if (path.endsWith(".js")) return "javascript";
  return null;
}

function escapeHtml(text) {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

/** Split text into lines without a phantom trailing empty line. */
function splitLines(text) {
  if (text === null || text === undefined || text === "") return [];
  const lines = text.split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();
  return lines;
}

/**
 * Align two file versions into paired rows for side-by-side rendering.
 *
 * jsdiff gives us an LCS line diff; consecutive removed/added runs are zipped
 * together so a modified line sits opposite its replacement, with hatched
 * padding where one side has no counterpart.
 */
function buildAlignedRows(oldText, newText) {
  const parts = window.Diff.diffLines(oldText ?? "", newText ?? "", {
    newlineIsToken: false,
  });

  const rows = [];
  let oldNo = 0;
  let newNo = 0;
  let pendingDel = [];
  let pendingAdd = [];

  const flush = () => {
    const span = Math.max(pendingDel.length, pendingAdd.length);
    for (let i = 0; i < span; i += 1) {
      const left = pendingDel[i];
      const right = pendingAdd[i];
      rows.push({
        left: left === undefined ? null : { no: ++oldNo, text: left, kind: "del" },
        right: right === undefined ? null : { no: ++newNo, text: right, kind: "add" },
      });
    }
    pendingDel = [];
    pendingAdd = [];
  };

  for (const part of parts) {
    const lines = splitLines(part.value);
    if (part.removed) {
      pendingDel.push(...lines);
      continue;
    }
    if (part.added) {
      pendingAdd.push(...lines);
      continue;
    }
    flush();
    for (const line of lines) {
      rows.push({
        left: { no: ++oldNo, text: line, kind: "same" },
        right: { no: ++newNo, text: line, kind: "same" },
      });
    }
  }
  flush();
  return rows;
}

function odooShift() {
  return {
    // ---- view state ----
    view: "upload",
    tab: "progress",
    theme: "light",
    loading: false,
    submitting: false,
    uploadError: "",

    // ---- account ----
    user: null,

    // ---- upload ----
    file: null,
    dragging: false,
    versions: [],
    validatable: {},
    hops: [],
    plan: null,
    planWarnings: [],
    sourceVersion: "18.0",
    targetVersion: "19.0",
    limits: { maxUpload: 20 * 1024 * 1024 },

    // ---- jobs ----
    jobs: [],
    job: null,
    files: [],
    artifacts: { report: false, zip: false },

    // ---- live stream ----
    lines: [],
    streaming: false,
    autoscroll: true,
    _es: null,
    _poll: null,
    _seenSeq: new Set(),
    maxStageIndex: 0,

    // ---- diff ----
    selectedPath: "",
    diff: null,
    unified: false,

    // ---- findings ----
    findingFilter: "all",
    findingFilters: ["all", "needs review", "auto-fixed"],

    // ---- report ----
    reportHtml: "",

    stages: STAGE_ORDER.map((key) => ({ key, ...STAGE_META[key] })),
    tabs: [
      { key: "progress", label: "Progress", count: null },
      { key: "changes", label: "Changes", count: true },
      { key: "findings", label: "Findings", count: true },
      { key: "report", label: "Report", count: null },
    ],

    // ======================================================================
    // lifecycle
    // ======================================================================

    async boot() {
      // Light by default: the Odoo backend is light, so that is the faithful
      // look. The system preference is not used as the default for that reason,
      // but an explicit choice is remembered.
      this.theme = localStorage.getItem("odooshift.theme") || "light";
      document.documentElement.dataset.theme = this.theme;

      if (window.hljs) window.hljs.configure({ ignoreUnescapedHTML: true });

      await this.loadUser();
      await Promise.all([this.loadVersions(), this.loadJobs()]);

      const deepLink = location.hash.match(/^#job\/([A-Za-z0-9]+)$/);
      if (deepLink) await this.openJob(deepLink[1]);

      this.$watch("unified", () => this.renderDiff());
      this.$watch("theme", () => this.renderDiff());
      this.$watch("tab", (value) => {
        if (value === "report" && !this.reportHtml) this.loadReport();
        if (value === "changes") this.$nextTick(() => this.renderDiff());
      });
    },

    toggleTheme() {
      this.theme = this.theme === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = this.theme;
      localStorage.setItem("odooshift.theme", this.theme);
    },

    // ======================================================================
    // API
    // ======================================================================

    async loadUser() {
      try {
        const response = await this.api("/api/auth/me");
        this.user = await response.json();
      } catch (error) {
        // The page is session-gated server-side, so a 401 here means the cookie
        // expired mid-visit; send the user back to sign in.
        if (error.status === 401) window.location.href = "/?auth=login";
      }
    },

    async logout() {
      try {
        await this.api("/api/auth/logout", { method: "POST" });
      } finally {
        window.location.href = "/";
      }
    },

    async api(path, options = {}) {
      const response = await fetch(path, options);
      if (!response.ok) {
        let detail = `${response.status} ${response.statusText}`;
        try {
          const body = await response.json();
          if (body.detail) detail = body.detail;
        } catch (_) {
          /* non-JSON error body; keep the status line */
        }
        const error = new Error(detail);
        error.status = response.status;
        throw error;
      }
      return response;
    },

    async loadVersions() {
      try {
        const response = await this.api("/api/versions");
        const body = await response.json();
        this.versions = body.versions.map((v) => v.version);
        this.validatable = Object.fromEntries(
          body.versions.map((v) => [v.version, v.validatable])
        );
        this.hops = body.hops;

        // Default to the newest hop that actually has rules, so the first thing
        // a user sees is a migration this tool can genuinely perform.
        const ready = this.hops.filter((h) => h.implemented);
        const preferred = ready.length ? ready[ready.length - 1] : this.hops.at(-1);
        if (preferred) {
          this.sourceVersion = preferred.source_version;
          this.targetVersion = preferred.target_version;
        }
        await this.refreshPlan();
      } catch (error) {
        this.uploadError = `Could not load supported versions: ${error.message}`;
      }
    },

    /** Ask the server what route the selected source→target would take. */
    async refreshPlan() {
      if (!this.sourceVersion || !this.targetVersion) return;
      // Keep the target ahead of the source; a downgrade is not a migration.
      if (this.versions.indexOf(this.targetVersion) <= this.versions.indexOf(this.sourceVersion)) {
        const next = this.versions[this.versions.indexOf(this.sourceVersion) + 1];
        if (!next) return;
        this.targetVersion = next;
      }
      try {
        const response = await this.api(
          `/api/plan?source_version=${encodeURIComponent(this.sourceVersion)}` +
            `&target_version=${encodeURIComponent(this.targetVersion)}`
        );
        this.plan = await response.json();
        this.planWarnings = this.buildPlanWarnings(this.plan);
      } catch (error) {
        this.plan = null;
        this.planWarnings = [];
      }
    },

    buildPlanWarnings(plan) {
      const warnings = [];
      const missing = plan.unimplemented ?? [];
      if (missing.length) {
        const list = missing
          .map((h) => `${h.source_version}→${h.target_version}`)
          .join(", ");
        warnings.push(
          `No migration rules exist yet for ${list}. Those hops will be analysed ` +
            `but largely left for review, so the result will be incomplete.`
        );
      }
      if (plan.validatable === false) {
        warnings.push(
          `Odoo ${plan.target_version} has no published Docker image, so the ` +
            `migrated module cannot be installed and verified. The result will ` +
            `be reported as unverified.`
        );
      }
      return warnings;
    },

    async loadJobs() {
      try {
        const response = await this.api("/api/jobs?limit=25");
        this.jobs = await response.json();
      } catch (error) {
        console.error("loadJobs", error);
      }
    },

    /** Every version except the newest can be a source. */
    get sourceOptions() {
      return this.versions.slice(0, -1);
    },

    /** Only versions strictly newer than the source can be a target. */
    get targetOptions() {
      const index = this.versions.indexOf(this.sourceVersion);
      return index < 0 ? this.versions : this.versions.slice(index + 1);
    },

    // ======================================================================
    // upload
    // ======================================================================

    pickFile(file) {
      this.uploadError = "";
      if (!file) return;
      if (!/\.zip$/i.test(file.name)) {
        this.uploadError = "Please choose a .zip archive.";
        return;
      }
      if (file.size > this.limits.maxUpload) {
        this.uploadError = `That file is ${this.formatBytes(
          file.size
        )}; the limit is ${this.formatBytes(this.limits.maxUpload)}.`;
        return;
      }
      this.file = file;
    },

    onDrop(event) {
      this.dragging = false;
      this.pickFile(event.dataTransfer?.files?.[0]);
    },

    async submitJob() {
      if (!this.file) return;
      this.submitting = true;
      this.uploadError = "";
      try {
        const form = new FormData();
        form.append("file", this.file);
        form.append("source_version", this.sourceVersion);
        form.append("target_version", this.targetVersion);

        const response = await this.api("/api/jobs", {
          method: "POST",
          body: form,
        });
        const created = await response.json();
        this.file = null;
        await this.loadJobs();
        await this.openJob(created.job_id);
      } catch (error) {
        this.uploadError = error.message;
      } finally {
        this.submitting = false;
      }
    },

    // ======================================================================
    // job view
    // ======================================================================

    async openJob(jobId) {
      this.stopStream();
      this.lines = [];
      this._seenSeq = new Set();
      this.maxStageIndex = 0;
      this.selectedPath = "";
      this.diff = null;
      this.reportHtml = "";
      this.tab = "progress";
      this.view = "job";
      location.hash = `#job/${jobId}`;

      await this.refreshJob(jobId);
      if (!this.job) return;
      // Always connect: the server replays retained events, so opening a job
      // that already finished still shows its full install log. For a terminal
      // job the stream closes itself immediately after the replay.
      this.startStream(jobId);
      if (!this.isTerminal) this.startPolling(jobId);
    },

    get isTerminal() {
      return ["DONE", "FAILED"].includes(this.job?.status);
    },

    async refreshJob(jobId = null) {
      const id = jobId ?? this.job?.id;
      if (!id) return;
      this.loading = true;
      try {
        const response = await this.api(`/api/jobs/${id}`);
        this.job = await response.json();
        this.artifacts = this.job.artifacts ?? { report: false, zip: false };
        this.maxStageIndex = Math.max(
          this.maxStageIndex,
          Math.max(0, STAGE_ORDER.indexOf(this.job.status))
        );
        await this.loadFiles(id);
        if (this.isTerminal) {
          this.stopPolling();
          await this.loadJobs();
        }
      } catch (error) {
        this.uploadError = error.message;
        this.view = "upload";
      } finally {
        this.loading = false;
      }
    },

    async loadFiles(jobId) {
      try {
        const response = await this.api(`/api/jobs/${jobId}/files`);
        this.files = await response.json();
        if (!this.selectedPath) {
          const firstChanged = this.files.find(
            (f) => f.disposition !== "unchanged"
          );
          // Preload the diff so the Changes tab is populated the moment it is
          // opened -- but don't switch tabs out from under the user.
          if (firstChanged) await this.fetchDiff(firstChanged.file_path);
        }
      } catch (error) {
        this.files = [];
      }
    },

    startPolling(jobId) {
      this.stopPolling();
      this._poll = setInterval(() => {
        if (this.isTerminal) {
          this.stopPolling();
          return;
        }
        this.refreshJob(jobId);
      }, 2500);
    },

    stopPolling() {
      if (this._poll) clearInterval(this._poll);
      this._poll = null;
    },

    // ======================================================================
    // SSE
    // ======================================================================

    startStream(jobId) {
      const source = new EventSource(`/api/jobs/${jobId}/events`);
      this._es = source;
      this.streaming = true;

      const handle = (kind) => (message) => {
        let event;
        try {
          event = JSON.parse(message.data);
        } catch (_) {
          return;
        }
        if (this._seenSeq.has(event.seq)) return;
        this._seenSeq.add(event.seq);
        this.onEvent(kind, event);
      };

      for (const kind of [
        "stage",
        "log",
        "finding",
        "change",
        "attempt",
        "validation",
        "done",
        "error",
      ]) {
        source.addEventListener(kind, handle(kind));
      }

      source.onerror = () => {
        // EventSource reconnects on its own; reflect the gap in the UI only.
        this.streaming = false;
        if (this.isTerminal) this.stopStream();
      };
      source.onopen = () => {
        this.streaming = true;
      };
    },

    stopStream() {
      if (this._es) this._es.close();
      this._es = null;
      this.streaming = false;
      this.stopPolling();
    },

    onEvent(kind, event) {
      const cls =
        kind === "stage"
          ? "stage"
          : event.level === "warn"
          ? "warn"
          : event.level === "error"
          ? "error"
          : event.level === "success"
          ? "success"
          : "info";

      const text =
        kind === "stage"
          ? `── ${event.data?.status ?? event.message} ──`
          : event.message;

      if (text) {
        this.lines.push({
          seq: event.seq,
          ts: new Date(event.at).toLocaleTimeString(undefined, {
            hour12: false,
          }),
          text,
          cls,
        });
        if (this.lines.length > 4000) this.lines.splice(0, this.lines.length - 4000);
        if (this.autoscroll) {
          this.$nextTick(() => {
            const term = this.$refs.term;
            if (term) term.scrollTop = term.scrollHeight;
          });
        }
      }

      if (kind === "stage" && event.data?.status) {
        const index = STAGE_ORDER.indexOf(event.data.status);
        if (index >= 0) this.maxStageIndex = Math.max(this.maxStageIndex, index);
        if (this.job) this.job.status = event.data.status;
      }

      if (["change", "finding", "attempt", "validation"].includes(kind)) {
        this.refreshJob();
      }

      if (kind === "done" || kind === "error") {
        this.stopStream();
        this.refreshJob();
      }
    },

    // ======================================================================
    // stage tracker
    // ======================================================================

    currentStageIndex() {
      const status = this.job?.status;
      if (!status) return 0;
      if (status === "NEEDS_REVIEW") return STAGE_ORDER.indexOf("SELF_CORRECTING");
      if (status === "FAILED") return this.maxStageIndex;
      const index = STAGE_ORDER.indexOf(status);
      return index >= 0 ? index : this.maxStageIndex;
    },

    stageClass(key) {
      const index = STAGE_ORDER.indexOf(key);
      const current = this.currentStageIndex();
      const status = this.job?.status;

      if (status === "FAILED" && index === current) return "is-failed";
      if (index < current) return "is-done";
      if (index > current) return "";
      if (status === "DONE") return "is-done";
      if (key === "SELF_CORRECTING" || status === "NEEDS_REVIEW") return "is-retry";
      return "is-active";
    },

    // ======================================================================
    // diff
    // ======================================================================

    async selectFile(path) {
      this.tab = "changes";
      await this.fetchDiff(path);
    },

    /** Load and render one file's diff without changing the active tab. */
    async fetchDiff(path) {
      this.selectedPath = path;
      try {
        const response = await this.api(
          `/api/jobs/${this.job.id}/diff/${path
            .split("/")
            .map(encodeURIComponent)
            .join("/")}`
        );
        this.diff = await response.json();
      } catch (error) {
        this.diff = null;
        this.uploadError = error.message;
      }
      this.$nextTick(() => this.renderDiff());
    },

    renderDiff() {
      const host = this.$refs.diffHost;
      if (!host) return;
      if (!this.diff) {
        host.innerHTML = "";
        return;
      }

      const { old_content: oldText, new_content: newText, file_path } = this.diff;
      const language = languageFor(file_path);
      const rows = buildAlignedRows(oldText, newText);
      // Skip syntax highlighting on very large files; per-line hljs calls get
      // expensive and the diff itself is the point.
      const highlight = language && window.hljs && rows.length <= 4000;

      const paint = (text) => {
        if (!highlight) return escapeHtml(text);
        try {
          return window.hljs.highlight(text, {
            language,
            ignoreIllegals: true,
          }).value;
        } catch (_) {
          return escapeHtml(text);
        }
      };

      const cell = (side) => {
        if (!side) {
          return `<div class="o-diff__row o-diff__row--pad"><span class="o-diff__gutter">·</span><span class="o-diff__code"></span></div>`;
        }
        const kindClass =
          side.kind === "same" ? "" : ` o-diff__row--${side.kind}`;
        return `<div class="o-diff__row${kindClass}"><span class="o-diff__gutter">${side.no}</span><span class="o-diff__code">${paint(
          side.text
        )}</span></div>`;
      };

      if (this.unified) {
        const body = rows
          .map((row) => {
            if (row.left && row.right && row.left.kind === "same") {
              return cell(row.left);
            }
            return (
              (row.left ? cell(row.left) : "") +
              (row.right ? cell(row.right) : "")
            );
          })
          .join("");
        host.innerHTML = `<div class="o-diff o-diff--unified"><div class="o-diff__pane"><div class="o-diff__head">Unified · ${escapeHtml(
          file_path
        )}</div>${body}</div></div>`;
        return;
      }

      const left = rows.map((row) => cell(row.left)).join("");
      const right = rows.map((row) => cell(row.right)).join("");
      host.innerHTML = `
        <div class="o-diff">
          <div class="o-diff__pane">
            <div class="o-diff__head">Before · Odoo ${escapeHtml(
              this.job?.source_version ?? ""
            )}</div>${left}
          </div>
          <div class="o-diff__pane">
            <div class="o-diff__head">After · Odoo ${escapeHtml(
              this.job?.target_version ?? ""
            )}</div>${right}
          </div>
        </div>`;
    },

    // ======================================================================
    // report + downloads
    // ======================================================================

    async loadReport() {
      if (!this.job) return;
      try {
        const response = await this.api(`/api/jobs/${this.job.id}/report`);
        const markdown = await response.text();
        this.reportHtml = window.marked
          ? window.marked.parse(markdown)
          : `<pre>${escapeHtml(markdown)}</pre>`;
      } catch (_) {
        this.reportHtml = "";
      }
    },

    downloadReport() {
      if (this.job) window.location.href = `/api/jobs/${this.job.id}/report`;
    },

    downloadZip() {
      if (this.job) window.location.href = `/api/jobs/${this.job.id}/download`;
    },

    // ======================================================================
    // derived data
    // ======================================================================

    get counts() {
      const findings = this.job?.findings ?? [];
      return {
        progress: 0,
        changes: this.files.filter((f) => f.disposition !== "unchanged").length,
        findings: findings.length,
        report: 0,
        autoFixed: findings.filter((f) => f.status === "AUTO_FIXED").length,
        needsReview: findings.filter((f) => f.status === "NEEDS_REVIEW").length,
      };
    },

    get visibleFindings() {
      const findings = this.job?.findings ?? [];
      if (this.findingFilter === "needs review") {
        return findings.filter((f) => f.status === "NEEDS_REVIEW");
      }
      if (this.findingFilter === "auto-fixed") {
        return findings.filter((f) => f.status === "AUTO_FIXED");
      }
      return findings;
    },

    // ======================================================================
    // presentation helpers
    // ======================================================================

    statusBadgeClass(status) {
      switch (status) {
        case "DONE":
          return "o-badge--success";
        case "FAILED":
          return "o-badge--danger";
        case "NEEDS_REVIEW":
        case "SELF_CORRECTING":
          return "o-badge--warning";
        case "QUEUED":
          return "o-badge--muted";
        default:
          return "o-badge--info";
      }
    },

    validationBadgeClass(status) {
      switch (status) {
        case "PASSED":
          return "o-badge--success";
        case "FAILED":
          return "o-badge--danger";
        case "SKIPPED":
          return "o-badge--warning";
        default:
          return "o-badge--muted";
      }
    },

    findingBadgeClass(status) {
      switch (status) {
        case "AUTO_FIXED":
          return "o-badge--success";
        case "NEEDS_REVIEW":
          return "o-badge--warning";
        case "FLAGGED":
          return "o-badge--info";
        default:
          return "o-badge--muted";
      }
    },

    dispositionBadgeClass(disposition) {
      switch (disposition) {
        case "auto_fixed":
          return "o-badge--success";
        case "needs_review":
          return "o-badge--warning";
        default:
          return "o-badge--muted";
      }
    },

    dispositionLabel(disposition) {
      switch (disposition) {
        case "auto_fixed":
          return "FIXED";
        case "needs_review":
          return "REVIEW";
        default:
          return "—";
      }
    },

    formatBytes(bytes) {
      if (!bytes) return "0 B";
      const units = ["B", "KB", "MB", "GB"];
      const exponent = Math.min(
        Math.floor(Math.log(bytes) / Math.log(1024)),
        units.length - 1
      );
      const value = bytes / 1024 ** exponent;
      return `${value >= 10 || exponent === 0 ? Math.round(value) : value.toFixed(1)} ${
        units[exponent]
      }`;
    },

    timeAgo(iso) {
      const then = new Date(iso).getTime();
      const seconds = Math.max(0, Math.round((Date.now() - then) / 1000));
      if (seconds < 60) return `${seconds}s ago`;
      const minutes = Math.round(seconds / 60);
      if (minutes < 60) return `${minutes}m ago`;
      const hours = Math.round(minutes / 60);
      if (hours < 24) return `${hours}h ago`;
      return new Date(iso).toLocaleDateString();
    },
  };
}

window.odooShift = odooShift;
