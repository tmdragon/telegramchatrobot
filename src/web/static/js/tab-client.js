// tab-client.js：独立打开的页面（不在 /shell 外壳里）点左侧菜单 → 进外壳开页签。
//
// 页面地址本身照旧可以直接打开（/、/project/<编号>、/vps …），行为不变；
// 只是从这些页面点左侧菜单不再整页跳转，而是进 /shell 把目标页面开成内部页签。
//
// 在外壳的 iframe 里（window.self !== window.top）什么都不做：那份侧边栏本来就是
// 藏起来的，外壳自己处理菜单点击。

export function init() {
  if (window.self !== window.top) return;
  document.querySelectorAll(".sidebar__link").forEach((link) => {
    link.addEventListener("click", (ev) => {
      if (ev.defaultPrevented) return;
      // Ctrl / Shift / Alt / 中键：保持浏览器原生行为（新窗口打开独立页面）。
      if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      const href = link.getAttribute("href");
      if (!href) return;
      ev.preventDefault();
      // from = 当前这个页面：进壳后把它也开成一个页签（后台），这样「上一个页面」不会没。
      const here = window.location.pathname + window.location.search;
      window.location.href =
        `/shell?open=${encodeURIComponent(href)}&from=${encodeURIComponent(here)}`;
    });
  });
}
