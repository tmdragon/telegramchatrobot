// artifact-expiry.js：产物下载链接（recognized_as="artifact_url"）的有效期徽章。
//
// 徽章首次由服务端渲染（模板里 `url | artifact_expiry`）。内联编辑换掉链接后，
// 单元格里的旧徽章不会自己更新——用户刚贴上新鲜链接却还看着"已过期"是最容易
// 误判的一种残留。所以编辑结束后按 field_id 回服务端重取一次。
//
// 判定逻辑（expires 解析、阈值、文案）只在 src/web/artifact_links.py 一份，
// JS 不重复实现，避免两套规则各说各话。

import { getJson } from "./api.js";
import { errors } from "./status-bar.js";

const ARTIFACT_RECOGNIZED = "artifact_url";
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
  // 样式类只取服务端给的 state，不从链接内容推断。
  badge.className = `expiry-badge expiry-badge--${data.state || "unknown"}`;
  badge.textContent = text;
  badge.title = data.title || "";
}

export async function refreshExpiryBadge(cell, projectId, fieldId) {
  if (!cell || cell.dataset.recognizedAs !== ARTIFACT_RECOGNIZED) return;
  const url = `/api/projects/${encodeURIComponent(projectId)}/fields/${encodeURIComponent(fieldId)}/expiry`;
  try {
    applyBadge(cell, await getJson(url));
  } catch (e) {
    // 取不到就不显示：留着一个可能已经过时的"已过期"比不显示更糟。
    const badge = cell.querySelector(BADGE_SELECTOR);
    if (badge) badge.remove();
    errors.bump(`expiry refresh failed: ${e.detail || e.message}`);
  }
}
