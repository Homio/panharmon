/**
 * 剪辑页（NLE）：左素材箱 / 中预览 / 右属性面板 / 下多轨时间线。
 * 模块接口：export default { id, mount(root, ctx) }
 *
 * 数据模型（纯 JSON，DOM 渲染，不做 canvas 绘制）：
 *   tracks: [{ id, type, clips: [{ id, trackId, src:{slot,path,name,kind,duration},
 *                                 in, out, speed, volume, subtitle, start }] }]
 *
 * 约定（与创作页 Agent）：
 *   - 创作页「发送到剪辑」写入 localStorage：`panharmon.editor.draft`
 *     `{ items: [{ slot, path, name, duration? }], addedAt }`
 */

import strings from "./editor.strings.js";

const DRAFT_KEY = "panharmon.editor.draft";

const VIDEO_EXT = [".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"];
const IMAGE_EXT = [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"];
const AUDIO_EXT = [".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"];

const TRACK_DEFS = [
  { id: "V2", type: "video", label: strings.timeline.V2 },
  { id: "V1", type: "video", label: strings.timeline.V1 },
  { id: "A1", type: "audio", label: strings.timeline.A1 },
  { id: "A2", type: "audio", label: strings.timeline.A2 },
  { id: "T1", type: "subtitle", label: strings.timeline.T1 },
];

const PLATFORMS = [
  { value: "douyin", label: strings.platform.douyin },
  { value: "bilibili", label: strings.platform.bilibili },
  { value: "xhs34", label: strings.platform.xhs34 },
  { value: "xhs11", label: strings.platform.xhs11 },
  { value: "channels", label: strings.platform.channels },
];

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

function uid(prefix) {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
}

function fmtTime(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const m = Math.floor(s / 60);
  const r = Math.floor(s % 60);
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}

function ensureStyle() {
  if (document.getElementById("editor-page-css")) return;
  const link = document.createElement("link");
  link.id = "editor-page-css";
  link.rel = "stylesheet";
  link.href = "/static/css/pages/editor.css";
  document.head.appendChild(link);
}

function readJSON(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

export default {
  id: "editor",
  desc: strings.desc,

  mount(root, ctx) {
    const { h, ui, icons, api, store, navigate } = ctx;
    ensureStyle();

    /* ------------------------------ 本地状态 ------------------------------ */

    let footageSources = [];
    let generatedSources = [];
    let jobs = [];
    let tracks = TRACK_DEFS.map((d) => ({ ...d, clips: [] }));
    let scale = 60; // 像素 / 秒，20–200
    let playhead = 0;
    let selection = new Set();
    let selectedSourceId = null;
    let selectedClipId = null;
    let binTab = "footage";
    let search = "";
    let poll = null;
    let pendingTtsJobId = null;
    let draftItems = [];
    let slotMap = {};
    let footageDir = "";

    footageDir = ctx.route?.params?.dir || "";

    /* ------------------------------  DOM 容器  ----------------------------- */

    const guideEl = h("div", { style: { marginBottom: "16px" } });
    const draftEl = h("div", {});
    const shellEl = h("div", { class: "editor-shell" });
    const binEl = h("div", { class: "editor-bin" });
    const previewEl = h("div", { class: "editor-preview" });
    const inspectorEl = h("div", { class: "editor-inspector" });
    const timelineEl = h("div", { class: "editor-timeline" });

    shellEl.appendChild(binEl);
    shellEl.appendChild(previewEl);
    shellEl.appendChild(inspectorEl);

    root.appendChild(guideEl);
    root.appendChild(draftEl);
    root.appendChild(shellEl);
    root.appendChild(timelineEl);

    /* ------------------------------ 工具函数 ------------------------------ */

    function trackById(id) {
      return tracks.find((t) => t.id === id) || null;
    }

    function clipById(id) {
      for (const t of tracks) {
        const c = t.clips.find((x) => x.id === id);
        if (c) return { clip: c, track: t };
      }
      return null;
    }

    function sourceById(id) {
      return (
        footageSources.find((s) => s.id === id) ||
        generatedSources.find((s) => s.id === id) ||
        null
      );
    }

    function totalDuration() {
      let max = 0;
      tracks.forEach((t) =>
        t.clips.forEach((c) => {
          const end = c.start + (c.out - c.in);
          if (end > max) max = end;
        })
      );
      return max;
    }

    function normalizeTrack(trackId) {
      const t = trackById(trackId);
      if (!t) return;
      t.clips.sort((a, b) => a.start - b.start);
      let cursor = 0;
      t.clips.forEach((c) => {
        if (c.start < cursor) c.start = cursor;
        cursor = c.start + Math.max(0.01, c.out - c.in);
      });
    }

    function defaultTrackFor(kind) {
      if (kind === "music") return "A1";
      if (kind === "tts" || kind === "voice" || kind === "audio") return "A2";
      return "V1";
    }

    /* ------------------------------ 数据加载 ----------------------------- */

    async function loadSlots() {
      const res = await api.get("/api/models/slots");
      slotMap = {};
      if (res.ok && res.data && Array.isArray(res.data.slots)) {
        res.data.slots.forEach((s) => {
          slotMap[s.id] = s;
        });
      }
    }

    function slotBound(kind) {
      const slotId = kind === "video" ? "video" : kind === "music" ? "music" : null;
      if (!slotId) return true; // 语音 edge 引擎不依赖本地模型槽位
      const slot = slotMap[slotId];
      return Boolean(slot && slot.bound);
    }

    async function loadFootage() {
      const params = { slot: "footage", path: footageDir, recursive: 0 };
      const res = await api.get("/api/assets/list" + api.qs(params));
      footageSources = [];
      if (!res.ok || !res.data || !Array.isArray(res.data.items)) {
        renderBin();
        return;
      }
      if (footageDir) {
        const parentDir = footageDir.includes("/") ? footageDir.slice(0, footageDir.lastIndexOf("/")) : "";
        footageSources.push({
          id: "footage:__back",
          slot: "footage",
          path: parentDir,
          name: strings.bin.back,
          kind: "folder",
          back: true,
          parentDir,
        });
      }
      res.data.items.forEach((it) => {
        footageSources.push({
          id: `footage:${it.path}`,
          slot: "footage",
          path: it.path,
          name: it.name,
          kind: it.is_dir ? "folder" : it.kind,
          duration: null,
          dirPath: it.is_dir ? it.path : null,
        });
      });
      renderBin();
    }

    async function reloadJobs() {
      const res = await api.get("/api/jobs" + api.qs({ limit: 80 }));
      jobs = res.ok && res.data && Array.isArray(res.data.items) ? res.data.items : [];
      generatedSources = [];
      jobs.forEach((job) => {
        if (!["video", "image", "music", "tts"].includes(job.kind)) return;
        if (job.status !== "done" || !job.result || !Array.isArray(job.result.files)) return;
        job.result.files.forEach((f) => {
          generatedSources.push({
            id: `${job.id}:${f.path}`,
            slot: f.slot,
            path: f.path,
            name: f.name,
            kind: job.kind === "tts" ? "tts" : job.kind === "music" ? "music" : mediaKind(f.name),
            duration: job.meta?.duration || null,
            jobId: job.id,
          });
        });
      });

      // 配音任务完成后自动插入 A2
      if (pendingTtsJobId) {
        const job = jobs.find((j) => j.id === pendingTtsJobId);
        if (job && job.status === "done" && job.result?.files?.length) {
          const f = job.result.files[0];
          insertSource({
            slot: f.slot,
            path: f.path,
            name: f.name,
            kind: "tts",
            jobId: job.id,
          });
          pendingTtsJobId = null;
          ui.toast(strings.tts.inserted, "ok");
        } else if (job && ["failed", "cancelled"].includes(job.status)) {
          pendingTtsJobId = null;
        }
      }
      renderBin();
    }

    /* ------------------------------ 素材箱 ------------------------------ */

    function renderGuide() {
      guideEl.innerHTML = "";
      const missing = [];
      if (!store.isConfigured("footage_root")) missing.push("素材目录");
      if (!store.isConfigured("output_root")) missing.push("产物目录");
      if (missing.length === 0) return;
      guideEl.appendChild(
        ui.guide({
          message: strings.guide.missing,
          actionLabel: strings.guide.goPaths,
          onAction: () => navigate("/settings?tab=paths"),
        })
      );
    }

    function renderDraftBar() {
      draftEl.innerHTML = "";
      if (!draftItems.length) return;
      draftEl.appendChild(
        h("div", { class: "draft-bar" }, [
          icons.svg("info", 16),
          h("span", { text: strings.bin.draftBanner.replace("{n}", draftItems.length) }),
          h("div", { class: "draft-bar__spacer" }),
          h(
            "button",
            {
              class: "btn btn--ghost btn--sm",
              onclick: () => {
                draftItems.forEach((item) => {
                  footageSources.push({
                    id: `draft:${item.path || item.name}`,
                    slot: item.slot || "footage",
                    path: item.path,
                    name: item.name,
                    kind: mediaKind(item.name),
                    duration: item.duration || null,
                  });
                });
                try {
                  localStorage.removeItem(DRAFT_KEY);
                } catch {
                  /* 忽略 */
                }
                ui.toast(strings.bin.imported.replace("{n}", draftItems.length), "ok");
                draftItems = [];
                renderDraftBar();
                renderBin();
              },
            },
            strings.bin.draftImport
          ),
        ])
      );
    }

    function binItems() {
      const list = binTab === "footage" ? footageSources : generatedSources;
      const q = search.trim().toLowerCase();
      if (!q) return list;
      return list.filter((s) => (s.name || "").toLowerCase().includes(q));
    }

    function renderBin() {
      binEl.innerHTML = "";

      const tabs = h("div", { class: "bin-tabs" });
      [["footage", strings.tabs.footage], ["generated", strings.tabs.generated]].forEach(
        ([id, label]) => {
          tabs.appendChild(
            h(
              "button",
              {
                class: `bin-tabs__item${binTab === id ? " is-active" : ""}`,
                onclick: () => {
                  binTab = id;
                  renderBin();
                },
              },
              label
            )
          );
        }
      );
      binEl.appendChild(tabs);

      const searchRow = h("div", { class: "bin-search" }, [
        h("input", {
          class: "input",
          placeholder: strings.bin.searchPh,
          value: search,
          oninput: (ev) => {
            search = ev.target.value;
            renderBinList();
          },
        }),
        h(
          "button",
          {
            class: "btn btn--ghost btn--icon",
            title: strings.bin.refresh,
            onclick: () => {
              loadFootage();
              reloadJobs();
            },
          },
          icons.svg("refresh", 16)
        ),
      ]);
      binEl.appendChild(searchRow);

      const listEl = h("div", { class: "bin-list" });
      binEl.appendChild(listEl);
      binEl.appendChild(
        h(
          "button",
          {
            class: "btn btn--ghost",
            onclick: openSupplementModal,
          },
          [icons.svg("create", 16), strings.bin.supplement]
        )
      );

      function renderBinList() {
        listEl.innerHTML = "";
        const items = binItems();

        if (!items.length) {
          listEl.appendChild(
            ui.emptyState(
              "folder",
              binTab === "footage" ? strings.bin.emptyFootage : strings.bin.emptyGenerated
            )
          );
          return;
        }

        items.forEach((item) => listEl.appendChild(sourceCard(item)));
      }

      function sourceCard(item) {
        const running =
          binTab === "generated" &&
          item.jobId &&
          jobs.find((j) => j.id === item.jobId && ["running", "queued"].includes(j.status));

        if (running) {
          const job = jobs.find((j) => j.id === item.jobId);
          const card = h("div", { class: "bin-progress" });
          card.appendChild(
            h("div", { class: "bin-progress__title", text: job.title || strings.bin.running })
          );
          card.appendChild(ui.progress(job.progress || 0));
          return card;
        }

        const card = h("div", {
          class: `bin-card${selectedSourceId === item.id ? " is-selected" : ""}`,
          draggable: "true",
          dataset: { source: item.id },
        });

        let thumb;
        if (item.kind === "folder") {
          thumb = h("div", { class: "thumb__fallback" }, icons.svg("folder", 22));
        } else {
          const icon =
            item.kind === "music" ? "music" : item.kind === "tts" ? "voice" : item.kind === "image" ? "image" : "video";
          thumb = ui.thumbnail({ slot: item.slot, path: item.path, name: item.name, icon });
        }
        const thumbWrap = h("div", { class: "bin-card__thumb" }, [thumb]);

        const meta =
          item.back
            ? ""
            : item.kind === "folder"
            ? `${item.count || 0} ${strings.bin.videoCount}`
            : strings.tabs[item.kind] || item.kind;

        const body = h("div", { class: "bin-card__body" }, [
          h("div", { class: "bin-card__name", text: item.name }),
          h("div", { class: "bin-card__meta", text: meta }),
        ]);

        card.appendChild(thumbWrap);
        card.appendChild(body);

        card.addEventListener("click", () => {
          if (item.kind === "folder") {
            footageDir = item.back ? item.parentDir : item.dirPath;
            loadFootage();
            return;
          }
          selectedSourceId = item.id;
          selectedClipId = null;
          renderBin();
          renderPreview();
          renderInspector();
        });

        card.addEventListener("dblclick", () => {
          if (item.kind !== "folder") insertSource(item);
        });

        card.addEventListener("dragstart", (ev) => {
          ev.dataTransfer.setData("text/editor-source", item.id);
          ev.dataTransfer.effectAllowed = "copy";
        });

        return card;
      }

      renderBinList();
    }

    /* ------------------------------ 时间线操作 ---------------------------- */

    function insertSource(source, trackId) {
      if (!source) return;
      const kind = source.kind || mediaKind(source.name);
      const tid = trackId || defaultTrackFor(kind);
      const track = trackById(tid);
      if (!track) return;

      const duration = source.duration || 5;
      const clip = {
        id: uid("clip"),
        trackId: tid,
        src: {
          slot: source.slot,
          path: source.path,
          name: source.name,
          kind,
          duration,
        },
        in: 0,
        out: duration,
        speed: 1,
        volume: 100,
        subtitle: { size: 24, color: "#ECEEF2", pos: "bottom", stroke: "#0F1115" },
        start: track.clips.length ? track.clips[track.clips.length - 1].start +
          Math.max(0.01, track.clips[track.clips.length - 1].out - track.clips[track.clips.length - 1].in) : 0,
      };
      track.clips.push(clip);
      selection.add(clip.id);
      selectedClipId = clip.id;
      normalizeTrack(tid);
      renderTimeline();
      renderInspector();
      renderPreview();
    }

    function removeSelected() {
      if (!selection.size) return;
      tracks.forEach((t) => {
        t.clips = t.clips.filter((c) => !selection.has(c.id));
        normalizeTrack(t.id);
      });
      selection.clear();
      selectedClipId = null;
      renderTimeline();
      renderInspector();
      renderPreview();
      ui.toast(strings.toast.removed, "ok");
    }

    function splitAtPlayhead() {
      let split = false;
      tracks.forEach((t) => {
        const next = [];
        t.clips.forEach((c) => {
          const end = c.start + (c.out - c.in);
          if (
            selection.has(c.id) &&
            playhead > c.start + 0.05 &&
            playhead < end - 0.05
          ) {
            const local = playhead - c.start;
            const second = {
              ...c,
              id: uid("clip"),
              in: c.in + local,
              start: playhead,
            };
            c.out = c.in + local;
            selection.add(second.id);
            selectedClipId = second.id;
            next.push(c, second);
            split = true;
          } else {
            next.push(c);
          }
        });
        t.clips = next;
        normalizeTrack(t.id);
      });
      if (split) {
        renderTimeline();
        ui.toast(strings.toast.split, "ok");
      }
    }

    /* ------------------------------ 渲染：预览 --------------------------- */

    function activeMedia() {
      if (selectedClipId) {
        const found = clipById(selectedClipId);
        if (found) return { clip: found.clip, source: found.clip.src };
      }
      if (selectedSourceId) return { source: sourceById(selectedSourceId) };
      return null;
    }

    function renderPreview() {
      previewEl.innerHTML = "";
      const active = activeMedia();

      const stage = h("div", { class: "preview-stage" });
      previewEl.appendChild(stage);

      if (!active || !active.source) {
        stage.appendChild(
          h("div", { class: "preview-stage__empty", text: strings.preview.noSelect })
        );
      } else {
        const src = active.source;
        const url = api.mediaUrl(src.slot, src.path);
        if (src.kind === "image") {
          stage.appendChild(h("img", { src: url, alt: src.name }));
        } else if (src.kind === "music" || src.kind === "tts" || src.kind === "audio") {
          stage.appendChild(h("audio", { src: url, controls: "true" }));
        } else {
          stage.appendChild(h("video", { src: url, controls: "true", playsinline: "true" }));
        }
      }

      const meta = h("div", { class: "preview-meta" }, [
        h("span", { text: strings.preview.current }),
        h("span", { class: "preview-meta__time", text: fmtTime(playhead) }),
        h("div", { class: "preview-meta__spacer" }),
        h("span", { class: "preview-meta__time", text: `${fmtTime(totalDuration())}` }),
      ]);
      previewEl.appendChild(meta);
    }

    /* ------------------------------ 渲染：属性 ---------------------------- */

    function renderInspector() {
      inspectorEl.innerHTML = "";
      inspectorEl.appendChild(
        h("div", { class: "card__title", text: strings.inspector.title })
      );

      const found = selectedClipId ? clipById(selectedClipId) : null;
      if (!found) {
        inspectorEl.appendChild(
          h("div", { class: "inspector-empty", text: strings.inspector.empty })
        );
        return;
      }
      const clip = found.clip;
      const full = clip.src.duration || clip.out - clip.in;

      const numField = (label, value, min, max, step, onInput) =>
        h("div", { class: "field" }, [
          h("div", { class: "field__label", text: label }),
          h("input", {
            class: "input",
            type: "number",
            value,
            min,
            max,
            step,
            oninput: (ev) => onInput(Number(ev.target.value)),
          }),
        ]);

      const body = h("div", { class: "inspector-group" });

      body.appendChild(
        h("div", { class: "inspector-row" }, [
          numField(strings.inspector.inPoint, clip.in.toFixed(2), 0, full, 0.1, (v) => {
            clip.in = Math.min(Math.max(0, v), clip.out - 0.05);
            renderTimeline();
          }),
          numField(strings.inspector.outPoint, clip.out.toFixed(2), 0, full, 0.1, (v) => {
            clip.out = Math.min(Math.max(clip.in + 0.05, v), full);
            renderTimeline();
          }),
        ])
      );

      body.appendChild(
        h("div", { class: "inspector-row" }, [
          numField(strings.inspector.speed, clip.speed.toFixed(2), 0.25, 4, 0.05, (v) => {
            clip.speed = Math.min(4, Math.max(0.25, v));
          }),
          numField(strings.inspector.volume, clip.volume, 0, 200, 5, (v) => {
            clip.volume = Math.min(200, Math.max(0, v));
          }),
        ])
      );

      // 字幕样式
      const sub = clip.subtitle;
      body.appendChild(h("div", { class: "field__label", text: strings.inspector.subtitle }));
      body.appendChild(
        h("div", { class: "inspector-row" }, [
          numField(strings.inspector.fontSize, sub.size, 12, 96, 2, (v) => {
            sub.size = Math.min(96, Math.max(12, v));
          }),
          h("div", { class: "field" }, [
            h("div", { class: "field__label", text: strings.inspector.color }),
            h("input", {
              type: "color",
              class: "input",
              value: sub.color,
              oninput: (ev) => {
                sub.color = ev.target.value;
              },
            }),
          ]),
        ])
      );
      body.appendChild(
        h("div", { class: "inspector-row" }, [
          h("div", { class: "field" }, [
            h("div", { class: "field__label", text: strings.inspector.position }),
            h(
              "select",
              {
                class: "select",
                onchange: (ev) => {
                  sub.pos = ev.target.value;
                },
              },
              ["bottom", "mid", "top"].map((p) =>
                h(
                  "option",
                  { value: p, selected: sub.pos === p ? "true" : null },
                  p === "top" ? strings.inspector.posTop : p === "mid" ? strings.inspector.posMid : strings.inspector.posBottom
                )
              )
            ),
          ]),
          h("div", { class: "field" }, [
            h("div", { class: "field__label", text: strings.inspector.stroke }),
            h("input", {
              type: "color",
              class: "input",
              value: sub.stroke,
              oninput: (ev) => {
                sub.stroke = ev.target.value;
              },
            }),
          ]),
        ])
      );

      body.appendChild(
        h(
          "button",
          {
            class: "btn btn--danger",
            onclick: () => {
              selection.add(clip.id);
              removeSelected();
            },
          },
          [icons.svg("trash", 16), strings.inspector.remove]
        )
      );

      inspectorEl.appendChild(body);
    }

    /* ------------------------------ 渲染：时间线 ------------------------- */

    function renderTimeline() {
      timelineEl.innerHTML = "";

      // 工具栏
      const toolbar = h("div", { class: "tl-toolbar" });

      const soon = (label, icon) =>
        h(
          "button",
          {
            class: "btn btn--ghost btn--sm",
            title: strings.toolbar.soon,
            onclick: () => ui.toast(strings.toast.soon, "danger"),
          },
          [icons.svg(icon, 14), label]
        );

      toolbar.appendChild(soon(strings.toolbar.subtitle, "cpu"));
      toolbar.appendChild(
        h(
          "button",
          { class: "btn btn--ghost btn--sm", onclick: openTtsModal },
          [icons.svg("voice", 14), strings.toolbar.tts]
        )
      );
      toolbar.appendChild(
        h(
          "button",
          { class: "btn btn--ghost btn--sm", onclick: openMusicModal },
          [icons.svg("music", 14), strings.toolbar.music]
        )
      );
      toolbar.appendChild(soon(strings.toolbar.cover, "image"));
      toolbar.appendChild(soon(strings.toolbar.introOutro, "file"));

      toolbar.appendChild(h("div", { class: "tl-toolbar__spacer" }));

      toolbar.appendChild(
        h(
          "button",
          { class: "btn btn--ghost btn--sm", onclick: splitAtPlayhead },
          [icons.svg("scissors", 14), strings.timeline.split]
        )
      );
      toolbar.appendChild(
        h(
          "button",
          { class: "btn btn--danger btn--sm", onclick: removeSelected },
          [icons.svg("trash", 14), strings.timeline.remove]
        )
      );

      const zoom = h("div", { class: "tl-zoom" }, [
        h("span", { text: strings.timeline.zoom }),
        h("input", {
          type: "range",
          min: 20,
          max: 200,
          value: scale,
          oninput: (ev) => {
            scale = Number(ev.target.value);
            renderTimeline();
          },
        }),
      ]);
      toolbar.appendChild(zoom);

      toolbar.appendChild(
        h(
          "button",
          { class: "btn btn--primary btn--sm", onclick: openExportModal },
          [icons.svg("download", 14), strings.toolbar.export]
        )
      );

      timelineEl.appendChild(toolbar);

      // 轨道区
      const bodyEl = h("div", { class: "tl-body" });

      const total = Math.max(totalDuration(), 10);
      const width = total * scale + 120;

      const ruler = h("div", { class: "tl-ruler", style: { width: `${width}px` } });
      const markStep = scale >= 120 ? 5 : scale >= 60 ? 10 : 30;
      for (let t = 0; t <= total; t += markStep) {
        ruler.appendChild(
          h("div", {
            class: "tl-ruler__mark",
            style: { left: `${t * scale}px` },
            text: fmtTime(t),
          })
        );
      }
      const playheadEl = h("div", {
        class: "tl-playhead",
        style: { left: `${playhead * scale}px` },
      });
      ruler.appendChild(playheadEl);
      ruler.addEventListener("pointerdown", (ev) => {
        const rect = ruler.getBoundingClientRect();
        playhead = Math.max(0, (ev.clientX - rect.left) / scale);
        renderTimeline();
      });
      bodyEl.appendChild(ruler);

      tracks.forEach((track) => {
        const row = h("div", { class: "tl-track" });
        row.appendChild(h("div", { class: "tl-track__label", text: track.label }));

        const lane = h("div", { class: "tl-lane", dataset: { track: track.id } });
        const inner = h("div", { class: "tl-lane__inner", style: { width: `${width}px` } });
        lane.appendChild(inner);

        // 拖放素材到轨道
        lane.addEventListener("dragover", (ev) => {
          if ([...ev.dataTransfer.types].includes("text/editor-source")) {
            ev.preventDefault();
            ev.dataTransfer.dropEffect = "copy";
          }
        });
        lane.addEventListener("drop", (ev) => {
          const id = ev.dataTransfer.getData("text/editor-source");
          if (!id) return;
          ev.preventDefault();
          insertSource(sourceById(id), track.id);
        });

        track.clips.forEach((clip) => inner.appendChild(clipBlock(track, clip)));

        if (!track.clips.length) {
          inner.appendChild(
            h("div", { class: "tl-empty", style: { width: `${width}px` } }, strings.timeline.empty)
          );
        }

        row.appendChild(lane);
        bodyEl.appendChild(row);
      });

      // Ctrl + 滚轮缩放
      bodyEl.addEventListener("wheel", (ev) => {
        if (!ev.ctrlKey) return;
        ev.preventDefault();
        scale = Math.min(200, Math.max(20, scale + (ev.deltaY < 0 ? 10 : -10)));
        renderTimeline();
      });

      timelineEl.appendChild(bodyEl);
    }

    function clipBlock(track, clip) {
      const dur = Math.max(0.01, clip.out - clip.in);
      const width = dur * scale;
      const cls = [
        "tl-clip",
        clip.trackId.startsWith("A") ? "tl-clip--audio" : "",
        clip.trackId === "T1" ? "tl-clip--subtitle" : "",
        selection.has(clip.id) ? "is-selected" : "",
      ]
        .filter(Boolean)
        .join(" ");

      const block = h("div", {
        class: cls,
        style: { left: `${clip.start * scale}px`, width: `${width}px` },
        dataset: { clip: clip.id },
      });

      // 缩略图 / 色块
      let thumbEl;
      thumbEl = h("div", { class: "tl-clip__thumb" });
      block.appendChild(thumbEl);
      block.appendChild(
        h("div", { class: "tl-clip__label", text: `${clip.src.name} · ${dur.toFixed(1)}s` })
      );

      // 边缘修剪手柄
      block.appendChild(h("div", { class: "tl-clip__edge tl-clip__edge--left" }));
      block.appendChild(h("div", { class: "tl-clip__edge tl-clip__edge--right" }));

      block.addEventListener("click", (ev) => {
        if (ev.shiftKey) {
          if (selection.has(clip.id)) selection.delete(clip.id);
          else selection.add(clip.id);
        } else {
          selection = new Set([clip.id]);
        }
        selectedClipId = clip.id;
        selectedSourceId = null;
        renderTimeline();
        renderInspector();
        renderPreview();
      });

      // 拖动移动
      block.addEventListener("pointerdown", (ev) => {
        if (ev.target.classList.contains("tl-clip__edge")) return;
        ev.preventDefault();
        const origStart = clip.start;
        const origTrack = clip.trackId;
        const startX = ev.clientX;
        const moving = true;

        const onMove = (me) => {
          if (!moving) return;
          const dx = me.clientX - startX;
          let candidate = origStart + dx / scale;
          // 磁吸：贴近同轨前一片段结尾时吸附
          const laneEl = document.elementFromPoint(me.clientX, me.clientY)?.closest(".tl-lane");
          const targetTrack = laneEl?.dataset.track || origTrack;
          candidate = Math.max(0, candidate);
          const snapList = trackById(targetTrack)?.clips || [];
          snapList.forEach((other) => {
            if (other.id === clip.id) return;
            const end = other.start + (other.out - other.in);
            if (Math.abs(candidate - end) < 3 / scale) candidate = end;
          });
          clip.start = candidate;
          clip.trackId = targetTrack;
          block.style.left = `${candidate * scale}px`;
        };

        const onUp = () => {
          document.removeEventListener("pointermove", onMove);
          document.removeEventListener("pointerup", onUp);
          normalizeTrack(origTrack);
          normalizeTrack(clip.trackId);
          moving = false;
          renderTimeline();
        };

        document.addEventListener("pointermove", onMove);
        document.addEventListener("pointerup", onUp);
      });

      // 边缘修剪
      block.querySelectorAll(".tl-clip__edge").forEach((edge, idx) => {
        edge.addEventListener("pointerdown", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          const dir = idx === 0 ? -1 : 1;
          const startX = ev.clientX;
          const origIn = clip.in;
          const origOut = clip.out;
          const origStart = clip.start;
          const trimming = true;

          const onMove = (me) => {
            if (!trimming) return;
            const dSec = (me.clientX - startX) / scale;
            if (dir < 0) {
              clip.in = Math.min(origIn + dSec, clip.out - 0.05);
              clip.start = origStart - (clip.in - origIn);
            } else {
              clip.out = Math.max(origOut + dSec, clip.in + 0.05);
            }
            renderTimeline();
          };
          const onUp = () => {
            document.removeEventListener("pointermove", onMove);
            document.removeEventListener("pointerup", onUp);
            trimming = false;
            normalizeTrack(clip.trackId);
            renderTimeline();
          };
          document.addEventListener("pointermove", onMove);
          document.addEventListener("pointerup", onUp);
        });
      });

      return block;
    }

    /* ------------------------------ 弹窗：配音 --------------------------- */

    function openTtsModal() {
      const text = h("textarea", { class: "textarea", rows: 3, placeholder: strings.tts.textPh });
      const engine = h("select", { class: "select" }, [
        h("option", { value: "edge", text: "Edge 在线语音" }),
        h("option", { value: "piper", text: "Piper 离线语音" }),
      ]);
      const voice = h("input", { class: "input", placeholder: strings.tts.voicePh });
      const speed = h("input", { class: "input", type: "number", value: 1.0, min: 0.5, max: 2, step: 0.1 });

      const body = h("div", {}, [
        h("div", { class: "modal-field" }, [h("div", { class: "field__label", text: strings.tts.text }), text]),
        h("div", { class: "inspector-row" }, [
          h("div", { class: "field" }, [h("div", { class: "field__label", text: strings.tts.engine }), engine]),
          h("div", { class: "field" }, [h("div", { class: "field__label", text: strings.tts.speed }), speed]),
        ]),
        h("div", { class: "modal-field" }, [h("div", { class: "field__label", text: strings.tts.voice }), voice]),
      ]);

      ui.modal({
        title: strings.tts.title,
        body,
        actions: [
          { label: strings.common.cancel, variant: "ghost" },
          {
            label: strings.tts.submit,
            variant: "primary",
            closeOnClick: false,
            onClick: async () => {
              const t = text.value.trim();
              if (!t) return ui.toast(strings.toast.importFail, "danger");
              const res = await api.post("/api/tts/generate", {
                text: t,
                engine: engine.value,
                voice: voice.value || undefined,
                speed: Number(speed.value) || 1.0,
              });
              if (res.ok) {
                pendingTtsJobId = res.data?.job?.id || null;
                ui.toast(strings.toast.submitted, "ok");
                reloadJobs();
              } else {
                ui.toast(res.error || strings.toast.importFail, "danger");
              }
            },
          },
        ],
      });
    }

    /* ------------------------------ 弹窗：配乐 --------------------------- */

    function openMusicModal() {
      const music = generatedSources.filter((s) => s.kind === "music");
      const list = h("div", { class: "bin-list" });
      if (!music.length) {
        list.appendChild(ui.emptyState("music", strings.music.empty));
      }
      music.forEach((item) => {
        list.appendChild(
          h(
            "div",
            { class: "bin-card" },
            [
              h("div", { class: "bin-card__thumb" }, [
                h("div", { class: "thumb__fallback" }, icons.svg("music", 22)),
              ]),
              h("div", { class: "bin-card__body" }, [
                h("div", { class: "bin-card__name", text: item.name }),
              ]),
              h(
                "button",
                {
                  class: "btn btn--ghost btn--sm",
                  onclick: () => {
                    insertSource(item, "A1");
                    ui.toast(strings.music.inserted, "ok");
                  },
                },
                strings.music.insert
              ),
            ]
          )
        );
      });
      ui.modal({ title: strings.music.title, body: list });
    }

    /* --------------------------- 弹窗：补充生成 ------------------------- */

    function openSupplementModal() {
      const kind = h("select", { class: "select" }, [
        h("option", { value: "video", text: strings.supplement.video }),
        h("option", { value: "music", text: strings.supplement.music }),
        h("option", { value: "tts", text: strings.supplement.tts }),
      ]);
      const prompt = h("textarea", { class: "textarea", rows: 3, placeholder: strings.supplement.promptPh });
      const duration = h("input", { class: "input", type: "number", value: 5, min: 3, max: 600, step: 1 });
      const ratio = h("select", { class: "select" }, [
        h("option", { value: "wide", text: "16:9" }),
        h("option", { value: "tall", text: "9:16" }),
      ]);
      const bodyEl = h("div", {});

      function renderBody() {
        bodyEl.innerHTML = "";
        if (!slotBound(kind.value)) {
          bodyEl.appendChild(
            ui.guide({
              message: strings.guide.noModel,
              actionLabel: strings.guide.goModels,
              onAction: () => navigate("/settings?tab=models"),
            })
          );
          return;
        }
        bodyEl.appendChild(
          h("div", {}, [
            h("div", { class: "modal-field" }, [h("div", { class: "field__label", text: strings.supplement.kind }), kind]),
            h("div", { class: "modal-field" }, [h("div", { class: "field__label", text: strings.supplement.prompt }), prompt]),
            h("div", { class: "inspector-row" }, [
              h("div", { class: "field" }, [h("div", { class: "field__label", text: strings.supplement.duration }), duration]),
              h("div", { class: "field" }, [h("div", { class: "field__label", text: strings.supplement.ratio }), ratio]),
            ]),
          ])
        );
      }

      kind.addEventListener("change", renderBody);
      renderBody();

      ui.modal({
        title: strings.bin.supplement,
        body: bodyEl,
        actions: [
          { label: strings.common.cancel, variant: "ghost" },
          {
            label: strings.supplement.submit,
            variant: "primary",
            closeOnClick: false,
            onClick: async () => {
              if (!slotBound(kind.value)) return ui.toast(strings.guide.noModel, "danger");
              const p = prompt.value.trim();
              if (!p) return ui.toast(strings.toast.importFail, "danger");
              const dur = Number(duration.value) || 5;
              let endpoint = "";
              let payload = {};
              if (kind.value === "video") {
                endpoint = "/api/generate";
                payload = { mode: "t2v", prompt: p, seconds: dur, quality: "quick", orientation: ratio.value };
              } else if (kind.value === "music") {
                endpoint = "/api/music/generate";
                payload = { prompt: p, lyrics: "", duration: dur };
              } else {
                endpoint = "/api/tts/generate";
                payload = { text: p, engine: "edge" };
              }
              const res = await api.post(endpoint, payload);
              if (res.ok) {
                ui.toast(strings.toast.submitted, "ok");
                reloadJobs();
              } else {
                ui.toast(res.error || strings.toast.importFail, "danger");
              }
            },
          },
        ],
      });
    }

    /* ------------------------------ 弹窗：导出 --------------------------- */

    function buildEdl() {
      const videoClips = tracks.filter((t) => t.type === "video").flatMap((t) => t.clips);
      const audioClips = tracks.filter((t) => t.type === "audio").flatMap((t) => t.clips);
      const subClips = tracks.filter((t) => t.type === "subtitle").flatMap((t) => t.clips);
      const r2 = (n) => Math.round(Number(n || 0) * 1000) / 1000;
      const clamp = (n, lo, hi) => Math.min(hi, Math.max(lo, Number(n) || 0));
      const ref = (c) => `${c.src.slot}:${c.src.path}`;
      const timeline = videoClips.map((c) => ({
        clip_id: c.id,
        src: ref(c),
        in: r2(c.in),
        out: r2(c.out),
        speed: clamp(c.speed, 0.25, 2),
        audio: { src_gain: clamp(c.volume / 100, 0, 2) },
      }));
      const music = audioClips.map((c) => ({
        src: ref(c),
        gain: clamp(c.volume / 100, 0, 2),
        fade_in: 1,
        fade_out: 2,
        start_at: 0,
      }));
      const captions = subClips
        .filter((c) => c.src && c.src.path)
        .map((c) => ({
          text: String(c.src.name || "字幕").slice(0, 80),
          t: r2(c.start || 0),
          dur: r2(Math.max(0.5, (c.out - c.in) || 2.5)),
        }));
      return {
        edl_version: "1.0",
        meta: { title: "时间线导出", target_duration: r2(totalDuration()), style: "custom", source_folder: "", prompt: "" },
        timeline,
        music,
        narration: null,
        tail: null,
        packaging: captions.length ? { captions } : null,
      };
    }

    function openExportModal() {
      const videoClips = tracks
        .filter((t) => t.type === "video")
        .flatMap((t) => t.clips);
      if (!videoClips.length) {
        ui.toast(strings.export.noClip, "danger");
        return;
      }

      const folders = footageSources.filter((s) => s.kind === "folder");
      const promptPrefill = `时间线包含 ${videoClips.length} 个片段：${videoClips
        .map((c) => c.src.name)
        .join("、")}`;

      const platform = h("select", { class: "select" }, PLATFORMS.map((p) => h("option", { value: p.value, text: p.label })));
      const folderSel = h("select", { class: "select" }, [
        h("option", { value: "", text: strings.export.folder }),
        ...folders.map((f) => h("option", { value: f.path, text: f.name })),
      ]);
      const promptEl = h("textarea", { class: "textarea", rows: 3, text: promptPrefill });
      const target = h("input", {
        class: "input",
        type: "number",
        value: Math.min(180, Math.max(10, Math.round(totalDuration()))),
        min: 10,
        max: 180,
        step: 1,
      });

      const body = h("div", {}, [
        h("div", { class: "modal-field" }, [h("div", { class: "field__label", text: strings.export.platform }), platform]),
        h("div", { class: "modal-field" }, [h("div", { class: "field__label", text: strings.export.folder }), folderSel]),
        h("div", { class: "modal-field" }, [h("div", { class: "field__label", text: strings.export.prompt }), promptEl]),
        h("div", { class: "modal-field" }, [h("div", { class: "field__label", text: strings.export.target }), target]),
        h("div", { class: "modal-summary", text: strings.export.mappingNote }),
        h("div", { class: "modal-summary", text: strings.export.timelineNote }),
      ]);

      ui.modal({
        title: strings.toolbar.export,
        body,
        actions: [
          { label: strings.common.cancel, variant: "ghost" },
          {
            label: strings.export.timelineExport,
            variant: "primary",
            closeOnClick: false,
            onClick: async () => {
              const res = await api.post("/api/edit/render", { edl: buildEdl() });
              if (res.ok) {
                ui.toast(strings.export.timelineSubmitted, "ok");
                navigate("/jobs");
              } else {
                ui.toast(res.error || strings.toast.importFail, "danger");
              }
            },
          },
          {
            label: strings.export.submit,
            variant: "primary",
            closeOnClick: false,
            onClick: async () => {
              if (!folderSel.value) return ui.toast(strings.export.noFolder, "danger");
              const res = await api.post("/api/edit/start", {
                folder: folderSel.value,
                prompt: promptEl.value.trim() || promptPrefill,
                target: Number(target.value) || 60,
                style: "",
              });
              if (res.ok) {
                ui.toast(strings.export.submitted, "ok");
                navigate("/jobs");
              } else {
                ui.toast(res.error || strings.toast.importFail, "danger");
              }
            },
          },
        ],
      });
    }

    /* ------------------------------ 自检 / 生命周期 ---------------------- */

    function exportState() {
      return {
        scale,
        playhead: Number(playhead.toFixed(2)),
        selection: [...selection],
        tracks: JSON.parse(JSON.stringify(tracks)),
        sources: {
          footage: footageSources.map((s) => ({ name: s.name, slot: s.slot, path: s.path, kind: s.kind })),
          generated: generatedSources.map((s) => ({ name: s.name, slot: s.slot, path: s.path, kind: s.kind })),
        },
      };
    }

    // 自检钩子：供无头浏览器导出状态 / 驱动时间线操作，不接业务写接口。
    window.__editorState = exportState;
    window.__editor = {
      state: exportState,
      seed() {
        const s = footageSources[0] || generatedSources[0];
        if (s) insertSource(s);
      },
      split: splitAtPlayhead,
      remove: removeSelected,
      seek(t) {
        playhead = Math.max(0, Number(t) || 0);
        renderTimeline();
      },
      zoom(n) {
        scale = Math.min(200, Math.max(20, Number(n) || 60));
        renderTimeline();
      },
    };

    // 读取创作页草稿
    const draft = readJSON(DRAFT_KEY, { items: [] });
    draftItems = Array.isArray(draft.items) ? draft.items : [];

    const unsub = store.on("change", () => {
      renderGuide();
    });

    renderGuide();
    renderDraftBar();
    renderBin();
    renderPreview();
    renderInspector();
    renderTimeline();

    loadSlots();
    const seedAfterLoad = ctx.route?.params?.seed === "1";
    loadFootage().then(() => {
      if (seedAfterLoad) {
        const s = footageSources.find((x) => x.kind !== "folder" && !x.back) || generatedSources[0];
        if (s) insertSource(s);
      }
    });
    reloadJobs();
    poll = setInterval(reloadJobs, 5000);

    return {
      destroy() {
        if (poll) clearInterval(poll);
        poll = null;
        if (unsub) unsub();
        if (window.__editorState === exportState) delete window.__editorState;
        if (window.__editor && window.__editor.state === exportState) delete window.__editor;
      },
    };
  },
};
