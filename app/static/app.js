(function () {
  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

  const chatForm = document.getElementById("chat-open-form");
  const convIdEl = document.getElementById("conv-id");
  const chatErr = document.getElementById("chat-err");

  const staffForm = document.getElementById("staff-login-form");
  const staffEmail = document.getElementById("staff-email");
  const staffPassword = document.getElementById("staff-password");
  const staffErr = document.getElementById("staff-err");
  const staffBtn = document.getElementById("staff-btn");

  function setError(el, msg) {
    el.textContent = msg || "";
    el.hidden = !msg;
  }

  // Customer chat entry
  chatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const id = convIdEl.value.trim();
    if (!id) {
      setError(chatErr, "Please enter your conversation ID.");
      return;
    }
    setError(chatErr, "");
    try {
      const res = await fetch(`/api/chat/${encodeURIComponent(id)}`);
      if (res.status === 404) {
        setError(chatErr, "Conversation not found. Please check your ID.");
        return;
      }
      if (!res.ok) {
        setError(chatErr, "Unable to open chat right now. Please try again.");
        return;
      }
      window.location.href = `/chat/${encodeURIComponent(id)}`;
    } catch (_err) {
      setError(chatErr, "Network error. Please retry in a moment.");
    }
  });

  // Staff gateway: validate format locally, verify allowlist + password on server
  staffForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const email = staffEmail.value.trim();
    const password = staffPassword.value;

    if (!EMAIL_RE.test(email)) {
      setError(staffErr, "Please enter a valid email address.");
      return;
    }
    if (password.length < 4) {
      setError(staffErr, "Password must be at least 4 characters.");
      return;
    }

    setError(staffErr, "");
    staffBtn.disabled = true;

    try {
      const res = await fetch("/api/ops/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password }),
      });

      if (res.status === 401) {
        setError(staffErr, "Access denied. Invalid email or password.");
        staffPassword.value = "";
        return;
      }
      if (!res.ok) {
        let detail = "Sign-in is currently unavailable.";
        try {
          const data = await res.json();
          if (data && data.detail) detail = data.detail;
        } catch (_ignore) {}
        setError(staffErr, detail);
        return;
      }

      // Server issued HttpOnly session cookie — safe to open Ops Console
      window.location.href = "/ops";
    } catch (_err) {
      setError(staffErr, "Network error. Please retry in a moment.");
    } finally {
      staffBtn.disabled = false;
    }
  });
})();