import { api } from "../api.js";
import { artwork, clock, duration, h, replace, toast, when } from "../dom.js";
import { SOURCE_ROLES, SYNC_STAGES, SYNC_TABS } from "../labels.js";
import { state } from "../state.js";

const PAGE = 200;
const DEFAULT_TAB = "to_download";
const ALWAYS_SHOWN = new Set(["review", "to_download", "downloaded", "missing", "not_on_am"]);
const CONFIDENT = new Set(["matched", "confirmed", "manual"]);
const FILE_TABS = new Set(["downloaded", "missing", "discarded"]);

export default function syncView(root, params) {
  let overview = state.sync;
  let spotify = state.spotify;
  let tab = DEFAULT_TAB;
  let source = "";
  let rows = null;
  let rowsError = null;
  let request = 0;
  let limit = PAGE;
  let adding = false; // the add-playlists panel is open
  let role = "download"; // role for playlists added from that panel
  let links = "";
  let picking = false; // the add panel lists the user's playlists
  let playlists = null; // the user's Spotify playlists: null, "loading", [...] or { error }
  let clientId = "";
  let busy = false;
  const settingsOpen = new Set(); // source ids whose settings are expanded
  // Unsaved source settings, by source id. The controls only change these;
  // nothing reaches the server (or Spotify) until the save button is pressed.
  const drafts = new Map();
  const stopping = new Set(); // source ids showing the "stop syncing" explanation
  let collapsed = localStorage.getItem("sync.sourcesCollapsed") === "1";
  const panels = new Map(); // track id -> { detail, query, results, loading }
  state.syncUpdates = [];

  const titleTools = h("div.toolbar");
  const cardHost = h("div.sync-block");
  const progressHost = h("div.sync-block");
  const sourcesHost = h("div.sync-block");
  const top = h("div.sync-top", null, cardHost, progressHost, sourcesHost);
  let sourcesKey = ""; // what the sources panel was last built from, counts aside
  // One textarea for the add panel, so typing survives live re-renders.
  const linkInput = h("textarea.input.link-input", {
    rows: 3,
    placeholder: "Spotify 播放清單連結，每行一個\nhttps://open.spotify.com/playlist/…",
    oninput: (e) => { links = e.target.value; },
    onkeydown: (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); submitLinks(); } },
  });
  const tabsHost = h("div.sync-tabs");
  const list = h("div.sync-list");
  root.append(
    h("div.view-header", null, h("h1", null, "Spotify 同步"), titleTools),
    top,
    h("section.section", null, tabsHost, list),
  );

  // ---- data --------------------------------------------------------------

  async function loadStatus() {
    try {
      [overview, spotify] = await Promise.all([api("/api/sync"), api("/api/spotify")]);
      state.sync = overview;
      state.spotify = spotify;
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
    renderTop();
    renderTabs();
  }

  async function loadRows() {
    const ticket = ++request;
    rowsError = null;
    try {
      const page = await api(`/api/sync/tracks?state=${tab}&source=${encodeURIComponent(source)}`);
      if (ticket !== request) return;
      rows = page;
    } catch (e) {
      if (ticket !== request) return;
      rowsError = e.message;
    }
    renderList();
  }

  async function loadPlaylists() {
    if (playlists === "loading" || Array.isArray(playlists)) return;
    playlists = "loading";
    renderTop();
    try {
      playlists = await api("/api/spotify/playlists");
    } catch (e) {
      playlists = { error: e.message };
    }
    renderTop();
  }

  let reloadTimer = 0;
  function reloadSoon() {
    clearTimeout(reloadTimer);
    reloadTimer = setTimeout(loadRows, 300);
  }

  async function run(fn, success) {
    try {
      const result = await fn();
      if (success) toast(typeof success === "function" ? success(result) : success);
      return result;
    } catch (e) {
      toast(e.message, { kind: "error" });
      return null;
    }
  }

  const startSync = () =>
    run(async () => { overview = await api("/api/sync/run", { method: "POST" }); renderTop(); });

  // ---- Spotify connection --------------------------------------------------

  const saveClientId = () =>
    run(async () => {
      spotify = await api("/api/spotify", { method: "PUT", body: { client_id: clientId } });
      renderTop();
    }, "已儲存 Client ID");

  const login = () =>
    run(async () => {
      const { url } = await api("/api/spotify/login", { method: "POST" });
      location.href = url;
    });

  const logout = () =>
    run(async () => {
      spotify = await api("/api/spotify/logout", { method: "POST" });
      renderTop();
    }, "已登出 Spotify");

  function copy(text) {
    navigator.clipboard?.writeText(text).then(
      () => toast("已複製"),
      () => toast("無法複製，請手動選取", { kind: "error" }),
    );
  }

  function spotifyCard() {
    if (!spotify) return null;
    if (!spotify.client_id) {
      return h("section.card-panel", null,
        h("header", null, h("h2", null, "連結 Spotify"),
          h("p", null, "Spotify 僅開放開發者 app 存取個人播放清單。首次使用須建立一個 app，僅需設定一次。")),
        h("ol.steps", null,
          h("li", null, "前往 ", h("a", { href: "https://developer.spotify.com/dashboard", target: "_blank", rel: "noopener" }, "developer.spotify.com/dashboard"),
            " 登入並選擇「Create app」。app 擁有者須為 Spotify Premium 會員。"),
          h("li", null, "名稱與說明可自訂。於「Redirect URIs」填入下列網址，「Which API/SDKs」勾選 Web API 後儲存。",
            h("div.copy-line", null,
              h("code", null, spotify.redirect_uri),
              h("button.btn.btn-ghost.btn-small", { type: "button", onclick: () => copy(spotify.redirect_uri) }, "複製"))),
          h("li", null, "開啟 app 的 Settings，將 Client ID 貼至下方（不需要 Client secret）。"),
        ),
        h("form.input-group", { onsubmit: (e) => { e.preventDefault(); saveClientId(); } },
          h("input.input", {
            type: "text", placeholder: "Client ID（32 個英數字元）", spellcheck: "false", autocomplete: "off",
            value: clientId, oninput: (e) => { clientId = e.target.value.trim(); },
          }),
          h("button.btn", { type: "submit" }, "儲存")),
      );
    }
    if (!spotify.connected) {
      return h("section.card-panel", null,
        h("header", null, h("h2", null, "連結 Spotify"),
          h("p", null, "將前往 Spotify 授權：讀取播放清單，並於啟用相關設定時加入或移除播放清單中的曲目。")),
        h("div.toolbar", null,
          h("button.btn", { type: "button", onclick: login }, "連結 Spotify"),
          h("span.muted", null, "Client ID ", h("code", null, spotify.client_id.slice(0, 8) + "…")),
          h("button.link", { type: "button", onclick: () => { spotify = { ...spotify, client_id: "" }; renderTop(); } }, "更換")),
        h("div.field-help", null, "Redirect URI 須與 Spotify app 的設定完全一致：", h("code", null, spotify.redirect_uri)),
      );
    }
    return null;
  }

  // ---- sources ---------------------------------------------------------------

  async function addLinks(refs) {
    const result = await run(() => api("/api/sync/sources", { method: "POST", body: { links: refs, role } }));
    if (!result) return null;
    for (const bad of result.rejected) toast(`無法加入：${bad.input.slice(0, 60)}（${bad.reason}）`, { kind: "error" });
    if (result.added.length) {
      const names = [...new Set(result.added.map((s) => `「${s.name}」`))].join("、");
      toast(`已加入 ${names}，開始同步`);
      if (!overview?.running) startSync();
    }
    return result;
  }

  async function submitLinks() {
    const refs = links.split(/\s+/).filter(Boolean);
    if (!refs.length) return;
    const result = await addLinks(refs);
    if (result && !result.rejected.length) {
      links = "";
      linkInput.value = "";
    }
    renderTop();
  }

  async function addSource(playlist) {
    const result = await addLinks([playlist.id]);
    if (result?.added.length) playlist.is_source = true;
    renderTop();
  }

  function draftOf(src) {
    if (!drafts.has(src.playlist_id)) {
      drafts.set(src.playlist_id, {
        role: src.role,
        file_to: src.file_to || "",
        file_to_name: src.file_to_name || "",
        remove_after_download: Boolean(src.remove_after_download),
      });
    }
    return drafts.get(src.playlist_id);
  }

  function editDraft(src, changes) {
    Object.assign(draftOf(src), changes);
    if (changes.role === "download") loadPlaylists();
    renderTop();
  }

  /** The fields the draft changes, as the PATCH body. */
  function draftChanges(src) {
    const d = draftOf(src);
    const out = {};
    if (d.role !== src.role) out.role = d.role;
    if (d.file_to !== (src.file_to || "")) Object.assign(out, { file_to: d.file_to, file_to_name: d.file_to_name });
    if (d.remove_after_download !== Boolean(src.remove_after_download))
      out.remove_after_download = d.remove_after_download;
    return out;
  }

  /** What saving will do, in words, and the save button that says so. */
  function saveSummary(src, changes) {
    const d = draftOf(src);
    const count = src.counts?.downloaded || 0;
    const target = d.file_to ? `「${d.file_to_name || "指定播放清單"}」` : "";
    const lines = [];
    let label = "儲存";
    let danger = false;
    if (changes.role === "reference") lines.push("改為核對：不再下載，僅核對盤點資料夾。");
    if (changes.role === "download") lines.push("改為下載：儲存後開始同步，比對 Apple Music。");
    const actsNow = count > 0 &&
      ((changes.file_to && d.file_to) || changes.remove_after_download === true);
    if (actsNow && d.file_to && d.remove_after_download) {
      lines.push({ warn: `將立即把「${src.name}」中 ${count} 首已入庫的曲目加入${target}，加入成功後自「${src.name}」移除。` });
      label = `儲存並移動 ${count} 首`;
      danger = true;
    } else if (actsNow && d.file_to) {
      lines.push(`將立即把「${src.name}」中 ${count} 首已入庫的曲目加入${target}，不會自「${src.name}」移除；已在其中的曲目不會重複加入。`);
      label = `儲存並加入 ${count} 首`;
    } else if (actsNow) {
      lines.push({ warn: `將立即自 Spotify 播放清單「${src.name}」移除 ${count} 首已入庫的曲目。未設定「加入播放清單」：移除的曲目不會保留於其他播放清單，本程式無法復原。` });
      label = `儲存並移除 ${count} 首`;
      danger = true;
    }
    if ("file_to" in changes || "remove_after_download" in changes) {
      const later = d.role === "reference" ? "之後入庫的曲目" : "之後下載完成的曲目";
      if (d.file_to && d.remove_after_download) lines.push(`${later}會移至${target}。`);
      else if (d.file_to) lines.push(`${later}會加入${target}。`);
      else if (d.remove_after_download) lines.push(`${later}會自「${src.name}」移除。`);
      else lines.push(`${later}不會加入或移除任何播放清單。`);
    }
    return { lines, label, danger };
  }

  async function saveDraft(src) {
    const changes = draftChanges(src);
    if (!Object.keys(changes).length) return;
    const saved = await run(
      () => api(`/api/sync/sources/${src.playlist_id}`, { method: "PATCH", body: changes }),
      `已儲存「${src.name}」的設定`);
    if (saved) {
      Object.assign(src, saved); // until the next overview arrives
      drafts.delete(src.playlist_id);
      if (changes.role === "download" && !overview?.running) startSync();
    }
    renderTop();
  }

  function discardDraft(src) {
    drafts.delete(src.playlist_id);
    renderTop();
  }

  const removeSource = (src) =>
    run(async () => {
      await api(`/api/sync/sources/${src.playlist_id}`, { method: "DELETE" });
      settingsOpen.delete(src.playlist_id);
      stopping.delete(src.playlist_id);
      drafts.delete(src.playlist_id);
      if (source === src.playlist_id) setFilter(tab, "");
    }, `已停止同步「${src.name}」`);

  /** What stopping a source does, and the button that does it. Nothing on Spotify changes. */
  function stopBar(src) {
    const c = src.counts || {};
    const open = [
      ["待確認", c.review], ["待下載", c.to_download], ["檔案缺漏", c.missing],
      ["無對應", c.not_on_am], ["待比對", c.pending], ["比對失敗", c.error],
    ].filter(([, n]) => n);
    const unfinished = open.reduce((sum, [, n]) => sum + n, 0);
    const cancel = () => { stopping.delete(src.playlist_id); renderTop(); };
    return h("div.source-save", null,
      h("div.source-save-summary", null,
        h("strong", null, `停止同步「${src.name}」`),
        h("p", null, "不再讀取此播放清單；Spotify 上的播放清單不會變更。"),
        c.downloaded ? h("p", null, `已入庫的 ${c.downloaded} 首照常保留。`) : null,
        unfinished
          ? h("p", null, `尚未入庫的 ${unfinished} 首（${open.map(([label, n]) => `${label} ${n}`).join("、")}）仍會顯示於各列表，不需要的曲目請按「捨棄」。`)
          : null),
      h("div.source-save-actions", null,
        h("button.btn.btn-ghost.btn-small", { type: "button", onclick: cancel }, "取消"),
        h("button.btn.btn-small", { type: "button", onclick: () => removeSource(src) }, "停止同步")));
  }

  const rereadSource = (src) =>
    run(async () => {
      overview = await api(`/api/sync/sources/${src.playlist_id}/reread`, { method: "POST" });
      renderTop();
    }, `正在重新讀取「${src.name}」`);

  const scanNow = () =>
    run(async () => { overview = await api("/api/sync/scan", { method: "POST" }); renderTop(); });

  function toggleSettings(src) {
    if (settingsOpen.has(src.playlist_id)) {
      settingsOpen.delete(src.playlist_id);
      drafts.delete(src.playlist_id); // closing without saving changes nothing
      stopping.delete(src.playlist_id);
    } else {
      settingsOpen.add(src.playlist_id);
      loadPlaylists();
    }
    renderTop();
  }

  function sourceCounts(counts) {
    const parts = [
      counts.review && `待確認 ${counts.review}`,
      counts.to_download && `待下載 ${counts.to_download}`,
      counts.missing && `檔案缺漏 ${counts.missing}`,
      counts.not_on_am && `無對應 ${counts.not_on_am}`,
      counts.downloaded && `已入庫 ${counts.downloaded}`,
      counts.pending && `待比對 ${counts.pending}`,
    ].filter(Boolean);
    return parts.join(" · ") || "尚未同步";
  }

  function sourceRules(src) {
    const rules = [
      src.file_to && h("span.rule", { title: "已入庫的曲目加入此播放清單" }, "→ ", src.file_to_name || "指定播放清單"),
      src.remove_after_download && h("span.rule", { title: "已入庫的曲目自來源播放清單移除" }, "自來源移除"),
    ].filter(Boolean);
    return rules.length ? h("div.source-rules", null, rules) : null;
  }

  function sourceRow(src) {
    const open = settingsOpen.has(src.playlist_id);
    const active = source === src.playlist_id;
    return h(`div.source${active ? ".active" : ""}${open ? ".open" : ""}`, null,
      h("div.source-line", null,
        artwork(src.artwork, "sm", src.name),
        h("button.source-main", {
          type: "button",
          title: active ? "取消篩選" : "僅顯示此播放清單的曲目",
          onclick: () => setFilter(tab, active ? "" : src.playlist_id),
        },
          h("strong.truncate", null, src.name),
          h("small.truncate", { dataset: { counts: src.playlist_id } }, sourceCounts(src.counts))),
        sourceRules(src),
        h("button.icon-btn", {
          type: "button",
          title: "來源設定",
          "aria-label": `${src.name} 的設定`,
          "aria-expanded": String(open),
          class: open ? "active" : null,
          onclick: () => toggleSettings(src),
        }, h("span.icon.icon-settings"))),
      src.error && h("div.source-error", null, src.error),
      open && sourceSettings(src),
    );
  }

  function fileToSelect(src) {
    const d = draftOf(src);
    const loading = playlists === "loading";
    let options = Array.isArray(playlists)
      ? playlists.filter((p) => p.readable && p.id !== src.playlist_id)
      : [];
    for (const [id, name] of [[d.file_to, d.file_to_name], [src.file_to, src.file_to_name]]) {
      if (id && !options.some((p) => p.id === id)) options = [{ id, name: name || id }, ...options];
    }
    return h("select.input.input-small.file-to", {
      "aria-label": "下載完成後加入的播放清單",
      disabled: loading,
      onchange: (e) => {
        const chosen = options.find((p) => p.id === e.target.value);
        editDraft(src, { file_to: e.target.value, file_to_name: chosen?.name || "" });
      },
    },
      h("option", { value: "", selected: !d.file_to }, loading ? "載入播放清單…" : "不加入"),
      options.map((p) => h("option", { value: p.id, selected: p.id === d.file_to },
        p.total != null ? `${p.name}（${p.total} 首）` : p.name)));
  }

  function saveBar(src) {
    const changes = draftChanges(src);
    if (!Object.keys(changes).length) return null;
    const { lines, label, danger } = saveSummary(src, changes);
    return h(`div.source-save${danger ? ".source-save-danger" : ""}`, null,
      h("div.source-save-summary", null,
        h("strong", null, "尚未儲存"),
        lines.map((line) => (line.warn ? h("p.source-save-warning", null, line.warn) : h("p", null, line)))),
      h("div.source-save-actions", null,
        h("button.btn.btn-ghost.btn-small", { type: "button", onclick: () => discardDraft(src) }, "取消"),
        h(`button.btn.btn-small${danger ? ".btn-solid-danger" : ""}`, { type: "button", onclick: () => saveDraft(src) }, label)));
  }

  function sourceSettings(src) {
    const d = draftOf(src);
    const reference = d.role === "reference";
    return h("div.source-settings", null,
      h("div.setting", null,
        h("div.setting-label", null, "用途"),
        h("div.setting-control", null,
          h("div.segmented", { role: "radiogroup", "aria-label": "用途" },
            Object.entries(SOURCE_ROLES).map(([value, info]) =>
              h("button", {
                type: "button", role: "radio",
                "aria-checked": String(d.role === value),
                class: d.role === value ? "active" : null,
                onclick: () => { if (d.role !== value) editDraft(src, { role: value }); },
              }, info.label))),
          h("small.muted", null, SOURCE_ROLES[d.role]?.hint))),
      reference && src.role === "reference" && h("div.setting", null,
        h("div.setting-label", null, "曲目"),
        h("div.setting-control", null,
          h("div.setting-inline", null,
            h("span", null, src.synced_at ? `讀取時間：${when(src.synced_at)}` : "尚未讀取"),
            h("button.btn.btn-ghost.btn-small", {
              type: "button",
              disabled: Boolean(overview?.running),
              title: "自 Spotify 重新讀取此播放清單的曲目",
              onclick: () => rereadSource(src),
            }, "重新讀取")),
          h("small.muted", null, "核對用的播放清單只讀取一次，之後同步不再讀取。於 Spotify 修改曲目後，請按「重新讀取」。"))),
      h("div.setting", null,
        h("div.setting-label", null, reference ? "已入庫的曲目" : "下載完成後"),
        h("div.setting-control", null,
          h("div.setting-inline", null, h("span", null, "加入播放清單"), fileToSelect(src)),
          playlists?.error && h("small.source-error", null, playlists.error),
          h("label.switch-row.switch-small", null,
            h("input.switch-input", {
              type: "checkbox",
              checked: d.remove_after_download,
              onchange: (e) => editDraft(src, { remove_after_download: e.target.checked }),
            }),
            h("span.switch", { "aria-hidden": "true" }),
            h("span.switch-text", null, "自來源播放清單移除")),
          h("small.muted", null, "兩者並用即為移至指定播放清單：先加入，成功後才移除。曾加入的曲目不會重複加入。"))),
      saveBar(src),
      h("div.setting-footer", null,
        src.url && h("a.btn.btn-ghost.btn-small", { href: src.url, target: "_blank", rel: "noopener" },
          h("span.icon.icon-external"), "在 Spotify 開啟"),
        h("button.btn.btn-ghost.btn-small.btn-danger", {
          type: "button",
          title: "不再同步此播放清單；已下載的紀錄與檔案保留",
          disabled: stopping.has(src.playlist_id),
          onclick: () => { stopping.add(src.playlist_id); renderTop(); },
        }, "停止同步")),
      stopping.has(src.playlist_id) && stopBar(src),
    );
  }

  function sourceGroup(title, sources) {
    if (!sources.length) return null;
    return h("div.source-group", null,
      h("div.source-group-head", null, h("span", null, title), h("span.muted", null, sources.length)),
      h("div.sources", null, sources.map(sourceRow)));
  }

  function addPanel() {
    if (!adding) return null;
    return h("div.picker", null,
      h("div.picker-head", null,
        h("strong", null, "加入來源播放清單"),
        h("div.segmented", { role: "radiogroup", "aria-label": "用途" },
          Object.entries(SOURCE_ROLES).map(([value, info]) =>
            h("button", {
              type: "button", role: "radio", "aria-checked": String(role === value),
              class: role === value ? "active" : null,
              onclick: () => { role = value; renderTop(); },
            }, info.label))),
        h("small.muted", null, SOURCE_ROLES[role].hint),
        h("button.icon-btn", { type: "button", "aria-label": "關閉", onclick: () => { adding = false; picking = false; renderTop(); } }, h("span.icon.icon-close"))),
      h("form.link-form", { onsubmit: (e) => { e.preventDefault(); submitLinks(); } },
        linkInput,
        h("div.link-actions", null,
          h("button.btn", { type: "submit" }, "加入"),
          !picking && h("button.link", { type: "button", onclick: () => { picking = true; loadPlaylists(); renderTop(); } }, "從我的播放清單選取"),
          h("small.muted", null, "⌘ Enter 送出"))),
      picking && pickerList(),
    );
  }

  function pickerList() {
    let body;
    if (playlists === "loading" || playlists === null) body = h("div.items-loading", null, h("span.spinner"), "讀取 Spotify 播放清單…");
    else if (playlists.error) body = h("div.notice.notice-error", null, playlists.error);
    else if (!playlists.length) body = h("div.items-empty", null, "Spotify 帳號中沒有播放清單");
    else {
      const sources = new Set((overview?.sources || []).map((s) => s.playlist_id));
      const sorted = [...playlists].sort((a, b) => Number(b.readable) - Number(a.readable));
      body = h("div.picker-list", null, sorted.map((p) =>
        h(`div.picker-row${p.readable ? "" : ".unreadable"}`, null,
          artwork(p.artwork, "xs", p.name),
          h("div.cell-main", null,
            h("div.truncate", null, p.name),
            h("small.truncate", null, [p.total != null && `${p.total} 首`, p.owner, `ID …${p.id.slice(-6)}`].filter(Boolean).join(" · "))),
          sources.has(p.id)
            ? h("span.status.status-done", null, h("span.icon.icon-check"), "已加入")
            : p.readable
              ? h("button.btn.btn-small", { type: "button", onclick: () => addSource(p) }, "加入")
              : h("span.muted.small", { title: "僅能存取本人建立或協作的播放清單" }, "無法存取"),
        )));
    }
    return h("div.picker-section", null,
      h("small.muted.picker-note", null, "Spotify API 不提供資料夾資訊；名稱重複時建議以連結加入。"),
      body);
  }

  function libraryLine() {
    const lib = overview?.library;
    if (!lib) return null;
    if (!lib.dir) {
      return h("div.library-line", null, h("span.icon.icon-folder"),
        h("span", null, "尚未設定盤點資料夾。請至 ", h("a", { href: "#settings" }, "設定"), " 指定，以判斷曲目是否已在曲庫中。"));
    }
    return h("div.library-line", null, h("span.icon.icon-folder"),
      h("span.truncate", { title: lib.dir }, "盤點資料夾 ", h("code", null, lib.dir)),
      h("span.muted", null, `${lib.files} 個音樂檔`, lib.scanned_at ? ` · ${when(lib.scanned_at)}掃描` : ""),
      h("button.link", { type: "button", disabled: overview.running, onclick: scanNow }, "重新掃描"),
      lib.error && h("span.source-error", null, lib.error));
  }

  function setCollapsed(next) {
    collapsed = next;
    localStorage.setItem("sync.sourcesCollapsed", next ? "1" : "0");
    renderTop();
  }

  function sourcesSummary(sources) {
    const download = sources.filter((s) => s.role !== "reference").length;
    const failing = sources.filter((s) => s.error).length;
    return h("div.sources-summary", null,
      h("span", null, `下載 ${download} · 核對 ${sources.length - download}`),
      failing > 0 && h("span.source-error", null, `${failing} 個來源發生錯誤`));
  }

  function sourcesPanel() {
    const sources = overview?.sources || [];
    // Nothing to hide yet: a first-time user needs the panel open.
    const folded = collapsed && sources.length > 0 && !adding;
    return h(`section.card-panel.sources-panel${folded ? ".folded" : ""}`, null,
      h("header.sources-head", null,
        h("div", null,
          h("button.sources-toggle", {
            type: "button",
            "aria-expanded": String(!folded),
            disabled: !sources.length,
            title: folded ? "展開" : "收合",
            onclick: () => setCollapsed(!folded),
          },
            h("h2", null, "來源播放清單"),
            sources.length > 0 && h(`span.icon.icon-chevron${folded ? "" : ".up"}`)),
          folded ? sourcesSummary(sources)
            : h("p", null, "「下載」來源的曲目會比對 Apple Music 並排入下載；「核對」來源僅確認盤點資料夾中是否已有。")),
        !adding && h("button.btn.btn-ghost.btn-small", { type: "button", onclick: () => { adding = true; renderTop(); } }, "＋ 加入播放清單")),
      addPanel(),
      !folded && (sources.length
        ? [
          sourceGroup("下載", sources.filter((s) => s.role !== "reference")),
          sourceGroup("核對", sources.filter((s) => s.role === "reference")),
        ]
        : !adding && h("div.items-empty", null, "尚未加入來源播放清單。")),
      libraryLine(),
    );
  }

  function progressLine() {
    if (!overview) return null;
    if (overview.running) {
      const p = overview.progress || {};
      const pct = p.total ? Math.round((p.done / p.total) * 100) : null;
      return h("div.sync-progress", null,
        h("div.sync-progress-text", null, h("span.spinner"),
          SYNC_STAGES[p.stage] || "同步中", p.total ? ` ${p.done} / ${p.total}` : "…"),
        h("div.bar", null, h("div.bar-fill", { style: { width: pct == null ? "100%" : `${pct}%`, opacity: pct == null ? 0.35 : 1 } })));
    }
    if (overview.error) return h("div.notice.notice-error", null, h("strong", null, "同步失敗"), h("p", null, overview.error));
    return null;
  }

  /** Everything the sources panel shows except the per-source counts. */
  function sourcesSignature() {
    const sources = (overview?.sources || []).map((s) =>
      [s.playlist_id, s.name, s.artwork, s.role, s.file_to, s.file_to_name, s.remove_after_download, s.error]);
    const lib = overview?.library || {};
    return JSON.stringify([sources, lib.dir, lib.files, lib.scanned_at, lib.error, Boolean(overview?.running), spotify?.connected]);
  }

  /** Live updates: rebuild the sources panel only when its structure changed,
   * so an open menu or a half-typed link survives a running sync. */
  function refreshTop() {
    const key = sourcesSignature();
    if (key !== sourcesKey) {
      renderTop();
      return;
    }
    renderHeader();
    replace(progressHost, progressLine());
    for (const src of overview?.sources || []) {
      const node = sourcesHost.querySelector(`[data-counts="${src.playlist_id}"]`);
      if (node) node.textContent = sourceCounts(src.counts);
    }
  }

  function renderHeader() {
    const connected = spotify?.connected;
    const sources = overview?.sources || [];
    const auto = overview?.auto;
    replace(titleTools,
      overview?.synced_at && h("span.muted", null, `上次同步：${when(overview.synced_at)}`),
      auto?.enabled && h("a.tag.tag-auto", { href: "#settings", title: auto.download ? "同步後自動下載已確定的配對" : "僅同步，不自動下載" },
        `自動同步 · 每 ${auto.minutes} 分鐘`, auto.next_at ? ` · 下次 ${clock(auto.next_at)}` : ""),
      connected && h("span.muted", null, spotify.user?.name, " · ", h("button.link", { type: "button", onclick: logout }, "登出")),
      h("button.btn", {
        type: "button",
        disabled: !connected || !sources.length || overview?.running,
        title: !sources.length ? "請先加入來源播放清單" : "讀取來源播放清單、掃描盤點資料夾並比對 Apple Music",
        onclick: startSync,
      }, h("span.icon.icon-sync"), overview?.running ? "同步中…" : "立即同步"),
    );
  }

  function renderTop() {
    renderHeader();
    const connected = spotify?.connected;
    const sources = overview?.sources || [];
    const needsModify = connected && !spotify.can_modify &&
      sources.some((s) => s.remove_after_download || s.file_to);
    replace(cardHost,
      spotifyCard(),
      needsModify && h("div.notice", null, "目前的 Spotify 授權不含修改權限，無法加入或移除播放清單中的曲目。請登出後重新連結 Spotify。"),
    );
    replace(progressHost, progressLine());
    replace(sourcesHost, connected && sourcesPanel());
    sourcesKey = sourcesSignature();
  }

  // ---- tracks ----------------------------------------------------------------

  function setFilter(nextTab, nextSource) {
    const p = new URLSearchParams();
    if (nextTab !== DEFAULT_TAB) p.set("tab", nextTab);
    if (nextSource) p.set("source", nextSource);
    const query = p.toString();
    location.hash = query ? `sync?${query}` : "sync";
  }

  function renderTabs() {
    const counts = overview?.counts || {};
    const sources = overview?.sources || [];
    const current = source ? sources.find((s) => s.playlist_id === source) : null;
    const scoped = current ? current.counts : counts;
    replace(tabsHost,
      h("div.tabs", { role: "tablist" },
        SYNC_TABS.filter(([key]) => ALWAYS_SHOWN.has(key) || scoped[key] || key === tab).map(([key, label]) =>
          h("button.tab", {
            type: "button",
            role: "tab",
            "aria-selected": String(tab === key),
            class: [tab === key && "active", key === "review" && scoped[key] && "tab-attention"].filter(Boolean).join(" ") || null,
            onclick: () => setFilter(key, source),
          }, label, scoped[key] ? h("span.tab-count", null, scoped[key]) : null))),
      current && h("div.filter-chip", null, "篩選：", current.name,
        h("button.icon-btn", { type: "button", "aria-label": "清除篩選", title: "清除篩選", onclick: () => setFilter(tab, "") }, h("span.icon.icon-close"))),
    );
  }

  const downloadAll = (kind) =>
    run(async () => {
      busy = true;
      renderList();
      try {
        return await api("/api/sync/download", { method: "POST", body: { kind } });
      } finally {
        busy = false;
        renderList();
      }
    }, (job) => `已排入下載佇列（${job.subtitle || ""}）`);

  const confirmAll = () =>
    run(() => api("/api/sync/confirm-uncertain", { method: "POST" }), (r) => `已確認 ${r.confirmed} 首`);

  function actionBar() {
    const count = rows?.length || 0;
    if (!count) return null;
    // Bulk actions cover every source, even while one is filtered.
    const scope = source ? "（含所有來源）" : "";
    const bar = (text, ...buttons) => h("div.action-bar", null, h("span", null, text), buttons.length ? h("div.toolbar", null, buttons) : null);
    switch (tab) {
      case "review":
        return bar(`${count} 首配對的相似度未達自動採用標準，確認後才會排入下載。`,
          h("button.btn.btn-ghost", { type: "button", onclick: confirmAll }, `全部確認${scope}`));
      case "to_download":
        return bar(`${count} 首已完成配對，尚未下載。`,
          h("button.btn", { type: "button", disabled: busy, onclick: () => downloadAll("to_download") },
            h("span.icon.icon-download"), `全部下載${scope}`));
      case "missing":
        return bar(`${count} 首應在曲庫中但找不到檔案。不再需要的曲目請「捨棄」，其餘可重新下載（僅含已確定的配對）。`,
          h("button.btn", { type: "button", disabled: busy, onclick: () => downloadAll("missing") },
            h("span.icon.icon-download"), `全部重新下載${scope}`));
      case "not_on_am":
        return bar("Apple Music 查無對應，或配對已被排除。每次同步會重新搜尋（同一曲目間隔 3 天），亦可手動選擇版本。");
      case "downloaded":
        return bar("已下載或於盤點資料夾找到的曲目。於 DJ 軟體刪除檔案後，曲目會列入「檔案缺漏」，可在該處捨棄。");
      case "discarded":
        return bar("已捨棄的曲目不會再下載，也不列為缺漏。復原後回到原本的狀態。");
      default:
        return null;
    }
  }

  const act = (row, action, amId, success) =>
    run(async () => {
      const updated = await api(`/api/sync/tracks/${row.id}`, { method: "POST", body: { action, am_id: amId } });
      panels.delete(row.id);
      applyRow(updated);
      return updated;
    }, success);

  async function togglePanel(row) {
    if (panels.has(row.id)) {
      panels.delete(row.id);
      renderList();
      return;
    }
    const panel = { detail: null, query: [row.sp_title, row.sp_artists?.[0]].filter(Boolean).join(" "), results: null, loading: true };
    panels.set(row.id, panel);
    renderList();
    try {
      panel.detail = await api(`/api/sync/tracks/${row.id}`);
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
    panel.loading = false;
    renderList();
  }

  async function searchAlternatives(row, panel) {
    if (!panel.query.trim()) return;
    panel.loading = true;
    renderList();
    try {
      const data = await api(`/api/search?term=${encodeURIComponent(panel.query)}&types=songs`);
      panel.results = data.songs.items;
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
    panel.loading = false;
    renderList();
  }

  function applyRow(updated) {
    if (!rows) return;
    const index = rows.findIndex((r) => r.id === updated.id);
    const belongs = updated.state === tab && (!source || (updated.sources || []).includes(source));
    if (index >= 0 && belongs) rows[index] = { ...rows[index], ...updated };
    else if (index >= 0) rows.splice(index, 1);
    else if (belongs) rows.push(updated);
    renderList();
  }

  function spotifySide(row) {
    return h("div.side", null,
      artwork(row.sp_artwork, "sm", row.sp_album || ""),
      h("div.side-text", null,
        h("div.side-title", null,
          row.sp_url ? h("a.truncate", { href: row.sp_url, target: "_blank", rel: "noopener", title: row.sp_title }, row.sp_title) : h("span.truncate", null, row.sp_title),
          row.sp_explicit && h("span.tag.tag-explicit", { title: "Explicit" }, "E")),
        h("div.side-sub.truncate", null, [(row.sp_artists || []).join(", "), row.sp_album].filter(Boolean).join(" · ")),
        h("div.side-meta", null, duration(row.sp_duration_ms),
          !source && row.source_names?.length ? ` · ${row.source_names.join("、")}` : ""),
      ));
  }

  function fileSide(row) {
    const name = row.path.split("/").pop();
    const origin = row.state === "missing"
      ? "檔案已不在原位置"
      : row.found_by === "scan" ? "盤點資料夾" : "由本程式下載";
    return h("div.side", null,
      h("div.side-text", null,
        h("div.side-title", null, h("span.icon.icon-folder"), h("span.truncate", { title: row.path }, name)),
        h("div.side-sub.truncate", null, origin, row.removed_from ? ` · 已自「${row.removed_from}」移除` : ""),
        row.am_title && h("div.side-meta.truncate", null, `Apple Music：${row.am_title} — ${row.am_artist || ""}`)));
  }

  function appleSide(row) {
    if (row.path && FILE_TABS.has(tab)) return fileSide(row);
    if (!row.am_id) {
      const text = { pending: "等待比對", error: row.error ? `比對失敗：${row.error}` : "比對失敗" }[row.state] || "Apple Music 查無對應";
      return h("div.side.side-empty", null, text);
    }
    const diff = row.sp_duration_ms && row.am_duration_ms ? Math.round((row.am_duration_ms - row.sp_duration_ms) / 1000) : null;
    return h("div.side", null,
      artwork(row.am_artwork, "sm", row.am_album || ""),
      h("div.side-text", null,
        h("div.side-title", null,
          row.am_url ? h("a.truncate", { href: row.am_url, target: "_blank", rel: "noopener", title: row.am_title }, row.am_title) : h("span.truncate", null, row.am_title),
          row.am_explicit && h("span.tag.tag-explicit", { title: "Explicit" }, "E")),
        h("div.side-sub.truncate", null, [row.am_artist, row.am_album].filter(Boolean).join(" · ")),
        h("div.side-meta", null, duration(row.am_duration_ms),
          diff && Math.abs(diff) > 3 ? h("span.diff", { title: "與 Spotify 版本的長度差" }, ` ${diff > 0 ? "+" : ""}${diff} 秒`) : ""),
      ));
  }

  function matchBadge(row) {
    if (row.state === "discarded") return h("div.match", null, "已捨棄");
    if (row.state === "downloaded") return h("div.match.match-ok", null, h("span.icon.icon-check"), "已入庫");
    if (row.state === "missing" && row.path)
      return h("div.match.match-bad", { title: "曾下載或曾於盤點資料夾找到，檔案已不在原位置" }, "檔案缺漏");
    if (row.state === "missing") {
      const badge = h("div.match.match-bad", { title: "位於核對清單，但盤點資料夾中查無檔案" }, "未入庫");
      if (!row.am_id) return badge;
      return h("div.match-stack", null, badge, h("small.muted", null, row.status === "uncertain" ? "配對待確認" : "可下載"));
    }
    if (!row.am_id) {
      if (row.state === "pending") return h("div.match", null, h("span.spinner"));
      return h("div.match.match-bad", null, "查無對應");
    }
    const pct = row.score != null ? `${Math.round(row.score * 100)}%` : "";
    if (row.status === "manual") return h("div.match.match-ok", { title: "手動指定的版本" }, "手動", h("small", null, "指定"));
    if (row.status === "confirmed") return h("div.match.match-ok", { title: "已確認的配對" }, "已確認", h("small", null, pct));
    if (row.method === "isrc") return h("div.match.match-ok", { title: "ISRC 相同，為同一錄音" }, "ISRC", h("small", null, "相符"));
    if (row.status === "uncertain") return h("div.match.match-warn", { title: "相似度" }, pct, h("small", null, "待確認"));
    return h("div.match.match-ok", { title: "相似度" }, pct, h("small", null, "相似度"));
  }

  const downloadOne = (row) =>
    run(() => api(`/api/sync/tracks/${row.id}/download`, { method: "POST" }), `已排入下載：${row.sp_title}`);

  function rowActions(row) {
    const buttons = [];
    const confident = CONFIDENT.has(row.status) && row.am_id;
    const { state: rowState } = row;
    if (rowState === "discarded") {
      buttons.push(h("button.btn.btn-small.btn-ghost", { type: "button", onclick: () => act(row, "restore", null, `已復原「${row.sp_title}」`) }, "復原"));
      return h("div.pair-actions", null, buttons);
    }
    if (["to_download", "missing"].includes(rowState) && confident)
      buttons.push(h("button.icon-btn", { type: "button", title: "下載", "aria-label": "下載", onclick: () => downloadOne(row) }, h("span.icon.icon-download")));
    if (rowState === "review" || (rowState === "missing" && row.status === "uncertain"))
      buttons.push(h("button.btn.btn-small", { type: "button", title: "採用此配對", onclick: () => act(row, "accept") }, "確認"));
    if (["review", "to_download"].includes(rowState) || (rowState === "missing" && row.am_id && !row.path))
      buttons.push(h("button.btn.btn-small.btn-ghost", { type: "button", title: "配對錯誤，不下載", onclick: () => act(row, "reject") }, "排除"));
    if (["review", "to_download", "not_on_am", "error"].includes(rowState) || (rowState === "missing" && !row.path))
      buttons.push(h("button.btn.btn-small.btn-ghost", { type: "button", title: "自候選或搜尋結果選擇其他版本", onclick: () => togglePanel(row) }, panels.has(row.id) ? "關閉" : "選擇版本"));
    if (["not_on_am", "error"].includes(rowState))
      buttons.push(h("button.icon-btn", { type: "button", title: "重新比對", "aria-label": "重新比對", onclick: () => act(row, "rematch") }, h("span.icon.icon-sync")));
    if (rowState === "downloaded")
      buttons.push(h("button.icon-btn", { type: "button", title: `在 Finder 中顯示\n${row.path}`, "aria-label": "在 Finder 中顯示", onclick: () => run(() => api(`/api/sync/tracks/${row.id}/reveal`, { method: "POST" })) }, h("span.icon.icon-folder")));
    if (["downloaded", "missing"].includes(rowState))
      buttons.push(h("button.icon-btn", {
        type: "button",
        title: "捨棄：不再追蹤與下載此曲目；若已加入紀錄播放清單，一併自該播放清單移除",
        "aria-label": "捨棄",
        onclick: () => act(row, "discard", null, `已捨棄「${row.sp_title}」`),
      }, h("span.icon.icon-trash")));
    return h("div.pair-actions", null, buttons);
  }

  function choiceRow(row, choice) {
    const current = choice.id === row.am_id;
    return h("div.choice", null,
      artwork(choice.artwork, "xs", choice.album || ""),
      h("div.cell-main", null,
        h("div.choice-title", null, h("span.truncate", null, choice.name), choice.explicit && h("span.tag.tag-explicit", { title: "Explicit" }, "E")),
        h("small.truncate", null, [choice.artist, choice.album, duration(choice.duration_ms)].filter(Boolean).join(" · "))),
      choice.score != null && h("span.muted.small", { title: "相似度" }, `${Math.round(choice.score * 100)}%`),
      choice.url && h("a.icon-btn", { href: choice.url, target: "_blank", rel: "noopener", title: "在 Apple Music 開啟" }, h("span.icon.icon-external")),
      h("button.btn.btn-small", { type: "button", disabled: current, onclick: () => act(row, "pick", choice.id) }, current ? "使用中" : "選用"),
    );
  }

  function panelView(row) {
    const panel = panels.get(row.id);
    if (!panel) return null;
    const candidates = panel.detail?.candidates || [];
    return h("div.pair-panel", null,
      candidates.length > 0 && h("div.choices", null,
        h("div.choices-head", null, "自動比對候選"),
        candidates.map((c) => choiceRow(row, c))),
      h("form.input-group", { onsubmit: (e) => { e.preventDefault(); searchAlternatives(row, panel); } },
        h("input.input", { type: "search", value: panel.query, placeholder: "搜尋 Apple Music", oninput: (e) => { panel.query = e.target.value; } }),
        h("button.btn.btn-ghost", { type: "submit", disabled: panel.loading }, panel.loading ? "搜尋中…" : "搜尋")),
      panel.results && (panel.results.length
        ? h("div.choices", null, h("div.choices-head", null, "搜尋結果"), panel.results.map((c) => choiceRow(row, c)))
        : h("div.items-empty", null, "查無結果")),
    );
  }

  function pairRow(row) {
    return h(`div.pair.pair-${row.state}`, { dataset: { id: row.id } },
      spotifySide(row),
      matchBadge(row),
      appleSide(row),
      rowActions(row),
      panelView(row),
    );
  }

  function emptyText() {
    if (!overview?.sources?.length) return "加入來源播放清單並同步後，曲目會顯示於此。";
    return {
      review: "沒有待確認的配對。",
      to_download: "沒有待下載的曲目。",
      downloaded: overview?.synced_at ? "尚無已入庫的曲目。" : "尚未同步。",
      missing: "沒有缺漏的檔案。",
      not_on_am: "所有曲目皆已找到對應。",
      pending: "沒有待比對的曲目。",
      error: "沒有比對失敗的曲目。",
      discarded: "沒有已捨棄的曲目。",
    }[tab];
  }

  function renderList() {
    if (rowsError) {
      replace(list, h("div.notice.notice-error", null, rowsError));
      return;
    }
    if (rows === null) {
      replace(list, h("div.empty", null, h("span.spinner"), "載入中…"));
      return;
    }
    if (!rows.length) {
      replace(list, h("div.empty", null, emptyText()));
      return;
    }
    const shown = rows.slice(0, limit);
    replace(list,
      actionBar(),
      h("div.pairs", null,
        h("div.pair.pair-head", null,
          h("span", null, h("span.brand-dot.brand-spotify"), "Spotify"),
          h("span"),
          h("span", null, FILE_TABS.has(tab) ? "檔案" : [h("span.brand-dot.brand-apple"), "Apple Music"]),
          h("span")),
        shown.map(pairRow)),
      rows.length > limit && h("div.more", null,
        h("button.btn.btn-ghost", { type: "button", onclick: () => { limit += PAGE; renderList(); } }, `顯示更多（剩餘 ${rows.length - limit} 首）`)),
    );
  }

  // ---- routing and live updates ---------------------------------------------

  function setParams(next) {
    if (next.get("spotify_error")) {
      toast(next.get("spotify_error"), { kind: "error" });
      history.replaceState(null, "", "#sync");
    } else if (next.get("spotify") === "connected") {
      toast("已連結 Spotify");
      history.replaceState(null, "", "#sync");
      loadStatus();
    }
    const nextTab = next.get("tab") || DEFAULT_TAB;
    const nextSource = next.get("source") || "";
    if (rows !== null && nextTab === tab && nextSource === source) return;
    tab = nextTab;
    source = nextSource;
    rows = null;
    limit = PAGE;
    panels.clear();
    renderTabs();
    renderTop();
    renderList();
    loadRows();
  }

  renderTop();
  setParams(params);
  loadStatus();

  return {
    setParams,
    update(topics) {
      if (topics.has("sync")) {
        overview = state.sync;
        refreshTop();
        renderTabs();
      }
      if (topics.has("spotify")) {
        spotify = state.spotify;
        renderTop();
      }
      if (topics.has("sync_tracks") && state.syncUpdates?.length) {
        const updates = state.syncUpdates.splice(0);
        for (const row of updates) applyRow(row);
      }
      if (topics.has("sync_reload")) reloadSoon();
    },
    destroy() {
      request += 1;
      state.syncUpdates = null;
      clearTimeout(reloadTimer);
    },
  };
}
