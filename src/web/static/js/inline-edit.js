// inline-edit.js：内联编辑（事件委托在 .sheet-section）。
//
// 关键：委托目标必须是稳定的祖先（.sheet-section），绝对不能挂在 innerHTML 会被替换的子树上。
// auto-refresh 替换子树时，挂在子树上的 listener 会被 GC；只有稳定祖先上的 listener 才会存活。
//
// 状态列(recognized_as="status")特殊处理:点编辑时渲染 <select> 而不是 <input>,
// 选项来自 GET /api/statuses(见 status-select.js)。

import { getJson, putJson, ApiError } from "./api.js";
import { errors } from "./status-bar.js";
import { buildStatusSelect, loadStatusOptions } from "./status-select.js";
import { refreshExpiryBadge } from "./artifact-expiry.js";
import { refreshVpsBadge } from "./vps-access.js";

const LOCKED_RECOGNIZED_AS = new Set(["project_id"]);
const FIELD_ID_KEY = "field-id";
const ORIGINAL_KEY = "data-original";
const SELECTOR_EDITABLE = ".field-cell[data-editable]";
const SELECTOR_SECTION = ".sheet-section";
const STATUS_RECOGNIZED = "status";
const MASKED_CONFIGURED = "已配置";
const MASKED_EMPTY = "未配置";

function _encodeFieldId(raw) {
  // 服务端期望 {spreadsheet_name}::{sheet_name}::{row}::{col}
  return encodeURIComponent(raw);
}

function _isLocked(cell) {
  return LOCKED_RECOGNIZED_AS.has(cell.dataset.recognizedAs);
}

function _isStatusCell(cell) {
  return cell.dataset.recognizedAs === STATUS_RECOGNIZED;
}

function _isSecretCell(cell) {
  // 敏感字段（vps_info）：显示一律是"已配置/未配置"，原值只在编辑时按需取。
  return cell.dataset.secret === "true";
}

function _projectId() {
  return document.querySelector("[data-project-id]")?.dataset.projectId;
}

function _newValueFromCell(cell) {
  // 优先取 select/input/textarea,否则 fallback 到 display 文本
  const editable = cell.querySelector(".field-cell__select, .field-cell__input, .field-cell__textarea");
  if (editable) return editable.value;
  const display = cell.querySelector(".field-cell__display");
  return display ? display.textContent : "";
}

async function _commit(cell) {
  const tr = cell.closest(".sheet-row");
  if (!tr) return;
  const fieldId = tr.dataset.fieldId;
  const projectId = _projectId();
  if (!fieldId || !projectId) return;

  const isSecret = _isSecretCell(cell);
  const maskedText = cell.dataset.maskedText || "";
  const newValue = _newValueFromCell(cell);
  const originalValue = tr.getAttribute(ORIGINAL_KEY) || "";

  // 乐观更新：敏感字段只回屏蔽后的状态，原值不进 DOM。
  cell.classList.remove("field-cell--editing");
  const display = cell.querySelector(".field-cell__display");
  if (display) {
    display.textContent = isSecret ? (newValue ? MASKED_CONFIGURED : MASKED_EMPTY) : newValue;
    display.style.display = "";
  }
  cell.querySelectorAll(".field-cell__select, .field-cell__input, .field-cell__textarea").forEach((n) => n.remove());
  cell.querySelectorAll(".field-cell__actions").forEach((n) => n.remove());
  tr.setAttribute(ORIGINAL_KEY, isSecret ? "" : newValue);

  try {
    await putJson(`/api/projects/${encodeURIComponent(projectId)}/fields/${_encodeFieldId(fieldId)}`, { new_value: newValue });
    cell.classList.remove("field-cell--error");
  } catch (e) {
    const restore = isSecret ? maskedText : originalValue;
    if (e instanceof ApiError && e.status === 409) {
      if (display) display.textContent = restore;
      tr.setAttribute(ORIGINAL_KEY, isSecret ? "" : originalValue);
      cell.classList.add("field-cell--error");
      cell.title = `WriteVerificationError: ${e.detail || ""}`;
      errors.bump(`field edit failed: ${e.detail || e.message}`);
    } else if (e instanceof ApiError && e.status === 400) {
      cell.classList.add("field-cell--error");
      cell.title = `Locked / invalid: ${e.detail || ""}`;
      errors.bump(`field edit rejected: ${e.detail || e.message}`);
      if (display) display.textContent = restore;
      tr.setAttribute(ORIGINAL_KEY, isSecret ? "" : originalValue);
    } else {
      cell.classList.add("field-cell--error");
      cell.title = `Error: ${e.message}`;
      errors.bump(`field edit error: ${e.message}`);
      if (display) display.textContent = restore;
      tr.setAttribute(ORIGINAL_KEY, isSecret ? "" : originalValue);
    }
  }

  // 链接换了/回滚了，徽章都要按服务端现在的值重算（成功走新值，失败走回滚后的旧值）。
  await refreshExpiryBadge(cell, projectId, fieldId);
  await refreshVpsBadge(cell, projectId, fieldId);
}

function _cancel(cell) {
  cell.classList.remove("field-cell--editing");
  const display = cell.querySelector(".field-cell__display");
  if (display) display.style.display = "";
  cell.querySelectorAll(".field-cell__select, .field-cell__input, .field-cell__textarea").forEach((n) => n.remove());
  cell.querySelectorAll(".field-cell__actions").forEach((n) => n.remove());
}

function _wireActions(cell, ok, cancel, editable) {
  ok.addEventListener("click", (ev) => { ev.stopPropagation(); _commit(cell); });
  cancel.addEventListener("click", (ev) => { ev.stopPropagation(); _cancel(cell); });
  editable.addEventListener("click", (ev) => ev.stopPropagation());
  const isTextarea = editable.tagName === "TEXTAREA";
  editable.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { ev.preventDefault(); _cancel(cell); return; }
    // textarea:Enter 插入换行;用 Ctrl+Enter / Cmd+Enter 提交
    if (isTextarea) {
      if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); _commit(cell); }
      return;
    }
    // input:Enter 直接提交
    if (ev.key === "Enter") { ev.preventDefault(); _commit(cell); }
  });
}

function _buildActions() {
  const actions = document.createElement("span");
  actions.className = "field-cell__actions";
  const ok = document.createElement("button");
  ok.textContent = "OK";
  ok.title = "确认";
  const cancel = document.createElement("button");
  cancel.textContent = "Cancel";
  cancel.title = "取消";
  actions.append(ok, cancel);
  return { actions, ok, cancel };
}

async function _enterEdit(cell) {
  if (cell.classList.contains("field-cell--editing")) return;
  if (_isLocked(cell)) return;

  cell.classList.add("field-cell--editing");
  const display = cell.querySelector(".field-cell__display");
  const maskedText = display ? display.textContent : "";
  if (display) display.style.display = "none";

  const tr = cell.closest(".sheet-row");
  const fieldId = tr ? tr.dataset.fieldId : null;
  const projectId = _projectId();
  const isSecret = _isSecretCell(cell);
  let initialText = maskedText;

  // 「hash值」手工补录行：显示层可能是空值占位「—」，编辑初值取表格原值（tr[data-original]），
  // 否则会把占位符「—」带进输入框、存进去就成了一格脏数据。
  if (cell.dataset.manualHash === "true" && tr) {
    initialText = tr.getAttribute(ORIGINAL_KEY) || "";
  }

  if (isSecret) {
    // 敏感字段：原值不在页面里，点开才去后端取；取不到就不进编辑态。
    cell.dataset.maskedText = maskedText;
    cell.classList.add("field-cell--loading");
    try {
      const raw = await getJson(
        `/api/projects/${encodeURIComponent(projectId)}/fields/${_encodeFieldId(fieldId)}/raw`,
      );
      initialText = raw && typeof raw.value === "string" ? raw.value : "";
    } catch (e) {
      cell.classList.remove("field-cell--editing", "field-cell--loading");
      if (display) display.style.display = "";
      cell.classList.add("field-cell--error");
      cell.title = `无法读取原值：${e.detail || e.message}`;
      errors.bump(`reveal failed: ${e.detail || e.message}`);
      return;
    }
    cell.classList.remove("field-cell--loading");
  }

  let editable;
  if (_isStatusCell(cell)) {
    // 状态列:渲染下拉框(选项来自 status-select.js)
    await loadStatusOptions();
    editable = buildStatusSelect(initialText);
  } else if (isSecret || initialText.length > 80) {
    // 长内容(URL、长字符串)用 textarea,方便查看全部 + 选择部分内容复制
    editable = document.createElement("textarea");
    editable.value = initialText;
    editable.className = "field-cell__textarea";
    editable.rows = Math.min(8, Math.max(3, Math.ceil(initialText.length / 60)));
    editable.spellcheck = false;
  } else {
    // 其他列:文本输入框
    editable = document.createElement("input");
    editable.type = "text";
    editable.value = initialText;
    editable.className = "field-cell__input";
  }

  const { actions, ok, cancel } = _buildActions();
  cell.append(editable, actions);
  _wireActions(cell, ok, cancel, editable);
  editable.focus();
  // textareas 用 select() 会全选文字,不利于点进去调整位置;只对 input 全选
  if (editable.tagName === "INPUT") editable.select();
}

export function init() {
  // 委托到稳定的祖先 .sheet-section —— 不会被 innerHTML 替换
  const sections = document.querySelectorAll(SELECTOR_SECTION);
  sections.forEach((section) => {
    section.addEventListener("click", (ev) => {
      const target = ev.target;
      if (!(target instanceof Element)) return;
      const editing = section.querySelector(".field-cell--editing");
      if (editing) {
        if (target instanceof Element && !editing.contains(target)) {
          if (target.closest(SELECTOR_EDITABLE) && target.closest(SELECTOR_EDITABLE) !== editing) {
            _cancel(editing);
          } else if (!target.closest(SELECTOR_EDITABLE)) {
            _cancel(editing);
          }
        }
      }
      const cell = target.closest(SELECTOR_EDITABLE);
      if (!cell) return;
      if (cell.classList.contains("field-cell--editing")) return;
      _enterEdit(cell);
    });
  });
}