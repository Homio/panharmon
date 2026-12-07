/**
 * 通用组件与 DOM 辅助。页面通过 ctx.ui 使用：
 * h / toast / modal / lightbox / promptText / guide / emptyState / badge / progress / thumbnail / dirBrowser。
 */

import api from "./api.js";
import icons from "./icons.js";
import strings from "./strings.js";

/* -------------------------------------------------------------------------- */
/* DOM 辅助                                                                    */
/* -------------------------------------------------------------------------- */

/** HTML 布尔属性：值为假时必须不输出（`selected="false"` 仍会被浏览器视为选中）。 */
const BOOLEAN_ATTRS = new Set([
  "selected", "checked", "disabled", "readonly", "multiple", "required",
  "hidden", "autofocus", "open", "controls", "muted", "loop", "autoplay",
]);

export function h(tag, attrs = {}, children = []) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value == null) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key === "html") el.innerHTML = value;
    else if (key === "style") Object.assign(el.style, value);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") {
      el.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (BOOLEAN_ATTRS.has(key)) {
      if (value) el.setAttribute(key, "");
    } else {
      el.setAttribute(key, value);
    }
  }
  for (const child of [].concat(children)) {
    if (child == null || child === false) continue;
    if (typeof child === "number") {
      el.appendChild(document.createTextNode(String(child)));
    } else if (typeof child === "string" && child.trim().startsWith("<svg")) {
      // 内联 SVG 字符串：解析为节点注入，避免被当文本转义
      const wrap = document.createElement("span");
      wrap.style.display = "contents";
      wrap.innerHTML = child;
      while (wrap.firstChild) el.appendChild(wrap.firstChild);
    } else if (typeof child === "string") {
      el.appendChild(document.createTextNode(child));
    } else {
      el.appendChild(child);
    }
  }
  return el;
}

const s = strings;

/* -------------------------------------------------------------------------- */
/* Toast                                                                       */
/* -------------------------------------------------------------------------- */

let toastStack = null;

function toast(message, type = "ok") {
  if (!toastStack) {
    toastStack = h("div", { class: "toast-stack" });
    document.body.appendChild(toastStack);
  }
  const node = h(
    "div",
    { class: `toast toast--${type}` },
    [icons.svg(type === "danger" ? "danger" : "check", 16), message]
  );
  toastStack.appendChild(node);
  setTimeout(() => {
    node.style.opacity = "0";
    node.style.transition = `opacity 150ms ${getComputedStyle(document.documentElement).getPropertyValue("--ease")}`;
    setTimeout(() => node.remove(), 180);
  }, 2600);
}

/* -------------------------------------------------------------------------- */
/* 徽标 / 进度 / 骨架 / 空状态                                                 */
/* -------------------------------------------------------------------------- */

function badge(text, variant = "") {
  return h("span", { class: `badge${variant ? ` badge--${variant}` : ""}` }, text);
}

function dot(variant = "") {
  return h("span", { class: `dot${variant ? ` dot--${variant}` : ""}` });
}

function progress(value) {
  const bar = h("div", { class: "progress__bar", style: { width: `${Math.max(0, Math.min(100, value || 0))}%` } });
  return h("div", { class: "progress" }, bar);
}

function emptyState(icon = "database", title = s.common.empty, hint = "") {
  return h("div", { class: "empty" }, [
    h("div", { class: "empty__icon" }, icons.svg(icon, 24)),
    h("div", { class: "empty__title", text: title }),
    hint ? h("div", { class: "empty__hint", text: hint }) : null,
  ]);
}

/* -------------------------------------------------------------------------- */
/* 内联引导卡（未配置 / 未就绪）                                                 */
/* -------------------------------------------------------------------------- */

function guide({ message, title, actionLabel = s.common.openSettings, onAction }) {
  return h("div", { class: "guide" }, [
    h("div", { class: "guide__icon" }, icons.svg("warn", 20)),
    h("div", { class: "guide__body" }, [
      h("div", { class: "guide__title", text: title || s.guide.missingPaths }),
      h("div", { class: "guide__desc", text: message }),
    ]),
    h("button", { class: "btn btn--ghost", onclick: onAction }, [
      icons.svg("settings", 16),
      actionLabel,
    ]),
  ]);
}

/* -------------------------------------------------------------------------- */
/* 模态框                                                                      */
/* -------------------------------------------------------------------------- */

function modal({ title, body, actions = [], closable = true }) {
  const mask = h("div", { class: "modal-mask" });
  const dialog = h("div", { class: "modal", role: "dialog", "aria-modal": "true" });

  const closeBtn = closable
    ? h("button", {
        class: "btn btn--icon btn--ghost",
        "aria-label": s.common.cancel,
        onclick: close,
      }, icons.svg("close", 16))
    : null;

  const head = h("div", { class: "modal__head" }, [
    h("div", { class: "modal__title", text: title }),
    closeBtn,
  ]);
  const bodyEl = h("div", { class: "modal__body" });
  if (body instanceof Node) bodyEl.appendChild(body);
  else if (body != null) bodyEl.textContent = String(body);

  const foot = h("div", { class: "modal__foot" });
  const resolvedActions = actions.map((act) => {
    const btn = h(
      "button",
      {
        class: `btn ${act.variant ? `btn--${act.variant}` : "btn--ghost"}`,
        onclick: () => {
          const result = act.onClick && act.onClick();
          if (act.closeOnClick !== false) close();
          return result;
        },
      },
      act.label
    );
    foot.appendChild(btn);
    return btn;
  });

  dialog.appendChild(head);
  dialog.appendChild(bodyEl);
  if (actions.length) dialog.appendChild(foot);
  mask.appendChild(dialog);

  function close() {
    mask.remove();
  }

  if (closable) {
    mask.addEventListener("mousedown", (ev) => {
      if (ev.target === mask) close();
    });
  }
  document.body.appendChild(mask);

  return { close, el: dialog, body: bodyEl, actions: resolvedActions };
}

/**
 * 确认对话框（基于 modal）：返回 Promise<boolean>，取消 / 关闭 / 点遮罩均为 false。
 * @param {{title: string, message?: string|Node, confirmLabel?: string, cancelLabel?: string, danger?: boolean}} opts
 *   danger=true 时确认按钮使用危险色，用于不可恢复的操作。
 */
function confirmDialog({ title, message = "", confirmLabel = strings.common.confirm, cancelLabel = strings.common.cancel, danger = false }) {
  return new Promise((resolve) => {
    let decided = false;
    const body = message instanceof Node ? message : h("p", { class: "modal__message", text: message });
    const m = modal({
      title,
      body,
      actions: [
        { label: cancelLabel, variant: "ghost", onClick: () => { decided = false; } },
        { label: confirmLabel, variant: danger ? "danger" : "primary", onClick: () => { decided = true; } },
      ],
    });
    const observer = new MutationObserver(() => {
      if (m.el.isConnected) return;
      observer.disconnect();
      resolve(decided);
    });
    observer.observe(document.body, { childList: true });
  });
}

/* -------------------------------------------------------------------------- */
/* 图片灯箱：全屏查看 · 滚轮 / 双指缩放 · 拖拽平移                               */
/* -------------------------------------------------------------------------- */

const LB_MIN_SCALE = 0.05; // 相对图片原始像素
const LB_MAX_SCALE = 10;

/**
 * 打开图片灯箱。缩放 1.0 = 图片原始像素 1:1；打开时自动"适应窗口"。
 * @param {{src: string, name?: string, downloadUrl?: string}} opts
 */
function lightbox({ src, name = "", downloadUrl }) {
  const t = strings.lightbox;
  const root = h("div", { class: "lightbox", role: "dialog", "aria-modal": "true", tabindex: "-1" });
  const stage = h("div", { class: "lightbox__stage" });
  const img = h("img", { class: "lightbox__img", src, alt: name, draggable: "false" });
  stage.appendChild(img);

  const zoomLabel = h("span", { class: "lightbox__zoom", text: "100%" });
  const fsBtn = h("button", { class: "btn btn--ghost", type: "button", onclick: toggleFullscreen }, t.fullscreen);
  const tool = (label, fn, title) =>
    h("button", { class: "btn btn--ghost", type: "button", title: title || label, onclick: fn }, label);
  const bar = h("div", { class: "lightbox__bar" }, [
    h("div", { class: "lightbox__title", text: name }),
    h("div", { class: "lightbox__tools" }, [
      tool("−", () => zoomBy(1 / 1.25), t.zoomOut),
      zoomLabel,
      tool("+", () => zoomBy(1.25), t.zoomIn),
      tool(t.fit, () => fit()),
      tool(t.actual, () => setScale(1)),
      fsBtn,
      downloadUrl
        ? h("a", { class: "btn btn--ghost", href: downloadUrl, download: name || "" }, t.download)
        : null,
      tool(t.close, () => close()),
    ]),
  ]);
  root.appendChild(bar);
  root.appendChild(stage);
  root.appendChild(h("div", { class: "lightbox__hint", text: t.hint }));
  document.body.appendChild(root);
  document.body.classList.add("is-lightbox");
  root.focus();

  // 视图状态：translate(x, y) scale(s)，transform-origin 固定为左上角
  const view = { x: 0, y: 0, s: 1 };
  const pointers = new Map();
  let fitScale = 1;
  let animated = true;
  let dragStart = null;
  let pinchStart = null;
  let moved = false;

  function apply() {
    img.style.transition = animated ? "transform 140ms ease" : "none";
    img.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.s})`;
    zoomLabel.textContent = `${Math.round(view.s * 100)}%`;
  }

  /** 以舞台内坐标 (px, py) 为锚点缩放到 scale。 */
  function zoomTo(scale, px, py) {
    const rect = stage.getBoundingClientRect();
    const ax = px == null ? rect.width / 2 : px;
    const ay = py == null ? rect.height / 2 : py;
    const next = Math.min(LB_MAX_SCALE, Math.max(LB_MIN_SCALE, scale));
    const k = next / view.s;
    view.x = ax - (ax - view.x) * k;
    view.y = ay - (ay - view.y) * k;
    view.s = next;
    apply();
  }

  function zoomBy(factor) {
    animated = true;
    zoomTo(view.s * factor);
    clampPan();
  }

  function setScale(scale) {
    animated = true;
    zoomTo(scale);
    clampPan();
  }

  /** 适应窗口：整图居中显示。 */
  function fit() {
    if (!img.naturalWidth) return;
    const rect = stage.getBoundingClientRect();
    view.s = Math.min(rect.width / img.naturalWidth, rect.height / img.naturalHeight);
    fitScale = view.s;
    view.x = (rect.width - img.naturalWidth * view.s) / 2;
    view.y = (rect.height - img.naturalHeight * view.s) / 2;
    animated = true;
    apply();
  }

  /** 图小于舞台时居中；大于舞台时至少保留贴边，不允许整图拖出视野。 */
  function clampPan() {
    const rect = stage.getBoundingClientRect();
    const w = img.naturalWidth * view.s;
    const hgt = img.naturalHeight * view.s;
    view.x = w <= rect.width ? (rect.width - w) / 2 : Math.min(0, Math.max(rect.width - w, view.x));
    view.y = hgt <= rect.height ? (rect.height - hgt) / 2 : Math.min(0, Math.max(rect.height - hgt, view.y));
  }

  function onWheel(ev) {
    ev.preventDefault();
    animated = false;
    const rect = stage.getBoundingClientRect();
    // 单次滚轮最多 ±2 倍，避免高分辨率滚轮 / 触控板一次事件跳得过大
    const factor = Math.min(2, Math.max(0.5, Math.exp(-ev.deltaY * 0.0015)));
    zoomTo(view.s * factor, ev.clientX - rect.left, ev.clientY - rect.top);
    clampPan();
  }

  function onPointerDown(ev) {
    if (ev.button !== 0) return;
    stage.setPointerCapture(ev.pointerId);
    pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    if (pointers.size === 1) {
      dragStart = { x: ev.clientX, y: ev.clientY };
      moved = false;
    } else if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      pinchStart = { dist: Math.hypot(a.x - b.x, a.y - b.y), scale: view.s };
      dragStart = null;
    }
  }

  function onPointerMove(ev) {
    if (!pointers.has(ev.pointerId)) return;
    pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    if (pointers.size === 2 && pinchStart) {
      const [a, b] = [...pointers.values()];
      const rect = stage.getBoundingClientRect();
      const dist = Math.hypot(a.x - b.x, a.y - b.y);
      animated = false;
      zoomTo(pinchStart.scale * (dist / pinchStart.dist), (a.x + b.x) / 2 - rect.left, (a.y + b.y) / 2 - rect.top);
      moved = true;
      return;
    }
    if (!dragStart) return;
    const dx = ev.clientX - dragStart.x;
    const dy = ev.clientY - dragStart.y;
    if (!moved && Math.hypot(dx, dy) < 3) return;
    moved = true;
    stage.classList.add("is-dragging");
    animated = false;
    view.x += dx;
    view.y += dy;
    dragStart = { x: ev.clientX, y: ev.clientY };
    clampPan();
    apply();
  }

  function onPointerUp(ev) {
    pointers.delete(ev.pointerId);
    if (pointers.size < 2) pinchStart = null;
    if (pointers.size === 0) {
      dragStart = null;
      stage.classList.remove("is-dragging");
    } else if (pointers.size === 1) {
      const [p] = [...pointers.values()];
      dragStart = { x: p.x, y: p.y };
    }
  }

  function onDblClick(ev) {
    const rect = stage.getBoundingClientRect();
    animated = true;
    if (view.s < 0.999) zoomTo(1, ev.clientX - rect.left, ev.clientY - rect.top);
    else fit();
  }

  function onStageClick(ev) {
    if (ev.target === stage && !moved) close();
  }

  function toggleFullscreen() {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else if (root.requestFullscreen) root.requestFullscreen().catch(() => {});
  }

  function onFullscreenChange() {
    fsBtn.textContent = document.fullscreenElement ? t.exitFullscreen : t.fullscreen;
    onResize();
  }

  function onResize() {
    if (!img.naturalWidth) return;
    if (Math.abs(view.s - fitScale) / fitScale < 0.01) fit();
    else clampPan();
    apply();
  }

  function onKeydown(ev) {
    if (ev.key === "Escape") { close(); return; }
    if (ev.key === "+" || ev.key === "=") zoomBy(1.25);
    else if (ev.key === "-" || ev.key === "_") zoomBy(1 / 1.25);
    else if (ev.key === "0") fit();
    else if (ev.key === "1") setScale(1);
    else return;
    ev.preventDefault();
  }

  stage.addEventListener("wheel", onWheel, { passive: false });
  stage.addEventListener("pointerdown", onPointerDown);
  stage.addEventListener("pointermove", onPointerMove);
  stage.addEventListener("pointerup", onPointerUp);
  stage.addEventListener("pointercancel", onPointerUp);
  stage.addEventListener("dblclick", onDblClick);
  stage.addEventListener("click", onStageClick);
  document.addEventListener("keydown", onKeydown);
  document.addEventListener("fullscreenchange", onFullscreenChange);
  window.addEventListener("resize", onResize);
  img.addEventListener("load", fit);
  if (img.complete && img.naturalWidth) fit();

  function close() {
    stage.removeEventListener("wheel", onWheel);
    stage.removeEventListener("pointerdown", onPointerDown);
    stage.removeEventListener("pointermove", onPointerMove);
    stage.removeEventListener("pointerup", onPointerUp);
    stage.removeEventListener("pointercancel", onPointerUp);
    stage.removeEventListener("dblclick", onDblClick);
    stage.removeEventListener("click", onStageClick);
    document.removeEventListener("keydown", onKeydown);
    document.removeEventListener("fullscreenchange", onFullscreenChange);
    window.removeEventListener("resize", onResize);
    if (document.fullscreenElement === root) document.exitFullscreen().catch(() => {});
    document.body.classList.remove("is-lightbox");
    root.remove();
  }

  return { close, fit, zoomBy };
}

/* -------------------------------------------------------------------------- */
/* 提示词文本：默认按行数截断，点击弹出完整内容并可复制                           */
/* -------------------------------------------------------------------------- */

/**
 * @param {string} text 完整提示词
 * @param {{lines?: number}} opts 截断行数（默认 2 行）
 */
function promptText(text, { lines = 2 } = {}) {
  const full = String(text || "");
  const el = h("div", {
    class: "clamp-text",
    text: full,
    title: full.length > 120 ? `${full.slice(0, 120)}…` : full,
    style: { "--clamp-lines": lines },
    onclick: () => openPrompt(full),
  });
  return el;
}

function openPrompt(full) {
  const pre = h("pre", { class: "prompt-full", text: full });
  modal({
    title: strings.common.promptFull,
    body: pre,
    actions: [{
      label: strings.common.copy,
      variant: "primary",
      closeOnClick: false,
      onClick: async () => {
        try {
          await navigator.clipboard.writeText(full);
          toast(strings.common.copied, "ok");
        } catch (err) {
          // 非安全上下文（http 局域网访问）没有 clipboard API：退回手动选中
          const range = document.createRange();
          range.selectNodeContents(pre);
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
          toast(strings.common.copyFailed, "danger");
        }
      },
    }],
  });
}

/* -------------------------------------------------------------------------- */
/* 媒体缩略图（失败回退占位）                                                    */
/* -------------------------------------------------------------------------- */

function thumbnail({ slot, path, name, icon = "image" }) {
  const wrap = h("div", { class: "thumb" });
  if (!path) {
    wrap.appendChild(h("div", { class: "thumb__fallback" }, icons.svg(icon, 26)));
    return wrap;
  }
  const img = h("img", {
    src: api.thumbUrl(slot, path),
    alt: name || "",
    loading: "lazy",
    onerror() {
      img.replaceWith(h("div", { class: "thumb__fallback" }, icons.svg(icon, 26)));
    },
  });
  wrap.appendChild(img);
  return wrap;
}

/* -------------------------------------------------------------------------- */
/* 目录浏览器对话框                                                              */
/* -------------------------------------------------------------------------- */

/**
 * @param {Object} opts
 * @param {'model'|'footage'|'output'|'voice'} opts.kind
 * @param {string} [opts.current] 初始路径（空=主目录）
 * @param {(path:string)=>void} opts.onPick 选中回调
 */
/** 这些 kind 下文件可直接点选（voice=本地音色 .onnx）。 */
const FILE_KINDS = ["voice"];

function dirBrowser({ kind = "model", current = "", onPick }) {
  let cur = current || "";
  // 初始路径若是文件（如已选的音色文件），从其所在目录开始浏览
  if (current && !current.endsWith("/") && /\.[A-Za-z0-9]+$/.test(current) && FILE_KINDS.includes(kind)) {
    cur = current.replace(/\/[^/]*$/, "") || "";
  }
  let showHidden = false;

  const listEl = h("div", { class: "browser__list" });
  const crumbEl = h("div", { class: "browser__crumb" });
  const metaEl = h("div", { class: "browser__meta" });
  const newFolderInput = h("input", { class: "input", placeholder: s.common.newFolder, style: { maxWidth: "180px" } });

  const box = h("div", {}, [
    crumbEl,
    listEl,
    h(
      "div",
      { style: { display: "flex", gap: "10px", marginTop: "12px", alignItems: "center", flexWrap: "wrap" } },
      [
        h("button", {
          class: "btn btn--ghost btn--sm",
          onclick: () => { cur = ""; reload(); },
        }, [icons.svg("home", 14), s.common.home]),
        h("label", { style: { display: "inline-flex", gap: "6px", alignItems: "center", color: "var(--text-2)", fontSize: "12px" } }, [
          h("input", {
            type: "checkbox",
            onchange: (ev) => { showHidden = ev.target.checked; reload(); },
          }),
          s.common.hidden,
        ]),
        h("div", { style: { flex: 1 } }),
        newFolderInput,
        h("button", { class: "btn btn--ghost btn--sm", onclick: makeFolder }, s.common.newFolder),
      ]
    ),
    metaEl,
  ]);

  const dlg = modal({
    title: s.common.browse,
    body: box,
    actions: [
      { label: s.common.cancel, variant: "ghost", closeOnClick: true },
      {
        label: FILE_KINDS.includes(kind) ? s.common.confirm : s.common.choose,
        variant: "primary",
        closeOnClick: true,
        onClick: () => onPick && onPick(cur),
      },
    ],
  });

  async function reload() {
    listEl.innerHTML = "";
    metaEl.textContent = s.common.loading;
    const params = { path: cur, kind };
    if (showHidden) params.hidden = "1";
    const res = await api.get(`/api/config/browse${api.qs(params)}`);
    if (!res.ok) {
      metaEl.textContent = res.error || s.error.network;
      return;
    }
    const data = res.data;
    cur = data.path || cur;
    renderCrumb(data);
    metaEl.textContent = data.error || "";

    const entries = data.entries || [];
    if (!entries.length && !data.error) {
      listEl.appendChild(h("div", { class: "empty__hint", style: { padding: "16px", textAlign: "center" } }, s.common.empty));
    }
    entries.forEach((entry) => {
      const iconName = entry.is_dir ? "folder" : "file";
      const item = h(
        "button",
        {
          class: "browser__item",
          onclick: () => {
            if (entry.is_dir) {
              cur = entry.path;
              reload();
            } else if (FILE_KINDS.includes(kind)) {
              onPick && onPick(entry.path);
              dlg.close();
            }
          },
        },
        [icons.svg(iconName, 16), h("span", { class: "ellipsis", text: entry.name })]
      );
      listEl.appendChild(item);
    });

    (data.suggestions || []).forEach((suggestion) => {
      const chip = h(
        "button",
        {
          class: "badge",
          style: { cursor: "pointer" },
          title: suggestion,
          onclick: () => { cur = suggestion; reload(); },
        },
        suggestion
      );
      listEl.appendChild(h("div", { style: { marginTop: "6px" } }, chip));
    });
  }

  function renderCrumb(data) {
    crumbEl.innerHTML = "";
    const homeBtn = h("button", { onclick: () => { cur = ""; reload(); } }, s.common.home);
    crumbEl.appendChild(homeBtn);
    const parts = (data.path || "").split("/").filter(Boolean);
    let acc = data.path.startsWith("/") ? "/" : "";
    parts.forEach((part, idx) => {
      acc += (acc.endsWith("/") ? "" : "/") + part;
      crumbEl.appendChild(h("span", { text: "/" }));
      const seg = h(
        "button",
        { onclick: () => { cur = acc; reload(); } },
        part
      );
      crumbEl.appendChild(seg);
    });
  }

  async function makeFolder() {
    const name = newFolderInput.value.trim();
    if (!name) return;
    const res = await api.post("/api/config/mkdir", { parent: cur, name });
    if (res.ok) {
      newFolderInput.value = "";
      reload();
    } else {
      metaEl.textContent = res.error || s.common.saveFailed;
    }
  }

  reload();
  return dlg;
}

export const ui = {
  h,
  icons,
  toast,
  badge,
  dot,
  progress,
  emptyState,
  guide,
  modal,
  confirm: confirmDialog,
  lightbox,
  promptText,
  thumbnail,
  dirBrowser,
};

export default ui;
