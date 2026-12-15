// shell-links.js：外壳接管 iframe 里的部分链接点击。
//
// 目前只有一条规则：**项目总览**页里点项目详情链接 → 详情另开一个新页签，
// 总览那个页签保持原样（筛选、滚动位置都还在）；同一个项目已经开着就切回那个页签。
//
// 其它页面的页内跳转维持原样（留在本页签里）——只有总览的筛选/滚动是用户明确
// 要保住的东西，其它页面点了链接本来就是要离开。

const PROJECT_PATH = /^\/project\/[^/]+$/;

/**
 * @param {Document} doc iframe 里的 document
 * @param {{isOverview: () => boolean, openTab: (url: string) => void}} api
 */
export function wireProjectLinks(doc, api) {
  if (!doc) return;
  doc.addEventListener("click", (ev) => {
    if (ev.defaultPrevented) return;
    // Ctrl / Shift / Alt / 中键：保持浏览器原生行为。
    if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
    const target = ev.target;
    // 注意：不能写 `target instanceof Element` —— 事件来自 iframe 的 document，
    // 那是另一个 realm，跨 realm 的 instanceof 恒为 false。
    const a = target && typeof target.closest === "function" ? target.closest("a[href]") : null;
    if (!a) return;
    // target=_blank 之类照旧（那是要开浏览器新窗口，不是页签）。
    if (a.target && a.target !== "_self") return;

    let url;
    try {
      url = new URL(a.href, window.location.origin);
    } catch (_) {
      return;
    }
    if (url.origin !== window.location.origin) return;
    if (!PROJECT_PATH.test(url.pathname)) return;
    if (!api.isOverview()) return;

    ev.preventDefault();
    api.openTab(url.pathname + url.search);
  }, true);
}
