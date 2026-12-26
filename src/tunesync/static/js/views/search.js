import { queueLinks } from "../actions.js";
import { api } from "../api.js";
import { artwork, duration, h, replace, year } from "../dom.js";
import { SEARCH_TABS, TRAITS } from "../labels.js";
import { state } from "../state.js";

const OVERVIEW_LIMIT = { songs: 8, albums: 12, playlists: 12, "music-videos": 6 };

export default function searchView(root, params) {
  let term = null; // null until the first setParams, so it always renders once
  let tab = "all";
  let results = null;
  let error = null;
  let loading = false;
  let controller = null;
  const queued = new Set();

  const body = h("div.search");
  root.append(body);

  function setParams(next) {
    const nextTerm = (next.get("q") || "").trim();
    const nextTab = next.get("tab") || "all";
    if (nextTerm !== term) {
      term = nextTerm;
      tab = nextTab;
      run();
    } else if (nextTab !== tab) {
      tab = nextTab;
      render();
    }
  }

  async function run() {
    controller?.abort();
    results = null;
    error = null;
    if (!term) {
      loading = false;
      render();
      return;
    }
    controller = new AbortController();
    loading = true;
    render();
    try {
      results = await api(`/api/search?term=${encodeURIComponent(term)}`, { signal: controller.signal });
    } catch (e) {
      if (e.name === "AbortError") return;
      error = e.message;
    }
    loading = false;
    render();
  }

  async function loadMore(kind, button) {
    button.disabled = true;
    button.textContent = "載入中…";
    try {
      const offset = results[kind].items.length;
      const page = await api(
        `/api/search?term=${encodeURIComponent(term)}&types=${kind}&offset=${offset}`,
      );
      const seen = new Set(results[kind].items.map((r) => r.id));
      results[kind].items.push(...page[kind].items.filter((r) => !seen.has(r.id)));
      results[kind].more = page[kind].more && page[kind].items.length > 0;
    } catch (e) {
      error = e.message;
    }
    render();
  }

  function setTab(next) {
    const p = new URLSearchParams({ q: term });
    if (next !== "all") p.set("tab", next);
    location.hash = `search?${p}`;
  }

  function download(row, button) {
    button.disabled = true;
    queueLinks([row.url], {
      kind: row.kind,
      title: row.name,
      subtitle: row.artist,
      artwork: row.artwork,
    }).then((ok) => {
      if (ok) {
        queued.add(row.url);
        button.replaceWith(
          button.classList.contains("card-dl")
            ? h("span.card-dl.card-dl-done", { title: "已排入佇列" }, h("span.icon.icon-check"))
            : queuedMark(),
        );
      } else {
        button.disabled = false;
      }
    });
  }

  function downloadButton(row, label = "下載") {
    if (queued.has(row.url)) return queuedMark();
    return h("button.btn.btn-small", {
      type: "button",
      title: `下載${label === "下載" ? "" : label}`,
      onclick: (e) => download(row, e.currentTarget),
    }, h("span.icon.icon-download"), label);
  }

  function badges(row) {
    const traits = row.audio_traits || [];
    const quality = traits.includes("hi-res-lossless") ? "hi-res-lossless" : traits.includes("lossless") ? "lossless" : null;
    return [
      row.explicit && h("span.tag.tag-explicit", { title: "Explicit" }, "E"),
      quality && h(`span.tag.tag-${quality}`, null, TRAITS[quality]),
      traits.includes("atmos") && h("span.tag.tag-atmos", null, TRAITS.atmos),
    ];
  }

  function songRow(row) {
    return h("div.row",
      null,
      artwork(row.artwork, "sm", row.album || row.name),
      h("div.row-main", null,
        h("div.row-title", null, h("span.truncate", null, row.name), badges(row)),
        h("div.row-sub.truncate", null, [row.artist, row.album].filter(Boolean).join(" · ")),
      ),
      row.downloaded && h("span.status.status-done", { title: "已存在於下載紀錄" }, h("span.icon.icon-check"), "已下載"),
      h("span.row-meta", null, duration(row.duration_ms)),
      downloadButton(row),
    );
  }

  function card(row, label) {
    const sub = [row.artist, year(row.release_date), row.track_count && `${row.track_count} 首`]
      .filter(Boolean)
      .join(" · ");
    const action = queued.has(row.url)
      ? h("span.card-dl.card-dl-done", { title: "已排入佇列" }, h("span.icon.icon-check"))
      : h("button.card-dl", {
          type: "button",
          title: `下載${label}`,
          "aria-label": `下載${label}：${row.name}`,
          onclick: (e) => download(row, e.currentTarget),
        }, h("span.icon.icon-download"));
    return h("div.card",
      null,
      h("div.card-art", null,
        h("a", { href: row.url, target: "_blank", rel: "noopener", title: "在 Apple Music 開啟" },
          artwork(row.artwork, "lg", row.name)),
        row.downloaded && h("span.card-flag", null, h("span.icon.icon-check"), "已下載"),
        action,
      ),
      h("div.card-title.truncate", { title: row.name }, row.name),
      h("div.card-sub", null, badges(row), h("span.truncate", { title: sub }, sub)),
    );
  }

  function section(kind, title, limit) {
    const group = results[kind];
    if (!group || !group.items.length) return null;
    const rows = limit ? group.items.slice(0, limit) : group.items;
    const label = { albums: "整張專輯", playlists: "整份播放清單", "music-videos": "MV" }[kind] ?? "";
    const list =
      kind === "songs"
        ? h("div.rows", null, rows.map(songRow))
        : h(`div.cards${kind === "music-videos" ? ".cards-wide" : ""}`, null, rows.map((r) => card(r, label)));
    const showAll = limit && (group.items.length > limit || group.more);
    return h("section.section", null,
      h("div.section-head", null,
        h("h2", null, title),
        showAll && h("button.link", { type: "button", onclick: () => setTab(kind) }, "查看全部 ›"),
      ),
      list,
      !limit && group.more &&
        h("div.more", null, h("button.btn.btn-ghost", { type: "button", onclick: (e) => loadMore(kind, e.currentTarget) }, "載入更多")),
    );
  }

  function render() {
    if (!term) {
      replace(body, welcome());
      return;
    }
    const tabs = h("div.tabs", { role: "tablist" },
      [["all", "全部"], ...SEARCH_TABS].map(([key, label]) => {
        const count = key === "all" || !results ? null : results[key]?.items.length;
        return h("button.tab", {
          type: "button",
          role: "tab",
          "aria-selected": String(tab === key),
          class: tab === key ? "active" : null,
          onclick: () => setTab(key),
        }, label, count ? h("span.tab-count", null, count + (results[key].more ? "+" : "")) : null);
      }),
    );
    let content;
    if (loading) content = h("div.empty", null, h("span.spinner"), "搜尋中…");
    else if (error) content = errorBox(error);
    else if (!results) content = null;
    else if (tab === "all") {
      const sections = SEARCH_TABS.map(([kind, title]) => section(kind, title, OVERVIEW_LIMIT[kind])).filter(Boolean);
      content = sections.length ? sections : h("div.empty", null, `查無「${term}」的結果`);
    } else {
      const label = SEARCH_TABS.find(([k]) => k === tab)?.[1] || "";
      content = section(tab, label, 0) || h("div.empty", null, `沒有符合「${term}」的${label}`);
    }
    replace(body,
      h("div.view-header", null, h("h1", null, `「${term}」`), tabs),
      content,
    );
  }

  function errorBox(message) {
    const needsSetup = !state.session.connected;
    return h("div.notice.notice-error", null,
      h("strong", null, "搜尋失敗"),
      h("p", null, message),
      needsSetup && h("a.btn.btn-small", { href: "#settings" }, "前往設定"),
    );
  }

  function welcome() {
    return h("div.welcome", null,
      h("div.welcome-mark", { "aria-hidden": "true" }),
      h("h1", null, "搜尋 Apple Music"),
      h("p", null, "於上方輸入關鍵字搜尋，或貼上歌曲、專輯、播放清單、MV 連結（可同時貼上多個）直接排入下載。"),
      h("ul.tips", null,
        h("li", null, h("kbd", null, "/"), " 跳至搜尋欄"),
        h("li", null, "支援 ISRC 代碼，例如 ", h("code", null, "isrc:USUM71703085")),
        h("li", null, "已下載的曲目標示為 ", h("span.status.status-done", null, h("span.icon.icon-check"), "已下載")),
      ),
      !state.session.connected &&
        h("p.welcome-setup", null, "尚未連線 Apple Music。請先至 ", h("a", { href: "#settings" }, "設定"), " 完成帳號驗證。"),
    );
  }

  setParams(params);
  return { setParams };
}

function queuedMark() {
  return h("span.status.status-queued", null, h("span.icon.icon-check"), "已排入");
}
