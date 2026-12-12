// review-machine-panel.js：提审工作台「选项目 → 看这个项目的机器」。
//
// 为什么要有：没有机器的任务必然失败，只会多留一条失败任务。所以选完项目立刻查一次，
// 没绑机器（或绑的机器都已停用）就不让点「创建任务」，并把原因写在按钮旁边。
//
// 只拦这两种：① 一个机器都没绑；② 绑的机器全部已停用。
// 其余情况一律只提示、不拦创建（warn 状态，按钮照常可点）：
//   - 绑了多台可用机器；
//   - 分享链接已过期；
//   - 机器信息没查到 / 检查请求失败。
//
// 显示内容：系统编号、来源、当前生效的访问链接、访问密码是否已填（默认打码，点「显示」
// 才取明文，取的动作后端会写审计）、链接是否过期、空闲还是忙碌（忙碌列出占用它的项目）。
// 忙碌同样只提示、不拦创建（同项目有任务在跑时新任务排队）。
//
// 实时刷新：选中项目后定时重查，机器被绑/解绑、占用变化、任务开始或结束都能自动更新。
// 页签口径：只刷当前页签 —— 外壳派 cgr:tab-active {active:false} 就停表，页面隐藏也停，
// 顶部「自动刷新」关掉同样停（要点「重新检查」）。切回来立刻查一次再继续计时。
//
// 切换或清空项目：面板立刻清空并作废在途请求，不残留上一个项目的机器信息。

const POLL_MS = 10_000;
// 这两种状态不拦创建：ok = 一切正常 / 忙碌只提示；warn = 有情况但只提示。
const ALLOWED = new Set(["ok", "warn"]);

function _isAutoOn() {
  try { return localStorage.getItem("cgr.autoRefresh") !== "false"; } catch { return true; }
}

function _el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function init() {
  const panel = document.querySelector("[data-machine-panel]");
  const form = document.getElementById("task-form");
  if (!panel || !form) return;
  const submit = form.querySelector('button[type="submit"]');
  const stateEl = panel.querySelector("[data-machine-state]");
  const bodyEl = panel.querySelector("[data-machine-body]");
  const refreshBtn = panel.querySelector("[data-machine-refresh]");

  let projectId = (form.querySelector('select[name="project_id"]')?.value || "").trim();
  let timer = null;
  let tabActive = true;
  let token = 0;
  let lastSignature = "";
  // 已经点过「显示」的密码：轮询重画时保留，不重复取（取一次就写一次审计）。
  const revealed = new Map();

  function setState(state, text) {
    // 写在表单上的是 data-machine-check（面板里那个 span 才叫 data-machine-state，
    // 两个同名会互相选错）。
    form.dataset.machineCheck = state;
    panel.hidden = false;
    if (stateEl) {
      stateEl.textContent = text;
      stateEl.dataset.state = state;
    }
    if (submit) submit.disabled = !ALLOWED.has(state);
  }

  function restart() {
    if (timer) { clearInterval(timer); timer = null; }
    if (!projectId || document.hidden || !tabActive || !_isAutoOn()) return;
    timer = setInterval(load, POLL_MS);
  }

  function renderMachine(machine) {
    const row = _el("div", "machine-panel__machine");
    const head = _el("div", "machine-panel__machine-head");
    head.append(_el("strong", "", machine.machine_id));
    head.append(_el("span", "machine-panel__provider", machine.provider_label || machine.provider || ""));
    if (machine.occupied) {
      const busy = _el("span", "machine-panel__busy", "忙碌");
      const who = (machine.occupying_projects || [])
        .map((pid) => `${pid}（${(machine.occupying_reasons || {})[pid] || "占用中"}）`)
        .join("、");
      busy.title = who;
      head.append(busy, _el("span", "machine-panel__busy-who", `占用它的项目：${who}`));
    } else {
      head.append(_el("span", "machine-panel__free", "空闲"));
    }
    row.append(head);

    const link = _el("a", "machine-panel__link", machine.share_url || "（没有链接）");
    if (machine.share_url) { link.href = machine.share_url; link.target = "_blank"; link.rel = "noreferrer noopener"; }
    row.append(_el("div", "machine-panel__row", "访问链接："), link);

    const pwRow = _el("div", "machine-panel__row", "访问密码：");
    const shown = revealed.get(machine.machine_id);
    const pw = _el("span", "machine-panel__password",
      shown !== undefined ? shown : (machine.has_password ? "••••••" : "未填"));
    pwRow.append(pw);
    if (machine.has_password && shown === undefined) {
      const show = _el("button", "machine-panel__show", "显示");
      show.type = "button";
      show.addEventListener("click", async () => {
        show.disabled = true;
        try {
          const r = await fetch(
            `/api/vps/machines/${encodeURIComponent(machine.machine_id)}/password` +
            `?project_id=${encodeURIComponent(projectId)}`,
            { headers: { Accept: "application/json" } });
          const data = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
          revealed.set(machine.machine_id, data.password || "（空）");
          pw.textContent = revealed.get(machine.machine_id);
          show.remove();
        } catch (error) {
          pw.textContent = `取密码失败：${error.message}`;
          show.disabled = false;
        }
      });
      pwRow.append(show);
    }
    row.append(pwRow);

    const expiry = machine.expiry || {};
    const expRow = _el("div", "machine-panel__row", "链接有效期：");
    expRow.append(_el("span", `expiry-badge expiry-badge--${expiry.state || "unknown"}`, expiry.text || "未记录"));
    row.append(expRow);
    if (!machine.enabled) row.append(_el("div", "machine-panel__warn", "这台机器已停用"));
    return row;
  }

  function render(machines) {
    const signature = JSON.stringify(machines);
    if (signature === lastSignature) return; // 数据没变就不重画（保住已显示的密码）
    lastSignature = signature;
    bodyEl.textContent = "";
    if (!machines.length) {
      setState("blocked", "这个项目还没有绑定机器，不能创建任务（没有机器任务必然失败）。请先到「VPS 管理」给它分配一台机器。");
      return;
    }
    machines.forEach((machine) => bodyEl.append(renderMachine(machine)));
    const usable = machines.filter((m) => m.enabled);
    if (!usable.length) {
      // 拦截 ②：绑的机器全部已停用。
      setState("blocked", "绑定的机器都已停用，不能创建任务。请到「VPS 管理」启用或换一台。");
    } else if (usable.length > 1) {
      // 只提示：机器多了不拦创建。
      setState("warn", `绑定了 ${usable.length} 台可用机器（创建任务要求恰好一台）。仍可创建任务，但建议先到「VPS 管理」只留一台。`);
    } else if ((usable[0].expiry || {}).state === "expired") {
      // 只提示：链接过期不拦创建。
      setState("warn", `${usable[0].machine_id} 的分享链接已过期。仍可创建任务，但任务跑到那一步会失败，建议先到「VPS 管理」更新链接。`);
    } else if (usable[0].occupied) {
      setState("ok", `${usable[0].machine_id} 正忙：现在创建会排队，等占用它的任务结束再开始。`);
    } else {
      setState("ok", `${usable[0].machine_id} 空闲，可以创建任务。`);
    }
  }

  async function load() {
    if (!projectId) return;
    const mine = ++token;
    try {
      const response = await fetch(`/api/vps/projects/${encodeURIComponent(projectId)}/machines`, {
        headers: { Accept: "application/json" },
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (mine !== token) return; // 已经换项目了：这次结果作废
      render(data.machines || []);
    } catch (error) {
      if (mine !== token) return;
      lastSignature = "";
      bodyEl.textContent = "";
      // 只提示：机器信息没查到 / 检查请求失败时不拦创建。
      setState("warn", `机器信息没查到（${error.message}），没法确认机器状态。仍可创建任务，点「重新检查」重试。`);
    }
  }

  function select(nextId) {
    projectId = (nextId || "").trim();
    token += 1;               // 作废在途请求
    lastSignature = "";
    revealed.clear();         // 换项目/清空：上一个项目的机器信息（含已显示的密码）不能残留
    bodyEl.textContent = "";
    if (!projectId) {
      setState("none", "请先选择一个项目");
      restart();
      return;
    }
    setState("checking", "正在检查机器…");
    load();
    restart();
  }

  document.addEventListener("cgr:review-project-change", (ev) => select(ev.detail?.project_id || ""));
  refreshBtn?.addEventListener("click", () => {
    if (!projectId) return;
    lastSignature = "";  // 手动重查：强制重画一次
    setState("checking", "正在检查机器…");
    load();
  });

  document.addEventListener("cgr:tab-active", (ev) => {
    tabActive = ev.detail?.active !== false;
    if (tabActive && projectId) load();
    restart();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && projectId) load();
    restart();
  });
  document.addEventListener("cgr:shell-auto-refresh", () => { if (_isAutoOn() && projectId) load(); restart(); });
  window.addEventListener("storage", (ev) => {
    if (ev.key !== "cgr.autoRefresh") return;
    if (_isAutoOn() && projectId) load();
    restart();
  });

  if (projectId) { setState("checking", "正在检查机器…"); load(); } else { setState("none", "请先选择一个项目"); }
  restart();
}
