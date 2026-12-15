// overview-check-memory.js：项目总览「检查进度记忆」。
//
// 用户一台一台打开 VPS 检查有没有被拒审，回来常忘了上次查到哪一行。这里把
// 「点行内『打开 VPS』」这个已有动作本身当书签：点一下就记下这一行，不用多按键。
//
// 口径：
// - 只存本机浏览器（localStorage，按浏览器隔离）：不改数据库、不写后端接口、不发请求。
// - 标记只表示「本次打开过」，不是项目状态：不改 data-status、不联动任何状态字段。
// - 「下一个」= 当前可见顺序里，下一条没打开过、且能打开的行；从上次那行往后找，找不到
//   再从表头绕一圈；全部看过就提示看完了（没机器 / 没链接的行跳不过去）。
// - 「回到这一行」= 回到上次那行（滚到屏幕中间并高亮）；那行不在列表里或被筛选隐藏时按钮置灰
//   并写明原因，不静默无反应。仍然只有这一份记忆（localStorage 的 last），不再另记滚动位置。
// - 只在加载/刷新时把上次那行滚到屏幕中间并高亮；切页签回来不滚（页签要保留滚动位置）。
// - 现有行为不动：打开 VPS 仍走原来那套（开链接 + 复制密码 + 写审计），这里只补记一笔。

import { bus } from "./status-bar.js";

const STORE_KEY = "cgr.checkMemory.v1";
const VIEWED_CLASS = "overview-row--viewed";
const LAST_CLASS = "overview-row--last-visited";
const JUMP_CLASS = "overview-row--jump";

function _load() {
  try {
    const raw = JSON.parse(localStorage.getItem(STORE_KEY) || "null") || {};
    return {
      last: raw.last && typeof raw.last === "object" ? raw.last : null,
      viewed: raw.viewed && typeof raw.viewed === "object" ? raw.viewed : {},
    };
  } catch (_) { return { last: null, viewed: {} }; }
}

function _save(state) {
  try { localStorage.setItem(STORE_KEY, JSON.stringify(state)); } catch (_) { /* 存不了就不记 */ }
}

function _ago(ms) {
  const sec = Math.max(0, Math.round((Date.now() - Number(ms || 0)) / 1000));
  if (sec < 60) return "刚刚";
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  return `${Math.floor(sec / 86400)} 天前`;
}

function _rows() {
  return [...document.querySelectorAll("#overview-table tbody .overview-row")];
}

function _visible(tr) { return tr.style.display !== "none" && tr.offsetParent !== null; }

function _canOpen(tr) {
  const btn = tr.querySelector("[data-vps-open]");
  return Boolean(btn) && !btn.disabled;
}

/** 下一条：当前可见顺序里，从锚点往后第一条「没打开过 + 能打开」的行；绕一圈；没有就 null。 */
function _nextRow(state, anchorPid) {
  const rows = _rows().filter(_visible);
  const n = rows.length;
  if (!n) return null;
  const idx = anchorPid ? rows.findIndex((tr) => tr.dataset.projectId === anchorPid) : -1;
  for (let i = 1; i <= n; i++) {
    const tr = rows[(idx + i + n) % n];
    if (idx >= 0 && tr === rows[idx]) continue;      // 不回到锚点自己
    if (!state.viewed[tr.dataset.projectId] && _canOpen(tr)) return tr;
  }
  return null;
}

function _applyMarks(state) {
  const lastPid = state.last ? state.last.project_id : "";
  for (const tr of _rows()) {
    const pid = tr.dataset.projectId || "";
    const viewed = Object.prototype.hasOwnProperty.call(state.viewed, pid);
    tr.classList.toggle(VIEWED_CLASS, viewed);
    tr.classList.toggle(LAST_CLASS, Boolean(lastPid) && pid === lastPid);
    const cell = tr.children[0];
    if (!cell) continue;
    let mark = cell.querySelector(".overview-row__viewed-mark");
    if (viewed && !mark) {
      mark = document.createElement("span");
      mark.className = "overview-row__viewed-mark";
      mark.textContent = "✓ 已查看";
      cell.appendChild(mark);
    } else if (!viewed && mark) {
      mark.remove();
    }
  }
}

export function init() {
  const table = document.getElementById("overview-table");
  const bar = document.getElementById("check-memory-bar");
  if (!table || !bar) return;

  const state = _load();
  let jumpPid = "";        // 「下一个」跳到的那一行（还没打开）
  let doneNote = "";       // 「这一轮都看过了」之类的提示
  let clearArmed = false;  // 「清除标记」要点两下
  let clearTimer = null;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(text, cls, onClick) {
    const b = el("button", `check-memory-bar__btn ${cls || ""}`.trim(), text);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  }

  /** 上次那行现在能不能跳回去：不在列表里 / 被筛选隐藏 / 可以跳。 */
  function lastRow() {
    const pid = state.last ? state.last.project_id : "";
    if (!pid) return { tr: null, why: "none" };
    const tr = _rows().find((row) => row.dataset.projectId === pid) || null;
    if (!tr) return { tr: null, why: "gone" };
    if (!_visible(tr)) return { tr: null, why: "filtered" };
    return { tr, why: "" };
  }

  function goLast() {
    const { tr } = lastRow();
    if (!tr) { renderBar(); return; }
    tr.scrollIntoView({ block: "center", behavior: "auto" });
    flash(tr);
  }

  function renderBar() {
    const hasState = Boolean(state.last) || Object.keys(state.viewed).length > 0;
    bar.textContent = "";
    if (!hasState && !jumpPid && !doneNote) { bar.hidden = true; return; }
    bar.hidden = false;
    if (state.last) {
      const pid = state.last.project_id;
      bar.appendChild(el("span", "check-memory-bar__text", `上次检查到：${pid} · ${_ago(state.last.at)}`));
      bar.appendChild(el("span", "check-memory-bar__hint", `已查看 ${Object.keys(state.viewed).length} 行`));
      // 「回到这一行」：回到上次那行（与「下一个」并列）。那行不在/被筛掉时置灰并写明原因，不静默。
      const back = button("回到这一行", "check-memory-bar__btn--primary", goLast);
      const info = lastRow();
      if (!info.tr) {
        back.disabled = true;
        back.title = info.why === "gone" ? "上次那行已不在列表里" : "上次那行被当前筛选隐藏了";
        bar.appendChild(back);
        bar.appendChild(el("span", "check-memory-bar__hint check-memory-bar__hint--warn",
          info.why === "gone"
            ? `上次那行 ${pid} 已不在列表里。`
            : `上次那行 ${pid} 被当前筛选隐藏了，放宽筛选才能回到它。`));
      } else {
        bar.appendChild(back);
      }
    }
    if (jumpPid) {
      bar.appendChild(el("span", "check-memory-bar__hint", `下一条：${jumpPid}`));
      bar.appendChild(button("打开 VPS", "check-memory-bar__btn--primary", openJumpRow));
    }
    if (doneNote) bar.appendChild(el("span", "check-memory-bar__hint", doneNote));
    bar.appendChild(button("下一个 ▸", "check-memory-bar__btn--primary", goNext));
    bar.appendChild(button(clearArmed ? "确认清除？" : "清除标记", "check-memory-bar__btn--quiet", clearMarks));
  }

  function render() { _applyMarks(state); renderBar(); }

  function flash(tr) {
    for (const other of _rows()) other.classList.remove(JUMP_CLASS);
    if (!tr) return;
    void tr.offsetWidth; // 重启闪烁动画
    tr.classList.add(JUMP_CLASS);
  }

  function goNext() {
    const anchor = jumpPid || (state.last ? state.last.project_id : "");
    const tr = _nextRow(state, anchor);
    jumpPid = tr ? (tr.dataset.projectId || "") : "";
    doneNote = tr ? ""
      : (_rows().filter(_visible).length ? "这一轮都看过了。" : "当前筛选下没有能打开的行。");
    if (tr) { tr.scrollIntoView({ block: "center", behavior: "auto" }); flash(tr); }
    render();
  }

  function openJumpRow() {
    const tr = _rows().find((row) => row.dataset.projectId === jumpPid);
    const btn = tr ? tr.querySelector("[data-vps-open]") : null;
    // 直接点那一行自己的按钮：打开链接、复制密码、写审计全部走原来那套。
    if (btn && !btn.disabled) btn.click();
  }

  function clearMarks() {
    if (!clearArmed) {
      clearArmed = true;
      clearTimer = setTimeout(() => { clearArmed = false; renderBar(); }, 3000);
      renderBar();
      return;
    }
    clearTimeout(clearTimer);
    clearArmed = false;
    state.last = null;
    state.viewed = {};
    jumpPid = "";
    doneNote = "";
    _save(state);
    flash(null);
    render();
  }

  // 点行内「打开 VPS」：记一笔。不拦截、不改行为，只是补记。
  table.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-vps-open]");
    if (!btn || btn.disabled) return;
    const pid = btn.dataset.projectId || btn.closest("tr")?.dataset.projectId || "";
    if (!pid) return;
    state.viewed[pid] = Date.now();
    state.last = { project_id: pid, at: state.viewed[pid] };
    jumpPid = "";
    doneNote = "";
    _save(state);
    flash(null);
    render();
  });

  // 动态新增/重画的行要补上标记；30 秒刷新完成时顺带把「几分钟前」更新一下。
  bus?.addEventListener("refresh:done", render);
  // 筛选/搜索一变，上次那行可能就被隐藏了：提示条要跟着更新（置灰 + 写明原因），不能静默。
  document.addEventListener("input", renderBar);
  document.addEventListener("change", renderBar);
  // 切回页签只补标记，不滚动（页签之间要保留滚动位置）。
  document.addEventListener("cgr:tab-active", () => _applyMarks(state));
  // 独立打开时顶部状态栏自己也是吸顶的：提示条排在它下面，别把「手动刷新/自动刷新」盖住。
  // 嵌在外壳页签里时页面那份状态栏是隐藏的，直接贴顶。
  function stickTop() {
    const sb = document.querySelector(".status-bar");
    const pinned = sb && sb.offsetParent !== null && ["sticky", "fixed"].includes(getComputedStyle(sb).position);
    bar.style.top = pinned ? `${Math.round(sb.getBoundingClientRect().height)}px` : "0px";
  }
  window.addEventListener("resize", stickTop);
  stickTop();

  render();

  // 页面加载/刷新：把上次那一行滚到屏幕中间。等筛选应用完再试，最多试 2 秒。
  if (state.last) {
    let tries = 0;
    const tryScroll = () => {
      const tr = _rows().find((row) => row.dataset.projectId === state.last.project_id);
      if (tr && _visible(tr)) tr.scrollIntoView({ block: "center", behavior: "auto" });
      else if (++tries < 10) setTimeout(tryScroll, 200);
    };
    setTimeout(tryScroll, 60);
  }
}
