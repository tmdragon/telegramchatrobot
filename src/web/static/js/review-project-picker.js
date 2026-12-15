// review-project-picker.js：提审工作台「启动提审准备任务」的项目选择。
//
// 原生 <select> 里有 233 个项目，从头翻到尾找一个项目基本不可用。这里给 select 旁边加一个
// 搜索框 + 结果列表：输入编号 / 名称 / 包名做模糊匹配，点一条就写回 select。
//
// 为什么保留 select：
//   - 表单提交读的是 FormData(form)，select 仍是唯一数据源，提交逻辑不用改；
//   - JS 没跑起来时（脚本加载失败等）页面退化成原来的原生下拉，功能不丢。
// 增强后把 select 隐藏、并且**清掉默认选中项**：原生下拉默认选第一个项目，
// 在这里很容易手滑建错任务，所以改成必须先搜再选。

const MAX_VISIBLE = 50;

// 比较前先归一化：大小写、分隔符、括号全不算差异，这样 kl1090 / KL-1090 / kl 1090 都能命中。
function normalize(text) {
  return String(text || "").toLowerCase().replace(/[\s\-_()（）\[\]【】:：.,，/\\]+/g, "");
}

// 子串命中：越靠前越高。分值区间 1001–2000，**永远**高于子序列命中。
function substringScore(hay, needle) {
  const idx = hay.indexOf(needle);
  return idx === -1 ? 0 : 2000 - Math.min(idx, 999);
}

// 顺序子序列命中：字符按顺序出现即可（kl1090 之于 KL-1090 Rummy Quest）。分值区间 100–500。
function subsequenceScore(hay, needle) {
  let matched = 0;
  let last = -1;
  let spread = 0;
  for (let pos = 0; pos < hay.length && matched < needle.length; pos += 1) {
    if (hay[pos] !== needle[matched]) continue;
    if (last !== -1) spread += pos - last - 1;
    last = pos;
    matched += 1;
  }
  return matched === needle.length ? 500 - Math.min(spread, 400) : 0;
}

function score(hay, needle) {
  return Math.max(substringScore(hay, needle), subsequenceScore(hay, needle));
}

// 项目名和包名来自表格，属于不可信内容：全程只用 textContent / createElement 渲染，不拼 HTML。
function highlight(el, text, rawQuery) {
  const query = rawQuery.trim();
  const at = query ? text.toLowerCase().indexOf(query.toLowerCase()) : -1;
  if (at === -1) {
    el.textContent = text;
    return;
  }
  const mark = document.createElement("mark");
  mark.textContent = text.slice(at, at + query.length);
  el.append(text.slice(0, at), mark, text.slice(at + query.length));
}

function labelOf(item) {
  return item.name ? `${item.id} — ${item.name}` : item.id;
}

export function init() {
  const root = document.querySelector("[data-project-picker]");
  if (!root) return;
  const select = root.querySelector("select");
  const input = root.querySelector(".project-picker__search");
  const list = root.querySelector(".project-picker__list");
  const status = root.querySelector("[data-picker-status]");
  if (!select || !input || !list || !status) return;

  const items = Array.from(select.options).map((option) => {
    const id = option.value;
    const name = option.dataset.name || "";
    const pkg = option.dataset.package || "";
    return { id, name, pkg, idNorm: normalize(id), hayNorm: normalize(`${id} ${name} ${pkg}`) };
  });

  root.classList.add("project-picker--enhanced");
  // select 被隐藏后没法弹出原生校验气泡，"必填"改由提交前在脚本里拦。
  select.required = false;
  select.selectedIndex = -1;

  let matches = [];
  let activeIndex = -1;
  let chosenLabel = "";

  // 选中/清空都要通知外面（机器面板要跟着换或清掉）。
  function notify(projectId) {
    document.dispatchEvent(new CustomEvent("cgr:review-project-change", {
      detail: { project_id: projectId || "" },
    }));
  }

  function setStatus(text) {
    status.textContent = text;
  }

  function setActive(index) {
    const options = list.querySelectorAll(".project-picker__option");
    options.forEach((el, i) => el.classList.toggle("is-active", i === index));
    activeIndex = index;
    const active = index >= 0 ? options[index] : null;
    if (active) {
      active.scrollIntoView({ block: "nearest" });
      input.setAttribute("aria-activedescendant", active.id);
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  }

  function render(query) {
    const needle = normalize(query);
    matches = needle
      ? items
          .map((item) => ({ item, rank: score(item.idNorm, needle) * 2 + score(item.hayNorm, needle) }))
          .filter((entry) => entry.rank > 0)
          // 编号命中权重加倍；同分时短的、字典序靠前的排前面。
          .sort((a, b) => b.rank - a.rank || a.item.id.length - b.item.id.length || a.item.id.localeCompare(b.item.id))
          .map((entry) => entry.item)
      : items.slice().sort((a, b) => a.id.localeCompare(b.id));

    list.textContent = "";
    setActive(-1);

    if (!matches.length) {
      const empty = document.createElement("li");
      empty.className = "project-picker__empty";
      empty.textContent = "没有匹配的项目";
      list.append(empty);
      setStatus(`无匹配（共 ${items.length} 个项目）`);
      return;
    }

    const visible = matches.slice(0, MAX_VISIBLE);
    visible.forEach((item, index) => {
      const li = document.createElement("li");
      li.className = "project-picker__option";
      li.setAttribute("role", "option");
      li.id = `task-project-option-${index}`;
      const idEl = document.createElement("span");
      idEl.className = "project-picker__option-id";
      highlight(idEl, item.id, query);
      const nameEl = document.createElement("span");
      nameEl.className = "project-picker__option-name";
      highlight(nameEl, item.pkg ? `${item.name} · ${item.pkg}` : item.name, query);
      li.append(idEl, nameEl);
      // mousedown 先于 blur：不让输入框失焦把列表关掉。
      li.addEventListener("mousedown", (event) => {
        event.preventDefault();
        choose(index);
      });
      list.append(li);
    });

    const hidden = matches.length - visible.length;
    setStatus(
      needle
        ? `匹配 ${matches.length} / ${items.length}` + (hidden > 0 ? `，只显示前 ${MAX_VISIBLE} 个，继续输入缩小范围` : "")
        : `共 ${items.length} 个项目，输入编号 / 名称 / 包名筛选`,
    );
  }

  function open() {
    root.classList.add("is-open");
    input.setAttribute("aria-expanded", "true");
  }

  function close() {
    root.classList.remove("is-open");
    input.setAttribute("aria-expanded", "false");
    setActive(-1);
    // 没选就离开：把输入框还原成上次选中的项目，免得下次看不出到底选了哪个。
    if (chosenLabel && input.value !== chosenLabel) input.value = chosenLabel;
  }

  function choose(index) {
    const item = matches[index];
    if (!item) return;
    select.value = item.id;
    chosenLabel = labelOf(item);
    input.value = chosenLabel;
    close();
    setStatus(`已选：${chosenLabel}`);
    notify(item.id);
  }

  input.addEventListener("focus", () => {
    // 聚焦时清掉上次选中的整串文字，否则按它过滤只剩一条，没法接着搜别的项目。
    if (input.value === chosenLabel) input.value = "";
    render(input.value);
    open();
  });
  input.addEventListener("input", () => {
    // 手改或清空输入框 = 现在没有选中任何项目：select 也要跟着清掉，
    // 否则提交时还会拿上一个项目去建任务，机器信息也会停在上一台。
    if (chosenLabel && input.value !== chosenLabel) {
      chosenLabel = "";
      select.selectedIndex = -1;
      setStatus(`共 ${items.length} 个项目，输入编号 / 名称 / 包名筛选`);
      notify("");
    }
    render(input.value);
    open();
  });
  input.addEventListener("keydown", (event) => {
    const last = Math.min(matches.length, MAX_VISIBLE) - 1;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      open();
      setActive(Math.min(activeIndex + 1, last));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive(Math.max(activeIndex - 1, 0));
    } else if (event.key === "Enter") {
      // 回车只负责选中，不提交表单：建任务是要落库的动作，不该由回车触发。
      event.preventDefault();
      choose(activeIndex >= 0 ? activeIndex : 0);
    } else if (event.key === "Escape") {
      close();
    }
  });
  input.addEventListener("blur", () => setTimeout(close, 120));
  document.addEventListener("click", (event) => {
    if (!root.contains(event.target)) close();
  });

  setStatus(`共 ${items.length} 个项目，输入编号 / 名称 / 包名筛选`);
}
