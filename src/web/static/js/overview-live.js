// overview-live.js：项目管理页动态刷新。
//
// 行为：
// - 每 N 秒（默认 30s）fetch /api/projects
// - 比对上次数据，只更新变化行（status / name / dwell / package）
// - 新项目 → 插入并 fade-in；删除项目 → fade-out 后移除
// - 数据真有变 → 整行闪一下（row-flash 动画）
// - 状态栏 last_refresh 时间由 status-bar 自己维护；这里只 emit 'refresh:done'

import { bus, errors } from "./status-bar.js";

const POLL_MS = 30_000;

/** 当前 DOM 状态：project_id → {status, name, package, dwell_seconds, el} */
const rows = new Map();

function _rowKey(tr) {
  return tr.dataset.projectId;
}

function _rowSnapshot(tr) {
  return {
    status: tr.dataset.status || "",
    name: tr.dataset.name || "",
    package: tr.dataset.package || "",
    payment: tr.dataset.payment || "",
    store_status: tr.dataset.storeStatus || "",
    store_next: tr.dataset.storeNext || "",
    store_url: tr.dataset.storeUrl || "",
    machine_key: _machineKeyFromRow(tr),
    dwell_seconds: Number(tr.querySelector("[data-dwell-seconds]")?.dataset.dwellSeconds || 0),
    el: tr,
  };
}

/** 「机器」列的指纹：机器编号 / 链接 / 有没有密码 / 台数，任何一项变了都要重画这一格。 */
function _machineKey(m) {
  if (!m) return "";
  return [m.machine_id || "", m.share_url || "", m.has_password ? "1" : "0", m.machine_count || 1].join("|");
}

function _machineKeyFromRow(tr) {
  const id = tr.dataset.machineId || "";
  if (!id) return "";
  return [id, tr.dataset.machineUrl || "", tr.dataset.machinePw || "0", tr.dataset.machineCount || "1"].join("|");
}

/** 与 overview.html 服务端渲染保持一致的「机器」单元格。 */
function _machineCellHtml(m, projectId) {
  const pid = _escape(projectId || "");
  if (!m) {
    return `<span class="overview-row__machine overview-row__machine--none">未分配</span>
      <button type="button" class="vps-open-btn vps-open-btn--row" disabled
              title="这个项目还没有分配机器">打开 VPS</button>`;
  }
  const extra = (m.machine_count || 1) > 1
    ? `<span class="overview-row__machine-extra" title="这个项目绑了 ${m.machine_count} 台机器，默认用编号最小的那台">+${m.machine_count - 1}</span>`
    : "";
  const disabled = m.share_url ? "" : 'disabled title="这台机器没有访问链接"';
  return `<span class="overview-row__machine">${_escape(m.machine_id)}${extra}</span>
    <button type="button" class="vps-open-btn vps-open-btn--row"
            data-vps-open="${_escape(m.machine_id)}"
            data-vps-url="${_escape(m.share_url || "")}"
            data-vps-has-pw="${m.has_password ? "1" : "0"}"
            data-project-id="${pid}" ${disabled}>打开 VPS</button>`;
}

function _applyMachine(tr, m, projectId) {
  tr.dataset.machineId = m ? (m.machine_id || "") : "";
  tr.dataset.machineUrl = m ? (m.share_url || "") : "";
  tr.dataset.machinePw = m ? (m.has_password ? "1" : "0") : "";
  tr.dataset.machineCount = m ? String(m.machine_count || 1) : "0";
  const cell = tr.children[6];  // 第 7 列 = 机器（在「上线时间」之后、「操作」之前）
  if (cell) cell.innerHTML = _machineCellHtml(m, projectId);
}

function _initFromDom() {
  document.querySelectorAll("#overview-table .overview-row").forEach((tr) => {
    rows.set(_rowKey(tr), _rowSnapshot(tr));
  });
}

function _formatDwell(sec) {
  if (sec < 60) return `${sec} 秒`;
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟`;
  if (sec < 86400) {
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    return m ? `${h} 小时 ${m} 分钟` : `${h} 小时`;
  }
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  return h ? `${d} 天 ${h} 小时` : `${d} 天`;
}

function _badgeHtml(status, label, modifier) {
  // 显示名（中文）与徽章 modifier 都由 /api/projects 给：和 overview.html 服务端渲染出来的行
  // 完全一致。以前这里自己拼 status 原码，动态新增的行会显示成 WAITING_SUBMIT 这种英文。
  const code = status || "";
  const cls = modifier || "unknown";
  const text = label || "未知";
  return `<span class="status-badge status-badge--${cls}" data-status-code="${code}">
      <span class="status-badge__dot" aria-hidden="true"></span>
      <span class="status-badge__name">${_escape(text)}</span>
    </span>`;
}

function _diffRow(tr, fresh) {
  // fresh = {project_id, project_name, status, package_name, payment_status, dwell_seconds}
  let changed = false;
  if ((tr.dataset.status || "") !== (fresh.status || "")) {
    tr.dataset.status = fresh.status || "NONE";
    const cell = tr.children[2];
    if (cell) cell.innerHTML = _badgeHtml(fresh.status, fresh.status_label, fresh.status_modifier);
    changed = true;
  }
  // 项目名 / 包名 / 已删除标记任一变化都重画这一格（包名与项目名同格，重画要一起带上）。
  const nameChanged = (tr.dataset.name || "") !== (fresh.project_name || "");
  const packageChanged = (tr.dataset.package || "") !== (fresh.package_name || "");
  const deletedChanged = (tr.dataset.deleted || "0") !== (fresh.deleted ? "1" : "0");
  if (nameChanged || packageChanged || deletedChanged) {
    tr.dataset.name = fresh.project_name || "";
    tr.dataset.package = fresh.package_name || "";
    tr.dataset.deleted = fresh.deleted ? "1" : "0";
    tr.classList.toggle("overview-row--deleted", Boolean(fresh.deleted));
    const cell = tr.children[1];
    if (cell) {
      cell.innerHTML = _nameCellHtml(
        fresh.project_name || "", fresh.package_name || "", Boolean(fresh.deleted),
      );
    }
    const actionCell = tr.children[7];
    if (actionCell && deletedChanged) actionCell.innerHTML = _actionCellHtml(fresh);
    changed = true;
  }
  if ((tr.dataset.payment || "") !== (fresh.payment_status || "")) {
    tr.dataset.payment = fresh.payment_status || "NONE";
    changed = true;
  }
  if ((tr.dataset.storeStatus || "") !== (fresh.store_status || "")) {
    tr.dataset.storeStatus = fresh.store_status || "";
    changed = true;
  }
  if ((tr.dataset.storeNext || "") !== (fresh.store_next || "")) {
    tr.dataset.storeNext = fresh.store_next || "";
    changed = true;
  }
  if ((tr.dataset.storeUrl || "") !== (fresh.store_url || "")) {
    tr.dataset.storeUrl = fresh.store_url || "";
    changed = true;
  }
  const dwellEl = tr.querySelector("[data-dwell-seconds]");
  if (dwellEl && Number(dwellEl.dataset.dwellSeconds) !== fresh.dwell_seconds) {
    dwellEl.dataset.dwellSeconds = String(fresh.dwell_seconds);
    dwellEl.textContent = _formatDwell(fresh.dwell_seconds);
    changed = true;
  }
  // 机器绑定变了（绑了 / 解绑 / 换了链接）→ 重画「机器」格
  if (_machineKeyFromRow(tr) !== _machineKey(fresh.machine)) {
    _applyMachine(tr, fresh.machine || null, fresh.project_id);
    changed = true;
  }
  if (changed) {
    tr.classList.remove("overview-row--changed");
    void tr.offsetWidth; // restart animation
    tr.classList.add("overview-row--changed");
  }
}

function _escape(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/** 与 overview.html 服务端渲染一致的「项目名」单元格：项目名 + 第二行包名（没登记显示占位）。 */
function _nameCellHtml(name, pkg, deleted) {
  const nameHtml = name
    ? `<span class="overview-row__name">${_escape(name)}</span>`
    : `<span class="overview-row__name--placeholder">（未命名）</span>`;
  const pkgHtml = pkg
    ? `<span class="overview-row__package" title="${_escape(pkg)}">${_escape(pkg)}</span>`
    : `<span class="overview-row__package overview-row__package--empty">未登记</span>`;
  const badge = deleted ? `<span class="overview-row__deleted-badge">已删除</span>` : "";
  return nameHtml + pkgHtml + badge;
}

/** 「操作」格：正常行 = 查看 + 删除；已删除行只有「恢复」。 */
function _actionCellHtml(p) {
  const pid = _escape(p.project_id);
  if (p.deleted) {
    return `<button type="button" class="overview-row__restore" data-project-restore="${pid}">恢复</button>`;
  }
  return `<a href="/project/${pid}" class="overview-row__view">查看 →</a>` +
    `<button type="button" class="overview-row__delete" data-project-delete="${pid}">删除</button>`;
}

function _paymentBadgeHtml(code) {
  const hit = { PAID: ["paid", "已回款"], UNPAID: ["unpaid", "未回款"] }[code];
  if (hit) {
    return `<span class="status-badge status-badge--${hit[0]}" data-payment-code="${code}">
      <span class="status-badge__dot" aria-hidden="true"></span>
      <span class="status-badge__name">${hit[1]}</span>
    </span>`;
  }
  return `<span class="status-badge status-badge--unknown" data-payment-code="">
    <span class="status-badge__dot" aria-hidden="true"></span>
    <span class="status-badge__name">无记录</span>
  </span>`;
}

/** 与服务端 `strftime('%Y-%m-%d %H:%M')` 一致：直接取 ISO 串里的墙上时间，不做时区换算。 */
function _formatPublishedAt(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(String(iso || ""));
  return m ? `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}` : "";
}

function _createRow(p) {
  const tr = document.createElement("tr");
  tr.className = "overview-row overview-row--new" + (p.deleted ? " overview-row--deleted" : "");
  tr.dataset.projectId = p.project_id;
  tr.dataset.status = p.status || "NONE";
  tr.dataset.name = p.project_name || "";
  tr.dataset.package = p.package_name || "";
  tr.dataset.payment = p.payment_status || "NONE";
  tr.dataset.deleted = p.deleted ? "1" : "0";
  const dwellSec = p.dwell_seconds || 0;
  const published = _formatPublishedAt(p.published_at);
  // 列顺序必须与 overview.html 的表头一致（8 列），否则「机器」格会串列。
  tr.innerHTML = `
    <td><a href="/project/${_escape(p.project_id)}" class="overview-row__id">${_escape(p.project_id)}</a></td>
    <td>${_nameCellHtml(p.project_name || "", p.package_name || "", Boolean(p.deleted))}</td>
    <td>${_badgeHtml(p.status, p.status_label, p.status_modifier)}</td>
    <td>${_paymentBadgeHtml(p.payment_status)}</td>
    <td><span class="overview-row__dwell" data-dwell-seconds="${dwellSec}">${_formatDwell(dwellSec)}</span></td>
    <td>${published
      ? `<span class="overview-row__published-at" title="${_escape(p.published_at)}">${published}</span>`
      : `<span class="overview-row__published-at overview-row__published-at--empty">—</span>`}</td>
    <td class="overview-row__machine-cell">${_machineCellHtml(p.machine || null, p.project_id)}</td>
    <td style="text-align: right;">${_actionCellHtml(p)}</td>`;
  _applyMachine(tr, p.machine || null, p.project_id);
  return tr;
}

function _applyDiff(freshList) {
  const tbody = document.querySelector("#overview-table tbody");
  if (!tbody) return;
  const freshById = new Map(freshList.map((p) => [p.project_id, p]));
  const seen = new Set();

  // 更新 / 新增行
  for (const p of freshList) {
    seen.add(p.project_id);
    const existing = rows.get(p.project_id);
    if (existing) {
      _diffRow(existing.el, p);
      existing.status = p.status || "";
      existing.name = p.project_name || "";
      existing.package = p.package_name || "";
      existing.payment = p.payment_status || "";
      existing.dwell_seconds = p.dwell_seconds || 0;
    } else {
      const tr = _createRow(p);
      tbody.appendChild(tr);
      rows.set(p.project_id, _rowSnapshot(tr));
    }
  }

  // 删除消失的行
  for (const [pid, snap] of rows.entries()) {
    if (!seen.has(pid)) {
      snap.el.classList.add("overview-row--removed");
      setTimeout(() => {
        snap.el.remove();
        rows.delete(pid);
      }, 300);
    }
  }

  // 更新项目计数（已删除的不算在「共 N 个项目」里）
  const counter = document.querySelector("[data-project-count]");
  if (counter) {
    counter.textContent = String(freshList.filter((p) => !p.deleted).length);
    // 「（已删除 N 个）」必须跟着一起改：只改上面那个数的话，删除/恢复之后括号里
    // 会一直停在这一页服务端渲染那一刻的旧值（恢复完还写着「已删除 1 个」）。
    const deletedCount = freshList.filter((p) => p.deleted).length;
    const host = counter.parentElement;
    let deletedEl = host?.querySelector("[data-deleted-count]") || null;
    if (deletedCount > 0) {
      if (!deletedEl && host) {
        deletedEl = document.createElement("span");
        deletedEl.setAttribute("data-deleted-count", "");
        host.appendChild(deletedEl);
      }
      if (deletedEl) deletedEl.textContent = `（已删除 ${deletedCount} 个）`;
    } else if (deletedEl) {
      deletedEl.remove();
    }
  }

  // 重新应用筛选（动态刷新后保留当前过滤条件）
  if (typeof window.__cgr_applyFilters === "function") {
    window.__cgr_applyFilters();
  }
}

async function _tick() {
  try {
    // 带 include_deleted=1：已删除的行也要跟服务端渲染保持一致（默认由筛选隐藏）。
    const r = await fetch("/api/projects?include_deleted=1", {
      headers: { "Accept": "application/json" },
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = await r.json();
    const list = (data.projects || []).map((p) => ({
      project_id: p.project_id,
      project_name: p.project_name,
      status: p.status,
      status_label: p.status_label,
      status_modifier: p.status_modifier,
      package_name: p.package_name,
      payment_status: p.payment_status,
      store_status: p.last_store_check_result,
      store_next: p.next_store_check_at,
      store_url: p.store_url,
      dwell_seconds: p.dwell_seconds,
      published_at: p.published_at,
      deleted: Boolean(p.deleted),
      // 机器：只有编号/链接/有没有密码，没有密码明文（要点按钮时才去取）。
      machine: p.machine || null,
    }));
    _applyDiff(list);
    bus.dispatchEvent(new CustomEvent("refresh:done", { detail: data }));
  } catch (e) {
    errors.bump(`overview refresh failed: ${e.message}`);
  }
}

export function start() {
  _initFromDom();
  let timer = null;
  // 外壳（/shell）里的后台页签不轮询：外壳派 cgr:tab-active {active:false} 就停表。
  let tabActive = true;

  function _sync() {
    if (timer) { clearInterval(timer); timer = null; }
    if (!tabActive || document.hidden) return;
    timer = setInterval(_tick, POLL_MS);
  }

  // 切走 → 停表；切回来 → 只重启计时、不立刻刷（要新数据请点「手动刷新」）。
  document.addEventListener("cgr:tab-active", (ev) => {
    tabActive = ev.detail?.active !== false;
    _sync();
  });
  document.addEventListener("visibilitychange", _sync);
  // 手动刷新完成时立即拉一次（不等 poll）
  document.addEventListener("cgr:trigger-refresh", _tick);

  _sync();
}