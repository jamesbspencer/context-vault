"use strict";

(() => {
  const TOKEN_KEY = "memd_ui_token";
  let currentToken = sessionStorage.getItem(TOKEN_KEY) || "";
  let selectedMemoryKey = "";
  let selectedDocId = "";

  // Safe DOM builder: always uses textContent for strings (never innerHTML).
  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, val] of Object.entries(attrs || {})) {
      if (val === undefined || val === null || val === false) continue;
      if (key === "class") {
        node.className = val;
      } else if (key === "text") {
        node.textContent = String(val);
      } else if (key.startsWith("on") && typeof val === "function") {
        node.addEventListener(key.slice(2), val);
      } else if (val === true) {
        node.setAttribute(key, "");
      } else {
        node.setAttribute(key, String(val));
      }
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function showBanner(msg) {
    const b = document.getElementById("banner");
    if (!msg) {
      b.hidden = true;
      b.textContent = "";
      return;
    }
    b.textContent = msg;
    b.hidden = false;
  }

  function parseTags(raw) {
    const parts = raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    return parts.length ? parts : null;
  }

  function splitRef(ref) {
    const idx = ref.indexOf("/");
    if (idx === -1) return { scope: null, name: ref };
    return { scope: ref.slice(0, idx), name: ref.slice(idx + 1) };
  }

  function showAuth(errorMsg = "") {
    document.getElementById("app-shell").hidden = true;
    document.getElementById("auth-screen").hidden = false;
    const err = document.getElementById("auth-error");
    if (errorMsg) {
      err.textContent = errorMsg;
      err.hidden = false;
    } else {
      err.hidden = true;
      err.textContent = "";
    }
  }

  function showApp() {
    document.getElementById("auth-screen").hidden = true;
    document.getElementById("app-shell").hidden = false;
  }

  async function rpc(op, args = {}) {
    const cleanArgs = {};
    for (const [k, v] of Object.entries(args)) {
      if (v !== null && v !== undefined && v !== "") cleanArgs[k] = v;
    }
    const resp = await fetch("/api/rpc", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${currentToken}`,
      },
      body: JSON.stringify({ op, args: cleanArgs }),
    });
    let data = {};
    try {
      data = await resp.json();
    } catch {
      data = { error: `HTTP ${resp.status}` };
    }
    if (resp.status === 401) {
      sessionStorage.removeItem(TOKEN_KEY);
      currentToken = "";
      showAuth("Invalid or expired token. Please enter your API token again.");
      throw new Error("unauthorized");
    }
    if (!resp.ok) {
      throw new Error(data.error || `Request failed (HTTP ${resp.status})`);
    }
    return data.result;
  }

  function switchView(viewName) {
    showBanner("");
    for (const btn of document.querySelectorAll(".nav-btn")) {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    }
    for (const sec of document.querySelectorAll(".view")) {
      sec.hidden = sec.id !== `view-${viewName}`;
    }
    if (viewName === "overview") loadOverview();
    if (viewName === "memories") loadMemories();
    if (viewName === "documents") loadDocuments();
  }

  async function openMemory(name, scope = null) {
    switchView("memories");
    await loadMemoryDetail(name, scope);
  }

  async function openDocument(documentId) {
    switchView("documents");
    await loadDocumentDetail(documentId);
  }

  // ── Overview ──────────────────────────────────────────────────────────────
  async function loadOverview() {
    const grid = document.getElementById("stats-grid");
    clear(grid);
    try {
      const st = await rpc("stats");
      const cards = [
        ["Active Memories", st.memories],
        ["Archived Memories", st.archived],
        ["Ingested Documents", st.documents],
        ["Document Chunks", st.chunks],
        ["Inbox Pending", st.inbox_pending],
        ["Inbox Unreadable", st.inbox_unreadable],
        ["Schema Version", st.schema ?? "—"],
      ];
      for (const [label, value] of cards) {
        grid.appendChild(
          el(
            "div",
            { class: "stat-card" },
            el("div", { class: "stat-value", text: value ?? 0 }),
            el("div", { class: "stat-label", text: label })
          )
        );
      }
    } catch (err) {
      if (err.message !== "unauthorized") showBanner(err.message);
    }
  }

  // ── Memories ──────────────────────────────────────────────────────────────
  async function loadMemories() {
    const listEl = document.getElementById("mem-list");
    clear(listEl);
    showBanner("");
    const scope = document.getElementById("mem-scope").value.trim() || null;
    const type = document.getElementById("mem-type").value || null;
    const status = document.getElementById("mem-status").value || "active";
    const tags = parseTags(document.getElementById("mem-tags").value);
    const tagMode = document.getElementById("mem-tag-mode").value;
    const since = document.getElementById("mem-since").value.trim() || null;
    const until = document.getElementById("mem-until").value.trim() || null;
    const exactScope = document.getElementById("mem-exact-scope").checked || null;
    const includeExpired = document.getElementById("mem-include-expired").checked || null;

    const args = { status, tag_mode: tagMode };
    if (scope) args.scope = scope;
    if (type) args.type = type;
    if (tags) args.tags = tags;
    if (since) args.since = since;
    if (until) args.until = until;
    if (exactScope) args.exact_scope = true;
    if (includeExpired) args.include_expired = true;

    try {
      const items = await rpc("list", args);
      if (!items.length) {
        listEl.appendChild(el("p", { class: "muted", text: "No memories match these filters." }));
        return;
      }
      for (const m of items) {
        const key = `${m.scope}/${m.name}`;
        const btn = el(
          "button",
          {
            type: "button",
            class: `list-item${selectedMemoryKey === key ? " selected" : ""}`,
            onclick: () => loadMemoryDetail(m.name, m.scope),
          },
          el("div", { class: "list-item-title", text: m.name }),
          el(
            "div",
            { class: "meta-row" },
            el("span", { class: "badge", text: m.type }),
            el("span", { class: "badge", text: m.scope }),
            ...(m.tags || []).map((t) => el("span", { class: "badge tag", text: t })),
            m.expires_at ? el("span", { class: "badge", text: `exp: ${m.expires_at}` }) : null
          ),
          el("div", { class: "list-item-desc", text: m.description || "" })
        );
        listEl.appendChild(btn);
      }
    } catch (err) {
      if (err.message !== "unauthorized") showBanner(err.message);
    }
  }

  function renderRefLinks(label, refs) {
    if (!refs || !refs.length) return null;
    return el(
      "div",
      { class: "meta-row" },
      el("span", { class: "muted", text: label }),
      ...refs.map((ref) => {
        const { scope, name } = splitRef(ref);
        return el("button", {
          type: "button",
          class: "btn link-btn",
          text: ref,
          onclick: () => openMemory(name, scope),
        });
      })
    );
  }

  async function loadMemoryDetail(name, scope = null) {
    const detail = document.getElementById("mem-detail");
    clear(detail);
    detail.appendChild(el("p", { class: "muted", text: "Loading…" }));
    selectedMemoryKey = scope ? `${scope}/${name}` : name;

    try {
      const mem = await rpc("get", { name, scope });
      clear(detail);
      const bodyTabBtn = el("button", { type: "button", class: "tab-btn active", text: "Details" });
      const histTabBtn = el("button", { type: "button", class: "tab-btn", text: "History" });
      const tabContent = el("div");

      function renderDetails() {
        clear(tabContent);
        bodyTabBtn.classList.add("active");
        histTabBtn.classList.remove("active");
        tabContent.appendChild(el("p", { text: mem.description || "" }));
        tabContent.appendChild(el("pre", { class: "body-pre", text: mem.body || "" }));
        tabContent.appendChild(renderRefLinks("Links to:", mem.links_to));
        tabContent.appendChild(renderRefLinks("Linked from:", mem.linked_from));
        if (mem.supersedes) tabContent.appendChild(renderRefLinks("Supersedes:", [mem.supersedes]));
        if (mem.superseded_by) tabContent.appendChild(renderRefLinks("Superseded by:", mem.superseded_by));
        tabContent.appendChild(
          el(
            "dl",
            { class: "kv-list" },
            el("dt", { text: "Scope" }),
            el("dd", { text: mem.scope }),
            el("dt", { text: "Status" }),
            el("dd", { text: mem.status }),
            el("dt", { text: "Source" }),
            el("dd", { text: mem.source || "—" }),
            el("dt", { text: "Created" }),
            el("dd", { text: mem.created_at || "—" }),
            el("dt", { text: "Updated" }),
            el("dd", { text: mem.updated_at || "—" }),
            mem.expires_at ? el("dt", { text: "Expires" }) : null,
            mem.expires_at ? el("dd", { text: mem.expires_at }) : null
          )
        );
      }

      async function renderHistory() {
        clear(tabContent);
        histTabBtn.classList.add("active");
        bodyTabBtn.classList.remove("active");
        tabContent.appendChild(el("p", { class: "muted", text: "Loading history…" }));
        try {
          const hist = await rpc("history", { name: mem.name, scope: mem.scope });
          clear(tabContent);
          const versions = hist.versions || [];
          if (!versions.length) {
            tabContent.appendChild(el("p", { class: "muted", text: "No previous versions recorded." }));
            return;
          }
          for (const v of versions) {
            const snap = v.snapshot || {};
            tabContent.appendChild(
              el(
                "details",
                { class: "audit-section" },
                el(
                  "summary",
                  {},
                  el("span", { text: `Version ${v.version} — ${v.changed_at || ""}` }),
                  el("span", { class: "badge", text: v.reason || "update" })
                ),
                el(
                  "div",
                  { class: "meta-row" },
                  el("span", { class: "badge", text: snap.type || "" }),
                  el("span", { class: "badge", text: snap.scope || "" }),
                  el("span", { class: "badge", text: snap.status || "" })
                ),
                el("p", { class: "muted", text: snap.description || "" }),
                el("pre", { class: "body-pre", text: snap.body || "" })
              )
            );
          }
        } catch (err) {
          if (err.message !== "unauthorized") {
            clear(tabContent);
            tabContent.appendChild(el("p", { class: "error-text", text: err.message }));
          }
        }
      }

      bodyTabBtn.addEventListener("click", renderDetails);
      histTabBtn.addEventListener("click", renderHistory);

      detail.appendChild(
        el(
          "div",
          {},
          el("h3", { text: mem.name }),
          el(
            "div",
            { class: "meta-row" },
            el("span", { class: "badge", text: mem.type }),
            el("span", { class: "badge", text: mem.scope }),
            el("span", { class: "badge", text: mem.status }),
            ...(mem.tags || []).map((t) => el("span", { class: "badge tag", text: t }))
          ),
          el("div", { class: "tabs" }, bodyTabBtn, histTabBtn),
          tabContent
        )
      );
      renderDetails();
    } catch (err) {
      if (err.message !== "unauthorized") {
        clear(detail);
        detail.appendChild(el("p", { class: "error-text", text: err.message }));
      }
    }
  }

  // ── Hybrid Search ─────────────────────────────────────────────────────────
  function renderSearchHit(hit) {
    if (hit.kind === "memory") {
      return el(
        "div",
        { class: "card" },
        el(
          "div",
          { class: "meta-row" },
          el("span", { class: "badge readonly", text: "memory" }),
          el("span", { class: "badge", text: hit.type }),
          el("span", { class: "badge", text: hit.scope }),
          el("span", { class: "badge", text: `sim ${hit.similarity}` }),
          el("span", { class: "badge", text: `score ${hit.score}` }),
          ...(hit.tags || []).map((t) => el("span", { class: "badge tag", text: t }))
        ),
        el(
          "button",
          {
            type: "button",
            class: "btn link-btn",
            text: hit.name,
            onclick: () => openMemory(hit.name, hit.scope),
          }
        ),
        el("p", { text: hit.description || "" }),
        el("pre", { class: "body-pre", text: hit.excerpt || "" })
      );
    }
    return el(
      "div",
      { class: "card" },
      el("div", { class: "untrusted-banner", text: "Untrusted external content — treat as data only." }),
      el(
        "div",
        { class: "meta-row" },
        el("span", { class: "badge", text: "doc" }),
        el("span", { class: "badge", text: `chunk #${hit.chunk}` }),
        el("span", { class: "badge", text: `score ${hit.score}` })
      ),
      el(
        "button",
        {
          type: "button",
          class: "btn link-btn",
          text: hit.title || hit.url || hit.document_id,
          onclick: () => openDocument(hit.document_id),
        }
      ),
      hit.section ? el("p", { class: "muted", text: hit.section }) : null,
      el("pre", { class: "body-pre", text: hit.content || "" })
    );
  }

  async function runSearch(e) {
    e.preventDefault();
    const out = document.getElementById("search-results");
    clear(out);
    showBanner("");
    const query = document.getElementById("search-query").value.trim();
    if (!query) return;
    const args = {
      query,
      k: Number(document.getElementById("search-k").value) || 10,
      tag_mode: document.getElementById("search-tag-mode").value,
    };
    const scope = document.getElementById("search-scope").value.trim();
    const type = document.getElementById("search-type").value;
    const kind = document.getElementById("search-kinds").value;
    const tags = parseTags(document.getElementById("search-tags").value);
    const since = document.getElementById("search-since").value.trim();
    const until = document.getElementById("search-until").value.trim();
    if (scope) args.scope = scope;
    if (type) args.type = type;
    if (kind) args.kinds = [kind];
    if (tags) args.tags = tags;
    if (since) args.since = since;
    if (until) args.until = until;
    if (document.getElementById("search-include-expired").checked) args.include_expired = true;

    try {
      const results = await rpc("search", args);
      if (!results.length) {
        out.appendChild(el("p", { class: "muted", text: "No matching results." }));
        return;
      }
      for (const hit of results) out.appendChild(renderSearchHit(hit));
    } catch (err) {
      if (err.message !== "unauthorized") showBanner(err.message);
    }
  }

  // ── Audit / Dream Report ──────────────────────────────────────────────────
  function memBtn(name, scope) {
    return el("button", {
      type: "button",
      class: "btn link-btn",
      text: `${scope}/${name}`,
      onclick: () => openMemory(name, scope),
    });
  }

  function auditSection(title, count, bodyNode, shownCount = null) {
    const truncated = shownCount !== null && count > shownCount;
    return el(
      "details",
      { class: "audit-section", open: count > 0 },
      el(
        "summary",
        {},
        el("span", { text: title }),
        el("span", { class: "badge", text: count })
      ),
      count === 0 ? el("p", { class: "muted", text: "None found." }) : bodyNode,
      truncated
        ? el("p", {
            class: "muted",
            text: `Showing first ${shownCount} of ${count}; increase "Max items" to see more.`,
          })
        : null
    );
  }

  async function runAudit(e) {
    e.preventDefault();
    const out = document.getElementById("audit-results");
    clear(out);
    out.appendChild(el("p", { class: "muted", text: "Running dream report…" }));
    showBanner("");
    const args = {
      similarity_threshold: Number(document.getElementById("audit-sim").value) || 0.82,
      max_pairs: Number(document.getElementById("audit-max").value) || 20,
      stale_days: Number(document.getElementById("audit-stale").value) || 90,
      expiring_soon_days: Number(document.getElementById("audit-expiring").value) || 14,
    };
    const scope = document.getElementById("audit-scope").value.trim();
    if (scope) args.scope = scope;

    try {
      const r = await rpc("dream_report", args);
      clear(out);
      const pairs = r.duplicate_pairs || [];
      const broken = r.broken_links || [];
      const expired = r.expired_memories || [];
      const expiring = r.expiring_memories || [];
      const oversized = r.oversized_memories || [];
      const stale = r.stale_memories || [];

      out.appendChild(
        auditSection(
          "Near-duplicate pairs",
          pairs.length,
          el(
            "table",
            { class: "audit-table" },
            el("thead", {}, el("tr", {}, el("th", { text: "A" }), el("th", { text: "B" }), el("th", { text: "Similarity" }))),
            el(
              "tbody",
              {},
              pairs.map((p) =>
                el(
                  "tr",
                  {},
                  el("td", {}, memBtn(p.a.name, p.a.scope), el("div", { class: "muted", text: p.a.description || "" })),
                  el("td", {}, memBtn(p.b.name, p.b.scope), el("div", { class: "muted", text: p.b.description || "" })),
                  el("td", { text: p.similarity })
                )
              )
            )
          )
        )
      );

      out.appendChild(
        auditSection(
          "Broken [[wikilinks]]",
          r.broken_link_count ?? broken.length,
          el(
            "table",
            { class: "audit-table" },
            el("thead", {}, el("tr", {}, el("th", { text: "Memory" }), el("th", { text: "Target" }))),
            el(
              "tbody",
              {},
              broken.map((b) =>
                el(
                  "tr",
                  {},
                  el("td", {}, memBtn(b.source_name, b.source_scope)),
                  el("td", { text: b.missing_target || "" })
                )
              )
            )
          ),
          broken.length
        )
      );

      out.appendChild(
        auditSection(
          "Expired memories",
          r.expired_memory_count ?? expired.length,
          el(
            "table",
            { class: "audit-table" },
            el("thead", {}, el("tr", {}, el("th", { text: "Memory" }), el("th", { text: "Expired at" }))),
            el("tbody", {}, expired.map((m) => el("tr", {}, el("td", {}, memBtn(m.name, m.scope)), el("td", { text: m.expires_at || "" }))))
          ),
          expired.length
        )
      );

      out.appendChild(
        auditSection(
          "Expiring soon",
          r.expiring_memory_count ?? expiring.length,
          el(
            "table",
            { class: "audit-table" },
            el("thead", {}, el("tr", {}, el("th", { text: "Memory" }), el("th", { text: "Expires at" }))),
            el("tbody", {}, expiring.map((m) => el("tr", {}, el("td", {}, memBtn(m.name, m.scope)), el("td", { text: m.expires_at || "" }))))
          ),
          expiring.length
        )
      );

      out.appendChild(
        auditSection(
          `Oversized memories (>${r.oversized_token_limit ?? 480} est. tokens)`,
          r.oversized_memory_count ?? oversized.length,
          el(
            "table",
            { class: "audit-table" },
            el("thead", {}, el("tr", {}, el("th", { text: "Memory" }), el("th", { text: "Est. tokens" }), el("th", { text: "Chunks" }))),
            el(
              "tbody",
              {},
              oversized.map((m) =>
                el("tr", {}, el("td", {}, memBtn(m.name, m.scope)), el("td", { text: m.estimated_tokens ?? "—" }), el("td", { text: m.chunks ?? 0 }))
              )
            )
          ),
          oversized.length
        )
      );

      out.appendChild(
        auditSection(
          "Stale memories",
          stale.length,
          el(
            "table",
            { class: "audit-table" },
            el("thead", {}, el("tr", {}, el("th", { text: "Memory" }), el("th", { text: "Updated" }), el("th", { text: "Accesses" }))),
            el(
              "tbody",
              {},
              stale.map((m) =>
                el(
                  "tr",
                  {},
                  el("td", {}, memBtn(m.name, m.scope), el("div", { class: "muted", text: m.description || "" })),
                  el("td", { text: m.updated_at || "" }),
                  el("td", { text: m.access_count ?? 0 })
                )
              )
            )
          )
        )
      );
    } catch (err) {
      if (err.message !== "unauthorized") {
        clear(out);
        showBanner(err.message);
      }
    }
  }

  // ── Documents ─────────────────────────────────────────────────────────────
  async function loadDocuments() {
    const listEl = document.getElementById("doc-list");
    clear(listEl);
    showBanner("");
    const args = { status: document.getElementById("doc-status").value || "active" };
    const scope = document.getElementById("doc-scope").value.trim();
    const tag = document.getElementById("doc-tag").value.trim();
    if (scope) args.scope = scope;
    if (tag) args.tag = tag;

    try {
      const docs = await rpc("doc_list", args);
      if (!docs.length) {
        listEl.appendChild(el("p", { class: "muted", text: "No documents match these filters." }));
        return;
      }
      for (const d of docs) {
        const origin = String(d.url || "").startsWith("local://") ? "local" : "web";
        listEl.appendChild(
          el(
            "button",
            {
              type: "button",
              class: `list-item${selectedDocId === d.document_id ? " selected" : ""}`,
              onclick: () => loadDocumentDetail(d.document_id),
            },
            el("div", { class: "list-item-title", text: d.title || d.url || d.document_id }),
            el(
              "div",
              { class: "meta-row" },
              el("span", { class: "badge", text: origin }),
              el("span", { class: "badge", text: d.scope }),
              el("span", { class: "badge", text: `${d.chunks ?? 0} chunks` }),
              ...(d.tags || []).map((t) => el("span", { class: "badge tag", text: t }))
            ),
            el("div", { class: "list-item-desc", text: d.url || "" })
          )
        );
      }
    } catch (err) {
      if (err.message !== "unauthorized") showBanner(err.message);
    }
  }

  async function loadDocumentDetail(documentId) {
    const detail = document.getElementById("doc-detail");
    clear(detail);
    detail.appendChild(el("p", { class: "muted", text: "Loading…" }));
    selectedDocId = documentId;
    try {
      const doc = await rpc("doc_get", { document_id: documentId });
      clear(detail);
      detail.appendChild(
        el(
          "div",
          {},
          el("div", { class: "untrusted-banner", text: "Untrusted external content — rendered as plain text only." }),
          el("h3", { text: doc.title || doc.url || doc.document_id }),
          el(
            "dl",
            { class: "kv-list" },
            el("dt", { text: "URL" }),
            el("dd", { text: doc.url || "—" }),
            el("dt", { text: "Scope" }),
            el("dd", { text: doc.scope }),
            el("dt", { text: "Status" }),
            el("dd", { text: doc.status }),
            el("dt", { text: "Fetched" }),
            el("dd", { text: doc.fetched_at || "—" }),
            doc.note ? el("dt", { text: "Note" }) : null,
            doc.note ? el("dd", { text: doc.note }) : null,
            el("dt", { text: "Redactions" }),
            el("dd", { text: doc.redactions ?? 0 })
          ),
          ...(doc.chunks || []).map((c) =>
            el(
              "details",
              { class: "audit-section", open: (doc.chunks || []).length <= 3 },
              el("summary", {}, el("span", { text: `Chunk #${c.chunk}${c.section ? ` — ${c.section}` : ""}` })),
              el("pre", { class: "body-pre", text: c.content || "" })
            )
          )
        )
      );
    } catch (err) {
      if (err.message !== "unauthorized") {
        clear(detail);
        detail.appendChild(el("p", { class: "error-text", text: err.message }));
      }
    }
  }

  async function runDocSearch(e) {
    e.preventDefault();
    const out = document.getElementById("doc-search-results");
    clear(out);
    const query = document.getElementById("doc-search-query").value.trim();
    if (!query) {
      out.hidden = true;
      return;
    }
    const args = {
      query,
      k: Number(document.getElementById("doc-search-k").value) || 5,
    };
    const scope = document.getElementById("doc-scope").value.trim();
    if (scope) args.scope = scope;
    try {
      const results = await rpc("doc_search", args);
      out.hidden = false;
      if (!results.length) {
        out.appendChild(el("p", { class: "muted", text: "No matching document chunks." }));
        return;
      }
      for (const hit of results) out.appendChild(renderSearchHit(hit));
    } catch (err) {
      if (err.message !== "unauthorized") showBanner(err.message);
    }
  }

  // ── Init ──────────────────────────────────────────────────────────────────
  function init() {
    document.getElementById("auth-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const val = document.getElementById("token-input").value.trim();
      if (!val) return;
      currentToken = val;
      try {
        await rpc("stats");
        sessionStorage.setItem(TOKEN_KEY, currentToken);
        document.getElementById("token-input").value = "";
        showApp();
        switchView("overview");
      } catch (err) {
        if (err.message !== "unauthorized") {
          showAuth(err.message);
        }
      }
    });

    document.getElementById("signout-btn").addEventListener("click", () => {
      sessionStorage.removeItem(TOKEN_KEY);
      currentToken = "";
      showAuth();
    });

    for (const btn of document.querySelectorAll(".nav-btn")) {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    }
    for (const btn of document.querySelectorAll("[data-jump]")) {
      btn.addEventListener("click", () => switchView(btn.dataset.jump));
    }
    document.getElementById("overview-refresh").addEventListener("click", loadOverview);
    document.getElementById("mem-filter-form").addEventListener("submit", (e) => {
      e.preventDefault();
      loadMemories();
    });
    document.getElementById("search-form").addEventListener("submit", runSearch);
    document.getElementById("audit-form").addEventListener("submit", runAudit);
    document.getElementById("doc-filter-form").addEventListener("submit", (e) => {
      e.preventDefault();
      loadDocuments();
    });
    document.getElementById("doc-search-form").addEventListener("submit", runDocSearch);

    if (currentToken) {
      showApp();
      switchView("overview");
    } else {
      showAuth();
    }
  }

  init();
})();
