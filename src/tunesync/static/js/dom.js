// Tiny DOM builder and formatting helpers.

export function h(tag, attrs, ...children) {
  const [name, ...classes] = tag.split(".");
  const el = document.createElement(name || "div");
  if (classes.length) el.className = classes.join(" ");
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value == null || value === false) continue;
      if (key === "class") el.className = [el.className, value].filter(Boolean).join(" ");
      else if (key.startsWith("on") && typeof value === "function")
        el.addEventListener(key.slice(2).toLowerCase(), value);
      else if (key === "style" && typeof value === "object") Object.assign(el.style, value);
      else if (key === "dataset") Object.assign(el.dataset, value);
      else if (typeof value !== "string" && key in el) el[key] = value;
      else el.setAttribute(key, value === true ? "" : value);
    }
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child == null || child === false) continue;
    el.append(child instanceof Node ? child : String(child));
  }
  return el;
}

export function replace(el, ...children) {
  el.replaceChildren();
  return append(el, children);
}

export function artwork(url, size = "md", label = "") {
  return url
    ? h(`img.art.art-${size}`, { src: url, alt: label, loading: "lazy", decoding: "async" })
    : h(`div.art.art-${size}.art-empty`, { "aria-hidden": "true" });
}

export function duration(ms) {
  if (!ms) return "";
  const total = Math.round(ms / 1000);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = String(total % 60).padStart(2, "0");
  return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${seconds}` : `${minutes}:${seconds}`;
}

export function bytes(n) {
  if (n == null) return "";
  const units = ["B", "KB", "MB", "GB"];
  let value = n;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit >= 2 ? 1 : 0)} ${units[unit]}`;
}

export function speed(bps) {
  return bps ? `${bytes(bps)}/s` : "";
}

export function when(ts) {
  if (!ts) return "";
  const date = new Date(ts * 1000);
  const diff = (Date.now() - date.getTime()) / 1000;
  if (diff < 60) return "剛剛";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分鐘前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小時前`;
  return date.toLocaleDateString("zh-TW", { month: "numeric", day: "numeric" }) +
    " " + date.toLocaleTimeString("zh-TW", { hour: "2-digit", minute: "2-digit", hour12: false });
}

/** A time of day, e.g. "14:30"; prefixed with the date when not today. */
export function clock(ts) {
  if (!ts) return "";
  const date = new Date(ts * 1000);
  const time = date.toLocaleTimeString("zh-TW", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (date.toDateString() === new Date().toDateString()) return time;
  return `${date.toLocaleDateString("zh-TW", { month: "numeric", day: "numeric" })} ${time}`;
}

export function year(dateText) {
  return dateText ? String(dateText).slice(0, 4) : "";
}

let toastTimer = 0;
export function toast(message, { kind = "info", action } = {}) {
  const host = document.getElementById("toasts");
  const node = h(
    `div.toast.toast-${kind}`,
    { role: kind === "error" ? "alert" : "status" },
    h("span", null, message),
    action && h("button.link", { type: "button", onclick: () => { action.run(); node.remove(); } }, action.label),
  );
  host.append(node);
  while (host.children.length > 4) host.firstElementChild.remove();
  setTimeout(() => node.classList.add("leaving"), kind === "error" ? 6000 : 3500);
  setTimeout(() => node.remove(), kind === "error" ? 6400 : 3900);
  clearTimeout(toastTimer);
}

export function debounce(fn, wait) {
  let timer = 0;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

