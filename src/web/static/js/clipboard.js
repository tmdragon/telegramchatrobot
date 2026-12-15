// clipboard.js：「打开 VPS」共用——打开机器链接的同时把访问密码复制到剪贴板。
//
// 为什么不能「先取密码、再复制」
// --------------------------------
// 打开链接会开新标签页并抢走焦点；焦点一旦离开，`navigator.clipboard.writeText()`
// 会被浏览器以 NotAllowedError 拒绝（document not focused）。而取密码要 await fetch，
// 等回来时早已不在用户手势里。所以正确做法是**在点击事件的同步阶段就登记剪贴板写入**：
// `ClipboardItem` 接受 Promise 作为内容，先同步调用 `navigator.clipboard.write([item])`
// 拿到手势授权，内容随后由 Promise 填上。这样新标签页再怎么抢焦点都不影响。
//
// 不支持 ClipboardItem（或 write 失败）时退回「取到密码后 writeText → execCommand」，
// 两条路都失败也必须明确提示用户（退回「点显示 → 手动复制」），不能静默失败。
//
// toast 样式（.toast-container / .toast / .toast--*）在 app.css 里，
// 容器 #toast-container 由 base.html 提供。

/** 复制纯文本。返回 true=成功，false=失败。用于取到密码之后的兜底路径。 */
export async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_) {
      // 权限策略拒绝 / 焦点已离开 → 落到 execCommand 兜底。
    }
  }
  // 兜底：临时 textarea + execCommand('copy')。必须先 focus 再 select，
  // 且元素要在文档里（display:none 会让 select 失效，所以移出视口而非隐藏）。
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch (_) {
    return false;
  }
}

/** 弹出提示条。容器不存在时返回 false。 */
export function showToast(message, type = "info") {
  const box = document.getElementById("toast-container");
  if (!box) return false;
  const el = document.createElement("div");
  el.className = `toast toast--${type}`;
  el.setAttribute("role", type === "error" ? "alert" : "status");
  const span = document.createElement("span");
  span.textContent = message;
  el.appendChild(span);
  const close = document.createElement("button");
  close.type = "button";
  close.className = "toast__close";
  close.textContent = "×";
  close.setAttribute("aria-label", "关闭");
  close.addEventListener("click", () => el.remove());
  el.appendChild(close);
  box.appendChild(el);
  setTimeout(() => { if (el.isConnected) el.remove(); }, 6000);
  return true;
}

function canUseClipboardItem() {
  return typeof ClipboardItem !== "undefined"
    && !!navigator.clipboard
    && typeof navigator.clipboard.write === "function"
    && window.isSecureContext;
}

/**
 * 取密码。**永不 reject** —— 返回 {ok, password} 或 {ok:false, error}，
 * 这样它可以安全地塞进 ClipboardItem 的 Promise 里（reject 会让整个 write 失败且难以提示）。
 */
async function fetchPassword(machineId, source, projectId) {
  const url =
    "/api/vps/machines/" + encodeURIComponent(machineId) + "/password" +
    "?action=copy&source=" + encodeURIComponent(source) +
    "&project_id=" + encodeURIComponent(projectId || "");
  try {
    const response = await fetch(url, { headers: { Accept: "application/json" } });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = String(data.detail || "读取密码失败");
      return {
        ok: false,
        error: detail.indexOf("authentication") >= 0
          ? "需要先到「提审工作台」登录才能复制密码。"
          : `取密码失败：${detail}`,
      };
    }
    return { ok: true, password: String(data.password || "") };
  } catch (e) {
    return { ok: false, error: `取密码失败：${e.message}` };
  }
}

/**
 * 「打开 VPS」的复制流程。**必须在点击事件里同步调用**（不要 await 后再调）。
 *
 * 函数体没有 await，所以调用时同步执行到结尾：先发起取密码，再同步登记剪贴板写入，
 * 两者都发生在用户手势内。之后调用方再去打开链接（新标签页抢焦点也不影响已登记的写入）。
 *
 * @param {object} opts
 * @param {string} opts.machineId 机器编号（写审计用）
 * @param {boolean} opts.hasPassword 没有密码就只打开链接并说明
 * @param {string} opts.source 从哪个页面触发：'detail' | 'list'（写审计用）
 * @param {string} [opts.projectId] 项目详情页带上，便于追溯
 * @param {(msg: string, type: string) => void} [opts.notify] 提示回调（默认走 toast）
 * @returns {Promise<void>}
 */
export function openAndCopyPassword(opts) {
  const { machineId, hasPassword, source, projectId = "", notify } = opts;
  const say = notify || ((msg, type) => { showToast(msg, type); });
  const okMsg = `已打开 ${machineId}，访问密码已复制到剪贴板。`;
  const failMsg = `已打开 ${machineId}，但自动复制失败（浏览器不允许）：请点「显示」后手动复制。`;

  if (!hasPassword) {
    say(`已打开 ${machineId}；这台机器没有设置访问密码。`, "info");
    return Promise.resolve();
  }

  // 同步发起：取密码（Promise）+ 登记剪贴板写入（手势内）。
  const pwPromise = fetchPassword(machineId, source, projectId);
  let writePromise = null;
  if (canUseClipboardItem()) {
    try {
      const item = new ClipboardItem({
        // 取密码失败时**必须 reject**，不能写空串——否则会把用户剪贴板里原有的内容清掉。
        // reject 后 write() 失败，剪贴板保持原样，下面统一走错误提示。
        "text/plain": pwPromise.then((r) => {
          if (!r.ok) throw new Error(r.error || "取密码失败");
          return new Blob([r.password], { type: "text/plain" });
        }),
      });
      writePromise = navigator.clipboard.write([item]);
      // r.ok 为 false 时下面会提前 return，不再 await writePromise；
      // 这里挂一个空 catch 避免「未处理的 Promise 拒绝」刷控制台。
      writePromise.catch(() => {});
    } catch (_) {
      writePromise = null;  // 构造失败就走取到密码后的普通路径
    }
  }

  return pwPromise.then((r) => {
    if (!r.ok) {
      say(`已打开 ${machineId}；${r.error}`, "error");
      return;
    }
    if (writePromise) {
      // 已登记：等它落地；失败再退回 writeText / execCommand。
      return writePromise.then(
        () => say(okMsg, "success"),
        () => copyText(r.password).then((ok) => say(ok ? okMsg : failMsg, ok ? "success" : "error")),
      );
    }
    return copyText(r.password).then((ok) => say(ok ? okMsg : failMsg, ok ? "success" : "error"));
  });
}
