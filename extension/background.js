// Beam extension: watches the network requests of each tab, picks out real videos
// (HLS/DASH playlists, MP4/WebM files, subtitle files) together with the headers the
// site used, and hands them to the Beam app on the Mac.

const VIDEO_EXT = /\.(m3u8|mpd|mp4|m4v|webm|mkv|mov)(\?|#|$)/i;
const SUB_EXT = /\.(vtt|srt)(\?|#|$)/i;
const SEGMENT = /\.(ts|m4s|aac|cmfv|cmfa|m4a|mp3)(\?|#|$)|\/(seg|segment|chunk|frag)[-_]?\d+/i;
const KEEP = ["referer", "origin", "cookie", "user-agent", "authorization"];
const MIN_FILE = 2 * 1024 * 1024; // ignore tiny clips (ads, previews, thumbnails)

let tabs = {};            // tabId -> {url, title, items: {url: item}, children: [urls]}
const reqHeaders = new Map(); // requestId -> headers

chrome.storage.session.get("tabs").then(r => { if (r.tabs) tabs = { ...r.tabs, ...tabs }; });
const save = () => chrome.storage.session.set({ tabs }).catch(() => {});

async function beamBase() {
  const { port } = await chrome.storage.local.get("port");
  return `http://127.0.0.1:${port || 8765}`;
}

function kindOf(url, ct) {
  ct = (ct || "").toLowerCase();
  if (/mpegurl/.test(ct) || /\.m3u8(\?|#|$)/i.test(url)) return "hls";
  if (/dash\+xml/.test(ct) || /\.mpd(\?|#|$)/i.test(url)) return "dash";
  if (/text\/vtt|x-subrip/.test(ct) || SUB_EXT.test(url)) return "sub";
  if (/^video\/(mp4|webm|x-matroska|quicktime|x-m4v)/.test(ct) || VIDEO_EXT.test(url)) return "file";
  return null;
}

chrome.webRequest.onBeforeSendHeaders.addListener(d => {
  if (d.tabId < 0) return;
  const h = {};
  for (const x of d.requestHeaders || []) if (KEEP.includes(x.name.toLowerCase())) h[x.name] = x.value;
  if (!h.Referer && !h.referer && d.initiator) h.Referer = d.initiator + "/";
  reqHeaders.set(d.requestId, h);
  if (reqHeaders.size > 3000) reqHeaders.delete(reqHeaders.keys().next().value);
}, { urls: ["<all_urls>"], types: ["media", "xmlhttprequest", "other", "object"] }, ["requestHeaders", "extraHeaders"]);

chrome.webRequest.onHeadersReceived.addListener(d => {
  const headers = reqHeaders.get(d.requestId) || {};
  reqHeaders.delete(d.requestId);
  if (d.tabId < 0 || d.statusCode >= 400) return;
  const get = n => (d.responseHeaders || []).find(x => x.name.toLowerCase() === n)?.value || "";
  const ct = get("content-type");
  if (/^video\/(mp2t|iso\.segment)/i.test(ct)) return;
  const kind = kindOf(d.url, ct);
  if (!kind) return;
  if (kind === "file" && SEGMENT.test(d.url)) return;
  let size = +get("content-length") || 0;
  const cr = get("content-range").match(/\/(\d+)$/);
  if (cr) size = +cr[1];
  if (kind === "file" && size && size < MIN_FILE) return;
  addItem(d.tabId, { url: d.url, kind, contentType: ct, size, headers });
}, { urls: ["<all_urls>"], types: ["media", "xmlhttprequest", "other", "object"] }, ["responseHeaders"]);

async function addItem(tabId, item) {
  const t = tabs[tabId] || (tabs[tabId] = { items: {}, children: [] });
  const key = item.url.split("#")[0];
  if (t.items[key] || t.children.includes(key)) return;
  item.url = key;
  try {
    const tab = await chrome.tabs.get(tabId);
    t.url = tab.url; t.title = tab.title;
  } catch (e) {}
  if (item.kind === "hls") {
    // label playlists and hide the per-quality ones that belong to a master playlist
    try {
      const text = await (await fetch(key, { credentials: "include" })).text();
      if (/#EXT-X-STREAM-INF/.test(text)) {
        item.label = "All qualities (master playlist)";
        const kids = text.split("\n").map(l => l.trim()).filter(l => l && !l.startsWith("#")).map(l => new URL(l, key).href);
        const media = [...text.matchAll(/URI="([^"]+)"/g)].map(m => new URL(m[1], key).href);
        t.children.push(...kids, ...media);
        for (const k of [...kids, ...media]) delete t.items[k];
        const res = [...text.matchAll(/RESOLUTION=\d+x(\d+)/g)].map(m => +m[1]);
        if (res.length) item.label = `All qualities, up to ${Math.max(...res)}p`;
      } else if (/#EXT-X-TARGETDURATION/.test(text)) {
        item.label = "Single-quality playlist";
      }
    } catch (e) {}
  }
  t.items[key] = item;
  updateBadge(tabId);
  save();
  // let the Beam app know so the phone/Mac panel can list it too
  try {
    await fetch(`${await beamBase()}/api/web/capture`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ page_url: t.url || "", page_title: t.title || "", items: [item] })
    });
  } catch (e) { /* Beam not running – popup will say so */ }
}

function updateBadge(tabId) {
  const t = tabs[tabId];
  const n = t ? Object.values(t.items).filter(i => i.kind !== "sub").length : 0;
  chrome.action.setBadgeText({ tabId, text: n ? String(n) : "" });
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#2d7fd1" });
}

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (info.url && tabs[tabId] && tabs[tabId].url && new URL(info.url).pathname !== new URL(tabs[tabId].url).pathname) {
    delete tabs[tabId]; updateBadge(tabId); save();
  }
  if (info.title && tabs[tabId]) tabs[tabId].title = info.title;
});
chrome.tabs.onRemoved.addListener(tabId => { delete tabs[tabId]; save(); });

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg.type === "list") reply(tabs[msg.tabId] || null);
  return false;
});
