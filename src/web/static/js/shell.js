// shell.js：内部页签外壳（/shell）的编排。
//
// 每个页面一个 iframe，页签只是 iframe 的显隐开关 —— 页面自己的 DOM、脚本、
// 滚动位置、填了一半的表单都原样留在 iframe 里，切页签不会丢。
// 外壳只做四件事：
//   1. 把左侧菜单点击变成「开页签 / 切回已开的页签」；
//   2. 页签栏（切换 + 单独关闭，见 shell-tabbar.js）；
//   3. 把顶部「手动刷新 / 自动刷新」转给当前页签那一个 iframe（见 shell-status.js）；
//   4. 记住已开的页签与当前页，F5 之后恢复（见 shell-state.js）。
//
// 后台页签不轮询：切走时给 iframe 派 cgr:tab-active {active:false}，
// 页面里的 auto-refresh.js / overview-live.js 收到就停表；切回来只重启计时、
// 不立刻刷（要新数据请点「手动刷新」）。
//
// 页面与外壳同源，所以直接读 iframe 的 location / title、往它的 document 派事件，
// 不需要 postMessage。
//
// 页内跳转默认留在本页签里；唯一的例外是**项目总览**里点项目详情 —— 详情另开新页签，
// 总览页签保持原样（见 shell-links.js）。

import { loadState, normUrl, saveState } from "./shell-state.js";
import { menuLabelFor, menuLinks, renderMenu, renderTabbar } from "./shell-tabbar.js";
import { wireProjectLinks } from "./shell-links.js";
import { mountShellStatus } from "./shell-status.js";

const framesEl = document.getElementById("shell-frames");
const tabsEl = document.getElementById("tabbar-tabs");
const emptyEl = document.getElementById("shell-empty");

/** @type {{id:string,key:string,url:string,title:string,scrollY:number,pendingScrollY:number,errors:object|null,frame:HTMLIFrameElement}[]} */
const tabs = [];
let activeId = null;
let seq = 0;
let statusApi = null;

function _activeTab() {
  return tabs.find((t) => t.id === activeId) || null;
}

function _save() {
  saveState(tabs, activeId);
}

function _captureScroll() {
  for (const tab of tabs) {
    try { tab.scrollY = tab.frame.contentWindow?.scrollY || 0; } catch (_) { /* 未加载/跨源：忽略 */ }
  }
}

/** 把「哪个页签是当前」告诉每个 iframe，并同步样式。 */
function _syncActive() {
  for (const tab of tabs) {
    const active = tab.id === activeId;
    tab.frame.classList.toggle("shell-frame--active", active);
    try {
      tab.frame.contentDocument?.dispatchEvent(
        new CustomEvent("cgr:tab-active", { detail: { active } }));
    } catch (_) { /* iframe 还没加载完 */ }
  }
}

function _onFrameLoad(tab) {
  let loc = "";
  let title = "";
  try {
    const w = tab.frame.contentWindow;
    loc = w.location.pathname + w.location.search;
    title = w.document.title || "";
  } catch (_) { /* 拿不到就沿用上次的值 */ }
  if (loc) tab.url = loc;
  const label = menuLabelFor(tab.url) || title.replace(/\s*—\s*checkGPRobot\s*$/, "").trim();
  if (label) tab.title = label;
  try {
    const doc = tab.frame.contentDocument;
    // 页面自己的状态栏在壳里是藏着的：它的错误计数要透出来给壳显示。
    doc.addEventListener("cgr:errors-changed", (ev) => {
      tab.errors = ev.detail || null;
      _render();
    });
    const st = tab.frame.contentWindow.__cgrErrorState;
    tab.errors = typeof st === "function" ? st() : null;
    // 总览里点项目详情 → 详情另开新页签，总览页签保持原样（见 shell-links.js）。
    wireProjectLinks(doc, {
      isOverview: () => {
        try { return tab.frame.contentWindow.location.pathname === "/"; } catch (_) { return false; }
      },
      openTab: (url) => _open(url),
    });
  } catch (_) { /* 忽略 */ }
  if (tab.pendingScrollY) {
    try { tab.frame.contentWindow.scrollTo(0, tab.pendingScrollY); } catch (_) { /* 忽略 */ }
    tab.pendingScrollY = 0;
  }
  _syncActive();
  _render();
  _save();
}

function _createTab({ key, url, title = "", scrollY = 0, activate = true }) {
  const id = `tab${++seq}`;
  const frame = document.createElement("iframe");
  frame.className = "shell-frame";
  frame.dataset.tabId = id;
  // 同源 iframe 默认就允许剪贴板；显式写上 allow，免得浏览器策略一收紧「打开 VPS」就复制不了。
  frame.setAttribute("allow", "clipboard-write; clipboard-read");
  frame.src = url;
  const tab = {
    id, key: normUrl(key), url: normUrl(url),
    title: title || menuLabelFor(key) || normUrl(url),
    scrollY: scrollY || 0,
    pendingScrollY: scrollY || 0,
    errors: null,
    frame,
  };
  frame.addEventListener("load", () => _onFrameLoad(tab));
  framesEl.appendChild(frame);
  tabs.push(tab);
  if (activate) _activate(id); else _render();
  return tab;
}

function _activate(id, { focus = true } = {}) {
  const tab = tabs.find((t) => t.id === id);
  if (!tab) return;
  if (activeId && activeId !== id) {
    const prev = _activeTab();
    if (prev) { try { prev.scrollY = prev.frame.contentWindow?.scrollY || 0; } catch (_) { /* 忽略 */ } }
  }
  activeId = id;
  _syncActive();
  _render();
  _save();
  if (focus) { try { tab.frame.focus(); } catch (_) { /* 忽略 */ } }
}

function _close(id) {
  const idx = tabs.findIndex((t) => t.id === id);
  if (idx < 0) return;
  const [tab] = tabs.splice(idx, 1);
  tab.frame.remove();
  if (activeId === id) {
    const next = tabs[idx] || tabs[idx - 1];
    activeId = next ? next.id : null;
  }
  _syncActive();
  _render();
  _save();
}

/**
 * 菜单 / ?open= / ?from= 打开一个地址。
 * 1) 已经有页签停在那个地址 → 切过去（不重复开）；
 * 2) 有页签是从那个菜单页开的、但被页内跳转带走了 → 把它导航回菜单页；
 * 3) 都没有 → 新开一个页签。
 */
function _open(url, { activate = true } = {}) {
  const target = normUrl(url);
  const shown = tabs.find((t) => normUrl(t.url) === target);
  if (shown) {
    if (activate) _activate(shown.id);
    return shown;
  }
  const owned = tabs.find((t) => normUrl(t.key) === target);
  if (owned) {
    owned.url = target;
    owned.pendingScrollY = 0;
    owned.frame.src = target;
    if (activate) _activate(owned.id);
    return owned;
  }
  return _createTab({ key: target, url: target, activate });
}

function _render() {
  renderTabbar(tabsEl, tabs, activeId, { onActivate: _activate, onClose: _close });
  if (emptyEl) emptyEl.hidden = tabs.length > 0;
  renderMenu(_activeTab());
  if (statusApi) statusApi.render();
}

function _wireMenu() {
  menuLinks().forEach((a) => {
    a.addEventListener("click", (ev) => {
      if (ev.defaultPrevented) return;
      // Ctrl/Shift/中键 保持浏览器原生行为（新窗口打开独立页面）。
      if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      const href = a.getAttribute("href");
      if (!href) return;
      ev.preventDefault();
      _open(href);
    });
  });
}

function _init() {
  _wireMenu();
  statusApi = mountShellStatus({ getActiveTab: _activeTab, getTabs: () => tabs });

  const saved = loadState();
  if (saved && saved.tabs.length) {
    saved.tabs.forEach((t) => _createTab({
      key: t.key || t.url, url: t.url, title: t.title || "", scrollY: t.scrollY || 0, activate: false,
    }));
    const idx = Math.min(Math.max(Number(saved.active) || 0, 0), tabs.length - 1);
    if (tabs[idx]) _activate(tabs[idx].id, { focus: false });
  }

  const params = new URLSearchParams(window.location.search);
  const open = params.get("open");
  const from = params.get("from");
  const isLocal = (p) => typeof p === "string" && p.startsWith("/") && !p.startsWith("//");
  // from = 从独立页面点菜单进来时「刚才那个页面」：先把它开成后台页签，不让它没掉。
  if (isLocal(from)) _open(from, { activate: false });
  if (isLocal(open)) _open(open);
  if (isLocal(open) || isLocal(from)) {
    // 去掉参数：之后 F5 只按存下来的页签恢复，不再被参数拉回去。
    window.history.replaceState({}, "", "/shell");
  }
  _render();

  // F5 / 关页面前把每个页签的滚动位置记下来。
  window.addEventListener("pagehide", () => { _captureScroll(); _save(); });
  window.addEventListener("beforeunload", () => { _captureScroll(); _save(); });
}

_init();
