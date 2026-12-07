/**
 * 创作页：视频 / 图片 / 音乐 / 语音 四子页签，左参数面板 + 右结果网格 + 历史。
 * 模块接口：export default { id, mount(root, ctx) }
 *
 * 约定（与剪辑页 Agent）：
 *   - 发送到剪辑写入 localStorage：`panharmon.editor.draft`
 *     `{ items: [{ slot, path, name, duration? }], addedAt }`
 *   - 收藏：`panharmon.fav`，数组项 `${slot}:${path}`。
 */

import globalStrings from "../strings.js";
import strings from "./create.strings.js";

const FAV_KEY = "panharmon.fav";
const DRAFT_KEY = "panharmon.editor.draft";
const TABS = ["video", "image", "music", "tts"];

const VIDEO_EXT = [".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"];
const IMAGE_EXT = [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"];
const AUDIO_EXT = [".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"];

function extOf(name) {
  const i = (name || "").lastIndexOf(".");
  return i >= 0 ? name.slice(i).toLowerCase() : "";
}

function shortError(err) {
  if (!err) return "";
  const line = String(err).split("\n")[0];
  return line.length > 120 ? line.slice(0, 120) + "…" : line;
}

function mediaKind(name) {
  const e = extOf(name);
  if (VIDEO_EXT.includes(e)) return "video";
  if (IMAGE_EXT.includes(e)) return "image";
  if (AUDIO_EXT.includes(e)) return "audio";
  return "file";
}

function ensureStyle() {
  if (document.getElementById("create-page-css")) return;
  const link = document.createElement("link");
  link.id = "create-page-css";
  link.rel = "stylesheet";
  link.href = "/static/css/pages/create.css";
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

function writeJSON(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* 私密模式下忽略写入 */
  }
}

export default {
  id: "create",
  desc: strings.desc,

  mount(root, ctx) {
    const { h, ui, icons, api, store, navigate } = ctx;
    ensureStyle();

    let active = TABS.includes(ctx.route?.params?.tab) ? ctx.route.params.tab : "video";
    let slots = [];
    let jobs = [];
    let refs = [];
    let lastParams = {};
    let poll = null;
    let inputs = {};

    const favs = new Set(readJSON(FAV_KEY, []));

    /* ------------------------------ 本地持久化 ------------------------------ */

    function saveFav() {
      writeJSON(FAV_KEY, [...favs]);
    }

    function appendDraft(item) {
      const draft = readJSON(DRAFT_KEY, { items: [] });
      draft.items = Array.isArray(draft.items) ? draft.items : [];
      draft.items.push(item);
      draft.addedAt = Date.now();
      writeJSON(DRAFT_KEY, draft);
    }

    /* ------------------------------ 数据加载 ------------------------------ */

    async function loadSlots() {
      const res = await api.get("/api/models/slots");
      if (res.ok && res.data && Array.isArray(res.data.slots)) slots = res.data.slots;
      else slots = [];
    }

    function slotById(id) {
      return slots.find((s) => s.id === id) || null;
    }

    async function reloadJobs() {
      const res = await api.get("/api/jobs" + api.qs({ limit: 80 }));
      jobs = res.ok && res.data && Array.isArray(res.data.items) ? res.data.items : [];
      renderResults();
    }

    /* ------------------------------ 结构容器 ------------------------------ */

    const tabsEl = h("div", { class: "tabs" });
    const layoutEl = h("div", { class: "create-layout" });
    const panelEl = h("div", { class: "create-panel" });
    const resultsEl = h("div", { class: "create-results" });

    root.appendChild(tabsEl);
    root.appendChild(layoutEl);
    layoutEl.appendChild(panelEl);
    layoutEl.appendChild(resultsEl);

    /* ------------------------------ 渲染 ------------------------------ */

    function renderTabs() {
      tabsEl.innerHTML = "";
      TABS.forEach((id) => {
        tabsEl.appendChild(
          h(
            "button",
            {
              class: `tabs__item${id === active ? " is-active" : ""}`,
              onclick: () => {
                active = id;
                refs = [];
                renderTabs();
                renderPanel();
                renderResults();
              },
            },
            strings.tabs[id]
          )
        );
      });
    }

    /** 图片采样的内置默认值（与后端 qwen_image.STEPS / CFG 一致），高级选项据此判断是否展开。 */
    const qwenDefaults = { cfg: 1, steps: 25 };

    /** control 可传单个控件或控件数组（并排输入）。 */
    function field(label, control, opts = {}) {
      return h(
        "div",
        { class: "field" },
        [h("div", { class: "field__label", text: label }), ...[].concat(control), opts.hint ? h("div", { class: "job-card__meta", text: opts.hint }) : null]
      );
    }

    function textInput(ph, value = "", attrs = {}) {
      return h("input", { class: "input", placeholder: ph, value, ...attrs });
    }

    /** 多行提示词输入：随内容自动增高（提示词可达数万字，单行输入框不便编辑）；``rows`` 为初始行数。 */
    function promptInput(ph, value = "", rows = 3) {
      const el = h("textarea", { class: "textarea", rows, placeholder: ph, text: value || "" });
      const grow = () => {
        // 尚未挂载到文档时 scrollHeight 为 0，保持 rows 的默认高度
        if (!el.scrollHeight) return;
        el.style.height = "auto";
        // border-box：scrollHeight 不含边框，补上边框高度才不会出现内滚动条
        const border = el.offsetHeight - el.clientHeight;
        el.style.height = `${Math.min(el.scrollHeight + border, 480)}px`;
      };
      el.addEventListener("input", grow);
      grow();
      // 挂载到文档后 scrollHeight 才准确：下一帧再算一次，避免多行内容刚渲染就出现内滚动条
      requestAnimationFrame(grow);
      return el;
    }

    function select(options, value) {
      const el = h(
        "select",
        { class: "select" },
        options.map((o) => h("option", { value: o.value, text: o.label }))
      );
      el.value = value;
      return el;
    }

    /** 语言模型是否可用：当前启用的来源（本地目录 / 在线接口）已就绪。 */
    function llmReady() {
      return ["llm", "llm_local"].some((id) => {
        const slot = slotById(id);
        return Boolean(slot && slot.active && slot.bound && (id !== "llm_local" || slot.bound.ready !== false));
      });
    }

    /** 提示词字段：多行输入 + 标签行右侧的「LLM 优化」入口。 */
    function promptField(capability) {
      const t = strings.optimize;
      const ready = llmReady();
      const trigger = h(
        "button",
        { class: "btn btn--ghost btn--sm", type: "button", onclick: () => (ready ? openOptimizer(capability) : guideLlm()) },
        [icons.svg("sparkles", 14), t.trigger]
      );
      trigger.title = ready ? t.trigger : t.unboundTitle;
      return h("div", { class: "field" }, [
        h("div", { class: "field__label field__label--row" }, [h("span", { text: strings.form.prompt }), trigger]),
        inputs.prompt,
      ]);
    }

    /** 语言模型未配置：弹窗说明并提供跳转。 */
    function guideLlm() {
      const t = strings.optimize;
      ui.modal({
        title: t.unboundTitle,
        body: h("div", { class: "card__desc", text: t.unbound }),
        actions: [
          { label: globalStrings.common.cancel },
          { label: t.goSettings, variant: "primary", onClick: () => navigate("/settings?tab=models") },
        ],      });
    }

    /**
     * LLM 优化流程：原始 / 优化后并排对比 → 可编辑、可按修改意见重新优化 →
     * 采用（回填提示词）或采用并生成。
     */
    function openOptimizer(capability) {
      const t = strings.optimize;
      const textarea = inputs.prompt;
      const original = (textarea.value || "").trim();
      if (!original) return ui.toast(t.emptyPrompt, "danger");

      const result = h("textarea", { class: "textarea prompt-opt__result", placeholder: t.loading, spellcheck: "false" });
      const feedback = h("input", { class: "input", placeholder: t.feedbackPh });
      const status = h("div", { class: "job-card__meta", text: "" });
      const error = h("div", { class: "inline-error", style: { display: "none" } }, [
        icons.svg("warn", 16),
        h("span", { text: "" }),
      ]);
      const wrap = h("div", { class: "prompt-opt" }, [
        h("div", { class: "prompt-opt__cols" }, [
          h("div", { class: "prompt-opt__col" }, [
            h("div", { class: "field__label", text: t.original }),
            h("pre", { class: "prompt-opt__original", text: original }),
          ]),
          h("div", { class: "prompt-opt__col" }, [
            h("div", { class: "field__label field__label--row" }, [h("span", { text: t.optimized }), status]),
            result,
          ]),
        ]),
        h("div", { class: "field" }, [h("div", { class: "field__label", text: t.feedback }), feedback]),
        error,
      ]);

      let busy = false;
      const dlg = ui.modal({
        title: `${t.title} · ${strings.tabs[active]}`,
        body: wrap,
        actions: [
          { label: t.reoptimize, variant: "ghost", closeOnClick: false, onClick: () => run() },
          { label: globalStrings.common.cancel },
          { label: t.apply, closeOnClick: false, onClick: () => apply(false) },
          { label: t.applyAndRun, variant: "primary", closeOnClick: false, onClick: () => apply(true) },
        ],
      });
      const [rerunBtn, , applyBtn, runBtn] = dlg.actions;

      function setBusy(value) {
        busy = value;
        wrap.classList.toggle("is-busy", value);
        result.disabled = value;
        rerunBtn.disabled = value;
        applyBtn.disabled = value || !result.value.trim();
        runBtn.disabled = value || !result.value.trim();
      }

      function showError(message) {
        const text = message ? shortError(message) : "";
        error.style.display = text ? "" : "none";
        error.querySelector("span").textContent = text;
      }

      async function run() {
        if (busy) return;
        const previous = (result.value || "").trim();
        const note = feedback.value.trim();
        setBusy(true);
        showError("");
        status.textContent = t.loading;
        const res = await api.post("/api/llm/optimize", {
          prompt: original,
          capability,
          feedback: note || undefined,
          previous: previous || undefined,
        });
        setBusy(false);
        if (!res.ok) {
          status.textContent = t.failed;
          showError(res.error || globalStrings.error.unknown);
          return;
        }
        result.value = res.data.prompt;
        status.textContent = `${res.data.model} · ${(res.data.latency_ms / 1000).toFixed(1)} s · ${res.data.prompt.length} 字`;
        setBusy(false);
      }

      function adopt() {
        const text = (result.value || "").trim();
        if (!text) {
          ui.toast(t.emptyResult, "danger");
          return false;
        }
        textarea.value = text;
        textarea.dispatchEvent(new Event("input"));
        return true;
      }

      function apply(andRun) {
        if (busy || !adopt()) return;
        dlg.close();
        if (andRun) {
          const btn = panelEl.querySelector("#create-submit");
          if (btn) submit(btn);
        } else {
          ui.toast(t.applied, "ok");
        }
      }

      run();
    }

    function numberInput(value, min, max, step) {
      return h("input", { class: "input", type: "number", value, min, max, step });
    }

    function guideCard(message, actionLabel, onAction, title) {
      return ui.guide({ message, title, actionLabel, onAction });
    }

    function renderPanel() {
      panelEl.innerHTML = "";
      inputs = {};
      refs = [];

      const slot = slotById(active);
      const outputOk = store.isConfigured("output_root");
      const modelOk = Boolean(slot && slot.bound);

      // 产物目录缺失：所有能力都给引导卡
      if (!outputOk) {
        panelEl.appendChild(
          guideCard(strings.guide.noOutput, strings.guide.goPaths, () => navigate("/settings?tab=paths"), strings.guide.titlePaths)
        );
        return;
      }

      // 模型未绑定引导（语音 edge 引擎不依赖模型，piper 才依赖）
      if (active !== "tts" && !modelOk) {
        panelEl.appendChild(
          guideCard(strings.guide.noModel, strings.guide.goModels, () => navigate("/settings?tab=models"), strings.guide.titleModel)
        );
        return;
      }

      const card = h("div", { class: "card" });
      panelEl.appendChild(card);
      const body = h("div", { class: "create-panel__body" });
      card.appendChild(body);

      if (active === "video") renderVideo(body, modelOk);
      else if (active === "image") renderImage(body);
      else if (active === "music") renderMusic(body, modelOk);
      else renderTts(body, modelOk);
    }

    /* ---------- 视频表单 ---------- */

    function renderVideo(body, modelOk) {
      const p = lastParams.video || {};

      inputs.prompt = promptInput(strings.form.promptPh, p.prompt || "");
      inputs.mode = select(
        [
          { value: "t2v", label: strings.form.modeT2v },
          { value: "r2v", label: strings.form.modeR2v },
        ],
        p.mode || "t2v"
      );
      inputs.seconds = numberInput(p.seconds || 5, 5, 15, 1);
      inputs.quality = select(
        [
          { value: "quick", label: strings.form.qualityQuick },
          { value: "final", label: strings.form.qualityFinal },
        ],
        p.quality || "quick"
      );
      inputs.orientation = select(
        [
          { value: "wide", label: strings.form.orientationWide },
          { value: "tall", label: strings.form.orientationTall },
        ],
        p.orientation || "wide"
      );

      body.appendChild(promptField("video"));
      body.appendChild(
        h("div", { class: "field-row" }, [
          field(strings.form.mode, inputs.mode),
          field(strings.form.seconds, inputs.seconds, { hint: strings.form.secondsHint }),
        ])
      );
      body.appendChild(
        h("div", { class: "field-row" }, [
          field(strings.form.quality, inputs.quality),
          field(strings.form.orientation, inputs.orientation),
        ])
      );

      body.appendChild(renderRefs());
      body.appendChild(submitButton(modelOk ? "submit" : "disabled"));
    }

    /* ---------- 图片表单 ---------- */

    /** 画幅预设；"custom" 时由用户填写宽高比。 */
    const RATIO_PRESETS = ["16:9", "9:16", "1:1", "4:3", "3:4", "3:2", "2:3", "21:9"];
    /** 输出像素档位：按长边像素定义（Qwen-Image-2.1 原生支持 2K）；"custom" 时用户填写宽高。 */
    const SIZE_PRESETS = [
      { value: "draft", label: "sizeDraft", long: 1280 },
      { value: "standard", label: "sizeStandard", long: 1664 },
      { value: "hd", label: "sizeHd", long: 2048 },
      { value: "custom", label: "sizeCustom" },
    ];
    const PIXEL_MIN = 256;
    const PIXEL_MAX = 2048;
    const PIXEL_STEP = 16;

    /** 比例 (rw:rh) + 长边像素 → 对齐到 PIXEL_STEP 的宽高。 */
    function imageSizeFor(rw, rh, long) {
      const ar = rw / rh;
      const short = Math.max(PIXEL_MIN, Math.floor((long / Math.max(ar, 1 / ar)) / PIXEL_STEP) * PIXEL_STEP);
      return ar >= 1 ? { width: long, height: short } : { width: short, height: long };
    }

    /** 自定义像素：对齐到 16 的倍数并限制范围；非法输入返回 null。 */
    function snapPixel(value) {
      const n = Number(value);
      if (!Number.isFinite(n) || n <= 0) return null;
      const snapped = Math.round(n / PIXEL_STEP) * PIXEL_STEP;
      if (snapped < PIXEL_MIN || snapped > PIXEL_MAX) return null;
      return snapped;
    }

    /** 从表单参数解析输出尺寸；返回 null 表示自定义输入非法。 */
    function resolveImageSize(p) {
      let rw;
      let rh;
      if (p.ratio === "custom") {
        rw = Number(p.ratioW);
        rh = Number(p.ratioH);
        if (!Number.isInteger(rw) || !Number.isInteger(rh) || rw < 1 || rh < 1 || rw > 100 || rh > 100) return null;
      } else {
        [rw, rh] = String(p.ratio || "16:9").split(":").map(Number);
      }
      const ratio = p.ratio === "custom" ? `${rw}:${rh}` : p.ratio;
      if (p.size === "custom") {
        const width = snapPixel(p.width);
        const height = snapPixel(p.height);
        if (!width || !height) return null;
        return { ratio, width, height };
      }
      const preset = SIZE_PRESETS.find((s) => s.value === p.size) || SIZE_PRESETS[1];
      return { ratio, ...imageSizeFor(rw, rh, preset.long) };
    }

    /** 自定义比例 / 像素校验，返回错误文案或 null。 */
    function imageSizeError(p) {
      if (p.ratio === "custom") {
        const rw = Number(p.ratioW);
        const rh = Number(p.ratioH);
        if (!Number.isInteger(rw) || !Number.isInteger(rh) || rw < 1 || rh < 1 || rw > 100 || rh > 100) {
          return strings.form.ratioInvalid;
        }
      }
      if (p.size === "custom" && (!snapPixel(p.width) || !snapPixel(p.height))) return strings.form.pixelInvalid;
      return null;
    }

    function renderImage(body) {
      const p = lastParams.image || {};
      const ratio = RATIO_PRESETS.includes(p.ratio) || p.ratio === "custom" ? p.ratio : "16:9";
      const size = SIZE_PRESETS.some((s) => s.value === p.size) ? p.size : "standard";
      inputs.prompt = promptInput(strings.form.promptPh, p.prompt || "");
      inputs.ratio = select(
        [...RATIO_PRESETS.map((r) => ({ value: r, label: r })), { value: "custom", label: strings.form.ratioCustom }],
        ratio
      );
      inputs.ratioW = numberInput(p.ratioW || 16, 1, 100, 1);
      inputs.ratioH = numberInput(p.ratioH || 9, 1, 100, 1);
      inputs.size = select([], size);
      inputs.width = numberInput(p.width || 1664, PIXEL_MIN, PIXEL_MAX, PIXEL_STEP);
      inputs.height = numberInput(p.height || 928, PIXEL_MIN, PIXEL_MAX, PIXEL_STEP);

      // 比例变化 → 重算像素档位的展示文案；自定义比例 / 像素时显示对应输入框
      const ratioRow = h("div", { class: "input-pair" }, [
        inputs.ratioW,
        h("span", { class: "input-pair__sep", text: ":" }),
        inputs.ratioH,
      ]);
      const pixelRow = h("div", { class: "input-pair" }, [
        inputs.width,
        h("span", { class: "input-pair__sep", text: "×" }),
        inputs.height,
      ]);
      function refresh() {
        const r = inputs.ratio.value;
        let rw;
        let rh;
        if (r === "custom") {
          rw = Number(inputs.ratioW.value) || 16;
          rh = Number(inputs.ratioH.value) || 9;
        } else {
          [rw, rh] = r.split(":").map(Number);
        }
        const current = inputs.size.value || "standard";
        inputs.size.innerHTML = "";
        SIZE_PRESETS.forEach((s) => {
          const label = s.long
            ? `${imageSizeFor(rw, rh, s.long).width} × ${imageSizeFor(rw, rh, s.long).height} · ${strings.form[s.label]}`
            : strings.form[s.label];
          inputs.size.appendChild(h("option", { value: s.value, text: label }));
        });
        inputs.size.value = current;
        ratioRow.style.display = r === "custom" ? "" : "none";
        pixelRow.style.display = inputs.size.value === "custom" ? "" : "none";
      }
      inputs.ratio.addEventListener("change", refresh);
      inputs.ratioW.addEventListener("input", refresh);
      inputs.ratioH.addEventListener("input", refresh);
      inputs.size.addEventListener("change", refresh);
      refresh();

      body.appendChild(promptField("image"));
      body.appendChild(field(strings.form.ratio, [inputs.ratio, ratioRow]));
      body.appendChild(field(strings.form.size, [inputs.size, pixelRow], { hint: strings.form.pixelHint }));
      body.appendChild(imageAdvanced(p));
      body.appendChild(submitButton("submit"));
    }

    /** 图片高级选项（默认收起）：负向提示词 / CFG 引导 / 采样步数；任一项改为非默认值时自动展开。 */
    function imageAdvanced(p) {
      const t = strings.form;
      inputs.negative = promptInput(t.negativePh, p.negative || "", 2);
      inputs.cfg = numberInput(p.cfg != null ? p.cfg : qwenDefaults.cfg, qwenDefaults.cfg, 10, 0.5);
      inputs.steps = numberInput(p.steps || qwenDefaults.steps, 4, 50, 1);

      // 负向提示词只在 CFG > 1 时参与采样：填了负向词却仍是 1 时给出提示
      const cfgWarn = h("div", { class: "job-card__meta", style: { color: "var(--warn)" }, text: t.cfgIgnored });
      function refreshCfgHint() {
        cfgWarn.hidden = !(inputs.negative.value.trim() && Number(inputs.cfg.value) <= qwenDefaults.cfg);
      }
      inputs.negative.addEventListener("input", refreshCfgHint);
      inputs.cfg.addEventListener("input", refreshCfgHint);
      refreshCfgHint();

      const panel = h("div", { class: "advanced-panel" }, [
        field(t.negative, inputs.negative, { hint: t.negativeHint }),
        h("div", { class: "field-row" }, [field(t.cfg, inputs.cfg), field(t.steps, inputs.steps)]),
        cfgWarn,
      ]);
      const isOpen = Boolean((p.negative || "").trim())
        || Number(inputs.cfg.value) !== qwenDefaults.cfg
        || Number(inputs.steps.value) !== qwenDefaults.steps;
      panel.hidden = !isOpen;
      const toggle = h("button", { class: "section-toggle", type: "button", "aria-expanded": String(isOpen) }, [
        h("span", { text: t.advanced }),
        icons.svg("chevron", 14),
      ]);
      if (isOpen) toggle.classList.add("is-open");
      toggle.onclick = () => {
        panel.hidden = !panel.hidden;
        toggle.classList.toggle("is-open", !panel.hidden);
        toggle.setAttribute("aria-expanded", String(!panel.hidden));
      };
      return h("div", { class: "advanced" }, [toggle, panel]);
    }

    /* ---------- 音乐表单 ---------- */

    function renderMusic(body, modelOk) {
      const p = lastParams.music || {};
      inputs.prompt = promptInput(strings.form.promptPh, p.prompt || "");
      inputs.lyrics = h("textarea", { class: "textarea", rows: 3, placeholder: strings.form.lyricsPh, text: p.lyrics || "" });
      inputs.duration = numberInput(p.duration || 30, 5, 600, 5);
      inputs.seed = textInput(strings.form.seedPh, p.seed != null ? String(p.seed) : "");
      inputs.instrumental = h("input", { type: "checkbox" });
      if (p.instrumental) inputs.instrumental.checked = true;

      body.appendChild(promptField("music"));
      body.appendChild(field(strings.form.lyrics, inputs.lyrics));
      body.appendChild(
        h("div", { class: "field-row" }, [
          field(strings.form.duration, inputs.duration),
          field(strings.form.seed, inputs.seed),
        ])
      );
      body.appendChild(
        h("label", { class: "check-row" }, [inputs.instrumental, strings.form.instrumental])
      );
      body.appendChild(submitButton(modelOk ? "submit" : "disabled"));
    }

    /* ---------- 语音表单 ---------- */

    function renderTts(body, modelOk) {
      const p = lastParams.tts || {};
      inputs.text = h("textarea", { class: "textarea", rows: 3, placeholder: strings.form.textPh, text: p.text || "" });
      inputs.engine = select(
        [
          { value: "edge", label: "Edge 在线语音" },
          { value: "piper", label: "Piper 离线语音" },
        ],
        p.engine || "edge"
      );
      inputs.voice = textInput(strings.form.voicePh, p.voice || "");
      inputs.speed = numberInput(p.speed || 1.0, 0.5, 2.0, 0.1);

      inputs.engine.onchange = () => {
        // piper 依赖离线语音包；edge 不依赖
        if (inputs.engine.value === "piper" && !modelOk) {
          panelEl.querySelector(".inline-error")?.remove();
        }
      };

      body.appendChild(field(strings.form.text, inputs.text));
      body.appendChild(
        h("div", { class: "field-row" }, [
          field(strings.form.engine, inputs.engine),
          field(strings.form.speed, inputs.speed),
        ])
      );
      body.appendChild(field(strings.form.voice, inputs.voice));

      if (p.engine === "piper" && !modelOk) {
        body.appendChild(
          h("div", { class: "inline-error", style: { marginTop: "4px" } }, [
            icons.svg("warn", 16),
            strings.guide.noModel,
          ])
        );
      }

      body.appendChild(submitButton("submit"));
    }

    /* ---------- 参考素材 ---------- */

    function renderRefs() {
      const wrap = h("div", { class: "field" });
      wrap.appendChild(h("div", { class: "field__label", text: strings.form.refs }));

      const inputOk = store.isConfigured("input_root");
      const fileInput = h("input", { type: "file", style: { display: "none" } });

      const pick = h(
        "button",
        {
          class: "btn btn--ghost btn--sm",
          disabled: !inputOk,
          onclick: () => (inputOk ? fileInput.click() : null),
        },
        [icons.svg("file", 14), strings.form.refsAdd]
      );

      fileInput.onchange = async () => {
        const file = fileInput.files && fileInput.files[0];
        if (!file) return;
        const kind = mediaKind(file.name) === "audio" ? "audio" : mediaKind(file.name) === "video" ? "video" : "image";
        const res = await uploadFile(file, kind);
        if (res.ok) {
          refs.push({ refKind: kind, name: res.name, has_audio: res.has_audio });
          renderRefsList();
        } else {
          ui.toast(res.error || strings.guide.noInput, "danger");
        }
        fileInput.value = "";
      };

      const list = h("div", { class: "ref-list" });
      wrap.appendChild(fileInput);
      wrap.appendChild(pick);
      wrap.appendChild(list);

      function renderRefsList() {
        list.innerHTML = "";
        refs.forEach((ref, idx) => {
          list.appendChild(
            h("div", { class: "ref-item" }, [
              icons.svg(mediaKind(ref.name) === "audio" ? "music" : mediaKind(ref.name) === "video" ? "video" : "image", 14),
              h("span", { class: "ellipsis", text: ref.name }),
              h(
                "button",
                {
                  class: "btn btn--danger btn--sm",
                  onclick: () => {
                    refs.splice(idx, 1);
                    renderRefsList();
                  },
                },
                strings.result.remove
              ),
            ])
          );
        });
      }

      if (!inputOk) {
        wrap.appendChild(h("div", { class: "job-card__meta", text: strings.guide.noInput }));
      }
      renderRefsList();
      return wrap;
    }

    async function uploadFile(file, kind) {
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
          return { ok: false, error: (data && (data.detail || data.message)) || `HTTP ${resp.status}` };
        }
        return { ok: true, name: data.filename || data.name, has_audio: data.has_audio };
      } catch {
        return { ok: false, error: "网络异常，请稍后重试" };
      }
    }

    /* ---------- 提交 ---------- */

    function submitButton(state) {
      const btn = h("button", { class: "btn btn--primary", id: "create-submit" }, [
        icons.svg("check", 16),
        strings.form.submit,
      ]);
      btn.onclick = () => submit(btn);
      if (state === "disabled") btn.disabled = true;
      return btn;
    }

    function readInputs() {
      const out = {};
      Object.entries(inputs).forEach(([k, el]) => {
        if (!el) return;
        out[k] = el.type === "checkbox" ? el.checked : el.value;
      });
      return out;
    }

    async function submit(btn) {
      const params = readInputs();
      let body = null;
      let endpoint = "";

      if (active === "video") {
        if (!params.prompt || !params.prompt.trim()) {
          return ui.toast(strings.form.prompt, "danger");
        }
        const images = refs.filter((r) => r.refKind === "image").map((r) => r.name);
        const videos = refs.filter((r) => r.refKind === "video").map((r) => ({ name: r.name, has_audio: !!r.has_audio }));
        const audios = refs.filter((r) => r.refKind === "audio").map((r) => r.name);
        body = {
          mode: params.mode,
          prompt: params.prompt.trim(),
          seconds: Number(params.seconds) || 5,
          quality: params.quality,
          orientation: params.orientation,
          images,
          videos,
          audios,
        };
        endpoint = "/api/generate";
      } else if (active === "image") {
        if (!params.prompt || !params.prompt.trim()) {
          return ui.toast(strings.form.prompt, "danger");
        }
        const err = imageSizeError(params);
        if (err) return ui.toast(err, "danger");
        body = {
          prompt: params.prompt.trim(),
          ...resolveImageSize(params),
          negative_prompt: (params.negative || "").trim(),
          cfg: Number(params.cfg) || qwenDefaults.cfg,
          steps: Number(params.steps) || qwenDefaults.steps,
        };
        endpoint = "/api/image/generate";
      } else if (active === "music") {
        body = {
          prompt: (params.prompt || "").trim(),
          lyrics: (params.lyrics || "").trim(),
          duration: Number(params.duration) || 30,
          instrumental: !!params.instrumental,
          seed: params.seed ? Number(params.seed) : null,
        };
        endpoint = "/api/music/generate";
      } else {
        body = {
          text: (params.text || "").trim(),
          engine: params.engine,
          voice: params.voice || undefined,
          speed: Number(params.speed) || 1.0,
        };
        endpoint = "/api/tts/generate";
      }

      btn.disabled = true;
      const res = await api.post(endpoint, body);
      btn.disabled = false;

      if (res.ok) {
        lastParams[active] = body;
        ui.toast(strings.toast.submitted, "ok");
        reloadJobs();
      } else {
        showInlineError(res.error || strings.toast.submitted);
      }
    }

    function showInlineError(message) {
      panelEl.querySelector(".inline-error")?.remove();
      panelEl.appendChild(
        h("div", { class: "inline-error", style: { marginTop: "12px" } }, [
          icons.svg("warn", 16),
          h("span", { text: shortError(message) }),
        ])
      );
    }

    /* ------------------------------ 结果网格 ------------------------------ */

    function jobItems(job) {
      if (!job.result || !Array.isArray(job.result.files)) return [];
      return job.result.files.map((f) => ({
        jobId: job.id,
        kind: job.kind,
        status: job.status,
        title: job.title,
        created_at: job.created_at,
        slot: f.slot,
        path: f.path,
        name: f.name,
        error: job.error,
      }));
    }

    function collectItems() {
      const sourceJobs = jobs;
      const items = [];
      sourceJobs.forEach((job) => {
        if (job.kind !== active) return;
        if (job.status === "running" || job.status === "queued") {
          items.push({ jobId: job.id, kind: job.kind, status: job.status, progress: job.progress || 0, title: job.title });
          return;
        }
        const files = jobItems(job);
        if (files.length) items.push(...files);
        else {
          items.push({ jobId: job.id, kind: job.kind, status: job.status, title: job.title, error: job.error, terminal: true });
        }
      });
      return items;
    }

    function renderResults() {
      resultsEl.innerHTML = "";
      const items = collectItems();

      const head = h("div", { class: "results-head" }, [
        h("div", { class: "results-head__title", text: strings.result.title }),
        h("span", { class: "badge", text: `${items.length}` }),
      ]);
      resultsEl.appendChild(head);

      if (!items.length) {
        resultsEl.appendChild(ui.emptyState(active, strings.result.empty));
        return;
      }

      const grid = h("div", { class: "result-grid" });
      items.forEach((item) => grid.appendChild(resultCard(item)));
      resultsEl.appendChild(grid);
    }

    function resultCard(item) {
      // 运行中 / 排队：骨架 + 进度
      if (item.status === "running" || item.status === "queued") {
        const card = h("div", { class: "result-card" });
        const media = h("div", { class: "result-card__media skeleton" });
        card.appendChild(media);
        card.appendChild(
          h("div", { class: "result-card__meta" }, [
            h("div", { class: "result-card__name" }, ui.promptText(item.title || strings.result.running)),
            h("div", { class: "result-card__sub", text: strings.result.running }),
          ])
        );
        card.appendChild(ui.progress(item.progress || 0));
        return card;
      }

      // 终端状态但无产物：历史 + 错误提示
      if (item.terminal) {
        const card = h("div", { class: "result-card" });
        const media = h("div", { class: "result-card__media" }, [
          h("div", { class: "thumb__fallback" }, icons.svg("danger", 28)),
        ]);
        card.appendChild(media);
        card.appendChild(
          h("div", { class: "result-card__meta" }, [
            h("div", { class: "result-card__name" }, ui.promptText(item.title || strings.kind[item.kind])),
            item.error
              ? h("div", { class: "result-card__sub", style: { color: "var(--danger)" }, text: shortError(item.error) })
              : h("div", { class: "result-card__sub", text: item.status }),
          ])
        );
        return card;
      }

      const key = `${item.slot}:${item.path}`;
      const fav = favs.has(key);
      const kind = mediaKind(item.name);
      const card = h("div", { class: `result-card${fav ? " is-fav" : ""}` });

      const media = h("div", { class: "result-card__media" });
      media.appendChild(
        ui.thumbnail({ slot: item.slot, path: item.path, name: item.name, icon: kind === "audio" ? "music" : kind })
      );
      card.appendChild(media);

      card.appendChild(
        h("div", { class: "result-card__meta" }, [
          h("div", { class: "result-card__name", text: item.name }),
          h("div", { class: "result-card__sub", text: strings.kind[item.kind] || kind }),
          item.title ? h("div", { class: "result-card__prompt" }, ui.promptText(item.title)) : null,
        ])
      );

      const actions = h("div", { class: "result-card__actions" });
      card.appendChild(actions);

      // 预览
      actions.appendChild(actionBtn(strings.result.preview, "ghost", () => openPreview(item)));

      // 下载
      actions.appendChild(
        h(
          "a",
          { class: "btn btn--ghost btn--sm", href: api.mediaUrl(item.slot, item.path), download: item.name },
          [icons.svg("download", 14), strings.result.download]
        )
      );
      // 发送到剪辑
      actions.appendChild(
        actionBtn(strings.result.toEditor, "ghost", () => {
          appendDraft({ slot: item.slot, path: item.path, name: item.name });
          ui.toast(strings.result.sent, "ok");
        })
      );
      // 重新生成
      actions.appendChild(
        actionBtn(strings.result.regenerate, "ghost", () => {
          active = item.kind;
          renderTabs();
          renderPanel();
          renderResults();
        })
      );
      // 删除
      actions.appendChild(
        actionBtn(strings.result.remove, "danger", async () => {
          const res = await api.delete("/api/assets", { items: [{ slot: item.slot, path: item.path }] });
          if (res.ok) {
            ui.toast(strings.result.trashNotice, "ok");
            reloadJobs();
          } else {
            ui.toast(res.error || strings.result.remove, "danger");
          }
        })
      );

      // 收藏（本地标记，不触碰后端）
      actions.appendChild(
        actionBtn(fav ? strings.result.unfav : strings.result.fav, "ghost", () => {
          if (favs.has(key)) favs.delete(key);
          else favs.add(key);
          saveFav();
          renderResults();
        })
      );

      return card;
    }

    function actionBtn(label, variant, onclick) {
      return h("button", { class: `btn btn--${variant} btn--sm`, onclick }, label);
    }

    function openPreview(item) {
      const kind = mediaKind(item.name);
      const url = api.mediaUrl(item.slot, item.path);
      if (kind === "image") {
        // 图片走灯箱：全屏 + 滚轮缩放，便于查看生成细节
        ui.lightbox({ src: url, name: item.name, downloadUrl: url });
        return;
      }
      let body;
      if (kind === "video") {
        body = h("video", { src: url, controls: "", playsinline: "" });
      } else if (kind === "audio") {
        body = h("audio", { src: url, controls: "" });
      } else {
        body = h("div", { class: "empty__hint", text: item.name });
      }
      ui.modal({ title: item.name, body: h("div", { class: "media-modal__media" }, body) });
    }

    /* ------------------------------ 启动 ------------------------------ */

    const unsub = store.on("change", () => {
      renderPanel();
      renderResults();
    });

    (async () => {
      await loadSlots();
      renderTabs();
      renderPanel();
      await reloadJobs();
      poll = setInterval(reloadJobs, 5000);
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
