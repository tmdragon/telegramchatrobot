// overview-back-to-top.js：项目总览「返回顶部」悬浮按钮。
//
// 口径：
// - 只滚自己这份文档（window.scrollTo）：嵌在外壳页签里时，当前页签就是一个 iframe，
//   它自己的滚动容器就是这一份 —— 不会跳到外壳、更不会动别的页签。
// - 向下滚过约一屏才出现；点一下回到顶部。
// - 不发请求、不写存储、不改任何行/状态字段：纯前端。
// - 宽屏放底部居中（下面只有不可点的单元格）；窄屏缩成圆钮贴右下角。
// - 保险：任何时候只要按钮会盖住行内可点控件（打开 VPS / 查看 / 删除 / 编号链接…），
//   就自动隐藏 —— 宁可按钮暂时不出现，也不挡操作。

const SHOW_RATIO = 0.9;   // 滚过约一屏才出现
const MIN_PX = 320;       // 再矮的窗口也至少滚这么多才出现
const HIT_SELECTOR = "[data-vps-open], .overview-row__delete, .overview-row__view,"
  + " .overview-row__restore, .store-monitor-btn, a.overview-row__id";

function _scrollY() {
  return window.scrollY || document.documentElement.scrollTop || 0;
}

function _threshold() {
  return Math.max(MIN_PX, Math.round(window.innerHeight * SHOW_RATIO));
}

/** 按钮当前会不会盖住某个行内可点控件。 */
function _coversControl(btn) {
  const br = btn.getBoundingClientRect();
  if (!br.width || !br.height) return false;
  for (const el of document.querySelectorAll(HIT_SELECTOR)) {
    const r = el.getBoundingClientRect();
    if (!r.width && !r.height) continue;   // 被筛选掉 / 不在屏内布局里的行
    const apart = r.right <= br.left || r.left >= br.right || r.bottom <= br.top || r.top >= br.bottom;
    if (!apart) return true;
  }
  return false;
}

export function init() {
  if (!document.getElementById("overview-table")) return;
  if (document.getElementById("back-to-top")) return;   // 重复 init 不叠按钮

  const btn = document.createElement("button");
  btn.type = "button";
  btn.id = "back-to-top";
  btn.className = "back-to-top";
  btn.title = "返回顶部";
  btn.setAttribute("aria-label", "返回顶部");

  const arrow = document.createElement("span");
  arrow.className = "back-to-top__arrow";
  arrow.setAttribute("aria-hidden", "true");
  arrow.textContent = "↑";
  const label = document.createElement("span");
  label.className = "back-to-top__label";
  label.textContent = "顶部";
  btn.append(arrow, label);
  btn.hidden = true;
  document.body.appendChild(btn);

  function sync() {
    const want = _scrollY() > _threshold();
    if (!want) { btn.hidden = true; return; }
    btn.hidden = false;                 // 先显示出来才能量它的位置
    if (_coversControl(btn)) btn.hidden = true;
  }

  let pending = false;
  function schedule() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => { pending = false; sync(); });
  }

  btn.addEventListener("click", () => {
    const reduce = Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)").matches);
    window.scrollTo({ top: 0, behavior: reduce ? "auto" : "smooth" });
  });
  window.addEventListener("scroll", schedule, { passive: true });
  window.addEventListener("resize", schedule);
  // 窄屏表格在卡片里横向滚动（不冒泡到 window）：操作列滚到按钮底下时要让位。
  document.querySelector(".overview-card")?.addEventListener("scroll", schedule, { passive: true });
  // 切回页签时补一次：后台页签不触发 scroll。
  document.addEventListener("cgr:tab-active", schedule);
  sync();
}
