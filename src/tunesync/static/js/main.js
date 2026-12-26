import { queueLinks } from "./actions.js";
import { h, replace } from "./dom.js";
import { activeJobCount, connect, loadSync, state, subscribe } from "./state.js";
import libraryView from "./views/library.js";
import queueView from "./views/queue.js";
import searchView from "./views/search.js";
import settingsView from "./views/settings.js";
import syncView from "./views/sync.js";

// Each view is (root, params) => { update?(topics), setParams?(params), destroy?() }.
const VIEWS = { search: searchView, queue: queueView, library: libraryView, sync: syncView, settings: settingsView };
const LINK = /^(https?:\/\/|isrc:)/i;

let current = null;
let currentName = null;

function parseHash() {
  const [name, query = ""] = location.hash.slice(1).split("?");
  return { name: VIEWS[name] ? name : "search", params: new URLSearchParams(query) };
}

function route() {
  const { name, params } = parseHash();
  if (current && currentName === name && current.setParams) {
    current.setParams(params);
  } else {
    current?.destroy?.();
    const root = document.getElementById("view");
    root.replaceChildren();
    document.querySelector(".main").scrollTop = 0;
    currentName = name;
    current = VIEWS[name](root, params) || {};
  }
  for (const link of document.querySelectorAll(".nav a")) {
    link.classList.toggle("active", link.dataset.view === name);
  }
  if (name === "search") {
    const input = document.getElementById("omnibox-input");
    const term = params.get("q") || "";
    if (document.activeElement !== input) input.value = term;
  }
}

function setupOmnibox() {
  const form = document.getElementById("omnibox");
  const input = document.getElementById("omnibox-input");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text) return;
    // Pasting several lines into a text input joins them with spaces.
    const links = text.split(/\s+/).filter((token) => LINK.test(token));
    if (links.length) {
      if (await queueLinks(links)) input.value = "";
    } else {
      location.hash = `search?q=${encodeURIComponent(text)}`;
    }
  });
  document.addEventListener("keydown", (event) => {
    const typing = event.target.closest("input, textarea, select, [contenteditable]");
    if (event.key === "/" && !typing && !event.metaKey && !event.ctrlKey) {
      event.preventDefault();
      input.focus();
      input.select();
    }
  });
}

function renderChrome(topics) {
  if (topics.has("jobs") || topics.has("items")) {
    const badge = document.getElementById("queue-badge");
    const count = activeJobCount();
    badge.hidden = count === 0;
    badge.textContent = count;
  }
  if (topics.has("sync")) {
    // Matches waiting for a decision: the review queue, not the download backlog.
    const badge = document.getElementById("sync-badge");
    const count = state.sync?.counts?.review || 0;
    badge.hidden = count === 0;
    badge.textContent = count;
  }
  if (topics.has("session") || topics.has("online")) {
    const s = state.session || {};
    let dot = "idle";
    let text = "尚未連線";
    let detail = "首次下載或搜尋時自動連線";
    if (!state.online) {
      dot = "error";
      text = "伺服器已停止";
      detail = "重新啟動 tunesync 後自動恢復";
    } else if (s.connected) {
      dot = "ok";
      text = `已連線 · ${(s.storefront || "").toUpperCase()}`;
      detail = s.active_subscription ? "Apple Music 訂閱有效" : "訂閱狀態未確認";
    } else if (s.error) {
      dot = "error";
      text = "連線失敗";
      detail = s.error;
    }
    replace(
      document.getElementById("session"),
      h("a.session-link", { href: "#settings", title: detail },
        h(`span.dot.dot-${dot}`),
        h("span.session-text", null, h("strong", null, text), h("small", null, detail)),
      ),
    );
  }
}

setupOmnibox();
subscribe((topics) => {
  renderChrome(topics);
  current?.update?.(topics);
});
window.addEventListener("hashchange", route);
connect();
route();
renderChrome(new Set(["jobs", "session"]));
loadSync();
