// Client state, kept in sync with the server over one EventSource.
//
// The server opens every stream with a "snapshot" (recent jobs, live
// progress, session), then sends deltas. EventSource reconnects by itself, and
// each reconnect starts from a fresh snapshot, so nothing here has to replay.

import { api } from "./api.js";

export const state = {
  online: false,
  session: { connected: false },
  jobs: new Map(), // id -> job row (with counts)
  items: new Map(), // job id -> Map(item id -> item row), only for jobs we opened
  live: {}, // item id -> { job_id, stage, percent, speed, track }
  sync: null, // Spotify sync overview (counts, sources, progress)
  spotify: null, // Spotify connection status
  syncUpdates: null, // track rows changed since the sync view last looked; null when closed
};

const listeners = new Set();
const pending = new Set();
let scheduled = false;

/** fn(topics: Set<string>) runs at most once per animation frame. */
export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function notify(topic) {
  pending.add(topic);
  if (scheduled) return;
  scheduled = true;
  requestAnimationFrame(() => {
    scheduled = false;
    const topics = new Set(pending);
    pending.clear();
    for (const fn of listeners) fn(topics);
  });
}

export async function loadSync() {
  try {
    state.sync = await api("/api/sync");
    notify("sync");
  } catch {
    // The sync view reports its own errors.
  }
}

export async function loadItems(jobId) {
  const job = await api(`/api/jobs/${jobId}`);
  state.jobs.set(job.id, stripItems(job));
  state.items.set(job.id, new Map(job.items.map((item) => [item.id, item])));
  notify("items");
}

function stripItems(job) {
  const { items, ...rest } = job;
  return rest;
}

const OPEN_ITEM = new Set(["pending", "running"]);

export function connect() {
  const source = new EventSource("/api/events");
  const on = (name, fn) =>
    source.addEventListener(name, (event) => fn(JSON.parse(event.data)));

  on("snapshot", (data) => {
    state.online = true;
    state.jobs = new Map(data.jobs.map((job) => [job.id, job]));
    state.live = data.live;
    state.session = data.session;
    for (const jobId of state.items.keys()) loadItems(jobId).catch(() => {});
    loadSync();
    notify("sync_reload");
    notify("jobs");
    notify("session");
    notify("online");
  });
  on("job", (job) => {
    state.jobs.set(job.id, job);
    notify("jobs");
  });
  on("item", (item) => {
    const items = state.items.get(item.job_id);
    if (items) items.set(item.id, item);
    if (!OPEN_ITEM.has(item.status)) delete state.live[item.id];
    notify("items");
  });
  on("progress", (batch) => {
    Object.assign(state.live, batch);
    notify("progress");
  });
  on("sync", (overview) => {
    state.sync = overview;
    notify("sync");
  });
  on("spotify", (status) => {
    state.spotify = status;
    notify("spotify");
  });
  on("sync_track", (row) => {
    if (state.syncUpdates) state.syncUpdates.push(row);
    notify("sync_tracks");
  });
  on("sync_reload", () => notify("sync_reload"));
  on("session", (session) => {
    state.session = session;
    notify("session");
  });
  on("job_deleted", ({ id }) => {
    state.jobs.delete(id);
    state.items.delete(id);
    notify("jobs");
  });
  on("jobs_cleared", async () => {
    const jobs = await api("/api/jobs?limit=100");
    state.jobs = new Map(jobs.map((job) => [job.id, job]));
    for (const id of [...state.items.keys()]) if (!state.jobs.has(id)) state.items.delete(id);
    notify("jobs");
  });
  source.onerror = () => {
    if (state.online) {
      state.online = false;
      notify("online");
    }
  };
}

/** Fraction 0..1 of a job, counting partial progress of running items. */
export function jobProgress(job) {
  if (!job.total) return job.status === "done" ? 1 : 0;
  let done = job.total - (job.remaining || 0);
  for (const live of Object.values(state.live)) {
    if (live.job_id === job.id && live.percent != null) done += live.percent / 100;
  }
  return Math.min(1, done / job.total);
}

export const activeJobCount = () =>
  [...state.jobs.values()].filter((job) => job.status === "queued" || job.status === "running").length;
