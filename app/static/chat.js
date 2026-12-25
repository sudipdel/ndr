(function () {
  const parts = window.location.pathname.split("/").filter(Boolean);
  const convId = decodeURIComponent(parts[parts.length - 1] || "");

  const brandEl = document.getElementById("brand-name");
  const metaEl = document.getElementById("shipment-meta");
  const statusEl = document.getElementById("status-pill");
  const errorEl = document.getElementById("error-banner");
  const infoEl = document.getElementById("info-banner");
  const messagesEl = document.getElementById("messages");
  const quickActionsEl = document.getElementById("quick-actions");
  const humanBtn = document.getElementById("human-btn");
  const formEl = document.getElementById("chat-form");
  const inputEl = document.getElementById("message-input");
  const sendBtn = document.getElementById("send-btn");

  const tipsModal = document.getElementById("tips-modal");
  const tipsBtn = document.getElementById("tips-btn");
  const tipsClose = document.getElementById("tips-close");
  const tipsOk = document.getElementById("tips-ok");

  const HARD_LOCKED_STATUSES = new Set(["opted_out"]);
  const SOFT_LOCKED_STATUSES = new Set(["resolved", "closed"]);
  const MAX_POST_CLOSE_ATTEMPTS = 3;

  let currentStatus = "";
  let postCloseAttempts = 0;
  let sending = false;
  let lastSig = "";

  function openTips() {
    if (tipsModal) tipsModal.hidden = false;
  }

  function closeTips() {
    if (tipsModal) tipsModal.hidden = true;
    sessionStorage.setItem("ndr_chat_tips_seen", "1");
  }

  function showError(msg) {
    errorEl.textContent = msg;
    errorEl.hidden = !msg;
  }

  function showInfo(msg) {
    infoEl.textContent = msg;
    infoEl.hidden = !msg;
  }

  function isStopMessage(text) {
    const normalized = text.trim().toLowerCase();
    return (
      normalized === "stop" ||
      normalized === "stop messaging" ||
      normalized === "stop messaging me" ||
      normalized === "unsubscribe" ||
      normalized === "opt out"
    );
  }

  function formatStatusLabel(status, hasPendingWrite) {
    if (status === "opted_out") return "OPTED OUT";
    if (status === "resolved" || status === "closed") return "RESOLVED";
    if (status === "pending_write" || hasPendingWrite) return "UPDATE PENDING";
    if (status === "human_takeover") return "AGENT JOINED";
    if (status === "handed_to_staff") return "PENDING SUPPORT";
    return (status || "unknown").replace(/_/g, " ").toUpperCase();
  }

  function appendBubble(role, text) {
    const bubble = document.createElement("div");
    bubble.className = `bubble ${role}`;

    if (role === "staff") {
      const label = document.createElement("span");
      label.className = "role-label";
      label.textContent = "Support Team";
      bubble.appendChild(label);
    }

    const body = document.createElement("span");
    body.textContent = text;
    bubble.appendChild(body);

    messagesEl.appendChild(bubble);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function setComposerState(status, hasPendingWrite = false) {
    currentStatus = status || "";
    const hardLocked = HARD_LOCKED_STATUSES.has(currentStatus);
    const softLockedOut =
      SOFT_LOCKED_STATUSES.has(currentStatus) &&
      postCloseAttempts >= MAX_POST_CLOSE_ATTEMPTS;

    const locked = hardLocked || softLockedOut;
    inputEl.disabled = locked || sending;
    sendBtn.disabled = locked || sending;

    const showHumanBtn =
      !hardLocked &&
      !SOFT_LOCKED_STATUSES.has(currentStatus) &&
      currentStatus !== "human_takeover" &&
      currentStatus !== "handed_to_staff";
    if (quickActionsEl) quickActionsEl.hidden = !showHumanBtn;
    if (humanBtn) humanBtn.disabled = sending || locked;

    const label = formatStatusLabel(currentStatus, hasPendingWrite);
    statusEl.textContent = label;
    statusEl.dataset.state = label.toLowerCase().replace(/\s+/g, "-");

    if (currentStatus === "opted_out") {
      showInfo("You have opted out of messages for this shipment.");
    } else if (softLockedOut) {
      infoEl.textContent = "Query resolved. Chat is now closed. ";
      const link = document.createElement("a");
      link.href = "/";
      link.textContent = "Start a new query";
      link.style.color = "inherit";
      link.style.fontWeight = "600";
      infoEl.appendChild(link);
      infoEl.hidden = false;
    } else if (SOFT_LOCKED_STATUSES.has(currentStatus)) {
      showInfo("This delivery chat is resolved. Reply STOP anytime to opt out.");
    } else if (currentStatus === "pending_write" || hasPendingWrite) {
      showInfo("Confirming your update with the courier. This page updates automatically.");
    } else if (currentStatus === "human_takeover") {
      showInfo("A support agent has joined this chat. Replies appear here live.");
    } else if (currentStatus === "handed_to_staff") {
      showInfo("Pending support review. Our team will update you here shortly.");
    } else {
      showInfo("");
    }
  }

  function renderChat(data) {
    brandEl.textContent = data.brand || "Dellivery Support";
    metaEl.textContent = `AWB: ${data.awb || "-"}`;

    messagesEl.textContent = "";
    (data.messages || []).forEach((m) => {
      appendBubble(m.role || "agent", m.text || "");
    });

    setComposerState(data.status, Boolean(data.has_pending_write));
  }

  async function loadChat(force = false) {
    if (!convId) {
      showError("Missing conversation ID in URL.");
      return;
    }
    if (!force && (document.hidden || sending)) return;

    try {
      const res = await fetch(`/api/chat/${encodeURIComponent(convId)}`, {
        cache: "no-store",
      });
      if (res.status === 404) {
        showError("Conversation not found.");
        return;
      }
      if (!res.ok) {
        if (force) showError("Unable to load chat right now. Please refresh in a moment.");
        return;
      }

      const data = await res.json();
      const messages = data.messages || [];
      const sig = `${data.status || ""}|${Boolean(data.has_pending_write)}|${messages.length}|${postCloseAttempts}`;
      if (!force && sig === lastSig) return;
      lastSig = sig;

      showError("");
      renderChat(data);
    } catch (_err) {
      if (force) {
        showError("Network error. The server may be waking up—please retry.");
      }
    }
  }

  async function submitText(rawText) {
    const text = rawText.trim();
    if (!text || sending) return;

    // Soft-lock check on resolved/closed chats: STOP always goes through.
    if (SOFT_LOCKED_STATUSES.has(currentStatus) && !isStopMessage(text)) {
      postCloseAttempts += 1;
      inputEl.value = "";
      if (postCloseAttempts >= MAX_POST_CLOSE_ATTEMPTS) {
        showError("");
        setComposerState(currentStatus);
      } else {
        showError(
          `This query is already resolved. Reply STOP to opt out (${postCloseAttempts}/${MAX_POST_CLOSE_ATTEMPTS}).`
        );
      }
      return;
    }

    sending = true;
    inputEl.value = "";
    showError("");
    appendBubble("customer", text);
    inputEl.disabled = true;
    sendBtn.disabled = true;
    if (humanBtn) humanBtn.disabled = true;

    try {
      const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });

      if (!res.ok) {
        let detail = "Message could not be processed. Please try again.";
        try {
          const body = await res.json();
          if (body && body.detail) detail = body.detail;
        } catch (_ignore) {}
        showError(detail);
      } else {
        await loadChat(true);
      }
    } catch (_err) {
      showError("Network error while sending. Please check your connection.");
    } finally {
      sending = false;
      setComposerState(currentStatus);
      if (!inputEl.disabled) {
        inputEl.focus();
      }
    }
  }

  formEl.addEventListener("submit", (e) => {
    e.preventDefault();
    submitText(inputEl.value);
  });

  humanBtn?.addEventListener("click", () => {
    submitText("I need human support");
  });

  tipsBtn?.addEventListener("click", openTips);
  tipsClose?.addEventListener("click", closeTips);
  tipsOk?.addEventListener("click", closeTips);
  tipsModal?.addEventListener("click", (e) => {
    if (e.target === tipsModal) closeTips();
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) loadChat(false);
  });

  if (!sessionStorage.getItem("ndr_chat_tips_seen")) {
    openTips();
  }

  loadChat(true);
  setInterval(() => loadChat(false), 3000);
})();