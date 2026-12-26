// Display text for server-side enums.

export const JOB_STATUS = {
  queued: "等候中",
  running: "下載中",
  done: "已完成",
  failed: "發生錯誤",
  cancelled: "已取消",
};

export const ITEM_STATUS = {
  pending: "等候中",
  running: "處理中",
  downloaded: "已下載",
  overwritten: "已覆寫",
  skipped: "已存在",
  unavailable: "無法取得",
  failed: "失敗",
  cancelled: "已取消",
};

export const STAGE = {
  waiting: "準備中",
  fetching_tags: "讀取中繼資料",
  fetching_streams: "取得串流",
  fetching_decryption_keys: "取得金鑰",
  downloading: "下載中",
  muxing: "封裝中",
  tagging: "寫入標籤",
  publishing: "儲存檔案",
  saving_cover: "儲存封面",
  saving_lyrics: "儲存歌詞",
  updating_database: "更新索引",
  updating_playlist: "更新播放清單",
  completed: "已完成",
};

export const KIND = {
  song: "歌曲",
  album: "專輯",
  playlist: "播放清單",
  "music-video": "MV",
  "uploaded-video": "影片",
  artist: "演出者",
  isrc: "ISRC",
  spotify: "Spotify",
};

// In workflow order: what needs a decision, what is ready, what is done,
// then the exceptions.
export const SYNC_TABS = [
  ["review", "待確認"],
  ["to_download", "待下載"],
  ["downloaded", "已入庫"],
  ["missing", "檔案缺漏"],
  ["not_on_am", "無對應曲目"],
  ["pending", "待比對"],
  ["error", "比對失敗"],
  ["discarded", "已捨棄"],
];

export const SYNC_STAGES = {
  reading: "讀取 Spotify 播放清單",
  scanning: "掃描盤點資料夾",
  matching: "比對 Apple Music",
};

export const SOURCE_ROLES = {
  download: { label: "下載", hint: "比對 Apple Music，配對成功的曲目排入下載。" },
  reference: { label: "核對", hint: "僅核對盤點資料夾中是否已有，不下載。曲目只讀取一次。" },
};

export const SEARCH_TABS = [
  ["songs", "歌曲"],
  ["albums", "專輯"],
  ["playlists", "播放清單"],
  ["music-videos", "MV"],
];

export const TRAITS = {
  "hi-res-lossless": "Hi-Res",
  lossless: "Lossless",
  atmos: "Atmos",
};

export const SONG_CODECS = {
  aac: "AAC 256 kbps",
  "aac-he": "HE-AAC 64 kbps",
  "aac-binaural": "AAC 雙耳",
  "aac-downmix": "AAC 混縮",
  "aac-he-binaural": "HE-AAC 雙耳",
  "aac-he-downmix": "HE-AAC 混縮",
  "aac-web": "AAC（網頁串流）",
  "aac-he-web": "HE-AAC（網頁串流）",
  atmos: "Dolby Atmos",
  ac3: "Dolby Digital AC-3",
  alac: "ALAC 無損（自動選擇最高規格）",
  "alac-lossless": "ALAC 無損 ≤48kHz",
  "alac-hires": "ALAC Hi-Res >48kHz",
};

export const ARTIST_CATEGORIES = {
  "main-albums": "主要專輯",
  "compilation-albums": "合輯",
  "live-albums": "現場專輯",
  "singles-eps": "單曲與 EP",
  "all-albums": "全部專輯",
  "top-songs": "熱門歌曲",
  "music-videos": "MV",
};
