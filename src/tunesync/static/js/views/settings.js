import { api } from "../api.js";
import { h, replace, toast } from "../dom.js";
import { ARTIST_CATEGORIES, SONG_CODECS } from "../labels.js";
import { state } from "../state.js";

const AUTH_KEYS = new Set([
  "auth_mode", "cookies_path", "media_user_token", "wrapper_url",
  "storefront", "language", "drm_backend", "device_path",
]);

const LAYOUTS = {
  albums: {
    label: "依專輯分資料夾",
    hint: "演出者/專輯/01 曲名.m4a（gamdl 預設）",
    values: {
      album_folder_template: "{album_artist}/{album}",
      compilation_folder_template: "Compilations/{album}",
      no_album_folder_template: "{artist}/Unknown Album",
      single_disc_file_template: "{track:02d} {title}",
      multi_disc_file_template: "{disc}-{track:02d} {title}",
      no_album_file_template: "{title}",
    },
  },
  flat: {
    label: "單一層級",
    hint: "演出者 - 曲名.m4a，適用於 DJ 軟體",
    values: {
      album_folder_template: "",
      compilation_folder_template: "",
      no_album_folder_template: "",
      single_disc_file_template: "{artist} - {title}",
      multi_disc_file_template: "{artist} - {title}",
      no_album_file_template: "{artist} - {title}",
    },
  },
};

const TEMPLATE_FIELDS = [
  ["album_folder_template", "專輯資料夾"],
  ["compilation_folder_template", "合輯資料夾"],
  ["no_album_folder_template", "無專輯資料夾"],
  ["single_disc_file_template", "檔名（單張 CD）"],
  ["multi_disc_file_template", "檔名（多張 CD）"],
  ["no_album_file_template", "檔名（無專輯）"],
  ["playlist_folder_template", "播放清單資料夾"],
  ["playlist_file_template", "播放清單檔名"],
];

const PLACEHOLDERS =
  "{title} {artist} {album} {album_artist} {track:02d} {disc} {date:%Y} {composer} {playlist_title} {playlist_artist} {playlist_track} {title_id} {album_id}";

const LYRICS_FORMATS = {
  lrc: "LRC（逐行）",
  "enhanced-lrc": "LRC（逐字，若有）",
  srt: "SRT 字幕",
  ttml: "TTML",
  "enhanced-ttml": "TTML（逐字）",
  text: "純文字",
};

export default function settingsView(root) {
  let original = null;
  let draft = null;
  let opts = null;
  let token = ""; // typed by the user; the server never sends the stored one
  let clearToken = false;
  let saving = false;
  let testing = false;
  let testResult = null;

  const form = h("form.settings", { onsubmit: (e) => { e.preventDefault(); save(); } });
  const saveBar = h("div.save-bar");
  root.append(h("div.view-header", null, h("h1", null, "設定")), form, saveBar);

  const clone = (value) => JSON.parse(JSON.stringify(value));

  async function load() {
    try {
      const data = await api("/api/settings");
      original = data.settings;
      draft = clone(original);
      opts = data.options;
      render();
    } catch (e) {
      replace(form, h("div.notice.notice-error", null, e.message));
    }
  }

  function changedKeys() {
    if (!draft) return [];
    const keys = Object.keys(draft).filter(
      (k) => k !== "has_media_user_token" && JSON.stringify(draft[k]) !== JSON.stringify(original[k]),
    );
    if (token || clearToken) keys.push("media_user_token");
    return keys;
  }

  function set(key, value, { rerender = false } = {}) {
    draft[key] = value;
    renderSaveBar();
    if (rerender) render();
  }

  async function save() {
    const keys = changedKeys();
    if (!keys.length || saving) return;
    saving = true;
    renderSaveBar();
    const body = {};
    for (const key of keys) body[key] = key === "media_user_token" ? (clearToken ? "" : token) : draft[key];
    try {
      const data = await api("/api/settings", { method: "PUT", body });
      original = data.settings;
      draft = clone(original);
      token = "";
      clearToken = false;
      toast("已儲存設定");
      if (data.changed.some((k) => AUTH_KEYS.has(k))) testConnection();
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
    saving = false;
    render();
  }

  function revert() {
    draft = clone(original);
    token = "";
    clearToken = false;
    render();
  }

  async function testConnection() {
    testing = true;
    testResult = null;
    render();
    try {
      testResult = await api("/api/session/connect", { method: "POST" });
    } catch (e) {
      testResult = { connected: false, error: e.message };
    }
    testing = false;
    render();
  }

  async function pick(kind, key) {
    try {
      const { path } = await api("/api/pick", { method: "POST", body: { kind } });
      if (path) set(key, path, { rerender: true });
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
  }

  async function uploadCookies(file) {
    if (!file) return;
    try {
      const content = await file.text();
      const data = await api("/api/settings/cookies", { method: "POST", body: { content } });
      // Keep unrelated unsaved edits; take the two fields the server set.
      for (const key of ["cookies_path", "auth_mode"]) {
        original[key] = data.settings[key];
        draft[key] = data.settings[key];
      }
      toast("已匯入 cookies.txt");
      testConnection();
    } catch (e) {
      toast(e.message, { kind: "error" });
    }
  }

  // ---- controls ----------------------------------------------------------

  const id = (key) => `f-${key}`;

  function field(key, label, control, help) {
    return h("div.field", null,
      h("label.field-label", { for: id(key) }, label),
      control,
      help && h("div.field-help", null, help),
    );
  }

  function text(key, attrs = {}) {
    return h("input.input", {
      id: id(key),
      type: "text",
      value: draft[key] ?? "",
      spellcheck: "false",
      autocomplete: "off",
      oninput: (e) => set(key, e.target.value),
      ...attrs,
    });
  }

  function number(key, { min, max, nullable = false } = {}) {
    return h("input.input.input-number", {
      id: id(key),
      type: "number",
      min,
      max,
      value: draft[key] ?? "",
      placeholder: nullable ? "不限" : "",
      oninput: (e) => {
        const raw = e.target.value.trim();
        set(key, raw === "" ? (nullable ? null : original[key]) : Number(raw));
      },
    });
  }

  function select(key, choices, { rerender = false, parse = (v) => v } = {}) {
    return h("select.input", {
      id: id(key),
      onchange: (e) => set(key, parse(e.target.value), { rerender }),
    }, Object.entries(choices).map(([value, label]) =>
      h("option", { value, selected: String(draft[key]) === value }, label)));
  }

  function toggle(key, label, help, { rerender = false } = {}) {
    return h("label.switch-row", { for: id(key) },
      h("input.switch-input", {
        id: id(key),
        type: "checkbox",
        checked: Boolean(draft[key]),
        onchange: (e) => set(key, e.target.checked, { rerender }),
      }),
      h("span.switch", { "aria-hidden": "true" }),
      h("span.switch-text", null, label, help && h("small", null, help)),
    );
  }

  function segmented(key, choices) {
    return h("div.segmented", { role: "radiogroup", id: id(key) },
      Object.entries(choices).map(([value, label]) =>
        h("button", {
          type: "button",
          role: "radio",
          "aria-checked": String(draft[key] === value),
          class: draft[key] === value ? "active" : null,
          onclick: () => set(key, value, { rerender: true }),
        }, label)));
  }

  function pathInput(key, kind, attrs = {}) {
    return h("div.input-group", null,
      text(key, attrs),
      h("button.btn.btn-ghost", { type: "button", onclick: () => pick(kind, key) }, "選擇…"),
    );
  }

  function checkGrid(key, choices) {
    const chosen = new Set(draft[key]);
    return h("div.check-grid", { id: id(key) },
      Object.entries(choices).map(([value, label]) =>
        h("label.check", null,
          h("input", {
            type: "checkbox",
            checked: chosen.has(value),
            onchange: (e) => {
              const next = new Set(draft[key]);
              if (e.target.checked) next.add(value);
              else next.delete(value);
              set(key, Object.keys(choices).filter((v) => next.has(v)));
            },
          }),
          h("span", null, label))));
  }

  function priorityList(key, all, labels) {
    const list = draft[key];
    const move = (from, to) => {
      const next = [...list];
      next.splice(to, 0, next.splice(from, 1)[0]);
      set(key, next, { rerender: true });
    };
    const remaining = all.filter((c) => !list.includes(c));
    return h("div.priority", { id: id(key) },
      list.map((codec, i) =>
        h("div.priority-item", null,
          h("span.priority-rank", null, i + 1),
          h("span.priority-name", null, labels[codec] || codec, h("code", null, codec)),
          h("button.icon-btn", { type: "button", title: "上移", "aria-label": "上移", disabled: i === 0, onclick: () => move(i, i - 1) }, h("span.icon.icon-chevron.up")),
          h("button.icon-btn", { type: "button", title: "下移", "aria-label": "下移", disabled: i === list.length - 1, onclick: () => move(i, i + 1) }, h("span.icon.icon-chevron")),
          h("button.icon-btn", { type: "button", title: "移除", "aria-label": "移除", disabled: list.length === 1, onclick: () => set(key, list.filter((c) => c !== codec), { rerender: true }) }, h("span.icon.icon-close")),
        )),
      remaining.length > 0 &&
        h("select.input.input-small", {
          "aria-label": "加入備援格式",
          onchange: (e) => e.target.value && set(key, [...list, e.target.value], { rerender: true }),
        },
        h("option", { value: "" }, "＋ 加入備援格式…"),
        remaining.map((c) => h("option", { value: c }, labels[c] || c))),
    );
  }

  function coverSize(key) {
    return h("div.input-group", null,
      h("input.input.input-number", {
        id: id(key),
        type: "number",
        min: 100,
        max: 10000,
        step: 100,
        disabled: draft[key] === "max",
        value: draft[key] === "max" ? "" : draft[key],
        oninput: (e) => e.target.value && set(key, Number(e.target.value)),
      }),
      h("label.check", null,
        h("input", { type: "checkbox", checked: draft[key] === "max", onchange: (e) => set(key, e.target.checked ? "max" : 1200, { rerender: true }) }),
        h("span", null, "最大")),
    );
  }

  // ---- sections ----------------------------------------------------------

  function card(title, description, ...children) {
    return h("section.card-panel", null,
      h("header", null, h("h2", null, title), description && h("p", null, description)),
      children);
  }

  function connectionStatus() {
    const s = testResult || state.session || {};
    let body;
    if (testing) body = [h("span.spinner"), "正在連線 Apple Music…"];
    else if (s.connected)
      body = [
        h("span.dot.dot-ok"),
        h("span", null, h("strong", null, "連線成功"),
          ` · 地區 ${String(s.storefront || "").toUpperCase()}`,
          s.active_subscription ? " · 訂閱有效" : " · 訂閱狀態未確認（可能無法下載）",
          s.wrapper ? " · 透過 Wrapper" : ""),
      ];
    else if (s.error) body = [h("span.dot.dot-error"), h("span", null, h("strong", null, "連線失敗："), s.error)];
    else body = [h("span.dot.dot-idle"), h("span", null, "尚未連線")];
    const dirtyAuth = changedKeys().some((k) => AUTH_KEYS.has(k));
    return h("div.connection", null,
      h("div.connection-status", null, body),
      h("button.btn.btn-small", {
        type: "button",
        disabled: testing,
        onclick: () => (dirtyAuth ? save() : testConnection()),
      }, dirtyAuth ? "儲存並測試" : "測試連線"),
    );
  }

  function authSection() {
    const mode = draft.auth_mode;
    const fileInput = h("input", {
      type: "file",
      accept: ".txt,text/plain",
      hidden: true,
      onchange: (e) => uploadCookies(e.target.files[0]),
    });
    return card("Apple Music 帳號", "須具備有效的 Apple Music 訂閱。驗證資訊僅儲存於本機。",
      connectionStatus(),
      field("auth_mode", "驗證方式", segmented("auth_mode", {
        cookies: "Cookies 檔",
        "media-user-token": "Media User Token",
        wrapper: "Wrapper",
      })),
      mode === "cookies" && [
        field("cookies_path", "cookies.txt",
          h("div.input-group", null,
            text("cookies_path", { placeholder: "/path/to/cookies.txt" }),
            h("button.btn.btn-ghost", { type: "button", onclick: () => pick("cookies", "cookies_path") }, "選擇…"),
            h("button.btn", { type: "button", onclick: () => fileInput.click() }, "匯入檔案"),
            fileInput),
          h("span", null,
            "於瀏覽器登入 ", h("a", { href: "https://music.apple.com", target: "_blank", rel: "noopener" }, "music.apple.com"),
            " 後，以「Get cookies.txt LOCALLY」(Chrome) 或「Export Cookies」(Firefox) 匯出 Netscape 格式。「匯入檔案」會將副本存於 ~/.tunesync，僅限本人讀取。")),
      ],
      mode === "media-user-token" &&
        field("media_user_token", "Media User Token",
          h("div.input-group", null,
            h("input.input", {
              id: id("media_user_token"),
              type: "password",
              autocomplete: "off",
              value: token,
              placeholder: original.has_media_user_token && !clearToken ? "已設定（留空表示不變）" : "貼上 media-user-token",
              oninput: (e) => { token = e.target.value.trim(); clearToken = false; renderSaveBar(); },
            }),
            original.has_media_user_token && !clearToken &&
              h("button.btn.btn-ghost", { type: "button", onclick: () => { clearToken = true; token = ""; render(); } }, "清除")),
          "music.apple.com 的 media-user-token Cookie 值，請比照密碼妥善保管。"),
      mode === "wrapper" &&
        field("wrapper_url", "Wrapper 網址", text("wrapper_url", { placeholder: "http://127.0.0.1:8080" }),
          "Wrapper-v2 1.x 服務位址，須先於 Wrapper 完成 Apple ID 登入。ALAC 無損格式通常須透過 Wrapper。"),
      h("div.field-row", null,
        field("storefront", "地區", text("storefront", { placeholder: "自動", maxlength: 2, style: { width: "6em" } }), "兩碼國家代碼（如 tw、us、jp）；留空則使用帳號地區"),
        field("language", "中繼資料語言", text("language", { placeholder: "en-US", style: { width: "8em" } }), "例如 zh-TW、en-US、ja-JP"),
      ),
    );
  }

  function syncSection() {
    return card("Spotify 同步", "適用於長時間運作的主機；僅在已連結 Spotify 且設有來源播放清單時執行。",
      toggle("auto_sync", "自動同步", "定期讀取來源播放清單、掃描盤點資料夾並比對 Apple Music", { rerender: true }),
      draft.auto_sync && h("div.field-row", null,
        field("auto_sync_minutes", "同步間隔（分鐘）", number("auto_sync_minutes", { min: 15, max: 1440 }), "15–1440 分鐘")),
      draft.auto_sync && toggle("auto_download", "同步後自動下載",
        "自動下載「待下載」中已確定的配對；待確認的配對仍須手動確認。關閉時僅同步。"),
    );
  }

  function outputSection() {
    const layout = Object.entries(LAYOUTS).find(([, preset]) =>
      Object.entries(preset.values).every(([k, v]) => draft[k] === v))?.[0];
    return card("儲存位置與命名", null,
      field("output_dir", "下載資料夾", pathInput("output_dir", "folder")),
      field("library_dir", "盤點資料夾", pathInput("library_dir", "folder", { placeholder: "未設定" }),
        "Spotify 同步會掃描此資料夾（含子資料夾）中的音樂檔，以判斷曲目是否已在曲庫中。僅讀取，不修改或移動檔案。"),
      h("div.field", null,
        h("div.field-label", null, "資料夾結構"),
        h("div.presets", null,
          Object.entries(LAYOUTS).map(([key, preset]) =>
            h("button.preset", {
              type: "button",
              class: layout === key ? "active" : null,
              "aria-pressed": String(layout === key),
              onclick: () => { Object.assign(draft, preset.values); render(); },
            }, h("strong", null, preset.label), h("small", null, preset.hint))),
          h("div.preset.preset-static", { class: layout ? null : "active" },
            h("strong", null, "自訂"), h("small", null, "於下方調整樣板")),
        ),
      ),
      h("details.details", { open: !layout },
        h("summary", null, "命名樣板"),
        h("div.template-grid", null, TEMPLATE_FIELDS.map(([key, label]) => field(key, label, text(key, { placeholder: "（不建立資料夾）" })))),
        h("div.field-help", null, "可用欄位：", h("code", null, PLACEHOLDERS), "。資料夾樣板留空則不建立該層。"),
        field("truncate", "檔名長度上限", number("truncate", { min: 1, nullable: true }), "超出則截斷；留空為不限"),
      ),
    );
  }

  function qualitySection() {
    return card("音質與下載", "依序嘗試，採用第一個可用的格式。",
      field("song_codec_priority", "歌曲格式", priorityList("song_codec_priority", opts.song_codecs, SONG_CODECS),
        "AAC 256 最穩定。未使用 Wrapper 時 ALAC 常無法取得授權，建議保留 AAC 作為備援。"),
      field("music_video_codec_priority", "MV 影像格式", priorityList("music_video_codec_priority", opts.music_video_codecs, { h264: "H.264", h265: "H.265 (HEVC)" })),
      h("div.field-row", null,
        field("max_height", "MV 最高解析度", select("max_height", { 480: "480p", 720: "720p", 1080: "1080p", 1440: "1440p", 2160: "2160p (4K)" }, { parse: Number }),
          "高於 1080p 須使用 L1 等級的 DRM 裝置"),
        field("music_video_container", "MV 容器", select("music_video_container", { m4v: ".m4v", mp4: ".mp4" })),
      ),
      h("div.field-row", null,
        field("concurrent_downloads", "同時下載數", number("concurrent_downloads", { min: 1, max: 8 })),
        field("segment_concurrency", "每首分段連線數", number("segment_concurrency", { min: 1, max: 32 })),
      ),
      toggle("overwrite", "覆寫既有檔案", "關閉時略過已存在的檔案"),
      toggle("use_album_date", "使用專輯發行日期", "以 iTunes 的專輯日期取代單曲日期"),
    );
  }

  function metadataSection() {
    return card("標籤、封面與歌詞", null,
      toggle("tag", "寫入中繼資料標籤", "曲名、演出者、專輯、封面等", { rerender: true }),
      draft.tag &&
        h("details.details", null,
          h("summary", null, `排除的標籤欄位${draft.exclude_tags.length ? `（${draft.exclude_tags.length}）` : ""}`),
          checkGrid("exclude_tags", Object.fromEntries(opts.tag_names.map((t) => [t, t])))),
      h("div.field-row", null,
        field("embedded_cover_size", "內嵌封面尺寸", coverSize("embedded_cover_size")),
        field("cover_format", "封面格式", select("cover_format", { jpg: "JPG", png: "PNG" })),
      ),
      toggle("save_cover", "另存封面圖檔", "每張專輯產生一個 Cover.jpg", { rerender: true }),
      draft.save_cover && field("file_cover_size", "封面圖檔尺寸", coverSize("file_cover_size")),
      toggle("save_lyrics", "另存歌詞檔", "與音檔並存的獨立歌詞檔；內嵌歌詞不受影響", { rerender: true }),
      h("div.field-row", null,
        draft.save_lyrics && field("lyrics_file_format", "歌詞檔格式", select("lyrics_file_format", LYRICS_FORMATS)),
        field("embedded_lyrics_format", "內嵌歌詞格式", select("embedded_lyrics_format", LYRICS_FORMATS)),
      ),
      toggle("save_playlist", "下載播放清單時產生 .m3u8"),
      field("date_tag_template", "日期標籤格式", text("date_tag_template", { style: { width: "16em" } }), "strftime 格式，例如 %Y 僅寫入年份"),
    );
  }

  function advancedSection() {
    return card("進階", null,
      field("artist_auto_select", "演出者連結下載範圍", checkGrid("artist_auto_select", ARTIST_CATEGORIES),
        "貼上演出者頁面連結時下載的類別；全部不勾選則不接受演出者連結。"),
      h("div.field-row", null,
        field("drm_backend", "DRM", select("drm_backend", { widevine: "Widevine（內建 L3）", playready: "PlayReady" }, { rerender: true })),
        field("device_path", draft.drm_backend === "playready" ? "裝置檔 (.prd)" : "自訂裝置檔 (.wvd)",
          pathInput("device_path", "device", { placeholder: draft.drm_backend === "playready" ? "必填" : "留空使用內建" })),
      ),
      field("temp_path", "暫存資料夾", pathInput("temp_path", "folder", { placeholder: "預設" })),
      toggle("use_database", "使用 gamdl 媒體索引", "記錄已下載的檔案，避免重複連線檢查（~/.tunesync/media.sqlite3）"),
    );
  }

  function renderSaveBar() {
    const keys = changedKeys();
    saveBar.classList.toggle("visible", keys.length > 0);
    replace(saveBar,
      h("span", null, `有 ${keys.length} 項變更尚未儲存`),
      h("button.btn.btn-ghost.btn-small", { type: "button", onclick: revert, disabled: saving }, "還原"),
      h("button.btn.btn-primary.btn-small", { type: "button", onclick: save, disabled: saving }, saving ? "儲存中…" : "儲存"),
    );
  }

  function render() {
    if (!draft) {
      replace(form, h("div.empty", null, h("span.spinner"), "載入中…"));
      return;
    }
    replace(form, authSection(), outputSection(), qualitySection(), metadataSection(), syncSection(), advancedSection());
    renderSaveBar();
  }

  render();
  load();
  return {
    update(topics) {
      if (topics.has("session") && !testing && draft) {
        testResult = null;
        const status = form.querySelector(".connection");
        if (status) status.replaceWith(connectionStatus());
      }
    },
  };
}
