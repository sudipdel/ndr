(function () {
  const loginView = document.getElementById("login-view");
  const appView = document.getElementById("app-view");
  const loginForm = document.getElementById("login-form");
  const loginEmail = document.getElementById("login-email");
  const loginPassword = document.getElementById("login-password");
  const loginError = document.getElementById("login-error");

  const userEmailEl = document.getElementById("user-email");
  const appError = document.getElementById("app-error");
  const appInfo = document.getElementById("app-info");

  const fQ = document.getElementById("f-q");
  const fStatus = document.getElementById("f-status");
  const fBrand = document.getElementById("f-brand");
  const fReason = document.getElementById("f-reason");
  const fLanguage = document.getElementById("f-language");

  const convList = document.getElementById("conv-list");
  const listCount = document.getElementById("list-count");
  const detailEmpty = document.getElementById("detail-empty");
  const detailContent = document.getElementById("detail-content");

  const dAwb = document.getElementById("d-awb");
  const dMeta = document.getElementById("d-meta");
  const dChatLink = document.getElementById("d-chat-link");
  const dMessages = document.getElementById("d-messages");
  const dEvents = document.getElementById("d-events");

  const btnTakeover = document.getElementById("btn-takeover");
  const btnPending = document.getElementById("btn-pending");
  const btnResolve = document.getElementById("btn-resolve");
  const btnRelease = document.getElementById("btn-release");
  const btnRemind = document.getElementById("btn-remind");
  const replyForm = document.getElementById("reply-form");
  const replyInput = document.getElementById("reply-input");
  const replyBtn = document.getElementById("reply-btn");
  const pollForm = document.getElementById("poll-form");
  const pollKey = document.getElementById("poll-key");
  const pollLimit = document.getElementById("poll-limit");

  const guidelinesModal = document.getElementById("guidelines-modal");
  const btnGuidelines = document.getElementById("btn-guidelines");
  const btnGuidelinesClose = document.getElementById("btn-guidelines-close");
  const btnGuidelinesOk = document.getElementById("btn-guidelines-ok");

  let selectedId = null;
  let lastDetailSig = "";
  let lastListSig = "";
  let lastFilterSig = "";
  let refreshTimer = null;
  let isRefreshing = false;

  function setBanner(el, msg) {
    el.textContent = msg || "";
    el.hidden = !msg;
  }

  function openGuidelines() {
    if (guidelinesModal) guidelinesModal.hidden = false;
  }

  function closeGuidelines() {
    if (guidelinesModal) guidelinesModal.hidden = true;
    sessionStorage.setItem("ndr_ops_guidelines_seen", "1");
  }

  function maybeShowGuidelinesOnce() {
    if (!sessionStorage.getItem("ndr_ops_guidelines_seen")) {
      openGuidelines();
    }
  }

  function showLogin(msg) {
    appView.hidden = true;
    loginView.hidden = false;
    setBanner(loginError, msg || "");
    if (refreshTimer) {
      clearInterval(refreshTimer);
      refreshTimer = null;
    }
  }

  function showApp(email) {
    loginView.hidden = true;
    appView.hidden = false;
    userEmailEl.textContent = `Signed in as ${email}`;
    setBanner(appError, "");
    maybeShowGuidelinesOnce();
    startAutoRefresh();
  }

  async function api(path, options) {
    const res = await fetch(path, { cache: "no-store", ...options });
    if (res.status === 401 && path !== "/api/ops/login") {
      showLogin("Session expired. Please sign in again.");
      throw new Error("Unauthorized");
    }
    let data = null;
    try {
      data = await res.json();
    } catch (_err) {}
    if (!res.ok) {
      const detail = (data && data.detail) || `Request failed (${res.status})`;
      throw new Error(detail);
    }
    return data;
  }

  function fillSelect(selectEl, values, placeholder) {
    const current = selectEl.value;
    selectEl.textContent = "";
    const def = document.createElement("option");
    def.value = "";
    def.textContent = placeholder;
    selectEl.appendChild(def);

    (values || []).forEach((val) => {
      const opt = document.createElement("option");
      opt.value = val;
      opt.textContent = val.replace(/_/g, " ");
      selectEl.appendChild(opt);
    });
    selectEl.value = current;
  }

  async function loadMetrics() {
    const m = await api("/api/ops/metrics");
    document.getElementById("m-contacted").textContent = String(m.contacted ?? 0);
    document.getElementById("m-resolved").textContent = String(m.resolved ?? 0);
    document.getElementById("m-rescued").textContent = `${m.rescued_pct ?? 0}%`;
    document.getElementById("m-ttr").textContent = `${m.median_time_to_resolve_minutes ?? 0}m`;
    document.getElementById("m-staff").textContent = String(m.handed_to_staff ?? 0);
    document.getElementById("m-optout").textContent = String(m.opted_out ?? 0);
    document.getElementById("m-pending").textContent = String(m.pending_writes ?? 0);
  }

  async function loadConversations() {
    const params = new URLSearchParams();
    if (fQ.value.trim()) params.set("q", fQ.value.trim());
    if (fStatus.value) params.set("status", fStatus.value);
    if (fBrand.value) params.set("brand", fBrand.value);
    if (fReason.value) params.set("reason_code", fReason.value);
    if (fLanguage.value) params.set("language", fLanguage.value);

    const data = await api(`/api/ops/conversations?${params.toString()}`);
    const f = data.filters || {};
    const filterSig = JSON.stringify(f);
    if (filterSig !== lastFilterSig) {
      lastFilterSig = filterSig;
      fillSelect(fStatus, f.statuses, "All statuses");
      fillSelect(fBrand, f.brands, "All brands");
      fillSelect(fReason, f.reason_codes, "All reasons");
      fillSelect(fLanguage, f.languages, "All languages");
    }

    const items = data.items || [];
    const listSig = `${selectedId}|${items.map((i) => `${i.id}:${i.status}:${i.language}`).join(",")}`;
    if (listSig === lastListSig) return;
    lastListSig = listSig;

    listCount.textContent = String(items.length);
    convList.textContent = "";

    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "No conversations match.";
      convList.appendChild(empty);
      return;
    }

    items.forEach((item) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `conv-item${item.id === selectedId ? " active" : ""}`;

      const awb = document.createElement("div");
      awb.className = "conv-awb";
      awb.textContent = item.awb || item.id;

      const sub = document.createElement("div");
      sub.className = "conv-sub";
      sub.textContent = `${item.brand || "-"} · ${item.status || "-"} · ${item.language || "-"}`;

      btn.appendChild(awb);
      btn.appendChild(sub);
      btn.addEventListener("click", () => selectConversation(item.id, true));
      convList.appendChild(btn);
    });
  }

  function applyAuthorityButtons(status) {
    const isOptedOut = status === "opted_out";
    // Staff has authority over every non-opt-out status; opted_out is always locked.
    btnTakeover.disabled = isOptedOut || status === "human_takeover";
    btnPending.disabled = isOptedOut || status === "handed_to_staff";
    btnResolve.disabled = isOptedOut || status === "resolved";
    btnRelease.disabled = isOptedOut || !["human_takeover", "handed_to_staff"].includes(status);
    btnRemind.disabled = isOptedOut || status === "resolved" || status === "closed";
    replyInput.disabled = isOptedOut;
    replyBtn.disabled = isOptedOut;
  }

  async function selectConversation(convId, forceReloadList = false) {
    const isSwitching = selectedId !== convId;
    selectedId = convId;
    if (isSwitching) {
      lastDetailSig = "";
      setBanner(appError, "");
    }

    try {
      const detail = await api(`/api/ops/conversations/${encodeURIComponent(convId)}`);
      const conv = detail.conversation || detail;
      const status = conv.status || "";
      const messages = detail.messages || [];
      const events = detail.events || [];

      const sig = `${convId}|${status}|${messages.length}|${events.length}`;
      if (!isSwitching && sig === lastDetailSig) {
        return;
      }
      lastDetailSig = sig;

      detailEmpty.hidden = true;
      detailContent.hidden = false;
      dAwb.textContent = conv.awb || convId;
      dMeta.textContent = `${conv.brand || "-"} · ${conv.reason_code || "-"} · ${conv.language || "-"} · ${status}`;
      dChatLink.href = `/chat/${encodeURIComponent(convId)}`;

      applyAuthorityButtons(status);

      dMessages.textContent = "";
      messages.forEach((m) => {
        const box = document.createElement("div");
        box.className = `msg ${m.role || "agent"}`;
        const role = document.createElement("span");
        role.className = "msg-role";
        role.textContent = (m.role || "agent").toUpperCase();
        const text = document.createElement("span");
        text.textContent = m.text || "";
        box.appendChild(role);
        box.appendChild(text);
        dMessages.appendChild(box);
      });
      dMessages.scrollTop = dMessages.scrollHeight;

      dEvents.textContent = "";
      if (!events.length) {
        const empty = document.createElement("div");
        empty.className = "event-meta";
        empty.textContent = "No timeline events recorded yet.";
        dEvents.appendChild(empty);
      } else {
        events.forEach((ev) => {
          const row = document.createElement("div");
          row.className = "event-row";

          const type = document.createElement("div");
          type.className = "event-type";
          type.textContent = ev.event_type || ev.event || ev.type || "EVENT";

          const body = document.createElement("div");
          body.textContent = ev.reason || ev.detail || "";

          const meta = document.createElement("div");
          meta.className = "event-meta";
          meta.textContent = [ev.detail, ev.created_at].filter(Boolean).join(" · ");

          row.appendChild(type);
          if (body.textContent) row.appendChild(body);
          if (meta.textContent) row.appendChild(meta);
          dEvents.appendChild(row);
        });
      }

      if (forceReloadList) await loadConversations();
    } catch (err) {
      if (err.message !== "Unauthorized") setBanner(appError, err.message);
    }
  }

  async function refreshAll(silent = false) {
    if (isRefreshing) return;
    isRefreshing = true;
    if (!silent) setBanner(appError, "");
    try {
      await Promise.all([loadMetrics(), loadConversations()]);
      if (selectedId) await selectConversation(selectedId, false);
    } catch (err) {
      if (!silent && err.message !== "Unauthorized") setBanner(appError, err.message);
    } finally {
      isRefreshing = false;
    }
  }

  function startAutoRefresh() {
    if (refreshTimer) clearInterval(refreshTimer);
    refreshTimer = setInterval(() => {
      if (!document.hidden && !appView.hidden) {
        refreshAll(true);
      }
    }, 4000);
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !appView.hidden) refreshAll(true);
  });

  loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    setBanner(loginError, "");
    try {
      const data = await api("/api/ops/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: loginEmail.value.trim(),
          password: loginPassword.value,
        }),
      });
      loginPassword.value = "";
      showApp(data.email);
      await refreshAll(false);
    } catch (err) {
      setBanner(loginError, err.message);
    }
  });

  document.getElementById("logout-btn").addEventListener("click", async () => {
    try { await api("/api/ops/logout", { method: "POST" }); } catch (_e) {}
    selectedId = null;
    lastDetailSig = "";
    lastListSig = "";
    lastFilterSig = "";
    detailContent.hidden = true;
    detailEmpty.hidden = false;
    showLogin("");
  });

  document.getElementById("refresh-btn").addEventListener("click", () => {
    lastDetailSig = "";
    lastListSig = "";
    refreshAll(false);
  });

  document.getElementById("apply-filters").addEventListener("click", () => {
    lastListSig = "";
    loadConversations();
  });

  btnGuidelines?.addEventListener("click", openGuidelines);
  btnGuidelinesClose?.addEventListener("click", closeGuidelines);
  btnGuidelinesOk?.addEventListener("click", closeGuidelines);
  guidelinesModal?.addEventListener("click", (e) => {
    if (e.target === guidelinesModal) closeGuidelines();
  });

  btnTakeover.addEventListener("click", async () => {
    if (!selectedId) return;
    try {
      await api(`/api/ops/conversations/${encodeURIComponent(selectedId)}/takeover`, { method: "POST" });
      setBanner(appInfo, "Bot paused — human takeover active.");
      lastDetailSig = "";
      lastListSig = "";
      await refreshAll(false);
    } catch (err) {
      setBanner(appError, err.message);
    }
  });

  btnPending.addEventListener("click", async () => {
    if (!selectedId) return;
    try {
      await api(`/api/ops/conversations/${encodeURIComponent(selectedId)}/pending`, { method: "POST" });
      setBanner(appInfo, "Marked pending — waiting on follow-up.");
      lastDetailSig = "";
      lastListSig = "";
      await refreshAll(false);
    } catch (err) {
      setBanner(appError, err.message);
    }
  });

  btnResolve.addEventListener("click", async () => {
    if (!selectedId) return;
    try {
      await api(`/api/ops/conversations/${encodeURIComponent(selectedId)}/resolve`, { method: "POST" });
      setBanner(appInfo, "Conversation marked resolved.");
      lastDetailSig = "";
      lastListSig = "";
      await refreshAll(false);
    } catch (err) {
      setBanner(appError, err.message);
    }
  });

  btnRelease.addEventListener("click", async () => {
    if (!selectedId) return;
    try {
      await api(`/api/ops/conversations/${encodeURIComponent(selectedId)}/release`, { method: "POST" });
      setBanner(appInfo, "Conversation released back to the bot.");
      lastDetailSig = "";
      lastListSig = "";
      await refreshAll(false);
    } catch (err) {
      setBanner(appError, err.message);
    }
  });

  btnRemind.addEventListener("click", async () => {
    if (!selectedId) return;
    try {
      const res = await api(`/api/ops/conversations/${encodeURIComponent(selectedId)}/remind`, { method: "POST" });
      setBanner(appInfo, `Reminder result: ${res.action || "done"}`);
      lastDetailSig = "";
      await refreshAll(false);
    } catch (err) {
      setBanner(appError, err.message);
    }
  });

  replyForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = replyInput.value.trim();
    if (!selectedId || !text) return;
    try {
      await api(`/api/ops/conversations/${encodeURIComponent(selectedId)}/reply`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      replyInput.value = "";
      setBanner(appInfo, "Staff reply sent.");
      lastDetailSig = "";
      await selectConversation(selectedId, false);
    } catch (err) {
      setBanner(appError, err.message);
    }
  });

  pollForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const key = pollKey.value.trim();
    const limit = Math.max(1, Math.min(50, Number(pollLimit.value) || 5));
    if (!key) return;
    pollKey.value = "";
    try {
      const res = await api("/api/ops/poll", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tms_api_key: key, limit }),
      });
      setBanner(appInfo, `Poll complete — started: ${res.started ?? 0}, skipped: ${res.skipped ?? 0}`);
      lastListSig = "";
      await refreshAll(false);
    } catch (err) {
      setBanner(appError, err.message);
    }
  });

  (async function init() {
    let me;
    try {
      me = await api("/api/ops/me");
    } catch (_err) {
      showLogin("");
      return;
    }

    showApp(me.email);
    await refreshAll(false);
  })();
})();