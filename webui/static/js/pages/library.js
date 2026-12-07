/**
 * 素材库页：来源 / 类型筛选、目录树、网格/列表、多选删除、回收站、预览。
 * 模块接口：export default { id, mount(root, ctx) }
 *
 * 数据来源（后端可用端点）：
 *   - GET /api/assets/list?slot=footage|output|input → 逐文件 / 子目录列表（磁盘为准）
 *   - GET /api/jobs → AI 产物信息，仅用来给磁盘上的文件补充「AI 生成 / 生成时间」标记
 *   - DELETE /api/assets · GET /api/assets/trash · POST /api/assets/restore · DELETE /api/assets/trash
 *   - GET /api/assets/trash/media|thumb/{batch}/{slot}/{path} → 回收站内文件的预览 / 缩略图
 *
 * 清单原则：素材库只展示磁盘上真实存在的文件。任务记录里引用的文件若已被删除（移入回收站），
 * 不再以「图片不可见」的空卡片占位。
 */

import strings from "./library.strings.js";

const VIDEO_EXT = [".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"];
const IMAGE_EXT = [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"];
const AUDIO_EXT = [".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"];

function extOf(name) {
  const i = (name || "").lastIndexOf(".");
  return i >= 0 ? name.slice(i).toLowerCase() : "";
}

function mediaKind(name) {
  const e = extOf(name);
  if (VIDEO_EXT.includes(e)) return "video";
  if (IMAGE_EXT.includes(e)) return "image";
  if (AUDIO_EXT.includes(e)) return "audio";
  return "file";
}

function iconFor(kind) {
  return kind === "audio" ? "music" : kind === "video" ? "video" : kind === "folder" ? "library" : "image";
}

function formatSize(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(Math.floor(Math.log(n) / Math.log(1024)), units.length - 1);
  return `${(n / 1024 ** i).toFixed(i ? 1 : 0)} ${units[i]}`;
}

/** 接受秒级时间戳 / 毫秒 / ISO 字符串，输出「YYYY-MM-DD HH:mm」。 */
function formatTime(value) {
  if (value == null || value === "") return "";
  const n = Number(value);
  const d = new Date(typeof value === "number" || (typeof value === "string" && /^\d+$/.test(value)) ? (n < 1e12 ? n * 1000 : n) : value);
  if (Number.isNaN(d.getTime())) return String(value);
  const p = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function ensureStyle() {
  if (document.getElementById("library-page-css")) return;
  const link = document.createElement("link");
  link.id = "library-page-css";
  link.rel = "stylesheet";
  link.href = "/static/css/pages/library.css";
  document.head.appendChild(link);
}

export default {
  id: "library",
  desc: strings.desc,

  mount(root, ctx) {
    const { h, ui, icons, api, store } = ctx;
    ensureStyle();

    /** 磁盘上的素材（去重后）。source ∈ footage|output|input（文件所在目录），origin=ai 表示由任务生成。 */
    let items = [];
    let trash = { root: null, items: [], count: 0, bytes: 0 };
    let poll = null;
    let view = "grid";
    let sourceFilter = "all";
    let typeFilter = "all";
    let showTrash = false;
    const selected = new Map();
    let anchorKey = null;
    const expanded = new Set();
    let activeSlot = ctx.route?.params?.slot || null;
    let activeDir = ctx.route?.params?.dir || "";
    let lastSignature = "";

    /* ------------------------------ 容器 ------------------------------ */

    const bodyEl = h("div", { class: "library-layout" });
    const treeEl = h("div", { class: "library-tree" });
    const contentEl = h("div", { class: "library-content" });

    root.appendChild(bodyEl);
    bodyEl.appendChild(treeEl);
    bodyEl.appendChild(contentEl);

    /* ------------------------------ 数据加载 ------------------------------ */

    function keyOf(it) {
      return `${it.slot}:${it.path}`;
    }

    /** 任务记录 → 「slot:path」索引，只用于补充来源 / 时间，不直接生成清单。 */
    async function loadJobIndex() {
      const index = new Map();
      const res = await api.get("/api/jobs" + api.qs({ limit: 200 }));
      if (!res.ok || !res.data) return index;
      (res.data.items || []).forEach((job) => {
        if (!job.result || !Array.isArray(job.result.files)) return;
        job.result.files.forEach((f) => {
          const key = `${f.slot}:${f.path}`;
          if (!index.has(key)) index.set(key, { jobId: job.id, time: job.created_at });
        });
      });
      return index;
    }

    /** 目录树用 recursive=0（只要当前层子目录）；素材清单对产物目录根默认递归。 */
    async function fetchSlotAssets(slot, path = "", recursive = null) {
      const rec = recursive == null ? (!path && slot === "output" ? 1 : 0) : recursive;
      const params = { slot, path, recursive: rec };
      const res = await api.get("/api/assets/list" + api.qs(params));
      return res.ok && res.data && Array.isArray(res.data.items) ? res.data.items : [];
    }

    /** 组装当前清单：三个目录并集 + 任务信息补充；同一文件只保留一条。 */
    async function buildItems() {
      const [jobIndex, footage, output, input] = await Promise.all([
        loadJobIndex(),
        fetchSlotAssets("footage"),
        fetchSlotAssets("output"),
        fetchSlotAssets("input"),
      ]);
      const next = [];
      const seen = new Set();
      const push = (slot, it) => {
        const key = `${slot}:${it.path}`;
        if (seen.has(key)) return;
        seen.add(key);
        const job = jobIndex.get(key);
        next.push({
          slot,
          path: it.path,
          name: it.name,
          source: slot,
          origin: job ? "ai" : null,
          jobId: job ? job.jobId : null,
          kind: it.is_dir ? "folder" : it.kind === "other" ? "file" : it.kind,
          size: it.size,
          mtime: it.mtime,
          time: job ? job.time : it.mtime ? it.mtime * 1000 : null,
        });
      };
      footage.forEach((it) => push("footage", it));
      output.forEach((it) => push("output", it));
      input.forEach((it) => push("input", it));
      return next;
    }

    async function loadTrash() {
      const res = await api.get("/api/assets/trash");
      trash = res.ok && res.data ? res.data : { root: null, items: [], count: 0, bytes: 0 };
    }

    function signature() {
      const files = items.map((it) => `${keyOf(it)}|${it.size}|${it.mtime}`).join("\n");
      const tr = (trash.items || []).map((b) => `${b.batch}|${b.count}|${b.bytes}`).join("\n");
      return `${files}\n---\n${tr}`;
    }

    /** 重新读取磁盘；内容没变化时不重绘（轮询不闪烁、不丢滚动位置）。 */
    async function reload(force = false) {
      const [next] = await Promise.all([buildItems(), loadTrash()]);
      items = next;
      const sig = signature();
      if (!force && sig === lastSignature) return;
      lastSignature = sig;
      renderTree();
      renderToolbar(true);
    }

    /* ------------------------------ 目录树 ------------------------------ */

    function resolvedRoot(key) {
      return (store.state.resolved && store.state.resolved[key]) || null;
    }

    function renderTree() {
      treeEl.innerHTML = "";
      const roots = [
        { slot: "footage", key: "footage_root", label: strings.tree.footage, icon: "library" },
        { slot: "output", key: "output_root", label: strings.tree.output, icon: "folder" },
        { slot: "input", key: "input_root", label: strings.tree.input, icon: "folder" },
      ];

      treeEl.appendChild(
        h(
          "button",
          { class: `tree-node${!activeSlot && !showTrash ? " is-active" : ""}`, onclick: () => { showTrash = false; selectSlot(null, ""); } },
          [icons.svg("library", 16), h("span", { class: "tree-node__label", text: strings.tree.all })]
        )
      );

      roots.forEach((root) => {
        const abs = resolvedRoot(root.key);
        const node = h(
          "button",
          { class: `tree-node${!showTrash && activeSlot === root.slot && !activeDir ? " is-active" : ""}`, onclick: () => { showTrash = false; toggleNode(); } },
          [icons.svg(root.icon, 16), h("span", { class: "tree-node__label", text: root.label })]
        );
        const isOpen = expanded.has(root.slot);
        const childrenWrap = h("div", { class: "tree-children", style: { display: isOpen ? "flex" : "none" } });
        treeEl.appendChild(node);
        if (root.slot !== "input") treeEl.appendChild(childrenWrap);

        if (!abs) {
          node.disabled = true;
          node.style.opacity = "0.5";
          return;
        }

        /** 读取根目录下的子目录并渲染为子节点（每次展开都重新读取，目录变动即时可见）。 */
        async function loadChildren() {
          childrenWrap.innerHTML = "";
          childrenWrap.appendChild(h("div", { class: "tree-node__label", text: strings.tree.loading }));
          const entries = await fetchSlotAssets(root.slot, "", 0);
          childrenWrap.innerHTML = "";
          const dirs = entries.filter((e) => e.is_dir);
          if (!dirs.length) {
            childrenWrap.appendChild(h("div", { class: "tree-node__label", text: strings.tree.empty }));
            return;
          }
          dirs.forEach((entry) => {
            childrenWrap.appendChild(
              h(
                "button",
                { class: `tree-node${!showTrash && activeSlot === root.slot && activeDir === entry.path ? " is-active" : ""}`,
                  onclick: () => { showTrash = false; selectSlot(root.slot, entry.path); } },
                [icons.svg("folder", 14), h("span", { class: "tree-node__label", text: entry.name })]
              )
            );
          });
        }

        function toggleNode() {
          if (expanded.has(root.slot)) {
            expanded.delete(root.slot);
            childrenWrap.style.display = "none";
          } else {
            expanded.add(root.slot);
            childrenWrap.style.display = "flex";
            loadChildren();
          }
          selectSlot(root.slot, "");
        }

        if (isOpen) loadChildren();
      });

      const trashNode = h(
        "button",
        { class: `tree-node${showTrash ? " is-active" : ""}`, onclick: () => openTrash() },
        [
          icons.svg("trash", 16),
          h("span", { class: "tree-node__label", text: strings.toolbar.trash }),
          trash.count ? h("span", { class: "badge", text: String(trash.count) }) : null,
        ]
      );
      treeEl.appendChild(trashNode);
    }

    function selectSlot(slot, dir = "") {
      activeSlot = slot;
      activeDir = dir;
      renderTree();
      renderToolbar();
    }

    function openTrash() {
      showTrash = true;
      selected.clear();
      renderTree();
      renderToolbar();
      loadTrash().then(() => renderToolbar());
    }

    /* ------------------------------ 工具栏 ------------------------------ */

    function renderToolbar(keepScroll = false) {
      const scrollers = [contentEl, contentEl.parentElement].filter(Boolean);
      const tops = scrollers.map((el) => el.scrollTop);
      contentEl.innerHTML = "";

      const noPaths = !store.isConfigured("footage_root") && !store.isConfigured("output_root");
      if (noPaths && !showTrash) {
        contentEl.appendChild(
          ui.guide({ message: strings.guide.noPaths, actionLabel: strings.guide.goPaths, onAction: () => navigatePaths() })
        );
        if (keepScroll) scrollers.forEach((el, i) => { el.scrollTop = tops[i]; });
        return;
      }

      const toolbar = h("div", { class: "library-toolbar" });

      if (showTrash) {
        const back = h(
          "button",
          { class: "btn btn--ghost btn--sm", onclick: () => { showTrash = false; renderTree(); renderToolbar(); } },
          [icons.svg("back", 14), strings.toolbar.back]
        );
        const refresh = h(
          "button",
          { class: "btn btn--ghost btn--sm", onclick: () => reload(true) },
          [icons.svg("refresh", 14), strings.toolbar.refresh]
        );
        toolbar.appendChild(back);
        toolbar.appendChild(h("div", { class: "spacer" }));
        toolbar.appendChild(refresh);
        contentEl.appendChild(toolbar);
        contentEl.appendChild(renderTrash());
        if (keepScroll) scrollers.forEach((el, i) => { el.scrollTop = tops[i]; });
        return;
      }

      const sourceSel = h(
        "select",
        { class: "toolbar-select", onchange: (e) => { sourceFilter = e.target.value; renderToolbar(); } },
        [
          ["all", strings.toolbar.sourceAll],
          ["footage", strings.toolbar.sourceFootage],
          ["output", strings.toolbar.sourceOutput],
          ["input", strings.toolbar.sourceInput],
          ["ai", strings.toolbar.sourceAi],
        ].map(([v, l]) => h("option", { value: v, text: l }))
      );
      sourceSel.value = sourceFilter;

      const typeSel = h(
        "select",
        { class: "toolbar-select", onchange: (e) => { typeFilter = e.target.value; renderToolbar(); } },
        [
          ["all", strings.toolbar.typeAll],
          ["video", strings.toolbar.typeVideo],
          ["image", strings.toolbar.typeImage],
          ["audio", strings.toolbar.typeAudio],
        ].map(([v, l]) => h("option", { value: v, text: l }))
      );
      typeSel.value = typeFilter;

      const viewGrid = h(
        "button",
        { class: `btn btn--ghost btn--sm${view === "grid" ? " is-active" : ""}`, onclick: () => { view = "grid"; renderToolbar(); } },
        strings.toolbar.grid
      );
      const viewList = h(
        "button",
        { class: `btn btn--ghost btn--sm${view === "list" ? " is-active" : ""}`, onclick: () => { view = "list"; renderToolbar(); } },
        strings.toolbar.list
      );

      const spacer = h("div", { class: "spacer" });

      const trashBtn = h(
        "button",
        { class: "btn btn--ghost btn--sm", onclick: () => openTrash() },
        [icons.svg("trash", 14), strings.toolbar.trash, trash.count ? h("span", { class: "badge", text: String(trash.count) }) : null]
      );

      const refreshBtn = h(
        "button",
        { class: "btn btn--ghost btn--sm", onclick: () => reload(true) },
        [icons.svg("refresh", 14), strings.toolbar.refresh]
      );

      toolbar.appendChild(sourceSel);
      toolbar.appendChild(typeSel);
      toolbar.appendChild(viewGrid);
      toolbar.appendChild(viewList);
      toolbar.appendChild(spacer);

      const fileInput = h("input", { type: "file", style: { display: "none" } });
      fileInput.onchange = () => uploadFile(fileInput);
      const uploadBtn = h("button", { class: "btn btn--primary btn--sm", onclick: () => fileInput.click() }, [
        icons.svg("file", 14),
        strings.toolbar.upload,
      ]);
      toolbar.appendChild(uploadBtn);
      toolbar.appendChild(fileInput);

      toolbar.appendChild(trashBtn);
      toolbar.appendChild(refreshBtn);
      contentEl.appendChild(toolbar);

      // 多选操作条
      if (selected.size > 0) {
        const bar = h(
          "div",
          { class: "library-toolbar", style: { marginTop: "4px" } },
          [
            h("span", { class: "badge", text: `${strings.grid.selected} ${selected.size}` }),
            h(
              "button",
              { class: "btn btn--ghost btn--sm", onclick: () => { selected.clear(); renderToolbar(); } },
              strings.grid.unselect
            ),
            h("div", { class: "spacer" }),
            h(
              "button",
              { class: "btn btn--danger btn--sm", onclick: batchDelete },
              [icons.svg("trash", 14), strings.grid.batchDelete]
            ),
          ]
        );
        contentEl.appendChild(bar);
      }

      renderGrid();
      if (keepScroll) scrollers.forEach((el, i) => { el.scrollTop = tops[i]; });
    }

    function navigatePaths() {
      const { navigate } = ctx;
      navigate("/settings?tab=paths");
    }

    /* ------------------------------ 网格 / 列表 ------------------------------ */

    function filteredItems() {
      return items.filter((it) => {
        if (activeSlot && it.slot !== activeSlot) return false;
        if (activeDir) {
          if (it.kind === "folder") {
            if (it.path === activeDir) return false;
            if (!it.path.startsWith(activeDir + "/")) return false;
          } else if (it.path !== activeDir && !it.path.startsWith(activeDir + "/")) return false;
        }
        if (sourceFilter === "ai") {
          if (it.origin !== "ai") return false;
        } else if (sourceFilter !== "all" && it.source !== sourceFilter) return false;
        if (typeFilter !== "all" && it.kind !== typeFilter) return false;
        return true;
      });
    }

    function renderGrid() {
      contentEl.querySelector(".lib-wrap")?.remove();
      const wrap = h("div", { class: "lib-wrap" });
      const list = filteredItems();

      if (!list.length) {
        wrap.appendChild(ui.emptyState("library", strings.grid.empty));
        contentEl.appendChild(wrap);
        return;
      }

      if (view === "grid") {
        const grid = h("div", { class: "library-grid" });
        list.forEach((it) => grid.appendChild(card(it)));
        wrap.appendChild(grid);
      } else {
        const listEl = h("div", { class: "library-list" });
        list.forEach((it) => listEl.appendChild(row(it)));
        wrap.appendChild(listEl);
      }
      contentEl.appendChild(wrap);
    }

    function subText(it) {
      if (it.kind === "folder") return strings.grid.folder;
      const parts = [];
      if (it.origin === "ai") parts.push(strings.toolbar.sourceAi);
      if (it.time) parts.push(formatTime(it.time));
      return parts.join(" · ");
    }

    function thumbFor(it) {
      return ui.thumbnail({ slot: it.slot, path: it.path, name: it.name, icon: iconFor(it.kind) });
    }

    function card(it) {
      const key = keyOf(it);
      const sel = selected.has(key);
      const card = h("div", { class: `lib-card${sel ? " is-selected" : ""}` });

      const check = h("input", { type: "checkbox", class: "lib-card__check", checked: sel, onchange: (e) => toggleSelect(key, it, e) });
      const media = h("div", { class: "lib-card__media" }, thumbFor(it));
      card.appendChild(check);
      card.appendChild(media);

      card.appendChild(
        h("div", { class: "lib-card__meta" }, [
          h("div", { class: "lib-card__name", text: it.name }),
          h("div", { class: "lib-card__sub", text: subText(it) }),
        ])
      );

      const actions = h("div", { class: "lib-card__actions" });
      if (it.kind !== "folder") {
        actions.appendChild(actionBtn(strings.item.preview, "ghost", () => openPreview(it)));
        actions.appendChild(
          h("a", { class: "btn btn--ghost btn--sm", href: api.mediaUrl(it.slot, it.path), download: it.name }, [
            icons.svg("download", 14),
            strings.item.download,
          ])
        );
        actions.appendChild(actionBtn(strings.item.remove, "danger", () => deleteOne(it)));
      }
      card.appendChild(actions);
      return card;
    }

    function row(it) {
      const key = keyOf(it);
      const sel = selected.has(key);
      const rowEl = h("div", { class: `lib-row${sel ? " is-selected" : ""}` });

      rowEl.appendChild(h("input", { type: "checkbox", checked: sel, onchange: (e) => toggleSelect(key, it, e) }));
      const thumb = h("div", { class: "lib-row__thumb" }, thumbFor(it));
      rowEl.appendChild(thumb);
      rowEl.appendChild(
        h("div", { class: "lib-row__meta" }, [
          h("div", { class: "lib-card__name", text: it.name }),
          h("div", { class: "lib-card__sub", text: subText(it) }),
        ])
      );
      const actions = h("div", { class: "lib-card__actions" });
      if (it.kind !== "folder") {
        actions.appendChild(actionBtn(strings.item.preview, "ghost", () => openPreview(it)));
        actions.appendChild(actionBtn(strings.item.remove, "danger", () => deleteOne(it)));
      }
      rowEl.appendChild(actions);
      return rowEl;
    }

    function toggleSelect(key, it, e) {
      if (e && e.shiftKey && anchorKey) {
        const list = filteredItems();
        const ai = list.findIndex((x) => keyOf(x) === anchorKey);
        const bi = list.findIndex((x) => keyOf(x) === key);
        if (ai >= 0 && bi >= 0) {
          const [lo, hi] = ai < bi ? [ai, bi] : [bi, ai];
          list.slice(lo, hi + 1).forEach((x) => selected.set(keyOf(x), x));
          renderToolbar();
          return;
        }
      }
      if (selected.has(key)) selected.delete(key);
      else selected.set(key, it);
      anchorKey = key;
      renderToolbar();
    }

    function actionBtn(label, variant, onclick, disabled = false) {
      const btn = h("button", { class: `btn btn--${variant} btn--sm`, onclick }, label);
      btn.disabled = disabled;
      return btn;
    }

    /* ------------------------------ 删除 / 回收站 ------------------------------ */

    async function deleteItems(list) {
      const res = await api.delete("/api/assets", {
        items: list.map((it) => ({ slot: it.slot, path: it.path })),
      });
      if (res.ok) {
        list.forEach((it) => selected.delete(keyOf(it)));
        ui.toast(strings.toast.deleted, "ok");
        await reload();
      } else {
        ui.toast(res.error || strings.toast.deleteFail, "danger");
      }
      return res.ok;
    }

    async function deleteOne(it) {
      await deleteItems([it]);
    }

    async function batchDelete() {
      const list = [...selected.values()].filter((it) => it.kind !== "folder");
      if (!list.length) {
        ui.toast(strings.grid.folderNoDelete, "danger");
        return;
      }
      const ok = await ui.confirm({
        title: strings.grid.confirmBatchTitle,
        message: strings.grid.confirmBatchMessage(list.length),
        confirmLabel: strings.item.remove,
        danger: true,
      });
      if (!ok) return;
      selected.clear();
      await deleteItems(list);
    }

    function trashKey(f, batch) {
      return `${batch.batch}/${f.slot}/${f.path}`;
    }

    function allTrashFiles() {
      return (trash.items || []).flatMap((batch) => (batch.files || []).map((f) => ({ batch: batch.batch, slot: f.slot, path: f.path })));
    }

    function trashThumb(f, batch) {
      const wrap = h("div", { class: "thumb" });
      if (f.kind !== "image" && f.kind !== "video") {
        wrap.appendChild(h("div", { class: "thumb__fallback" }, icons.svg(iconFor(f.kind), 22)));
        return wrap;
      }
      const src = `/api/assets/trash/thumb/${batch.batch}/${f.slot}/${encodeURI(f.path)}`;
      const img = h("img", { src, alt: f.name, loading: "lazy" });
      img.onerror = () => img.replaceWith(h("div", { class: "thumb__fallback" }, icons.svg(iconFor(f.kind), 22)));
      wrap.appendChild(img);
      return wrap;
    }

    function openTrashPreview(f, batch) {
      const url = `/api/assets/trash/media/${batch.batch}/${f.slot}/${encodeURI(f.path)}`;
      if (f.kind === "image") {
        ui.lightbox({ src: url, name: f.name });
        return;
      }
      let body;
      if (f.kind === "video") body = h("video", { src: url, controls: "", playsinline: "" });
      else if (f.kind === "audio") body = h("audio", { src: url, controls: "" });
      else body = h("div", { class: "empty__hint", text: f.name });
      ui.modal({ title: f.name, body: h("div", { class: "media-modal__media" }, body) });
    }

    function renderTrash() {
      const wrap = h("div", { class: "lib-wrap trash" });
      const t = strings.trash;
      const batches = trash.items || [];

      const head = h("div", { class: "trash-head" }, [
        h("div", { class: "trash-head__text" }, [
          h("div", { class: "trash-head__title" }, [
            icons.svg("trash", 16),
            h("span", { text: t.title }),
            trash.count ? h("span", { class: "badge", text: `${trash.count} ${t.files} · ${formatSize(trash.bytes)}` }) : null,
          ]),
          h("div", { class: "trash-head__loc", title: trash.root || "" }, [
            icons.svg("folder", 14),
            h("span", { text: `${t.location}：${trash.root || "—"}` }),
          ]),
          h("div", { class: "trash-head__hint", text: t.hint }),
        ]),
        h("div", { class: "trash-head__actions" }, [
          actionBtn(t.restoreAll, "ghost", restoreFiles, !trash.count),
          actionBtn(t.emptyAll, "danger", emptyTrash, !trash.count),
        ]),
      ]);
      wrap.appendChild(head);

      if (!trash.count) {
        wrap.appendChild(ui.emptyState("trash", t.empty));
        return wrap;
      }

      batches.forEach((batch) => {
        const files = batch.files || [];
        const picks = files.map((f) => ({ batch: batch.batch, slot: f.slot, path: f.path }));
        const section = h("div", { class: "trash-batch" });
        section.appendChild(
          h("div", { class: "trash-batch__head" }, [
            h("div", { class: "trash-batch__meta" }, [
              h("span", { class: "trash-batch__time", text: batch.time || batch.batch }),
              h("span", { class: "lib-card__sub", text: `${files.length} ${t.files} · ${formatSize(batch.bytes)}` }),
            ]),
            h("div", { class: "spacer" }),
            actionBtn(t.restoreBatch, "ghost", () => restoreFiles(picks)),
            actionBtn(t.deleteBatch, "danger", () => purgeFiles(picks, files.length)),
          ])
        );
        files.forEach((f) => section.appendChild(trashFileRow(f, batch)));
        wrap.appendChild(section);
      });
      return wrap;
    }

    function trashFileRow(f, batch) {
      const t = strings.trash;
      const pick = { batch: batch.batch, slot: f.slot, path: f.path };
      const rowEl = h("div", { class: "trash-file" });
      rowEl.appendChild(h("div", { class: "trash-file__thumb", onclick: () => openTrashPreview(f, batch) }, trashThumb(f, batch)));
      rowEl.appendChild(
        h("div", { class: "trash-file__meta" }, [
          h("div", { class: "lib-card__name", text: f.name }),
          h("div", { class: "trash-file__loc", title: f.path }, `${t.original}：${strings.tree[f.slot] || f.slot} / ${f.path}`),
          h("div", { class: "lib-card__sub", text: formatSize(f.size) }),
        ])
      );
      const actions = h("div", { class: "trash-file__actions" });
      actions.appendChild(actionBtn(t.restore, "ghost", () => restoreFiles([pick])));
      actions.appendChild(actionBtn(t.purge, "danger", () => purgeFiles([pick], 1, f.name)));
      rowEl.appendChild(actions);
      return rowEl;
    }

    /** 恢复一批文件到原位置（逐文件结果汇总，单个失败不影响其余）。 */
    async function restoreFiles(picks) {
      if (!picks || !picks.length) {
        ui.toast(strings.toast.nothingToRestore, "danger");
        return;
      }
      const res = await api.post("/api/assets/restore", { items: picks });
      if (!res.ok) {
        ui.toast(res.error || strings.toast.restoreFail, "danger");
        return;
      }
      const data = res.data || {};
      const restored = data.restored || [];
      const renamed = restored.filter((r) => r.restored_to && r.restored_to !== r.path).length;
      const issues = (data.missing || []).length + (data.failed || []).length;
      if (!restored.length) {
        ui.toast(strings.toast.restoreFail, "danger");
      } else if (renamed) {
        ui.toast(strings.toast.restoredRenamed(restored.length, renamed), "ok");
      } else if (issues) {
        ui.toast(strings.toast.restoredWithIssues(restored.length, issues), "ok");
      } else {
        ui.toast(strings.toast.restored(restored.length), "ok");
      }
      await reload();
    }

    /** 彻底删除指定文件（不可恢复，需二次确认）。 */
    async function purgeFiles(picks, count, firstName) {
      const t = strings.trash;
      const ok = await ui.confirm({
        title: count > 1 ? t.confirmBatchPurgeTitle : t.confirmPurgeTitle,
        message: count > 1 ? t.confirmBatchPurgeMessage(count) : t.confirmPurgeMessage(firstName || ""),
        confirmLabel: t.purge,
        danger: true,
      });
      if (!ok) return;
      const res = await api.delete("/api/assets/trash", { items: picks });
      if (res.ok) {
        ui.toast(strings.toast.purged((res.data && res.data.removed) || 0), "ok");
        await reload();
      } else {
        ui.toast(res.error || strings.toast.purgeFail, "danger");
      }
    }

    /** 清空整个回收站（不可恢复，需二次确认）。 */
    async function emptyTrash() {
      const t = strings.trash;
      const ok = await ui.confirm({
        title: t.confirmEmptyTitle,
        message: t.confirmEmptyMessage(trash.count),
        confirmLabel: t.emptyAll,
        danger: true,
      });
      if (!ok) return;
      const res = await api.delete("/api/assets/trash");
      if (res.ok) {
        ui.toast(strings.toast.trashEmpty, "ok");
        await reload();
      } else {
        ui.toast(res.error || strings.toast.purgeFail, "danger");
      }
    }

    /* ------------------------------ 上传 ------------------------------ */

    async function uploadFile(fileInput) {
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      const kind = mediaKind(file.name) === "audio" ? "audio" : mediaKind(file.name) === "video" ? "video" : "image";
      const fd = new FormData();
      fd.append("kind", kind);
      fd.append("file", file);
      try {
        const resp = await fetch("/api/upload", { method: "POST", body: fd });
        let data = null;
        try {
          data = await resp.json();
        } catch {
          data = null;
        }
        if (!resp.ok) {
          ui.toast((data && (data.detail || data.message)) || `HTTP ${resp.status}`, "danger");
          return;
        }
        ui.toast(strings.toast.uploaded, "ok");
        await reload();
      } catch {
        ui.toast("网络异常，请稍后重试", "danger");
      } finally {
        fileInput.value = "";
      }
    }

    /* ------------------------------ 预览 ------------------------------ */

    function openPreview(it) {
      const kind = it.kind;
      const url = api.mediaUrl(it.slot, it.path);
      if (kind === "image") {
        ui.lightbox({ src: url, name: it.name, downloadUrl: url });
        return;
      }
      let body;
      if (kind === "video") body = h("video", { src: url, controls: "", playsinline: "" });
      else if (kind === "audio") body = h("audio", { src: url, controls: "" });
      else body = h("div", { class: "empty__hint", text: it.name });
      ui.modal({ title: it.name, body: h("div", { class: "media-modal__media" }, body) });
    }

    /* ------------------------------ 启动 ------------------------------ */

    const unsub = store.on("change", () => {
      renderTree();
      renderToolbar(true);
    });

    (async () => {
      renderTree();
      await reload(true);
      poll = setInterval(reload, 8000);
    })();

    return {
      destroy() {
        if (poll) clearInterval(poll);
        poll = null;
        if (unsub) unsub();
      },
    };
  },
};
