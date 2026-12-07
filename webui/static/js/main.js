/**
 * 应用启动：外壳渲染 + 哈希路由 + 全局状态接线。
 * 路由：#/create #/library #/editor #/jobs #/settings[?tab=...]
 */

import api from "./api.js";
import ui, { h } from "./ui.js";
import icons from "./icons.js";
import strings from "./strings.js";
import store from "./store.js";

import createPage from "./pages/create.js";
import libraryPage from "./pages/library.js";
import editorPage from "./pages/editor.js";
import jobsPage from "./pages/jobs.js";
import settingsPage from "./pages/settings.js";

const ROUTES = {
  "/create": createPage,
  "/library": libraryPage,
  "/editor": editorPage,
  "/jobs": jobsPage,
  "/settings": settingsPage,
};

const NAV = [
  { path: "/create", label: strings.nav.create, icon: "create" },
  { path: "/library", label: strings.nav.library, icon: "library" },
  { path: "/editor", label: strings.nav.editor, icon: "editor" },
  { path: "/jobs", label: strings.nav.jobs, icon: "jobs" },
  { path: "/settings", label: strings.nav.settings, icon: "settings" },
];

const DEFAULT_ROUTE = "/create";

/* -------------------------------------------------------------------------- */
/* 路由解析                                                                    */
/* -------------------------------------------------------------------------- */

function parseHash() {
  const raw = location.hash.replace(/^#/, "") || DEFAULT_ROUTE;
  const [path, query] = raw.split("?");
  const params = {};
  if (query) {
    query.split("&").forEach((pair) => {
      const [k, v] = pair.split("=");
      if (k) params[k] = decodeURIComponent(v || "");
    });
  }
  return { path: path || DEFAULT_ROUTE, params };
}

function navigate(hash) {
  location.hash = hash.startsWith("#") ? hash : `#${hash}`;
}

/* -------------------------------------------------------------------------- */
/* 外壳                                                                        */
/* -------------------------------------------------------------------------- */

const app = document.getElementById("app") || h("div", { id: "app" });
app.classList.add("app");
app.id = "app-shell";
const sidebar = h("aside", { class: "sidebar" });
const main = h("main", { class: "main" });
const topbar = h("header", { class: "topbar" });
const content = h("section", { class: "content", id: "content" });

const navEl = h("nav", { class: "nav" });
const topbarTitle = h("div", { class: "topbar__title" });
const topbarDesc = h("div", { class: "topbar__desc" });
// 折叠按钮放在品牌行右侧（折叠后居中显示在品牌标记下方）
const collapseBtn = h(
  "button",
  { class: "sidebar__toggle", type: "button", title: strings.topbar.collapse, "aria-label": strings.topbar.collapse, "aria-expanded": "true", onclick: toggleCollapse },
  icons.svg("chevron", 16)
);
const enginePill = h("div", { class: "pill", id: "engine-pill" });
const configPill = h("div", { class: "pill", id: "config-pill" });

function buildShell() {
  const brand = h("div", { class: "sidebar__brand" }, [
    h("div", { class: "sidebar__brand-mark", text: "P" }),
    h("div", { class: "sidebar__brand-text" }, [
      h("div", { class: "sidebar__brand-name", text: strings.app.brand }),
      h("div", { class: "sidebar__brand-sub", text: strings.app.brandSub }),
    ]),
    collapseBtn,
  ]);
  sidebar.appendChild(brand);
  sidebar.appendChild(navEl);

  topbar.appendChild(topbarTitle);
  topbar.appendChild(topbarDesc);
  topbar.appendChild(h("div", { class: "topbar__spacer" }));
  topbar.appendChild(h("div", { class: "topbar__group" }, [enginePill, configPill]));

  main.appendChild(topbar);
  main.appendChild(content);
  app.appendChild(sidebar);
  app.appendChild(main);
}

function toggleCollapse() {
  app.classList.toggle("is-collapsed");
  const collapsed = app.classList.contains("is-collapsed");
  const label = collapsed ? strings.topbar.expand : strings.topbar.collapse;
  collapseBtn.title = label;
  collapseBtn.setAttribute("aria-label", label);
  collapseBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
}
// 顶栏标题右侧的页面说明由各页模块的 desc 提供
function setTopbarText(label, desc) {
  topbarTitle.textContent = label;
  topbarDesc.textContent = desc || "";
  topbarDesc.hidden = !desc;
}

function buildNav(activePath) {
  navEl.innerHTML = "";
  NAV.forEach((item) => {
    const btn = h(
      "button",
      {
        class: `nav__item${item.path === activePath ? " is-active" : ""}`,
        onclick: () => navigate(item.path),
      },
      [icons.svg(item.icon, 18), h("span", { class: "nav__label", text: item.label })]
    );
    navEl.appendChild(btn);
  });
}

/* -------------------------------------------------------------------------- */
/* 顶栏胶囊                                                                    */
/* -------------------------------------------------------------------------- */

function renderPills() {
  // 引擎状态
  enginePill.innerHTML = "";
  const online = store.engineOnline();
  enginePill.appendChild(ui.dot(online ? "ok" : "warn"));
  enginePill.appendChild(
    h("span", { text: online ? strings.topbar.engineOnline : strings.topbar.engineOffline })
  );

  // 配置完整性
  configPill.innerHTML = "";
  const ready = store.configReady();
  configPill.appendChild(ui.dot(ready ? "ok" : "warn"));
  configPill.appendChild(
    h("span", { text: ready ? strings.topbar.configReady : strings.topbar.configIncomplete })
  );
  configPill.style.cursor = "pointer";
  configPill.onclick = () => navigate("/settings?tab=paths");
}

/* -------------------------------------------------------------------------- */
/* 页面渲染                                                                     */
/* -------------------------------------------------------------------------- */

let currentDestroy = null;

function renderRoute() {
  const { path, params } = parseHash();
  const page = ROUTES[path] || ROUTES[DEFAULT_ROUTE];

  buildNav(path);
  const navItem = NAV.find((n) => n.path === path);
  setTopbarText(navItem ? navItem.label : strings.app.brand, page.desc);

  if (typeof currentDestroy === "function") {
    try { currentDestroy(); } catch { /* noop */ }
    currentDestroy = null;
  }
  content.innerHTML = "";

  const ctx = {
    api,
    store,
    ui,
    h,
    icons,
    strings,
    navigate,
    route: { path, params },
  };

  const result = page.mount(content, ctx);
  if (result && typeof result.destroy === "function") currentDestroy = result.destroy;
}

/* -------------------------------------------------------------------------- */
/* 启动                                                                        */
/* -------------------------------------------------------------------------- */

function bindEvents() {
  window.addEventListener("hashchange", renderRoute);
  store.on("change", renderPills);
}

async function boot() {
  buildShell();
  bindEvents();
  renderPills();
  await store.refresh();
  renderPills();
  renderRoute();
}

boot();
