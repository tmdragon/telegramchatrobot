// shell-tabbar.js：外壳的页签栏与左侧菜单高亮（只渲染，不存状态）。

import { normUrl } from "./shell-state.js";

export function menuLinks() {
  return Array.from(document.querySelectorAll(".sidebar__link"));
}

/** 这个地址对应哪个菜单项的名字（页签标题优先用菜单名，和左边一致）。 */
export function menuLabelFor(url) {
  const hit = menuLinks().find((a) => normUrl(a.getAttribute("href")) === normUrl(url));
  return hit ? (hit.querySelector(".sidebar__label")?.textContent || "").trim() : "";
}

/** 左侧菜单高亮：跟当前页签的归属页 / 当前地址对应的那一项。 */
export function renderMenu(activeTab) {
  const urls = new Set(activeTab ? [normUrl(activeTab.key), normUrl(activeTab.url)] : []);
  menuLinks().forEach((a) => {
    a.classList.toggle("sidebar__link--active", urls.has(normUrl(a.getAttribute("href"))));
  });
}

/**
 * 重画页签栏。
 * @param {HTMLElement} tabsEl
 * @param {{id:string,title:string,url:string}[]} tabs
 * @param {string|null} activeId
 * @param {{onActivate:(id:string)=>void, onClose:(id:string)=>void}} handlers
 */
export function renderTabbar(tabsEl, tabs, activeId, { onActivate, onClose }) {
  tabsEl.textContent = "";
  for (const tab of tabs) {
    const active = tab.id === activeId;
    const el = document.createElement("div");
    el.className = active ? "tab tab--active" : "tab";
    el.setAttribute("role", "tab");
    el.setAttribute("aria-selected", String(active));
    el.tabIndex = 0;
    el.title = tab.url;
    el.dataset.tabId = tab.id;

    const title = document.createElement("span");
    title.className = "tab__title";
    title.textContent = tab.title;

    const close = document.createElement("button");
    close.type = "button";
    close.className = "tab__close";
    close.textContent = "×";
    close.setAttribute("aria-label", `关闭 ${tab.title}`);
    close.addEventListener("click", (ev) => { ev.stopPropagation(); onClose(tab.id); });

    el.append(title, close);
    el.addEventListener("click", () => onActivate(tab.id));
    el.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); onActivate(tab.id); }
    });
    tabsEl.appendChild(el);
  }
}
