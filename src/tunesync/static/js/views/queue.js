import { api } from "../api.js";
import { artwork, bytes, h, replace, speed, toast, when } from "../dom.js";
import { ITEM_STATUS, JOB_STATUS, KIND, STAGE } from "../labels.js";
import { jobProgress, loadItems, state } from "../state.js";

const FILTERS = [
  ["all", "全部"],
  ["active", "進行中"],
  ["done", "已完成"],
  ["problem", "異常"],
];
const ACTIVE = new Set(["queued", "running"]);
const FINISHED_ITEM = new Set(["downloaded", "overwritten", "skipped"]);

export default function queueView(root) {
  let filter = "all";
  const expanded = new Set(); // opened by the user
  const collapsed = new Set(); // running jobs the user closed
  const list = h("div.jobs");
  const toolbar = h("div.toolbar");
  root.append(h("div.view-header", null, h("h1", null, "下載佇列"), toolbar), list);

  function isOpen(job) {
    if (expanded.has(job.id)) return true;
    return job.status === "running" && !collapsed.has(job.id);
  }

  function toggle(job) {
    if (isOpen(job)) {
      expanded.delete(job.id);
      collapsed.add(job.id);
    } else {
      collapsed.delete(job.id);
      expanded.add(job.id);
    }
    render();
  }

  async function act(fn, success) {
    try {
      await fn();
      if (success) toast(success);
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
  }

  const cancel = (job) => act(() => api(`/api/jobs/${job.id}/cancel`, { method: "POST" }));
  const retry = (job) => act(() => api(`/api/jobs/${job.id}/retry`, { method: "POST" }), "已重新排入佇列");
  const remove = (job) => act(() => api(`/api/jobs/${job.id}`, { method: "DELETE" }));
  const reveal = (item) => act(() => api(`/api/items/${item.id}/reveal`, { method: "POST" }));
  const clearFinished = () => act(() => api("/api/jobs/clear", { method: "POST" }), "已清除已結束的工作");

  function matches(job) {
    if (filter === "active") return ACTIVE.has(job.status);
    if (filter === "done") return job.status === "done";
    if (filter === "problem") return job.status === "failed" || job.status === "cancelled" || job.failed > 0;
    return true;
  }

  function sorted() {
    const rank = { running: 0, queued: 1 };
    return [...state.jobs.values()].sort((a, b) => {
      const ra = rank[a.status] ?? 2;
      const rb = rank[b.status] ?? 2;
      if (ra !== rb) return ra - rb;
      return ra === 1 ? a.id - b.id : b.id - a.id;
    });
  }

  function renderToolbar() {
    const jobs = [...state.jobs.values()];
    const hasFinished = jobs.some((j) => !ACTIVE.has(j.status));
    replace(toolbar,
      h("div.segmented", { role: "group", "aria-label": "篩選" },
        FILTERS.map(([key, label]) =>
          h("button", {
            type: "button",
            class: filter === key ? "active" : null,
            "aria-pressed": String(filter === key),
            onclick: () => { filter = key; render(); },
          }, label),
        ),
      ),
      h("button.btn.btn-ghost.btn-small", {
        type: "button",
        disabled: !hasFinished,
        title: "清除已結束的工作；已下載的檔案與下載紀錄保留",
        onclick: clearFinished,
      }, "清除已結束"),
    );
  }

  function countsText(job) {
    const parts = [];
    if (job.total) parts.push(`${job.total - (job.remaining || 0)} / ${job.total}`);
    if (job.skipped) parts.push(`已存在 ${job.skipped}`);
    if (job.failed) parts.push(`失敗 ${job.failed}`);
    if (job.status === "running" && !job.total) parts.push("讀取曲目清單中…");
    if (job.status === "queued") parts.push(`加入於 ${when(job.created_at)}`);
    if (!ACTIVE.has(job.status) && job.finished_at) parts.push(when(job.finished_at));
    return parts.join(" · ");
  }

  function jobCard(job) {
    const open = isOpen(job);
    const active = ACTIVE.has(job.status);
    const title = displayTitle(job);
    const progress = jobProgress(job);
    if (open && !state.items.has(job.id)) loadItems(job.id).catch((e) => toast(e.message, { kind: "error" }));

    return h(`article.job.job-${job.status}`, { dataset: { jobId: job.id } },
      h("div.job-head", null,
        artwork(job.artwork, "md", title),
        h("div.job-main", null,
          h("div.job-title", null,
            h("span.truncate", { title }, title),
            job.kind && KIND[job.kind] && h("span.tag", null, KIND[job.kind]),
          ),
          h("div.job-sub.truncate", null, [job.subtitle, countsText(job)].filter(Boolean).join(" · ")),
        ),
        h(`span.pill.pill-${job.status}`, null, JOB_STATUS[job.status] || job.status),
        h("div.job-actions", null,
          active && h("button.btn.btn-small.btn-ghost", { type: "button", onclick: () => cancel(job) }, "取消"),
          !active && h("button.btn.btn-small.btn-ghost", {
            type: "button",
            title: "重新執行；已下載的項目將略過",
            onclick: () => retry(job),
          }, job.status === "done" && !job.failed ? "再次下載" : "重試"),
          !active && h("button.icon-btn", { type: "button", title: "刪除此工作（不影響檔案與下載紀錄）", "aria-label": "刪除工作", onclick: () => remove(job) }, h("span.icon.icon-trash")),
          (job.total > 0 || active) && h("button.icon-btn", {
            type: "button",
            title: open ? "收合" : "展開曲目",
            "aria-expanded": String(open),
            onclick: () => toggle(job),
          }, h(`span.icon.icon-chevron${open ? ".up" : ""}`)),
        ),
      ),
      (active || job.total > 0) &&
        h("div.bar", { role: "progressbar", "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": Math.round(progress * 100) },
          h("div.bar-fill", { style: { width: `${progress * 100}%` } })),
      job.error && h("div.job-error", null, job.error),
      open && itemsList(job),
    );
  }

  function itemsList(job) {
    const items = state.items.get(job.id);
    if (!items) return h("div.items.items-loading", null, h("span.spinner"), "載入中…");
    if (!items.size) return h("div.items.items-empty", null, job.status === "running" ? "讀取曲目清單中…" : "沒有曲目");
    return h("div.items", null, [...items.values()].sort((a, b) => a.position - b.position).map(itemRow));
  }

  function itemState(item) {
    const live = state.live[item.id];
    if (item.status === "running" && live) {
      const pct = live.percent;
      return h("div.item-live", null,
        h("span.item-stage", null,
          STAGE[live.stage] || live.stage,
          pct != null && live.stage === "downloading" ? ` ${pct.toFixed(0)}%` : "",
          live.speed && live.stage === "downloading" ? h("small", null, ` ${speed(live.speed)}`) : null,
        ),
        h("div.bar.bar-thin", null, h("div.bar-fill", { style: { width: `${pct ?? 0}%` } })),
      );
    }
    const label = ITEM_STATUS[item.status] || item.status;
    const extra = FINISHED_ITEM.has(item.status) ? [item.codec, bytes(item.bytes)].filter(Boolean).join(" · ") : "";
    return h("div.item-done", null,
      h(`span.status.status-${statusClass(item.status)}`, { title: item.error || "" }, label),
      extra && h("small", null, extra),
      item.error && h("small.item-error", { title: item.error }, item.error),
    );
  }

  function itemRow(item) {
    return h(`div.item.item-${item.status}`, { dataset: { itemId: item.id } },
      h("span.item-pos", null, item.position + 1),
      artwork(item.artwork, "xs", item.album || ""),
      h("div.item-main", null,
        h("div.truncate", { title: item.title || item.media_id }, item.title || item.media_id),
        h("small.truncate", null, [item.artist, item.album].filter(Boolean).join(" · ")),
      ),
      h("div.item-state", null, itemState(item)),
      item.path && FINISHED_ITEM.has(item.status)
        ? h("button.icon-btn", { type: "button", title: "在 Finder 中顯示", "aria-label": "在 Finder 中顯示", onclick: () => reveal(item) }, h("span.icon.icon-folder"))
        : h("span.icon-btn-spacer"),
    );
  }

  function render() {
    renderToolbar();
    const jobs = sorted().filter(matches);
    if (!jobs.length) {
      replace(list, h("div.empty", null,
        state.jobs.size ? "沒有符合篩選條件的工作" : "佇列中沒有工作。可透過搜尋或貼上 Apple Music 連結排入下載。"));
      return;
    }
    replace(list, jobs.map(jobCard));
  }

  /** Progress ticks: move bars in place instead of rebuilding the list. */
  function patchProgress() {
    for (const node of list.querySelectorAll(".job[data-job-id]")) {
      const job = state.jobs.get(Number(node.dataset.jobId));
      const fill = node.querySelector(":scope > .bar > .bar-fill");
      if (job && fill) fill.style.width = `${jobProgress(job) * 100}%`;
    }
    for (const [id, live] of Object.entries(state.live)) {
      const row = list.querySelector(`.item[data-item-id="${id}"] .item-state`);
      const items = state.items.get(live.job_id);
      const item = items && items.get(Number(id));
      if (row && item) replace(row, itemState(item));
    }
  }

  render();
  return {
    update(topics) {
      if (topics.has("jobs") || topics.has("items")) render();
      else if (topics.has("progress")) patchProgress();
    },
  };
}

/** The job's name, or a readable guess from its link before Apple answers. */
function displayTitle(job) {
  if (job.title) return job.title;
  try {
    const parts = new URL(job.input).pathname.split("/").filter(Boolean);
    // /{storefront}/{type}/{slug}/{id}
    const slug = parts.length >= 4 ? decodeURIComponent(parts[2]) : "";
    if (slug && !/^\d+$/.test(slug)) return slug.replace(/-/g, " ");
  } catch {
    // isrc: inputs and anything unparsable fall through
  }
  return job.input;
}

function statusClass(status) {
  if (status === "downloaded" || status === "overwritten") return "done";
  if (status === "skipped") return "skipped";
  if (status === "failed" || status === "unavailable") return "failed";
  return "muted";
}
