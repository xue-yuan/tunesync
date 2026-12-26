import { api } from "../api.js";
import { artwork, bytes, debounce, duration, h, replace, toast, when } from "../dom.js";
import { ITEM_STATUS } from "../labels.js";

const PAGE = 200;

export default function libraryView(root) {
  let query = "";
  let rows = [];
  let more = false;
  let loading = false;
  let request = 0;

  const input = h("input.input", {
    type: "search",
    placeholder: "篩選曲名、演出者、專輯",
    "aria-label": "篩選下載紀錄",
    oninput: debounce(() => {
      query = input.value.trim();
      load(true);
    }, 200),
  });
  const summary = h("span.muted");
  const body = h("div");
  root.append(
    h("div.view-header", null, h("h1", null, "下載紀錄"), h("div.toolbar", null, summary, input)),
    body,
  );

  async function load(reset) {
    const ticket = ++request;
    loading = true;
    if (reset) render();
    try {
      const offset = reset ? 0 : rows.length;
      const page = await api(`/api/library?q=${encodeURIComponent(query)}&limit=${PAGE}&offset=${offset}`);
      if (ticket !== request) return;
      rows = reset ? page : rows.concat(page);
      more = page.length === PAGE;
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
    loading = false;
    render();
  }

  async function reveal(row) {
    try {
      await api(`/api/items/${row.id}/reveal`, { method: "POST" });
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
  }

  function render() {
    summary.textContent = rows.length ? `${rows.length}${more ? "+" : ""} 首` : "";
    if (loading && !rows.length) {
      replace(body, h("div.empty", null, h("span.spinner"), "載入中…"));
      return;
    }
    if (!rows.length) {
      replace(body, h("div.empty", null, query ? `沒有符合「${query}」的項目` : "尚無下載紀錄。下載完成的曲目會顯示於此。"));
      return;
    }
    replace(body,
      h("div.table", { role: "table", "aria-label": "下載紀錄" },
        h("div.tr.th", { role: "row" },
          h("span", { role: "columnheader" }),
          h("span", { role: "columnheader" }, "標題"),
          h("span", { role: "columnheader" }, "專輯"),
          h("span.num", { role: "columnheader" }, "長度"),
          h("span", { role: "columnheader" }, "格式"),
          h("span", { role: "columnheader" }, "完成時間"),
          h("span", { role: "columnheader" }),
        ),
        rows.map((row) =>
          h(`div.tr${row.exists ? "" : ".missing"}`, { role: "row" },
            artwork(row.artwork, "xs", row.album || ""),
            h("div.cell-main", { role: "cell" },
              h("div.truncate", { title: row.title }, row.title || row.media_id),
              h("small.truncate", null, row.artist),
            ),
            h("span.truncate.muted", { role: "cell", title: row.album || "" }, row.album || ""),
            h("span.num.muted", { role: "cell" }, duration(row.duration_ms)),
            h("span.muted", { role: "cell" }, [row.codec, bytes(row.bytes)].filter(Boolean).join(" · ") || ITEM_STATUS[row.status]),
            h("span.muted", { role: "cell" }, when(row.finished_at)),
            row.exists
              ? h("button.icon-btn", {
                  type: "button",
                  title: `${row.moved ? "已移至盤點資料夾" : "在 Finder 中顯示"}\n${row.path}`,
                  "aria-label": "在 Finder 中顯示",
                  onclick: () => reveal(row),
                }, h("span.icon.icon-folder"))
              : h("span.tag.tag-warn", { title: `查無檔案：${row.path}` }, "檔案遺失"),
          ),
        ),
      ),
      more && h("div.more", null, h("button.btn.btn-ghost", { type: "button", disabled: loading, onclick: () => load(false) }, "載入更多")),
    );
  }

  load(true);
  return {
    update(topics) {
      // New downloads appear without a manual refresh.
      if (topics.has("items") && !query && rows.length < PAGE) refresh();
    },
    destroy() {
      request += 1;
    },
  };

  function refresh() {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => load(true), 800);
  }
}

let refreshTimer = 0;
