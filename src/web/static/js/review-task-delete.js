// review-task-delete.js：提审工作台「删除失败任务」。
//
// 只允许删已经失败（failed）的任务：按钮只出现在失败卡片和「最近任务」的失败行上，
// 在跑的、等待人工的任务没有这个入口。后端同样只认 failed（其它状态 409）。
//
// 删除是彻底的：任务、步骤、重试记录都从库里删掉，删了找不回 —— 所以必须先弹框确认，
// 弹框里写明任务编号、项目编号和「删了找不回」。失败必须在弹框里说清楚，不能静默失败。
//
// 删完**不整页重载**：只把这三块服务端渲染的任务区域重新拉一遍换掉（任务进度 / 最近任务 /
// 任务明细）。这样其它页签里填了一半的表单、滚动位置都不会丢，本页选好的项目、机器面板也原样留着。
//
// 用事件委托挂在 document 上：局部重画出来的卡片同样能点。

const MODAL_ID = "delete-task-modal";
const AREA_IDS = ["review-progress", "review-recent", "review-details"];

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

  function notify(text) {
    const message = document.getElementById("review-message");
    if (!message) return;
    message.textContent = text;
    message.scrollIntoView({ block: "start" });
  }

  /** 只重画任务区域：重新拉一次本页 HTML，换掉那三块，其余一律不动。 */
  async function refreshTaskAreas() {
    const response = await fetch(window.location.href, {
      headers: { Accept: "text/html" },
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const html = await response.text();
    const doc = new DOMParser().parseFromString(html, "text/html");
    let replaced = 0;
    for (const id of AREA_IDS) {
      const fresh = doc.getElementById(id);
      const now = document.getElementById(id);
      if (fresh && now) {
        now.replaceWith(fresh);
        replaced += 1;
      }
    }
    if (!replaced) throw new Error("页面里没找到任务区域");
    // 新画出来的「从失败步骤重试」按钮要重新绑一次（页面脚本不会跟着重跑）。
    document.dispatchEvent(new CustomEvent("cgr:review-refreshed"));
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
      try {
        await refreshTaskAreas();
      } catch (error) {
        // 任务已经删掉了，只是列表没换成新的：必须说清楚，不能让人以为没删掉。
        notify(`任务 ${taskId} 已删除，但列表没刷新成功（${error.message}）。请点顶部「手动刷新」再看。`);
      }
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
