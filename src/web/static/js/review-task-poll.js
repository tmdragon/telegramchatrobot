// review-task-poll.js：给「任务进度 / 最近任务 / 任务明细」加轮询。
//
// 为什么要有：任务建好之后由后台 worker 自己跑，页面是服务端渲染的静态快照 ——
// 不刷新的话，页面会一直停在「排队中 / 跑到第 2 步」，用户只能手动刷新才知道跑完没有。
//
// 口径：
// - 每 10 秒重新拉一次本页 HTML（只读 GET），只把任务区域换掉，**不整页重载** ——
//   滚动位置、本页选好的项目、机器面板、其它页签里填了一半的表单都不动。
// - 数据没变就不重画（不闪烁、不会把正在点的按钮换掉）。
// - 有确认弹框开着、或者区域里有按钮正被禁用（点击的请求还在飞）时，这一轮都不重画。
// - 新画出来的按钮（删除任务 / 从失败步骤重试）沿用现有那套局部刷新机制：
//   换完派 cgr:review-refreshed，页面脚本重新绑一次。
// - 页签切走、页面隐藏、顶部「自动刷新」关掉 → 停表；恢复可见 → 立刻查一次再继续计时。
//
// 只读：只 GET 本页 HTML，不改任务执行逻辑、不碰后端状态机。

const POLL_MS = 10_000;
const AREA_IDS = ["review-progress", "review-recent", "review-details"];

function _isAutoOn() {
  try { return localStorage.getItem("cgr.autoRefresh") !== "false"; } catch { return true; }
}

/** 有确认弹框开着吗？开着就不重画（弹框里的按钮正等着被点）。 */
function _modalOpen() {
  return Array.from(document.querySelectorAll(".modal")).some((node) => !node.hidden);
}

/** 区域里有按钮正被禁用吗（点了「重试」，请求还在飞）？有就不重画，别把正在点的按钮换掉。 */
function _busy(ids) {
  return ids.some((id) => document.getElementById(id)?.querySelector("button[disabled]"));
}

/**
 * 比较用的签名：抹掉运行期才加上的属性再比。
 * 页面脚本给「从失败步骤重试」按钮绑过事件后会留一个 data-retry-bound="1"，
 * 不抹掉的话服务端 HTML 永远和页面上不一样，每 10 秒都会误判「变了」而白白重画一次。
 */
function _signature(node) {
  const clone = node.cloneNode(true);
  clone.querySelectorAll("[data-retry-bound]").forEach((el) => el.removeAttribute("data-retry-bound"));
  return clone.innerHTML;
}

export function init({ areaIds } = {}) {
  const ids = (areaIds || AREA_IDS).filter((id) => document.getElementById(id));
  if (!ids.length) return;

  let timer = null;
  let tabActive = true;
  let token = 0;

  function restart() {
    if (timer) { clearInterval(timer); timer = null; }
    if (document.hidden || !tabActive || !_isAutoOn()) return;
    timer = setInterval(load, POLL_MS);
  }

  async function load() {
    const mine = ++token;
    try {
      const response = await fetch(window.location.href, {
        headers: { Accept: "text/html" },
        cache: "no-store",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const html = await response.text();
      if (mine !== token) return;          // 已经有更新的一轮在跑：这次结果作废
      if (_modalOpen() || _busy(ids)) return; // 弹框开着 / 有请求在飞：这一轮不重画
      const doc = new DOMParser().parseFromString(html, "text/html");
      let changed = false;
      for (const id of ids) {
        const fresh = doc.getElementById(id);
        const now = document.getElementById(id);
        if (!fresh || !now) continue;       // 登录过期被重定向到别的页面：什么都不换
        if (_signature(fresh) === _signature(now)) continue; // 数据没变：不重画
        now.replaceWith(fresh);
        changed = true;
      }
      if (changed) document.dispatchEvent(new CustomEvent("cgr:review-refreshed"));
    } catch (error) {
      // 只读轮询：这一轮失败就等下一轮，不弹提示、不动页面。
    }
  }

  document.addEventListener("cgr:tab-active", (ev) => {
    tabActive = ev.detail?.active !== false;
    if (tabActive) load();
    restart();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) load();
    restart();
  });
  document.addEventListener("cgr:shell-auto-refresh", () => {
    if (_isAutoOn()) load();
    restart();
  });
  window.addEventListener("storage", (ev) => {
    if (ev.key !== "cgr.autoRefresh") return;
    if (_isAutoOn()) load();
    restart();
  });

  restart();
}
