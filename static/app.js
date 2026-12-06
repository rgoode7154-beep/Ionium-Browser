const loginView = document.getElementById("loginView");
const browserApp = document.getElementById("browserApp");
const loginForm = document.getElementById("loginForm");
const loginError = document.getElementById("loginError");
const toast = document.getElementById("toast");
const tabBar = document.getElementById("tabBar");
const addressBar = document.getElementById("addressBar");
const statusLabel = document.getElementById("connectionStatus");
const browserFrame = document.getElementById("browserFrame");
const sidePanel = document.getElementById("sidePanel");
const panelTitle = document.getElementById("panelTitle");
let selectedTarget = null;
let toastTimer;
let conversation = [];
let lastPrompt = "";

function showToast(message) {
  toast.textContent = message;
  toast.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("visible"), 3500);
}

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body && !(options.body instanceof FormData)) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch(path, {
    credentials: "same-origin",
    ...options,
    headers,
  });
  if (response.status === 401) {
    window.location.reload();
    throw new Error("Your browser session is locked. Sign in again.");
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(result.error || `Request failed (${response.status}).`);
  }
  return result;
}

function setAuthenticated(authenticated) {
  loginView.hidden = authenticated;
  browserApp.hidden = !authenticated;
  document.body.dataset.authenticated = String(authenticated);
}

function addListItem(parent, title, detail, action) {
  const item = document.createElement("li");
  if (action) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = title;
    button.addEventListener("click", action);
    item.append(button);
  } else {
    const titleText = document.createElement("strong");
    titleText.textContent = title;
    item.append(titleText);
  }
  if (detail) {
    const meta = document.createElement("span");
    meta.className = "meta";
    meta.textContent = detail;
    item.append(meta);
  }
  parent.append(item);
}

function renderTabs(tabs, selected) {
  selectedTarget = selected || (tabs[0] && tabs[0].id) || null;
  tabBar.replaceChildren();
  for (const target of tabs) {
    const tab = document.createElement("div");
    tab.className = `tab${target.id === selectedTarget ? " selected" : ""}`;
    const title = document.createElement("span");
    title.className = "tab-title";
    title.textContent = target.title || target.url || "New tab";
    tab.append(title);
    tab.addEventListener("click", () => selectTab(target.id));

    const close = document.createElement("button");
    close.type = "button";
    close.className = "tab-close";
    close.disabled = tabs.length < 2;
    close.setAttribute("aria-label", `Close ${target.title || "tab"}`);
    close.textContent = "×";
    close.addEventListener("click", event => {
      event.stopPropagation();
      closeTab(target.id);
    });
    tab.append(close);
    tabBar.append(tab);
  }
  const selectedTab = tabs.find(target => target.id === selectedTarget);
  if (selectedTab && /^https?:/.test(selectedTab.url || "")) {
    addressBar.value = selectedTab.url;
  } else if (selectedTab) {
    addressBar.value = "";
  }
}

async function refreshTabs() {
  const result = await api("/api/tabs");
  renderTabs(result.tabs, result.selected);
  statusLabel.textContent = "Chromium connected";
  statusLabel.classList.add("online");
  statusLabel.classList.remove("offline");
}

async function selectTab(targetId) {
  try {
    await api("/api/tabs/select", {
      method: "POST",
      body: JSON.stringify({ targetId }),
    });
    selectedTarget = targetId;
    await refreshTabs();
  } catch (error) {
    showToast(error.message);
  }
}

async function closeTab(targetId) {
  try {
    await api(`/api/tabs/${encodeURIComponent(targetId)}`, { method: "DELETE" });
    await refreshTabs();
  } catch (error) {
    showToast(error.message);
  }
}

async function navigate(url) {
  if (!selectedTarget) {
    await newTab();
  }
  await api("/api/navigate", {
    method: "POST",
    body: JSON.stringify({ url, targetId: selectedTarget }),
  });
  await refreshTabs();
}

async function newTab() {
  const result = await api("/api/tabs", {
    method: "POST",
    body: JSON.stringify({}),
  });
  selectedTarget = result.targetId;
  await refreshTabs();
}

function openPanel(name, title) {
  for (const panel of document.querySelectorAll(".panel-content")) {
    panel.hidden = panel.id !== `${name}Panel`;
  }
  panelTitle.textContent = title;
  sidePanel.hidden = false;
}

async function showHistory() {
  openPanel("history", "Browsing history");
  const list = document.getElementById("historyList");
  list.replaceChildren();
  const result = await api("/api/history");
  if (!result.history.length) {
    addListItem(list, "No browsing history yet.");
    return;
  }
  for (const entry of result.history) {
    addListItem(list, entry.title || entry.url, `${entry.visited_at} · ${entry.url}`, () => {
      addressBar.value = entry.url;
      navigate(entry.url).catch(error => showToast(error.message));
    });
  }
}

async function showDownloads() {
  openPanel("downloads", "Downloads");
  const list = document.getElementById("downloadsList");
  list.replaceChildren();
  const result = await api("/api/downloads");
  if (!result.downloads.length) {
    addListItem(list, "No downloads yet.");
    return;
  }
  for (const file of result.downloads) {
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = `/api/downloads/${encodeURIComponent(file.name)}`;
    link.textContent = file.name;
    item.append(link);
    const details = document.createElement("span");
    details.className = "meta";
    details.textContent = `${formatBytes(file.size)} · ${file.modified}`;
    item.append(details);
    if (/\.(exe|scr|vbs|bat|cmd|pif|jar|ps1)$/i.test(file.name)) {
      link.addEventListener("click", event => {
        if (!window.confirm(`"${file.name}" can run code. Download it anyway?`)) {
          event.preventDefault();
        }
      });
    }
    list.append(item);
  }
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} bytes`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}

function addChatMessage(role, text) {
  const message = document.createElement("div");
  message.className = `chat-message ${role}`;
  if (role !== "assistant") {
    message.textContent = text;
  } else {
    const codeBlocks = /```([^\n]*)\n([\s\S]*?)```/g;
    let offset = 0;
    let match;
    while ((match = codeBlocks.exec(text)) !== null) {
      if (match.index > offset) {
        message.append(document.createTextNode(text.slice(offset, match.index)));
      }
      const block = document.createElement("div");
      block.className = "code-block";
      const header = document.createElement("div");
      header.className = "code-block-header";
      const language = document.createElement("span");
      language.textContent = match[1] || "Code";
      const codeText = match[2];
      const copyButton = document.createElement("button");
      copyButton.type = "button";
      copyButton.textContent = "Copy";
      copyButton.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(codeText);
          showToast("Code copied.");
        } catch {
          showToast("Clipboard access is unavailable.");
        }
      });
      header.append(language, copyButton);
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      code.textContent = codeText;
      pre.append(code);
      block.append(header, pre);
      message.append(block);
      offset = codeBlocks.lastIndex;
    }
    if (offset < text.length) {
      message.append(document.createTextNode(text.slice(offset)));
    }
    if (!text) message.textContent = "";
  }
  document.getElementById("chatHistory").append(message);
  message.scrollIntoView({ block: "end" });
}

async function initialize() {
  try {
    const config = await api("/api/config");
    browserFrame.src = config.browserUrl;
    await api("/api/status");
    await refreshTabs();
  } catch (error) {
    statusLabel.textContent = "Chromium offline";
    statusLabel.classList.add("offline");
    statusLabel.classList.remove("online");
    showToast(error.message);
  }
}

loginForm?.addEventListener("submit", async event => {
  event.preventDefault();
  loginError.textContent = "";
  const body = new URLSearchParams(new FormData(loginForm));
  try {
    const response = await fetch("/login", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body,
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(result.login_error || "The access token is incorrect.");
    }
    setAuthenticated(true);
    await initialize();
  } catch (error) {
    loginError.textContent = error.message;
  }
});

document.getElementById("addressForm").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    await navigate(addressBar.value);
  } catch (error) {
    showToast(error.message);
  }
});

document.querySelectorAll("[data-action]").forEach(button => {
  button.addEventListener("click", async () => {
    try {
      await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action: button.dataset.action, targetId: selectedTarget }),
      });
      setTimeout(() => refreshTabs().catch(error => showToast(error.message)), 350);
    } catch (error) {
      showToast(error.message);
    }
  });
});

document.getElementById("newTabButton").addEventListener("click", () => {
  newTab().catch(error => showToast(error.message));
});

document.querySelectorAll("[data-feature]").forEach(button => {
  button.addEventListener("click", async () => {
    try {
      const result = await api("/api/feature", {
        method: "POST",
        body: JSON.stringify({
          feature: button.dataset.feature,
          targetId: selectedTarget,
        }),
      });
      button.classList.toggle("active", result.message.endsWith("on"));
      showToast(result.message);
    } catch (error) {
      showToast(error.message);
    }
  });
});

document.querySelectorAll("[data-panel]").forEach(button => {
  button.addEventListener("click", async () => {
    try {
      const panel = button.dataset.panel;
      const title = button.textContent.replace(/^\S+\s*/, "");
      if (panel === "history") await showHistory();
      else if (panel === "downloads") await showDownloads();
      else openPanel(panel, title);
    } catch (error) {
      showToast(error.message);
    }
  });
});

document.querySelectorAll("[data-search-engine]").forEach(button => {
  button.addEventListener("click", () => {
    const query = lastPrompt || document.getElementById("chatInput").value.trim();
    if (!query) {
      showToast("Ask Doge AI or enter a search phrase first.");
      return;
    }
    const base = button.dataset.searchEngine === "google"
      ? "https://www.google.com/search?q="
      : "https://duckduckgo.com/?q=";
    navigate(base + encodeURIComponent(query)).catch(error => showToast(error.message));
  });
});

document.getElementById("closePanelButton").addEventListener("click", () => {
  sidePanel.hidden = true;
});

document.getElementById("logoutButton").addEventListener("click", async () => {
  try {
    await api("/logout", { method: "POST", body: JSON.stringify({}) });
    window.location.reload();
  } catch (error) {
    showToast(error.message);
  }
});

document.getElementById("passwordImportForm").addEventListener("submit", async event => {
  event.preventDefault();
  const file = document.getElementById("passwordCsv").files[0];
  const passphrase = document.getElementById("vaultPassphrase").value;
  const form = new FormData();
  form.set("file", file);
  form.set("passphrase", passphrase);
  try {
    const result = await api("/api/passwords/import", { method: "POST", body: form });
    showToast(`Encrypted and imported ${result.imported} password(s).`);
    document.getElementById("passwordCsv").value = "";
  } catch (error) {
    showToast(error.message);
  }
});

document.getElementById("viewVaultButton").addEventListener("click", async () => {
  const passphrase = document.getElementById("vaultPassphrase").value;
  const list = document.getElementById("passwordList");
  list.replaceChildren();
  try {
    const result = await api("/api/passwords", {
      method: "POST",
      body: JSON.stringify({ passphrase }),
    });
    if (!result.passwords.length) {
      addListItem(list, "The vault is empty.");
      return;
    }
    for (const entry of result.passwords) {
      addListItem(
        list,
        `${entry.username || "(no username)"} · ${entry.url}`,
        `Password: ${entry.password}`,
      );
    }
  } catch (error) {
    showToast(error.message);
  }
});

document.getElementById("chatForm").addEventListener("submit", async event => {
  event.preventDefault();
  const input = document.getElementById("chatInput");
  const message = input.value.trim();
  if (!message) return;
  lastPrompt = message;
  input.value = "";
  addChatMessage("user", message);
  try {
    const result = await api("/api/ai", {
      method: "POST",
      body: JSON.stringify({
        message,
        messages: conversation,
        persona: document.getElementById("personaInput").value,
      }),
    });
    conversation.push({ role: "user", content: message });
    conversation.push({ role: "assistant", content: result.response });
    addChatMessage("assistant", result.response);
  } catch (error) {
    addChatMessage("assistant", error.message);
  }
});

window.addEventListener("keydown", event => {
  if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
  const target = event.target;
  if (target instanceof HTMLElement && (
    target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName)
  )) return;
  if (event.key.toLowerCase() === "t") {
    event.preventDefault();
    newTab().catch(error => showToast(error.message));
  } else if (event.key.toLowerCase() === "w" && selectedTarget) {
    event.preventDefault();
    closeTab(selectedTarget).catch(error => showToast(error.message));
  }
});

if (document.body.dataset.authenticated === "true") {
  setAuthenticated(true);
  initialize();
}

setInterval(() => {
  if (document.body.dataset.authenticated === "true" && !browserApp.hidden) {
    refreshTabs().catch(error => {
      statusLabel.textContent = "Chromium offline";
      statusLabel.classList.add("offline");
      statusLabel.classList.remove("online");
    });
  }
}, 5000);
