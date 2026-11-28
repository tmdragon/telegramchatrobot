// rename-project.js：改项目编号。
//
// 流程：
// 1. 点「✏️ 改编号」→ 打开 modal（预填当前编号）
// 2. 输入新编号 → 确认对话框说明影响面
// 3. PUT /api/projects/{old_id}/project-id
// 4. 成功 → 跳到新编号的详情页；失败 → 弹窗里显示服务端给的错误原因
//
// 校验规则只在服务端实现（src/web/rename.py），前端不重复一份 ——
// 两边规则漂移比晚一点拿到报错更麻烦。

import { putJson, ApiError } from "./api.js";
import { confirmDialog } from "./confirm-dialog.js";

const MODAL_ID = "rename-modal";
const ERROR_ID = "rename-error";

export function buildRenameConfirmMessage(oldId, newId) {
  return [
    `确定要把项目编号从「${oldId}」改成「${newId}」吗？`,
    "",
    "会同步修改：项目表、对账表、群映射表里的编号。",
    "SQLite 里的历史记录（停留时长、广播记录）不会跟着迁移。",
  ].join("\n");
}

function _el(id) {
  return document.getElementById(id);
}

function _showError(msg) {
  const el = _el(ERROR_ID);
  if (!el) return;
  if (msg) {
    el.textContent = msg;
    el.hidden = false;
  } else {
    el.textContent = "";
    el.hidden = true;
  }
}

export function init() {
  const modal = _el(MODAL_ID);
  const input = _el("rename-new-id");
  const openBtn = _el("rename-open-btn");
  const submitBtn = _el("rename-submit");
  if (!modal || !input || !openBtn || !submitBtn) return;

  const projectId = document.querySelector("[data-project-id]")?.dataset.projectId || "";

  openBtn.addEventListener("click", () => {
    modal.hidden = false;
    input.value = projectId;
    _showError("");
    input.focus();
    input.select();
  });

  modal.querySelectorAll("[data-modal-close]").forEach((el) => {
    el.addEventListener("click", () => {
      modal.hidden = true;
    });
  });

  const submit = async () => {
    const newId = input.value.trim();
    if (!newId) {
      _showError("新编号不能为空");
      return;
    }
    const ok = await confirmDialog(buildRenameConfirmMessage(projectId, newId));
    if (!ok) return;

    submitBtn.disabled = true;
    _showError("");
    try {
      await putJson(`/api/projects/${encodeURIComponent(projectId)}/project-id`, {
        new_project_id: newId,
      });
      // 改完跳到新编号的详情页
      window.location.href = `/project/${encodeURIComponent(newId)}`;
    } catch (e) {
      submitBtn.disabled = false;
      const detail = e instanceof ApiError ? (e.detail || e.message) : e.message;
      _showError(detail);
    }
  };

  submitBtn.addEventListener("click", submit);
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      submit();
    }
  });
}
