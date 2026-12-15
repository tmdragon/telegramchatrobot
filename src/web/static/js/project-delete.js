// project-delete.js：项目总览的「删除 / 恢复」。
//
// 删除是软删除：只在库里打「已删除」标记，Google 表格里的行不动，映射 / 提审任务 /
// 播报记录都保留；已绑的机器自动解绑。必须输入完整项目编号做二次确认；
// 有在跑的提审任务或已绑机器时额外提示一次（只提示，不拦）。
// 删除与恢复都不发任何 Telegram 消息，只写审计。
//
// 用事件委托挂在 document 上：overview-live.js 动态新增的行同样能点。

const MODAL_ID = "delete-project-modal";

function _modal() {
  return document.getElementById(MODAL_ID);
}

function _toast(text, type) {
  let box = document.getElementById("overview-toast");
  if (!box) {
    box = document.createElement("div");
    box.id = "overview-toast";
    box.className = "overview-toast";
    document.body.appendChild(box);
  }
  box.textContent = text;
  box.dataset.type = type || "info";
  box.hidden = false;
  clearTimeout(box._timer);
  box._timer = setTimeout(() => { box.hidden = true; }, 4000);
}

function _reload() {
  // 走 overview-live.js 的同一条刷新路径：已删除标记变化由它重画并重新套用筛选。
  document.dispatchEvent(new CustomEvent("cgr:trigger-refresh"));
}

export function init() {
  const modal = _modal();
  if (!modal) return;
  const idNode = document.getElementById("delete-project-id");
  const input = document.getElementById("delete-project-confirm");
  const submit = document.getElementById("delete-project-submit");
  const warnBox = document.getElementById("delete-project-warnings");
  const errBox = document.getElementById("delete-project-error");
  let currentId = "";

  function close() {
    modal.hidden = true;
    modal.setAttribute("aria-hidden", "true");
    currentId = "";
  }

  function setError(text) {
    if (!errBox) return;
    errBox.textContent = text || "";
    errBox.hidden = !text;
  }

  function syncSubmit() {
    submit.disabled = (input.value || "").trim() !== currentId || !currentId;
  }

  async function open(projectId) {
    currentId = projectId;
    idNode.textContent = projectId;
    input.value = "";
    setError("");
    warnBox.hidden = true;
    warnBox.textContent = "";
    syncSubmit();
    modal.hidden = false;
    modal.setAttribute("aria-hidden", "false");
    input.focus();
    try {
      const r = await fetch(`/api/projects/${encodeURIComponent(projectId)}/delete-info`,
        { headers: { "Accept": "application/json" } });
      if (!r.ok) return;
      const info = await r.json();
      const lines = [];
      if ((info.in_flight_tasks || []).length) {
        lines.push(`这个项目有 ${info.in_flight_tasks.length} 个提审任务正在跑（` +
          info.in_flight_tasks.map((t) => t.status).join("、") + "），删除不会停掉它们。");
      }
      if ((info.bound_machines || []).length) {
        lines.push(`已绑机器 ${info.bound_machines.join("、")} 会自动解绑。`);
      }
      if (lines.length) {
        warnBox.textContent = lines.join(" ");
        warnBox.hidden = false;
      }
    } catch {
      // 提示信息拿不到不影响删除流程（确认框本身已经说清楚后果）。
    }
  }

  async function submitDelete() {
    if (!currentId) return;
    submit.disabled = true;
    setError("");
    try {
      const r = await fetch(`/api/projects/${encodeURIComponent(currentId)}/delete`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify({ confirm_project_id: (input.value || "").trim() }),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        setError(data.detail || `删除失败（HTTP ${r.status}）`);
        syncSubmit();
        return;
      }
      const unbound = (data.unbound_machines || []).length
        ? `，已解绑 ${data.unbound_machines.join("、")}` : "";
      // close() 会清掉 currentId，先把编号取出来再关，不然提示里就没有编号了。
      const deletedId = currentId;
      close();
      _toast(`${deletedId} 已标记为已删除${unbound}（未发任何消息）`, "ok");
      _reload();
    } catch (e) {
      setError(`网络错误：${e.message}`);
      syncSubmit();
    }
  }

  async function restore(projectId) {
    try {
      const r = await fetch(`/api/projects/${encodeURIComponent(projectId)}/restore`, {
        method: "POST",
        headers: { "Accept": "application/json" },
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        _toast(data.detail || `恢复失败（HTTP ${r.status}）`, "err");
        return;
      }
      _toast(`${projectId} 已恢复（机器需要重新分配）`, "ok");
      _reload();
    } catch (e) {
      _toast(`网络错误：${e.message}`, "err");
    }
  }

  document.addEventListener("click", (ev) => {
    const del = ev.target.closest("[data-project-delete]");
    if (del) { open(del.dataset.projectDelete); return; }
    const res = ev.target.closest("[data-project-restore]");
    if (res) { restore(res.dataset.projectRestore); return; }
    if (modal.contains(ev.target) && ev.target.closest("[data-modal-close]")) close();
  });
  input?.addEventListener("input", syncSubmit);
  submit?.addEventListener("click", submitDelete);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !modal.hidden) close();
  });
}
