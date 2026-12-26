// JSON calls to the local server. Every write carries X-Tunesync, which
// the server requires so other websites cannot drive it (see app.py).

export async function api(path, { method = "GET", body, signal } = {}) {
  const options = { method, headers: {}, signal };
  if (method !== "GET") options.headers["X-Tunesync"] = "1";
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }
  if (!response.ok) {
    const detail = data && data.detail;
    const message =
      typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((e) => e.msg).join("；")
          : `HTTP ${response.status}`;
    throw new Error(message);
  }
  return data;
}

export const enqueue = (inputs, hints) =>
  api("/api/jobs", { method: "POST", body: { inputs, hints } });
