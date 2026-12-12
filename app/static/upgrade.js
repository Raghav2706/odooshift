// One-click whole-instance upgrade page (Alpine.js component).
//
// API keys only ever travel in the POST body of the request that needs them;
// they are cleared from the form as soon as the server has accepted the run.

function escapeHtml(text) {
  return String(text)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

// Plans quote module names, authors and websites read from Odoo. Render
// Markdown, but never raw HTML that may have come from those fields. The one
// exception is the fold OdooShift itself writes around long tables: bare
// <details>/</details> tags and a <summary> holding plain text.
const FOLD_ONLY = /^(?:\s|<details>|<\/details>|<summary>[^<>]*<\/summary>)*$/;

if (window.marked) {
  window.marked.use({
    renderer: {
      html(token) {
        const text = typeof token === "string" ? token : token.text || "";
        return FOLD_ONLY.test(text) ? text : escapeHtml(text);
      },
    },
  });
}

function renderMarkdown(markdown) {
  return window.marked ? window.marked.parse(markdown) : `<pre>${escapeHtml(markdown)}</pre>`;
}

function upgradeApp() {
  return {
    user: null,
    theme: "light",
    options: { profiles: [], versions: [], steps: [], max_repo_mb: 0 },
    runs: [],
    run: null,
    form: {
      url: "",
      database: "",
      login: "",
      api_key: "",
      profile: "zafco",
      target_version: "18.0",
      check_oca: true,
      take_baseline: true,
      cutoff: "",
    },
    vform: { url: "", database: "", login: "", api_key: "", source_api_key: "" },
    repoName: "",
    busy: false,
    error: "",
    lines: [],
    streaming: false,
    source: null,
    poller: null,
    doc: "plan",
    planHtml: "",
    verificationHtml: "",

    async boot() {
      this.theme = localStorage.getItem("odooshift.theme") || "light";
      document.documentElement.dataset.theme = this.theme;
      await Promise.all([this.loadUser(), this.loadOptions(), this.loadRuns()]);
      const match = location.hash.match(/^#run\/([a-f0-9]+)$/);
      if (match) this.open(match[1]);
      window.addEventListener("hashchange", () => {
        const m = location.hash.match(/^#run\/([a-f0-9]+)$/);
        if (m && m[1] !== this.run?.id) this.open(m[1]);
        if (!m && this.run) this.reset();
      });
    },

    toggleTheme() {
      this.theme = this.theme === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = this.theme;
      localStorage.setItem("odooshift.theme", this.theme);
    },

    async api(path, options = {}) {
      const response = await fetch(path, options);
      if (!response.ok) {
        let detail = `${response.status} ${response.statusText}`;
        try {
          const body = await response.json();
          if (body.detail) detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
        } catch (_) {
          /* keep the status line */
        }
        const error = new Error(detail);
        error.status = response.status;
        throw error;
      }
      return response;
    },

    async loadUser() {
      try {
        this.user = await (await this.api("/api/auth/me")).json();
      } catch (error) {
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

    async loadOptions() {
      this.options = await (await this.api("/api/upgrade/options")).json();
      if (!this.options.versions.includes(this.form.target_version)) {
        this.form.target_version = this.options.versions.at(-1);
      }
    },

    async loadRuns() {
      try {
        this.runs = await (await this.api("/api/upgrade/runs")).json();
      } catch (_) {
        this.runs = [];
      }
    },

    // ------------------------------------------------------------------ start

    async start() {
      this.error = "";
      this.busy = true;
      const body = new FormData();
      for (const key of ["url", "database", "login", "api_key", "profile", "target_version"]) {
        body.append(key, this.form[key].trim());
      }
      body.append("check_oca", this.form.check_oca ? "true" : "false");
      body.append("take_baseline", this.form.take_baseline ? "true" : "false");
      if (this.form.take_baseline && this.form.cutoff) body.append("cutoff", this.form.cutoff);
      const file = this.$refs.repo?.files?.[0];
      if (file) body.append("repository", file);
      try {
        const run = await (await this.api("/api/upgrade/runs", { method: "POST", body })).json();
        this.form.api_key = "";
        this.show(run);
        this.stream("prepare");
      } catch (error) {
        this.error = error.message;
      } finally {
        this.busy = false;
      }
    },

    // ------------------------------------------------------------------ run view

    async open(id) {
      this.error = "";
      try {
        const run = await (await this.api(`/api/upgrade/runs/${id}`)).json();
        this.show(run);
        if (run.status === "running" || run.status === "queued") this.stream("prepare");
        else if (run.status === "verifying") this.stream("verify");
        this.loadDocs();
      } catch (error) {
        this.error = error.message;
        this.reset();
      }
    },

    show(run) {
      this.run = run;
      this.lines = [];
      this.planHtml = "";
      this.verificationHtml = "";
      this.doc = "plan";
      if (location.hash !== `#run/${run.id}`) location.hash = `run/${run.id}`;
      this.vform.login = this.vform.login || run.source?.login || "";
    },

    reset() {
      this.stopStream();
      this.run = null;
      this.lines = [];
      this.loadRuns();
    },

    newRun() {
      history.pushState(null, "", "/upgrade");
      this.reset();
    },

    async refresh() {
      if (!this.run) return;
      try {
        this.run = await (await this.api(`/api/upgrade/runs/${this.run.id}`)).json();
      } catch (_) {
        /* transient */
      }
    },

    async loadDocs() {
      if (!this.run) return;
      const id = this.run.id;
      try {
        const plan = await (await this.api(`/api/upgrade/runs/${id}/plan`)).text();
        this.planHtml = renderMarkdown(plan);
      } catch (_) {
        this.planHtml = "";
      }
      if (!this.run.verification || this.run.verification.status === "running") {
        this.verificationHtml = "";
        return;
      }
      try {
        const verification = await (await this.api(`/api/upgrade/runs/${id}/verification`)).text();
        this.verificationHtml = renderMarkdown(verification);
        if (this.run.verification && this.run.verification.status !== "running") this.doc = "verification";
      } catch (_) {
        this.verificationHtml = "";
      }
    },

    // ------------------------------------------------------------------ events

    stream(kind) {
      this.stopStream();
      if (!this.run) return;
      const source = new EventSource(`/api/upgrade/runs/${this.run.id}/events?kind=${kind}`);
      this.source = source;
      this.streaming = true;
      const add = (event) => {
        const payload = JSON.parse(event.data);
        if (payload.message) this.addLine(payload);
      };
      source.addEventListener("log", (event) => {
        add(event);
        this.scheduleRefresh();
      });
      const finish = async (event) => {
        add(event);
        this.stopStream();
        await this.refresh();
        await this.loadDocs();
        this.loadRuns();
      };
      source.addEventListener("done", finish);
      source.addEventListener("error", (event) => {
        // A server-sent "error" event carries data; a dropped connection does not.
        if (event.data) finish(event);
        else if (source.readyState === EventSource.CLOSED) this.stopStream();
      });
      // Belt and braces: poll the record while the stream is open.
      this.poller = setInterval(() => this.refresh(), 4000);
    },

    stopStream() {
      if (this.source) this.source.close();
      this.source = null;
      this.streaming = false;
      if (this.poller) clearInterval(this.poller);
      this.poller = null;
    },

    scheduleRefresh() {
      if (this._refreshTimer) return;
      this._refreshTimer = setTimeout(() => {
        this._refreshTimer = null;
        this.refresh();
      }, 500);
    },

    addLine(payload) {
      const step = payload.data?.step ? `[${payload.data.step}] ` : "";
      const cls = { warn: "warn", error: "error", success: "success" }[payload.level] || "info";
      this.lines.push({
        key: `${this.lines.length}-${payload.seq}`,
        ts: (payload.at || "").slice(11, 19),
        text: step + payload.message,
        cls,
      });
      this.$nextTick(() => {
        const term = this.$refs.term;
        if (term) term.scrollTop = term.scrollHeight;
      });
    },

    // ------------------------------------------------------------------ verify

    async verify() {
      this.error = "";
      this.busy = true;
      const body = new FormData();
      for (const key of ["url", "database", "login", "api_key", "source_api_key"]) {
        body.append(key, this.vform[key].trim());
      }
      try {
        this.run = await (await this.api(`/api/upgrade/runs/${this.run.id}/verify`, { method: "POST", body })).json();
        this.vform.api_key = "";
        this.vform.source_api_key = "";
        this.lines = [];
        this.verificationHtml = "";
        this.stream("verify");
      } catch (error) {
        this.error = error.message;
      } finally {
        this.busy = false;
      }
    },

    // ------------------------------------------------------------------ helpers

    get migrations() {
      return this.run?.migrations || [];
    },

    count(bucket) {
      const counts = this.run?.summary?.counts;
      return counts ? counts[bucket] ?? 0 : "–";
    },

    stepClass(key) {
      const state = this.run?.steps?.[key];
      if (state === "done") return "is-done";
      if (state === "running") return "is-active";
      if (state === "warn") return "is-retry";
      if (state === "error") return "is-failed";
      if (this.run?.status === "failed" && this.run?.step === key) return "is-failed";
      return "";
    },

    statusBadge(status) {
      return (
        {
          done: "o-badge--success",
          DONE: "o-badge--success",
          passed: "o-badge--success",
          running: "o-badge--info",
          queued: "o-badge--info",
          verifying: "o-badge--info",
          failed: "o-badge--danger",
          FAILED: "o-badge--danger",
          REJECTED: "o-badge--danger",
          error: "o-badge--danger",
          interrupted: "o-badge--warning",
          NEEDS_REVIEW: "o-badge--warning",
        }[status] || "o-badge--muted"
      );
    },
  };
}
