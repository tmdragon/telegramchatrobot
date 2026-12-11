// shell-state.js：页签的持久化（localStorage）与地址规范化。
//
// 存的是「开了哪些页签、每个页签现在停在哪个地址、当前是哪个页签」，
// F5 之后外壳照着它把页签原样开回来。

export const STORAGE_KEY = "cgr.shell.v1";

/** 地址规范成 pathname + search（页签之间按这个比较是否同一个页面）。 */
export function normUrl(url) {
  try {
    const u = new URL(url, window.location.origin);
    return u.pathname + u.search;
  } catch (_) {
    return String(url || "");
  }
}

export function loadState() {
  try {
    const raw = JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
    if (!raw || !Array.isArray(raw.tabs)) return null;
    return raw;
  } catch (_) {
    return null;
  }
}

/** @param {{id:string,key:string,url:string,title:string,scrollY:number}[]} tabs */
export function saveState(tabs, activeId) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({
      active: tabs.findIndex((t) => t.id === activeId),
      tabs: tabs.map((t) => ({ key: t.key, url: t.url, title: t.title, scrollY: t.scrollY })),
    }));
  } catch (_) { /* 隐私模式等：存不了就只在本次会话里有效 */ }
}
