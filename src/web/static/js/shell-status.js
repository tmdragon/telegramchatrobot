// shell-status.js：外壳（/shell）顶部状态栏的行为。
//
// 壳里的页面把自带的状态栏藏掉了（见 app.css 的 .is-framed），所以「上次刷新 /
// 手动刷新 / 自动刷新 / 错误计数」由壳代为显示与操作 —— 但**只作用于当前页签**：
//   - 手动刷新：只给当前页签那个 iframe 派 cgr:shell-manual-refresh（页面里
//     auto-refresh.js 收到后照旧 POST /api/refresh 并 reload 自己那个 iframe）；
//   - 自动刷新开关：写 localStorage（页面里读的是同一个 key），后台页签本来就停着表；
//   - 上次刷新 / 错误计数：从当前页签的页面里读出来显示。

const AUTO_KEY = "cgr.autoRefresh";

function _isAutoOn() {
  return localStorage.getItem(AUTO_KEY) !== "false";
}

function _formatLocal(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function _dispatch(tab, type, detail) {
  try {
    const doc = tab?.frame?.contentDocument;
    if (!doc) return false;
    doc.dispatchEvent(new CustomEvent(type, { detail }));
    return true;
  } catch (_) {
    return false;
  }
}

/**
 * @param {{getActiveTab: () => object|null, getTabs: () => object[]}} api
 * @returns {{render: () => void}}
 */
export function mountShellStatus(api) {
  const manualBtn = document.querySelector('[data-action="manual-refresh"]');
  const toggleBtn = document.querySelector('[data-action="auto-refresh-toggle"]');
  const toggleState = toggleBtn?.querySelector("[data-auto-refresh-state]");
  const errBtn = document.querySelector('[data-action="show-errors"]');
  const lastRefreshEl = document.querySelector("[data-last-refresh]");

  if (manualBtn) {
    manualBtn.addEventListener("click", () => {
      const tab = api.getActiveTab();
      if (!tab) return;
      manualBtn.disabled = true;
      // 页面那边是 POST + reload 自己那个 iframe；这里等它重新加载完再放开按钮。
      const done = () => { manualBtn.disabled = false; };
      tab.frame.addEventListener("load", done, { once: true });
      setTimeout(done, 15000);
      _dispatch(tab, "cgr:shell-manual-refresh");
    });
  }

  if (toggleBtn) {
    toggleBtn.addEventListener("click", () => {
      const next = !_isAutoOn();
      try { localStorage.setItem(AUTO_KEY, String(next)); } catch (_) { /* 忽略 */ }
      api.getTabs().forEach((tab) => _dispatch(tab, "cgr:shell-auto-refresh", { enabled: next }));
      render();
    });
  }

  if (errBtn) {
    errBtn.addEventListener("click", () => {
      const tab = api.getActiveTab();
      const recent = (tab && tab.errors && tab.errors.recent) || [];
      const lines = recent.map((e) => `${e.at}: ${e.reason}`).join("\n");
      window.alert(`最近错误:\n${lines || "(无)"}`);
    });
  }

  function render() {
    const tab = api.getActiveTab();

    if (lastRefreshEl) {
      let iso = "";
      try {
        iso = tab?.frame?.contentDocument
          ?.querySelector("[data-last-refresh]")?.getAttribute("data-last-refresh") || "";
      } catch (_) { /* 忽略 */ }
      lastRefreshEl.setAttribute("data-last-refresh", iso);
      lastRefreshEl.textContent = _formatLocal(iso);
      lastRefreshEl.title = iso ? `服务器时间: ${_formatLocal(iso)} (${iso})` : "";
    }

    if (toggleBtn) {
      const on = _isAutoOn();
      if (toggleState) toggleState.textContent = on ? "⏸ 自动刷新:开" : "▶ 自动刷新:关";
      toggleBtn.setAttribute("aria-pressed", String(on));
    }

    if (errBtn) {
      const count = (tab && tab.errors && tab.errors.count) || 0;
      errBtn.hidden = count === 0;
      errBtn.dataset.errorCount = String(count);
      const txt = errBtn.querySelector("[data-error-count-text]");
      if (txt) txt.textContent = String(count);
    }
  }

  render();
  return { render };
}
