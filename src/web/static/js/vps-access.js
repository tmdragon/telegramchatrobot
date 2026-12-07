// vps-access.js：vps_info 分享链接（recognized_as="vps_info"）的有效期徽章。
//
// 徽章首次由服务端渲染（模板里 `cell | vps_access_status`）。内联编辑换掉整格内容后，
// 单元格里的旧徽章不会自己更新——刚贴上一条新链接却还看着"已过期"，是最容易误判的残留。
// 所以编辑结束后按 field_id 回服务端重取一次。
//
// 判定逻辑（标签切分、北京时间、阈值、文案）只在 src/web/vps_info.py 一份，
// JS 不重复实现。响应里没有链接、没有 key、没有密码，JS 也无从回显。

import { getJson } from "./api.js";
import { errors } from "./status-bar.js";

const VPS_RECOGNIZED = "vps_info";
const BADGE_SELECTOR = ".expiry-badge";

function applyBadge(cell, data) {
  const text = data && typeof data.text === "string" ? data.text : "";
  let badge = cell.querySelector(BADGE_SELECTOR);
  if (!text) {
    if (badge) badge.remove();
    return;
  }
  if (!badge) {
    badge = document.createElement("span");
    cell.append(badge);
  }
  // 样式类只取服务端给的 state，不从单元格内容推断。
  badge.className = `expiry-badge expiry-badge--${data.state || "unknown"}`;
  badge.textContent = text;
  badge.title = data.title || "";
}

export async function refreshVpsBadge(cell, projectId, fieldId) {
  if (!cell || cell.dataset.recognizedAs !== VPS_RECOGNIZED) return;
  const url = `/api/projects/${encodeURIComponent(projectId)}/fields/${encodeURIComponent(fieldId)}/vps-access`;
  try {
    applyBadge(cell, await getJson(url));
  } catch (e) {
    // 取不到就不显示：留着一个可能已经过时的"已过期"比不显示更糟。
    const badge = cell.querySelector(BADGE_SELECTOR);
    if (badge) badge.remove();
    errors.bump(`vps access refresh failed: ${e.detail || e.message}`);
  }
}
