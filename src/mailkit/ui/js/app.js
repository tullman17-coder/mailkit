(() => {
  const SECTIONS = [
    ["inbox", "Inbox"],
    ["saved", "Saved"],
    ["sent", "Sent"],
    ["drafts", "Drafts"],
    ["archives", "Archives"],
  ];

  const state = {
    token: "",
    base: "http://127.0.0.1:8765",
    accounts: [],
    account: null,
    mailbox: "inbox",
    messages: [],
    current: null,
    unread: false,
    flagged: false,
    discovery: null,
    forcePassword: false,
    connecting: false,
    editingId: null,
    composeReply: null,
    composing: false,
    unsubscribing: false,
  };

  const $ = (id) => document.getElementById(id);
  const toast = (msg) => {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("open");
    setTimeout(() => el.classList.remove("open"), 2400);
  };

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function friendlyError(msg) {
    const s = String(msg || "");
    if (/nodename nor servname/i.test(s) || /Errno 8/i.test(s)) {
      return "Can't find that mail server — the hostname doesn't exist. Registrar-hosted mail uses imap.porkbun.com (or the registrar's public IMAP), not imap.yourdomain.com. Open Edit and save, or run Doctor.";
    }
    return s;
  }

  async function api(method, path, body) {
    const headers = { Accept: "application/json" };
    if (state.token) headers.Authorization = `Bearer ${state.token}`;
    if (body) headers["Content-Type"] = "application/json";
    const res = await fetch(state.base + path, {
      method,
      headers,
      body: body ? JSON.stringify(body) : undefined,
    });
    const json = await res.json().catch(() => ({}));
    if (!res.ok || json.ok === false) {
      const err = new Error((json.error && json.error.message) || res.statusText || "request failed");
      err.details = (json.error && json.error.details) || {};
      err.code = json.error && json.error.code;
      throw err;
    }
    return json.data;
  }

  function handleParts(acc) {
    const addr = String(acc.address || acc.id || "");
    const at = addr.indexOf("@");
    const local = at > 0 ? addr.slice(0, at) : addr;
    const domain = at > 0 ? addr.slice(at + 1) : "";
    const label = addr || acc.name || acc.id || "handle";
    return { label, local, domain, addr, mark: (local[0] || label[0] || "?").toUpperCase() };
  }

  function renderAccounts() {
    const root = $("accounts");
    const editBtn = $("edit-handle-btn");
    if (editBtn) editBtn.disabled = !state.account;
    if (!state.accounts.length) {
      root.innerHTML = `<p class="empty">No handles yet. Add a handle — OAuth opens in the browser.</p>`;
      return;
    }
    root.innerHTML = state.accounts
      .map((a) => {
        const parts = handleParts(a);
        const selected = state.account === a.id;
        const off = a.enabled === false;
        return `<button class="handle" type="button" role="tab" data-id="${esc(a.id)}" aria-selected="${selected}" title="${esc(parts.addr)}" data-enabled="${off ? "false" : "true"}">
            <span class="handle-mark" aria-hidden="true">${esc(parts.mark)}</span>
            <span class="handle-name">${esc(parts.label)}${off ? " · off" : ""}</span>
          </button>`;
      })
      .join("");
    root.querySelectorAll(".handle").forEach((btn) => {
      btn.addEventListener("click", () => selectAccount(btn.dataset.id));
      btn.addEventListener("dblclick", () => openEditAccount(btn.dataset.id));
    });
    const app = $("app");
    if (app) app.dataset.handle = state.account || "";
  }

  function renderBoxes() {
    const root = $("boxes");
    root.innerHTML = SECTIONS.map(
      ([id, label]) =>
        `<button class="box" type="button" data-id="${id}" aria-current="${state.mailbox === id}">${label}</button>`
    ).join("");
    root.querySelectorAll(".box").forEach((btn) =>
      btn.addEventListener("click", () => selectMailbox(btn.dataset.id))
    );
  }

  function setListTitle() {
    $("list-title").textContent = SECTIONS.find((s) => s[0] === state.mailbox)?.[1] || state.mailbox;
  }

  function renderList() {
    const root = $("msgs");
    setListTitle();
    if (!state.messages.length) {
      root.className = "empty";
      root.innerHTML = "No messages in this mailbox.";
      return;
    }
    root.className = "";
    root.innerHTML = `<ul class="msgs">${state.messages
      .map((m) => {
        const unread = m.unread ? "" : " off";
        const current = state.current && state.current.id === m.id;
        return `<li><button class="msg" type="button" data-id="${esc(m.id)}" aria-current="${current}">
          <span class="dot${unread}" aria-hidden="true"></span>
          <span>
            <span class="subject">${esc(m.subject || "(no subject)")}</span>
            <small class="mono">${esc(m.account_id || "")} · ${esc(fromAddr(m))}</small>
          </span>
        </button></li>`;
      })
      .join("")}</ul>`;
    root.querySelectorAll(".msg").forEach((btn) =>
      btn.addEventListener("click", () => openMessage(btn.dataset.id))
    );
  }

  function fromAddr(m) {
    const row = (m.from || [])[0];
    return row ? row.address || row.name || "" : "";
  }

  function sanitizeHtml(html) {
    const doc = new DOMParser().parseFromString(String(html || ""), "text/html");
    doc.querySelectorAll("script, iframe, object, embed, form, link, meta, base").forEach((n) => n.remove());
    doc.querySelectorAll("*").forEach((el) => {
      [...el.attributes].forEach((attr) => {
        const name = attr.name.toLowerCase();
        const value = attr.value || "";
        if (name.startsWith("on") || /^(javascript|vbscript|data):/i.test(value.trim())) {
          el.removeAttribute(attr.name);
        }
      });
    });
    return doc.body ? doc.body.innerHTML : "";
  }

  function renderRead() {
    const root = $("read");
    const m = state.current;
    $("flag-btn").disabled = !m;
    $("archive-btn").disabled = !m;
    $("reply-btn").disabled = !m;
    $("unsubscribe-btn").disabled = !m || !m.list_unsubscribe;
    if (!m) {
      root.innerHTML = `<p class="empty">Handle → mailbox → message. This view is one email handle at a time.</p>`;
      return;
    }
    const html = m.body_html && String(m.body_html).trim();
    const text = m.body_text || m.snippet || "";
    const attachments = (m.attachments || [])
      .map((a) => `<li class="mono">${esc(a.filename || a.content_type || "attachment")}</li>`)
      .join("");
    const body = html
      ? `<iframe class="mail-frame" sandbox="allow-popups allow-popups-to-escape-sandbox" referrerpolicy="no-referrer" srcdoc="${esc(sanitizeHtml(html))}" title="Message body"></iframe>`
      : `<div class="body">${esc(text)}</div>`;
    root.innerHTML = `
      <h1>${esc(m.subject || "(no subject)")}</h1>
      <p class="meta mono">${esc(m.account_id)} · ${esc(m.mailbox)} · ${esc(fromAddr(m))}${m.date ? " · " + esc(m.date) : ""}</p>
      ${body}
      ${attachments ? `<ul class="attach-list">${attachments}</ul>` : ""}
    `;
  }

  function bindPanes() {
    const app = $("app");
    if (!app) return;
    const keys = ["boxes", "list", "read"];
    const stored = JSON.parse(localStorage.getItem("mailkit.panes") || "null") || {};
    keys.forEach((key) => {
      if (stored[key]) app.style.setProperty(`--col-${key}`, stored[key]);
    });
    const save = () => {
      const panes = app.querySelectorAll(".boxes, .list, .read");
      const next = {};
      keys.forEach((key, i) => {
        if (panes[i]) next[key] = `${Math.round(panes[i].getBoundingClientRect().width)}px`;
      });
      localStorage.setItem("mailkit.panes", JSON.stringify(next));
    };
    app.querySelectorAll(".gutter").forEach((gutter) => {
      gutter.addEventListener("pointerdown", (ev) => {
        ev.preventDefault();
        const split = Number(gutter.dataset.split);
        const leftKey = keys[split];
        const pane = gutter.previousElementSibling;
        const startX = ev.clientX;
        const startW = pane.getBoundingClientRect().width;
        const onMove = (moveEv) => {
          const w = Math.max(140, startW + (moveEv.clientX - startX));
          app.style.setProperty(`--col-${leftKey}`, `${w}px`);
          gutter.classList.add("is-dragging");
        };
        const onUp = () => {
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          gutter.classList.remove("is-dragging");
          save();
        };
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
      });
    });
  }

  function where() {
    const acc = state.accounts.find((a) => a.id === state.account);
    const label = acc ? acc.address || acc.id : "none";
    $("where").innerHTML = `Handle <b>${esc(label)}</b> · Mailbox <b>${esc(state.mailbox)}</b>`;
  }

  async function selectAccount(id) {
    const switching = state.account !== id;
    state.account = id;
    if (switching) {
      state.mailbox = "inbox";
      state.current = null;
      state.messages = [];
    }
    renderAccounts();
    renderBoxes();
    setListTitle();
    where();
    await loadMessages();
    renderRead();
  }

  async function selectMailbox(id) {
    state.mailbox = id;
    state.current = null;
    renderBoxes();
    where();
    await loadMessages();
    renderRead();
  }

  async function loadMessages() {
    if (!state.account) return;
    $("msgs").className = "empty";
    $("msgs").textContent = "Loading…";
    const q = new URLSearchParams({
      account: state.account,
      mailbox: state.mailbox,
      limit: "40",
    });
    if (state.unread) q.set("unread", "true");
    if (state.flagged) q.set("flagged", "true");
    try {
      state.messages = (await api("GET", "/v1/messages?" + q.toString())) || [];
    } catch (err) {
      $("msgs").className = "error";
      $("msgs").textContent = friendlyError(err.message);
      return;
    }
    renderList();
  }

  async function openMessage(id) {
    try {
      state.current = await api("GET", `/v1/messages/${encodeURIComponent(id)}?account=${encodeURIComponent(state.account)}&mailbox=${encodeURIComponent(state.mailbox)}`);
    } catch (err) {
      toast(err.message);
      return;
    }
    renderList();
    renderRead();
  }

  function esc(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/"/g, "&quot;");
  }

  async function openSystemBrowser(url) {
    if (!url) return;
    try {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.openUrl) {
        await window.pywebview.api.openUrl(url);
        return;
      }
    } catch {
      /* fall through */
    }
    window.open(url, "_blank", "noopener");
  }

  async function waitForEngine(tries = 48) {
    for (let i = 0; i < tries; i++) {
      try {
        if (window.pywebview && window.pywebview.api && window.pywebview.api.ensureEngine && i === 0) {
          await window.pywebview.api.ensureEngine();
        }
      } catch {
        /* engine spawn is best-effort */
      }
      try {
        await api("GET", "/v1/health");
        return true;
      } catch {
        $("engine").textContent = "Engine: starting…";
        await sleep(250);
      }
    }
    $("engine").textContent = "Engine: not running";
    return false;
  }

  function wantsOAuth() {
    if (state.forcePassword) return false;
    const hint = state.discovery && state.discovery.auth_hint;
    const urls = state.discovery && state.discovery.oauth;
    return hint === "oauth2" || hint === "xoauth2" || Boolean(urls && urls.auth_url);
  }

  function oauthProviderLabel() {
    const id = (state.discovery && state.discovery.provider_id) || "";
    return { gmail: "Google", graph: "Microsoft", yahoo: "Yahoo" }[id] || id || "this provider";
  }

  function updateAccountFields() {
    const oauth = wantsOAuth();
    const needClient = oauth && state.discovery && !state.discovery.oauth_client_configured && !$("acc-client-id").value;
    $("acc-oauth-fields").hidden = !oauth || (state.discovery && state.discovery.oauth_client_configured);
    if (oauth && needClient) $("acc-oauth-fields").hidden = false;
    $("acc-password-fields").hidden = oauth;
    $("acc-use-password").hidden = !oauth;
    const provider = (state.discovery && state.discovery.provider_id) || "";
    if (!state.discovery) {
      $("acc-hint").textContent = "";
      return;
    }
    const note = (state.discovery.notes && state.discovery.notes[0]) || "";
    if (note && !state.discovery.imap?.host && !(state.discovery.imap && state.discovery.imap.host)) {
      $("acc-hint").textContent = note;
      return;
    }
    if (oauth) {
      $("acc-hint").textContent = `Detected ${oauthProviderLabel()}. Continue opens the ${oauthProviderLabel()} sign-in page. The OAuth client ID is stored on this Mac for the next account.`;
    } else if ((state.discovery.auth_hint || "") === "app_password") {
      $("acc-hint").textContent = `Detected ${provider || "IMAP"}. This provider uses an app password.`;
    } else {
      $("acc-hint").textContent = note || `Detected ${provider || "IMAP"}.`;
    }
  }

  async function discoverAddress() {
    const address = $("acc-address").value.trim();
    if (!address || !address.includes("@")) {
      state.discovery = null;
      updateAccountFields();
      return;
    }
    try {
      state.discovery = await api("GET", "/v1/discover?address=" + encodeURIComponent(address));
    } catch (err) {
      state.discovery = null;
      $("acc-hint").textContent = err.message;
      return;
    }
    updateAccountFields();
  }

  function setEditChrome(editing) {
    $("account-title").textContent = editing ? "Account settings" : "Add account";
    $("acc-lead").textContent = editing
      ? "Hosts, password, and whether this account is watched. Credentials stay on this Mac."
      : "Mailkit talks to Gmail, Microsoft 365, Yahoo, and IMAP on this machine. Sign-in opens in your browser.";
    $("acc-submit").textContent = editing ? "Save" : "Continue";
    $("acc-edit-fields").hidden = !editing;
    $("acc-remove-wrap").hidden = !editing;
    $("acc-password-hint").hidden = !editing;
    $("acc-address").readOnly = editing;
    $("acc-reconnect").hidden = true;
    $("acc-remove-confirm").hidden = true;
  }

  function openAddAccount() {
    state.editingId = null;
    state.forcePassword = false;
    state.discovery = null;
    $("account-form").reset();
    $("acc-status").textContent = "";
    $("acc-submit").disabled = false;
    $("acc-enabled").checked = true;
    setEditChrome(false);
    updateAccountFields();
    $("account-modal").classList.add("open");
    $("acc-address").focus();
  }

  function closeAddAccount() {
    state.editingId = null;
    $("account-modal").classList.remove("open");
  }

  function openEditAccount(id) {
    const acc = state.accounts.find((a) => a.id === id);
    if (!acc) return;
    state.editingId = id;
    state.forcePassword = acc.auth === "password";
    state.discovery = null;
    $("account-form").reset();
    $("acc-status").textContent = "";
    $("acc-submit").disabled = false;
    setEditChrome(true);
    $("acc-address").value = acc.address || "";
    $("acc-name").value = acc.name || acc.address || "";
    $("acc-enabled").checked = acc.enabled !== false;
    $("acc-imap-host").value = (acc.imap && acc.imap.host) || "";
    $("acc-imap-port").value = (acc.imap && acc.imap.port) || "";
    $("acc-smtp-host").value = (acc.smtp && acc.smtp.host) || "";
    $("acc-smtp-port").value = (acc.smtp && acc.smtp.port) || "";
    $("acc-username").value = acc.username || acc.address || "";
    $("acc-password-fields").hidden = false;
    $("acc-oauth-fields").hidden = true;
    const oauth = acc.auth === "oauth2" || acc.auth === "xoauth2";
    $("acc-use-password").hidden = true;
    $("acc-reconnect").hidden = !oauth;
    if (acc.oauth_status && acc.oauth_status !== "ready" && acc.oauth_status !== "password") {
      $("acc-status").textContent = `Sign-in: ${acc.oauth_status}`;
    }
    $("account-modal").classList.add("open");
    $("acc-name").focus();
  }

  async function saveEditedAccount(id) {
    const body = {
      name: $("acc-name").value.trim(),
      enabled: $("acc-enabled").checked,
      imap: {},
      smtp: {},
    };
    if ($("acc-imap-host").value.trim()) body.imap.host = $("acc-imap-host").value.trim();
    if ($("acc-imap-port").value) body.imap.port = Number($("acc-imap-port").value);
    if ($("acc-smtp-host").value.trim()) body.smtp.host = $("acc-smtp-host").value.trim();
    if ($("acc-smtp-port").value) body.smtp.port = Number($("acc-smtp-port").value);
    if ($("acc-username").value.trim()) body.username = $("acc-username").value.trim();
    if ($("acc-password").value) body.password = $("acc-password").value;
    const updated = await api("PATCH", `/v1/accounts/${encodeURIComponent(id)}`, body);
    toast(`Saved ${updated.address || updated.id}`);
    closeAddAccount();
    state.accounts = (await api("GET", "/v1/accounts")) || [];
    renderAccounts();
    if (state.account === id) await selectAccount(id);
  }

  async function removeAccount(id) {
    await api("DELETE", `/v1/accounts/${encodeURIComponent(id)}`);
    toast("Account removed.");
    closeAddAccount();
    state.accounts = (await api("GET", "/v1/accounts")) || [];
    if (state.account === id) {
      state.account = null;
      state.messages = [];
      state.current = null;
    }
    renderAccounts();
    renderList();
    renderRead();
    where();
    if (!state.account && state.accounts[0]) await selectAccount(state.accounts[0].id);
  }

  async function pollOAuth(accountId) {
    const deadline = Date.now() + 5 * 60 * 1000;
    while (Date.now() < deadline) {
      const status = await api("GET", `/v1/accounts/${encodeURIComponent(accountId)}/oauth`);
      if (status.status === "ready") return status;
      if (status.status === "error") throw new Error(status.error || "OAuth failed");
      $("acc-status").textContent = "Waiting for browser sign-in…";
      await sleep(700);
    }
    throw new Error("OAuth timed out waiting for the browser");
  }

  async function connect() {
    if (state.connecting) return;
    state.connecting = true;
    renderBoxes();
    bindPanes();
    try {
      const up = await waitForEngine();
      if (!up) return;
      $("engine").textContent = "Engine: live";
      if (!state.token) {
        $("engine").textContent = "Engine: live · no token";
        return;
      }
      try {
        state.accounts = (await api("GET", "/v1/accounts")) || [];
      } catch (err) {
        toast(err.message);
        return;
      }
      renderAccounts();
      if (!state.accounts.length) openAddAccount();
      else if (state.accounts[0] && !state.account) await selectAccount(state.accounts[0].id);
    } finally {
      state.connecting = false;
    }
  }

  $("compose-btn").addEventListener("click", () => {
    if (state.composing) return;
    state.composeReply = null;
    $("compose-form").reset();
    $("compose-save-draft").hidden = true;
    $("compose-title").textContent = "New message";
    $("compose").classList.add("open");
  });
  $("compose-cancel").addEventListener("click", () => $("compose").classList.remove("open"));
  $("compose-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (state.composing) return;
    const reply = state.composeReply;
    const account = reply ? reply.account_id : state.account;
    const draft = ev.submitter && ev.submitter.id === "compose-save-draft";
    if (!account || (draft && !reply)) {
      toast("Select an account first.");
      return;
    }
    state.composing = true;
    $("compose-send").disabled = $("compose-save-draft").disabled = true;
    try {
      const payload = {
        account,
        to: [$("to").value],
        subject: $("subject").value,
        body: $("body").value,
      };
      if (reply) Object.assign(payload, { id: reply.id, draft: Boolean(draft) });
      const result = await api("POST", reply ? "/v1/reply" : "/v1/send", payload);
      $("compose").classList.remove("open");
      toast(draft ? `Draft saved in ${account} / ${result.mailbox}. Not sent.` : "Sent.");
    } catch (err) {
      toast(err.message);
    } finally {
      state.composing = false;
      $("compose-send").disabled = $("compose-save-draft").disabled = false;
    }
  });
  $("doctor-btn").addEventListener("click", async () => {
    try {
      const report = await api("POST", "/v1/doctor/repair");
      toast(report.ok ? "Doctor: clear" : `${report.failed} issue(s) remain`);
    } catch (err) {
      toast(err.message);
    }
  });
  $("flag-btn").addEventListener("click", async () => {
    if (!state.current) return;
    try {
      await api("POST", `/v1/messages/${state.current.id}/flag`, {});
      toast("Starred.");
    } catch (err) {
      toast(err.message);
    }
  });
  $("archive-btn").addEventListener("click", async () => {
    if (!state.current) return;
    try {
      await api("POST", `/v1/messages/${state.current.id}/move`, { mailbox: "Archive" });
      toast("Moved to Archive.");
      await loadMessages();
    } catch (err) {
      toast(err.message);
    }
  });
  $("reply-btn").addEventListener("click", () => {
    if (!state.current || state.composing) return;
    state.composeReply = { id: state.current.id, account_id: state.current.account_id };
    $("compose-form").reset();
    $("compose-save-draft").hidden = false;
    $("compose-title").textContent = `Reply · ${state.current.account_id}`;
    $("compose").classList.add("open");
    $("subject").value = /^re:/i.test(state.current.subject || "")
      ? state.current.subject
      : `Re: ${state.current.subject || ""}`;
    $("to").value = (state.current.reply_to && state.current.reply_to.length
      ? state.current.reply_to : state.current.from || []).map(a => a.address).filter(Boolean).join(", ");
  });
  $("unsubscribe-btn").addEventListener("click", async () => {
    if (!state.current || state.unsubscribing) return;
    const message = { id: state.current.id, account: state.current.account_id };
    state.unsubscribing = true;
    $("unsubscribe-btn").disabled = true;
    try {
      const plan = await api("POST", "/v1/unsubscribe", message);
      if (!["https_one_click", "mailto"].includes(plan.method)) {
        toast(plan.reason || "No supported one-click unsubscribe. Review the sender's preferences manually.");
        return;
      }
      const action = plan.method === "mailto" ? "Save an unsubscribe email draft" : "Request unsubscribe";
      const target = plan.method === "mailto" ? plan.to.join(", ") : new URL(plan.target).hostname;
      if (!window.confirm(`${action}?\nAccount: ${message.account}\nTarget: ${target}\n${(plan.warnings || ["Sender-provided target; not independently authenticated."]).join(" ")}`)) return;
      const result = await api("POST", "/v1/unsubscribe", { ...message, confirmation_token: plan.confirmation_token });
      toast(result.status === "draft_saved" ? `Unsubscribe draft saved in ${message.account} / ${result.mailbox}. You send it.`
        : "Unsubscribe request accepted. Removal is not independently confirmed.");
    } catch (err) {
      toast(err.message);
    } finally {
      state.unsubscribing = false;
      $("unsubscribe-btn").disabled = !state.current || !state.current.list_unsubscribe;
    }
  });
  document.querySelectorAll("[data-filter]").forEach((chip) => {
    chip.addEventListener("click", async () => {
      const key = chip.dataset.filter;
      state[key] = !state[key];
      chip.setAttribute("aria-pressed", String(state[key]));
      await loadMessages();
    });
  });

  $("accounts").addEventListener("keydown", (ev) => {
    if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
    const tabs = [...$("accounts").querySelectorAll(".handle")];
    if (!tabs.length) return;
    const i = Math.max(0, tabs.findIndex((t) => t.dataset.id === state.account));
    const next = ev.key === "ArrowRight" ? (i + 1) % tabs.length : (i - 1 + tabs.length) % tabs.length;
    ev.preventDefault();
    selectAccount(tabs[next].dataset.id);
    tabs[next].focus();
  });
  $("add-account-btn").addEventListener("click", openAddAccount);
  $("edit-handle-btn").addEventListener("click", () => {
    if (state.account) openEditAccount(state.account);
  });
  $("acc-cancel").addEventListener("click", closeAddAccount);
  $("acc-address").addEventListener("change", () => {
    if (!state.editingId) discoverAddress();
  });
  $("acc-address").addEventListener("blur", () => {
    if (!state.editingId) discoverAddress();
  });
  let discoverTimer = 0;
  $("acc-address").addEventListener("input", () => {
    if (state.editingId) return;
    window.clearTimeout(discoverTimer);
    discoverTimer = window.setTimeout(() => discoverAddress(), 400);
  });
  $("acc-use-password").addEventListener("click", () => {
    state.forcePassword = true;
    $("acc-password-fields").hidden = false;
    $("acc-password").focus();
  });
  $("acc-reconnect").addEventListener("click", async () => {
    if (!state.editingId) return;
    $("acc-status").textContent = "Opening sign-in…";
    try {
      const result = await api("POST", `/v1/accounts/${encodeURIComponent(state.editingId)}/oauth`, {
        open_browser: true,
      });
      const url = result.oauth_flow && result.oauth_flow.authorize_url;
      if (url) await openSystemBrowser(url);
      await pollOAuth(state.editingId);
      toast("Reconnected.");
      state.accounts = (await api("GET", "/v1/accounts")) || [];
      renderAccounts();
    } catch (err) {
      $("acc-status").textContent = err.message;
    }
  });
  $("acc-remove").addEventListener("click", () => {
    $("acc-remove-confirm").hidden = false;
  });
  $("acc-remove-no").addEventListener("click", () => {
    $("acc-remove-confirm").hidden = true;
  });
  $("acc-remove-yes").addEventListener("click", async () => {
    if (!state.editingId) return;
    $("acc-submit").disabled = true;
    try {
      await removeAccount(state.editingId);
    } catch (err) {
      $("acc-status").textContent = err.message;
      toast(err.message);
      $("acc-submit").disabled = false;
    }
  });
  $("account-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (state.editingId) {
      $("acc-submit").disabled = true;
      $("acc-status").textContent = "Saving…";
      try {
        await saveEditedAccount(state.editingId);
      } catch (err) {
        $("acc-status").textContent = err.message;
        toast(err.message);
      } finally {
        $("acc-submit").disabled = false;
      }
      return;
    }
    const address = $("acc-address").value.trim();
    if (!address) return;
    if (!state.discovery) await discoverAddress();
    $("acc-submit").disabled = true;
    $("acc-status").textContent = wantsOAuth() ? "Opening sign-in…" : "Saving…";
    const body = {
      address,
      discover: true,
      open_browser: true,
    };
    if (wantsOAuth()) {
      body.auth = "oauth2";
      if ($("acc-client-id").value.trim()) body.client_id = $("acc-client-id").value.trim();
    } else {
      body.auth = (state.discovery && state.discovery.auth_hint) || "password";
      if ($("acc-password").value) body.password = $("acc-password").value;
    }
    try {
      const created = await api("POST", "/v1/accounts", body);
      const url = created.oauth_flow && created.oauth_flow.authorize_url;
      if (url) {
        await openSystemBrowser(url);
        $("acc-status").textContent = "Browser opened. Sign in, then return here.";
        await pollOAuth(created.id);
      }
      toast(`Added ${created.address || created.id}`);
      closeAddAccount();
      state.accounts = (await api("GET", "/v1/accounts")) || [];
      renderAccounts();
      await selectAccount(created.id);
    } catch (err) {
      if (err.details && err.details.need === "client_id") {
        $("acc-oauth-fields").hidden = false;
        $("acc-status").textContent = "Paste a Desktop OAuth client ID once. It stays on this Mac.";
        $("acc-client-id").focus();
      } else {
        $("acc-status").textContent = err.message;
        toast(err.message);
      }
    } finally {
      $("acc-submit").disabled = false;
    }
  });

  window.mailkitDesktop = {
    setToken(token, base) {
      state.token = token || "";
      if (base) state.base = base;
      try {
        if (state.token) localStorage.setItem("mailkit.token", state.token);
      } catch {
        /* private mode */
      }
      connect();
    },
  };

  (function bootFromLocation() {
    if (location.protocol === "http:" || location.protocol === "https:") {
      state.base = location.origin;
    }
    const params = new URLSearchParams(location.search);
    let token = params.get("token") || "";
    if (!token) {
      try {
        token = localStorage.getItem("mailkit.token") || "";
      } catch {
        token = "";
      }
    }
    if (token) {
      state.token = token;
      try {
        localStorage.setItem("mailkit.token", token);
      } catch {
        /* private mode */
      }
      if (params.has("token")) {
        params.delete("token");
        const q = params.toString();
        history.replaceState({}, "", location.pathname + (q ? `?${q}` : "") + location.hash);
      }
    }
  })();

  connect();
})();
