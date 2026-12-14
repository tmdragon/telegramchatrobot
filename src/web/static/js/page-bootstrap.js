// page-bootstrap.js：page dispatcher。
// 读 <body data-page="...">，动态 import 对应的 feature module 并调用 init()。
// base 页面（所有页面都挂的）放这里统一 import。

import { mount as mountStatusBar } from "./status-bar.js";
import { start as startAutoRefresh } from "./auto-refresh.js";
import { init as initTabClient } from "./tab-client.js";

// base 模块：状态栏 + 自动刷新（所有页都启用；超时/暂停由 status-bar 控件决定）
mountStatusBar();
startAutoRefresh();
// 独立打开的页面点左侧菜单 → 进 /shell 外壳开内部页签（在外壳里时它自己什么都不做）
initTabClient();

// page-specific 模块：按 data-page 加载
// 注意：mappings 页面的 CRUD JS 处理器不在 Phase 2 范围（T10b 决定）；
// 该页面仅渲染，按钮存在但不响应 —— 无 mapping-crud.js 模块。
const PAGE_MODULES = {
  overview: () => import("./overview-live.js").then(async (m) => {
    m.start();
    const np = await import("./new-project.js");
    np.init();
    const pd = await import("./project-delete.js");
    pd.init();
    const mem = await import("./overview-check-memory.js");
    mem.init();
    const top = await import("./overview-back-to-top.js");
    top.init();
  }),
  detail: () => import("./inline-edit.js").then(async (m) => {
    m.init();
    // 改编号模块：返回它，外层 dispatcher 会调它的 init()
    return import("./rename-project.js");
  }),
  groups: () => import("./groups.js"),
  mappings: () => import("./mappings-crud.js"),
  online: () => import("./online.js"),
  settings: () => import("./settings.js"),
  review: () => import("./review-project-picker.js").then(async (m) => {
    m.init();
    // 选项目 → 查机器 / 拦截创建；失败任务上的「删除」；任务区域定时轮询。
    const panel = await import("./review-machine-panel.js");
    panel.init();
    const del = await import("./review-task-delete.js");
    del.init();
    const poll = await import("./review-task-poll.js");
    poll.init();
  }),
};

const page = document.body.dataset.page || "overview";
const loader = PAGE_MODULES[page];
if (loader) {
  loader().then((mod) => {
    // 有的 loader 自己已经把活干完了、返回 undefined（如 overview），没有 init 可调。
    if (mod && typeof mod.init === "function") mod.init();
  }).catch((err) => {
    console.error("page module load failed", err);
  });
}

// 左导航 active 标记:根据 <body data-page> 高亮当前链接
document.querySelectorAll(".sidebar__link").forEach((el) => {
  if (el.dataset.pageTarget === page) el.classList.add("sidebar__link--active");
});