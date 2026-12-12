// review-task-delete.js：提审工作台「删除失败任务」。
//
// 只允许删已经失败（failed）的任务：按钮只出现在失败卡片和「最近任务」的失败行上，
// 在跑的、等待人工的任务没有这个入口。后端同样只认 failed（其它状态 409）。
//
// 删除是彻底的：任务、步骤、重试记录都从库里删掉，删了找不回 —— 所以必须先弹框确认，
// 弹框里写明任务编号、项目编号和「删了找不回」。删完重载页面，「任务进度」跟着刷新；
// 失败必须在弹框里说清楚，不能静默失败。
//
// 用事件委托挂在 document 上：页面重载后新渲染的卡片同样能点。

const MODAL_ID = "delete-task-modal";

export function init() {
  const modal = document.getElementById(MODAL_ID);
  if (!modal) return;
  const idEl = modal.querySelector("[data-delete-task-id]");
  const projectEl = modal.querySelector("[data-delete-task-project]");
  const errEl = modal.querySelector("[data-delete-task-error]");
  const submit = modal.querySelector("[data-delete-task-submit]");
  let current = null;

  function setError(text) {
    if (!errEl) return;
    errEl.textContent = text || "";
    errEl.hidden = !text;
  }

  function close() {
    modal.hidden = true;
    modal.setAttribute("aria-hidden", "true");
    current = null;
  }

  function open(taskId, projectId) {
    current = { taskId, projectId };
    if (idEl) idEl.textContent = taskId;
    if (projectEl) projectEl.textContent = projectId || "（未知）";
    setError("");
    modal.hidden = false;
    modal.setAttribute("aria-hidden", "false");
    submit?.focus();
  }

  async function confirmDelete() {
    if (!current) return;
    const { taskId } = current;
    if (submit) submit.disabled = true;
    setError("");
    try {
      const response = await fetch(`/api/review/tasks/${encodeURIComponent(taskId)}/delete`, {
        method: "POST",
        headers: { "Accept": "application/json" },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `删除失败（HTTP ${response.status}）`);
      close();
      // 「任务进度」「最近任务」「任务明细」都是服务端渲染的：删完必须重载才看得到变化。
      window.location.reload();
    } catch (error) {
      setError(error.message);
    } finally {
      if (submit) submit.disabled = false;
    }
  }

  document.addEventListener("click", (ev) => {
    const button = ev.target.closest("[data-delete-task]");
    if (button) {
      open(button.dataset.deleteTask, button.dataset.deleteProject || "");
      return;
    }
    if (modal.contains(ev.target) && ev.target.closest("[data-modal-close]")) close();
  });
  submit?.addEventListener("click", confirmDelete);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !modal.hidden) close();
  });
}
