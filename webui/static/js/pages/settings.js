/**
 * 设置页：路径 / 模型 / 引擎 / 关于。
 * 模块接口：export default { id, mount(root, ctx) }
 */

// 「工作目录」只展示当前已具备的能力：四类模型目录 + 素材 / 产物目录。
// 缓存与任务目录由产物目录自动派生；视觉理解 / 语音合成 / 输入目录为可选能力，
// 后端保留字段，暂不在界面暴露。
const EDITABLE_KEYS = [
  "h3_model_dir",
  "image_model_dir",
  "music_model_dir",
  "llm_model_dir",
  "footage_root",
  "output_root",
];

const KIND_BY_KEY = {
  h3_model_dir: "model",
  image_model_dir: "model",
  music_model_dir: "model",
  llm_model_dir: "model",
  footage_root: "footage",
  output_root: "output",
};

const SLOT_ICON = {
  video: "video",
  image: "image",
  music: "music",
  vlm: "voice",
  tts: "voice",
  llm_local: "cpu",
  llm: "sparkles",
};

import strings from "../strings.js";

export default {
  id: "settings",
  desc: strings.settings.desc,

  mount(root, ctx) {
    const { h, ui, icons, strings, api, store, navigate, route } = ctx;
    const draft = {};
    let activeTab = route.params.tab || "paths";
    let unsubscribe = null;

    const tabsRoot = h("div", { class: "tabs" });
    const panelRoot = h("div", { id: "settings-panel" });

    root.appendChild(tabsRoot);
    root.appendChild(panelRoot);

    /* ------------------------------ 工具 ------------------------------ */

    function entryOf(key) {
      return store.validateEntry(key);
    }

    function syncDraft() {
      EDITABLE_KEYS.forEach((key) => {
        const entry = entryOf(key);
        draft[key] = entry && entry.configured ? entry.path : "";
      });
    }

    function badgeFor(entry) {
      if (!entry || !entry.configured) {
        return ui.badge(strings.common.notConfigured, "warn");
      }
      if (entry.exists && entry.writable) return ui.badge(entry.detail, "ok");
      if (!entry.exists) return ui.badge(entry.detail, "danger");
      return ui.badge(entry.detail, "warn");
    }

    /* ------------------------------ 路径 ------------------------------ */

    function renderPaths() {
      panelRoot.innerHTML = "";
      syncDraft();

      const card = h("div", { class: "card" });
      card.appendChild(
        h("div", {}, [
          h("div", { class: "card__title", text: strings.settings.paths.title }),
          h("div", { class: "card__desc", text: strings.settings.paths.desc }),
        ])
      );

      EDITABLE_KEYS.forEach((key) => card.appendChild(pathRow(key)));

      const actions = h(
        "div",
        { style: { display: "flex", justifyContent: "flex-end", gap: "10px", marginTop: "18px" } },
        [
          h("button", { class: "btn btn--primary", id: "paths-save" }, [
            icons.svg("check", 16),
            strings.common.save,
          ]),
        ]
      );
      card.appendChild(actions);
      panelRoot.appendChild(card);

      panelRoot.querySelector("#paths-save").onclick = savePaths;
    }

    function pathRow(key) {
      const entry = entryOf(key);
      const value = draft[key];

      const row = h("div", { class: "path-row" });

      const labelCol = h("div", {}, [
        h("div", { class: "path-row__label", text: strings.paths[key] || key }),
      ]);

      const valueCol = h("div", { class: `path-row__value${value ? "" : " is-empty"}` }, [
        h("span", { class: "mono ellipsis", text: value || strings.common.notConfigured, title: value || "" }),
        badgeFor(entry),
      ]);

      const actionCol = h("div", { style: { display: "flex", gap: "8px" } });
      const choose = h("button", { class: "btn btn--ghost btn--sm" }, [
        icons.svg("folderOpen", 14),
        strings.settings.paths.pickDir,
      ]);
      choose.onclick = () => {
        ui.dirBrowser({
          kind: KIND_BY_KEY[key] || "model",
          current: draft[key],
          onPick: (picked) => {
            draft[key] = picked;
            renderPaths();
          },
        });
      };
      actionCol.appendChild(choose);

      if (draft[key]) {
        const clear = h("button", { class: "btn btn--ghost btn--sm" }, strings.common.clear);
        clear.onclick = () => {
          draft[key] = "";
          renderPaths();
        };
        actionCol.appendChild(clear);
      }

      row.appendChild(labelCol);
      row.appendChild(valueCol);
      row.appendChild(actionCol);
      return row;
    }

    async function savePaths() {
      const payload = { paths: {} };
      EDITABLE_KEYS.forEach((key) => {
        payload.paths[key] = draft[key] || "";
      });
      const btn = panelRoot.querySelector("#paths-save");
      if (btn) btn.disabled = true;
      const res = await api.put("/api/config", payload);
      if (res.ok) {
        store.applyConfig(res.data);
        await store.refresh();
        ui.toast(strings.settings.paths.saved, "ok");
        renderPaths();
      } else {
        ui.toast(res.error || strings.settings.paths.saveFailed, "danger");
      }
      if (btn) btn.disabled = false;
    }

    /* ------------------------------ 模型 ------------------------------ */

    async function renderModels() {
      panelRoot.innerHTML = "";
      panelRoot.appendChild(ui.emptyState("database", strings.common.loading));

      const res = await api.get("/api/models/slots");
      const card = h("div", { class: "card" });
      card.appendChild(
        h("div", {}, [
          h("div", { class: "card__title", text: strings.settings.models.title }),
          h("div", { class: "card__desc", text: strings.settings.models.desc }),
        ])
      );

      if (!res.ok) {
        panelRoot.innerHTML = "";
        panelRoot.appendChild(ui.emptyState("database", strings.error.notFound, res.error));
        return;
      }

      const slots = (res.data && res.data.slots) || [];
      const source = (res.data && res.data.llm_source) || "remote";
      panelRoot.innerHTML = "";
      panelRoot.appendChild(card);

      if (!slots.length) {
        card.appendChild(ui.emptyState("database", strings.common.empty));
        return;
      }

      const grid = h("div", { class: "grid grid--2" });
      slots.forEach((slot) => {
        grid.appendChild(slot.kind === "remote" ? llmCard(slot, source) : slotCard(slot, source));
      });
      card.appendChild(grid);
    }

    /* ---------- 语言模型来源（本地 / 在线 二选一） ---------- */

    /** 当前槽位对应的语言模型来源值。 */
    function sourceOf(slot) {
      return slot.id === "llm_local" ? "local" : "remote";
    }

    /** 该槽位的语言模型是否可用（本地需含 config.json，在线需接口 + 模型名）。 */
    function sourceReady(slot) {
      if (!slot.bound) return false;
      return slot.id === "llm_local" ? slot.bound.ready !== false : Boolean(slot.bound.base_url && slot.bound.model);
    }

    /** 来源徽标：启用中 / 已就绪 / 未配置。 */
    function sourceBadge(slot, source) {
      const t = strings.settings.models.llm;
      if (source === sourceOf(slot) && sourceReady(slot)) return ui.badge(t.using, "ok");
      if (sourceReady(slot)) return ui.badge(slot.id === "llm_local" ? t.boundLocal : t.configured, "info");
      return ui.badge(slot.id === "llm_local" ? strings.settings.models.unbound : t.unconfigured, "warn");
    }

    /** 来源单选（两张语言模型卡共用同一 radio 组）：选中即切换启用来源。 */
    function sourceRadio(slot, source) {
      const t = strings.settings.models.llm;
      const value = sourceOf(slot);
      const ready = sourceReady(slot);
      const input = h("input", {
        type: "radio", name: "llm-source", value, checked: source === value, disabled: !ready,
        title: ready ? t.useHint : t.useNotReady,
      });
      input.addEventListener("change", () => switchSource(value));
      const active = source === value && ready;
      return h("label", { class: `llm-source${active ? " is-active" : ""}${ready ? "" : " is-disabled"}` }, [
        input,
        h("span", { text: active ? t.using : t.use }),
      ]);
    }

    async function switchSource(value) {
      const t = strings.settings.models.llm;
      const res = await api.post("/api/llm/source", { source: value });
      if (res.ok) {
        if (res.data && res.data.config) store.applyConfig(res.data.config);
        await store.refresh();
        ui.toast(t.switched, "ok");
      } else {
        ui.toast(res.error || strings.error.unknown, "danger");
      }
      renderModels();
    }

    /* ---------- 语言模型槽位（在线 API） ---------- */

    /** 表单字段：标签 + 控件（并排控件传数组）。 */
    function formField(label, control) {
      return h("div", { class: "field" }, [
        h("div", { class: "field__label", text: label }),
        ...[].concat(control),
      ]);
    }

    /** 语言模型槽位卡片：默认收起（与其它槽位等高），点击「配置 / 更换」展开表单。 */
    function llmCard(slot, source) {
      const t = strings.settings.models.llm;
      const bound = slot.bound;
      const active = source === sourceOf(slot) && sourceReady(slot);
      const card = h("div", { class: `card card--pad-sm llm-card${active ? " is-active" : ""}` });

      // 头部：与本地模型槽位一致；点击标题区域也可展开 / 收起
      const head = h("div", { class: "llm-card__head" }, [
        h("div", { class: "job-card__icon" }, icons.svg(SLOT_ICON[slot.id] || "database", 18)),
        h("div", { class: "llm-card__heading" }, [
          h("div", { class: "card__title", text: slot.name }),
          slot.description ? h("div", { class: "card__desc", text: slot.description }) : null,
        ]),
        h("span", { class: "llm-card__chevron" }, icons.svg("chevron", 16)),
        h("div", { class: "llm-card__source" }, [sourceRadio(slot, source), sourceBadge(slot, source)]),
      ]);
      head.addEventListener("click", (ev) => {
        if (ev.target.closest("button, .llm-source")) return;
        toggle();
      });

      // 已配置时在头部下方显示「模型 · 接口地址」，与其它卡片显示路径的位置一致
      const summary = bound
        ? h("div", { class: "mono llm-card__summary", title: bound.base_url, text: `${bound.model} · ${bound.base_url}` })
        : null;

      // 表单（默认收起）
      const baseUrl = h("input", {
        class: "input", type: "url", value: bound ? bound.base_url : "",
        placeholder: t.baseUrlPh, autocomplete: "off", spellcheck: "false",
      });
      const model = h("input", {
        class: "input", type: "text", value: bound ? bound.model : "",
        placeholder: t.modelPh, autocomplete: "off", spellcheck: "false",
      });
      const apiKey = h("input", {
        class: "input", type: "password", value: "", autocomplete: "new-password",
        placeholder: bound && bound.has_key ? t.apiKeyKeep : t.apiKeyPh,
      });

      const formFields = h("div", { class: "llm-card__fields" });
      if (Array.isArray(slot.providers) && slot.providers.length) {
        const chips = h("div", { class: "chips" });
        slot.providers.forEach((provider) => {
          chips.appendChild(
            h("button", {
              class: "badge", type: "button", title: provider.base_url,
              onclick: () => {
                baseUrl.value = provider.base_url;
                if (provider.model) model.value = provider.model;
                apiKey.focus();
              },
            }, provider.name)
          );
        });
        formFields.appendChild(formField(t.provider, chips));
      }
      formFields.appendChild(formField(t.baseUrl, baseUrl));

      // 模型名：输入框内嵌「获取」按钮，拉取接口的可用模型列表供点选
      const modelList = h("div", { class: "llm-card__models", style: { display: "none" } });
      const fetchBtn = h("button", {
        class: "btn btn--ghost btn--sm input-affix__btn", type: "button",
        title: t.modelsTitle, onclick: (ev) => fetchModels(ev.currentTarget),
      }, t.fetchModels);
      formFields.appendChild(formField(t.model, h("div", { class: "input-affix" }, [model, fetchBtn])));
      formFields.appendChild(modelList);
      formFields.appendChild(formField(t.apiKey, apiKey));
      formFields.appendChild(h("div", { class: "card__desc", text: t.hint }));

      const status = h("div", { class: "job-card__meta", style: { minHeight: "18px" } });
      const form = h("div", { class: "llm-card__form" }, h("div", { class: "llm-card__form-inner" }, [formFields, status]));
      card.appendChild(head);
      if (summary) card.appendChild(summary);
      card.appendChild(form);

      const actions = h("div", { class: "llm-card__actions" });
      card.appendChild(actions);

      function toggle(force) {
        const next = typeof force === "boolean" ? force : !card.classList.contains("is-expanded");
        card.classList.toggle("is-expanded", next);
        renderActions();
        if (next) baseUrl.focus();
      }

      /** 拉取可用模型列表并渲染为可点选的胶囊；选中项高亮并回填模型名。 */
      async function fetchModels(btn) {
        btn.disabled = true;
        btn.textContent = t.fetching;
        const res = await api.post("/api/llm/models", {
          base_url: baseUrl.value.trim(),
          api_key: apiKey.value.trim(),
        });
        btn.disabled = false;
        btn.textContent = t.fetchModels;
        if (!res.ok) {
          ui.toast(res.error || strings.error.unknown, "danger");
          return;
        }
        const ids = (res.data && res.data.models) || [];
        modelList.innerHTML = "";
        modelList.appendChild(h("div", { class: "field__label", text: `${t.modelsTitle} · ${ids.length}` }));
        const chips = h("div", { class: "chips llm-card__model-chips" });
        ids.forEach((id) => {
          const chip = h("button", {
            class: `badge${id === model.value.trim() ? " is-active" : ""}`, type: "button",
            onclick: (ev) => {
              model.value = id;
              chips.querySelectorAll(".badge").forEach((b) => b.classList.remove("is-active"));
              ev.currentTarget.classList.add("is-active");
            },
          }, id);
          chips.appendChild(chip);
        });
        modelList.appendChild(chips);
        modelList.style.display = "";
      }

      const save = async () => {
        if (!baseUrl.value.trim() || !model.value.trim()) {
          ui.toast(t.needFields, "danger");
          return;
        }
        const res = await api.post("/api/models/bind", {
          slot: slot.id,
          base_url: baseUrl.value.trim(),
          model: model.value.trim(),
          api_key: apiKey.value.trim(),
        });
        if (res.ok) {
          if (res.data && res.data.config) store.applyConfig(res.data);
          await store.refresh();
          ui.toast(t.saved, "ok");
          renderModels();
        } else {
          ui.toast(res.error || strings.error.unknown, "danger");
        }
      };

      const test = async (btn) => {
        btn.disabled = true;
        status.textContent = t.testing;
        status.style.color = "";
        const res = await api.post("/api/llm/test", {
          base_url: baseUrl.value.trim(),
          model: model.value.trim(),
          api_key: apiKey.value.trim(),
        });
        btn.disabled = false;
        if (res.ok) {
          status.textContent = `${t.testOk} · ${res.data.model} · ${res.data.latency_ms} ms · 回复「${res.data.reply}」`;
          status.style.color = "var(--ok)";
        } else {
          status.textContent = res.error || strings.error.unknown;
          status.style.color = "var(--danger)";
        }
      };

      const remove = async () => {
        const res = await api.post("/api/models/bind", { slot: slot.id, path: "" });
        if (res.ok) {
          if (res.data && res.data.config) store.applyConfig(res.data);
          await store.refresh();
          ui.toast(t.removed, "ok");
          renderModels();
        } else {
          ui.toast(res.error || strings.error.unknown, "danger");
        }
      };

      /** 按展开状态渲染操作按钮。 */
      function renderActions() {
        const expanded = card.classList.contains("is-expanded");
        actions.innerHTML = "";
        const button = (label, variant, onclick, icon) =>
          h("button", { class: `btn btn--${variant} btn--sm`, type: "button", onclick }, [
            icon ? icons.svg(icon, 14) : null,
            label,
          ]);

        if (expanded) {
          actions.appendChild(button(t.save, "primary", save, "check"));
          actions.appendChild(button(t.test, "ghost", (ev) => test(ev.currentTarget)));
          actions.appendChild(button(t.collapse, "ghost", () => toggle(false)));
          if (bound) actions.appendChild(button(strings.settings.models.remove, "danger", remove));
        } else {
          actions.appendChild(button(bound ? strings.settings.models.replace : t.configure, bound ? "ghost" : "primary", () => toggle(true), "sparkles"));
          if (bound) actions.appendChild(button(strings.settings.models.remove, "danger", remove));
        }
      }

      renderActions();
      return card;
    }

    function slotCard(slot, source) {
      const bound = slot.bound;
      const isLlm = slot.id === "llm_local";
      const active = isLlm && source === "local" && sourceReady(slot);
      const card = h("div", { class: `card card--pad-sm llm-card${active ? " is-active" : ""}` });
      const t = strings.settings.models.llm;

      card.appendChild(
        h("div", { style: { display: "flex", gap: "12px", alignItems: "flex-start" } }, [
          h("div", { class: "job-card__icon" }, icons.svg(SLOT_ICON[slot.id] || "database", 18)),
          h("div", { style: { flex: 1, minWidth: 0 } }, [
            h("div", { class: "card__title", text: slot.name }),
            slot.description ? h("div", { class: "card__desc", text: slot.description }) : null,
          ]),
          isLlm
            ? h("div", { class: "llm-card__source" }, [sourceRadio(slot, source), sourceBadge(slot, source)])
            : bound ? ui.badge(strings.settings.models.bound, "ok") : ui.badge(strings.settings.models.unbound, "warn"),
        ])
      );

      if (bound) {
        card.appendChild(
          h("div", { class: "mono", style: { marginTop: "10px", color: "var(--text-2)" }, text: bound.path || bound.name }),
        );
        if (slot.id === "image" && Array.isArray(bound.diffusion_models)) {
          card.appendChild(unetRow(bound));
        }
      }

      const status = h("div", { class: "job-card__meta", style: { minHeight: isLlm && bound ? "18px" : "0" } });
      const actions = h("div", { style: { display: "flex", flexWrap: "wrap", gap: "8px", marginTop: "14px" } });

      const mainAction = h("button", { class: `btn ${bound ? "btn--ghost" : "btn--primary"} btn--sm` }, [
        icons.svg("folderOpen", 14),
        bound ? strings.settings.models.replace : strings.common.add,
      ]);
      mainAction.onclick = () => pickModelRoot(slot);
      actions.appendChild(mainAction);

      if (bound) {
        if (isLlm) {
          const test = h("button", { class: "btn btn--ghost btn--sm" }, t.test);
          test.onclick = async () => {
            test.disabled = true;
            status.textContent = t.loadingLocal;
            status.style.color = "";
            const res = await api.post("/api/llm/test", { engine: "local" });
            test.disabled = false;
            if (res.ok) {
              status.textContent = `${t.testOk} · ${res.data.model} · ${res.data.latency_ms} ms · 回复「${res.data.reply}」`;
              status.style.color = "var(--ok)";
            } else {
              status.textContent = res.error || strings.error.unknown;
              status.style.color = "var(--danger)";
            }
          };
          actions.appendChild(test);
        }
        const remove = h("button", { class: "btn btn--danger btn--sm" }, strings.settings.models.remove);
        remove.onclick = async () => {
          const res = await api.post("/api/models/bind", { slot: slot.id, path: "" });
          if (res.ok) {
            if (res.data && res.data.config) store.applyConfig(res.data.config);
            ui.toast(strings.settings.models.removed, "ok");
            await store.refresh();
            renderModels();
          } else {
            ui.toast(res.error || strings.error.unknown, "danger");
          }
        };
        actions.appendChild(remove);
      }

      card.appendChild(actions);
      if (isLlm && bound) card.appendChild(status);
      return card;
    }

    /** 图片槽位：扩散模型下拉（模型目录 diffusion_models 下的 .safetensors），切换即保存。 */
    function unetRow(bound) {
      const t = strings.settings.models.image;
      const sel = h("select", { class: "select", "aria-label": t.unet });
      if (!bound.diffusion_models.length) {
        sel.appendChild(h("option", { value: "", text: t.unetEmpty }));
        sel.disabled = true;
      } else {
        bound.diffusion_models.forEach((m) => {
          const label = m.name + (m.is_default ? t.unetDefaultTag : "") + (m.size ? ` · ${(m.size / 1024 ** 3).toFixed(1)} GB` : "");
          sel.appendChild(h("option", { value: m.name, text: label }));
        });
        sel.value = bound.diffusion_model || bound.diffusion_models[0].name;
      }
      const status = h("div", { class: "job-card__meta" });
      sel.onchange = async () => {
        sel.disabled = true;
        const res = await api.post("/api/image/model", { name: sel.value });
        sel.disabled = false;
        if (res.ok) {
          if (res.data && res.data.config) store.applyConfig(res.data.config);
          status.textContent = `${t.unetSaved}：${res.data.current}`;
          status.style.color = "var(--ok)";
        } else {
          status.textContent = res.error || strings.error.unknown;
          status.style.color = "var(--danger)";
          sel.value = bound.diffusion_model || "";
        }
      };
      return h("div", { style: { marginTop: "14px" } }, [
        formField(t.unet, sel),
        h("div", { class: "job-card__meta", text: t.unetHint }),
        status,
      ]);
    }

    function pickModelRoot(slot) {
      ui.dirBrowser({
        kind: "model",
        onPick: async (root) => {
          const scanRes = await api.post("/api/models/scan", { root });
          if (!scanRes.ok) {
            ui.toast(scanRes.error || strings.error.unknown, "danger");
            return;
          }
          const candidates = (scanRes.data && scanRes.data.candidates) || [];
          const body = h("div", {});
          if (!candidates.length) {
            body.appendChild(ui.emptyState("database", strings.common.empty, strings.settings.models.scanRootHint));
          } else {
            const list = h("div", { class: "browser__list" });
            candidates.forEach((candidate) => {
              const item = h(
                "button",
                { class: "browser__item", onclick: () => bindModel(slot, candidate.path) },
                [
                  icons.svg(SLOT_ICON[slot.id] || "database", 16),
                  h("div", { style: { flex: 1, minWidth: 0 } }, [
                    h("div", { class: "ellipsis", text: candidate.name || candidate.path }),
                    h("div", { class: "browser__meta", text: candidate.evidence || candidate.kind || "" }),
                  ]),
                ]
              );
              list.appendChild(item);
            });
            body.appendChild(list);
          }
          ui.modal({ title: strings.settings.models.candidates, body, actions: [{ label: strings.common.cancel }] });
        },
      });
    }

    async function bindModel(slot, path) {
      const res = await api.post("/api/models/bind", { slot: slot.id, path });
      if (res.ok) {
        if (res.data && res.data.config) store.applyConfig(res.data);
        await store.refresh();
        ui.toast(strings.settings.models.boundOk, "ok");
        renderModels();
      } else {
        ui.toast(res.error || strings.error.unknown, "danger");
      }
    }

    /* ------------------------------ 引擎 ------------------------------ */

    async function renderEngine() {
      panelRoot.innerHTML = "";
      panelRoot.appendChild(ui.emptyState("cpu", strings.common.loading));

      const res = await api.get("/api/engine/status");
      const card = h("div", { class: "card" });
      panelRoot.innerHTML = "";
      panelRoot.appendChild(card);

      const engine = res.ok ? res.data : null;
      const comfy = engine && engine.comfyui;
      const gpu = engine && engine.gpu;

      const row = (label, value, variant) =>
        h("div", { class: "path-row" }, [
          h("div", { class: "path-row__label", text: label }),
          h("div", { class: "path-row__value" }, [value]),
          h("div", {}),
        ]);

      card.appendChild(
        h("div", {}, [
          h("div", { class: "card__title", text: strings.settings.engine.title }),
          h("div", { class: "card__desc", text: strings.settings.engine.desc }),
        ])
      );

      card.appendChild(
        row(
          strings.settings.engine.reachable,
          comfy
            ? (comfy.reachable ? ui.badge(strings.settings.engine.reachable, "ok") : ui.badge(strings.settings.engine.unreachable, "danger"))
            : ui.badge(strings.settings.engine.unknown, "warn")
        )
      );
      card.appendChild(
        row(strings.settings.engine.version, comfy && comfy.version ? comfy.version : strings.settings.engine.unknown)
      );

      if (gpu) {
        card.appendChild(row(strings.settings.engine.gpuName, gpu.name || strings.settings.engine.unknown));
        const mem = gpu.used_mib != null && gpu.total_mib != null
          ? `${gpu.used_mib} / ${gpu.total_mib} MiB`
          : strings.settings.engine.unknown;
        card.appendChild(row(strings.settings.engine.gpuMem, mem));
      }

      const cfg = store.state.config.comfyui || {};
      card.appendChild(
        row(
          strings.settings.engine.configFile,
          h("span", { class: "mono", text: cfg.host ? `${cfg.host}:${cfg.port || ""}` : strings.settings.engine.unknown })
        )
      );
      card.appendChild(
        h("div", { class: "card__desc", style: { marginTop: "12px" } }, strings.settings.engine.envVarDesc)
      );
    }

    /* ------------------------------ 关于 ------------------------------ */

    function renderAbout() {
      panelRoot.innerHTML = "";
      const card = h("div", { class: "card" });
      card.appendChild(
        h("div", {}, [
          h("div", { class: "card__title", text: `Panharmon · ${strings.app.brandSub}` }),
          h("div", { class: "card__desc", style: { marginTop: "8px" }, text: strings.settings.about.nameOrigin }),
        ])
      );
      card.appendChild(
        h("div", { style: { marginTop: "20px", display: "flex", flexDirection: "column", gap: "6px" } }, [
          h("div", { class: "card__title", text: strings.settings.about.sloganEn }),
          h("div", { class: "card__desc", text: strings.settings.about.sloganZh }),
          h("div", { class: "card__desc", style: { marginTop: "8px" }, text: strings.settings.about.localNote }),
        ])
      );
      panelRoot.appendChild(card);
    }

    /* ------------------------------ 标签切换 ------------------------------ */

    const TABS = [
      { id: "paths", label: strings.settings.tabs.paths, render: renderPaths },
      { id: "models", label: strings.settings.tabs.models, render: renderModels },
      { id: "engine", label: strings.settings.tabs.engine, render: renderEngine },
      { id: "about", label: strings.settings.tabs.about, render: renderAbout },
    ];

    function renderTabs() {
      tabsRoot.innerHTML = "";
      TABS.forEach((tab) => {
        const btn = h(
          "button",
          { class: `tabs__item${tab.id === activeTab ? " is-active" : ""}`, onclick: () => { activeTab = tab.id; renderTabs(); tab.render(); } },
          tab.label
        );
        tabsRoot.appendChild(btn);
      });
    }

    function renderActive() {
      const tab = TABS.find((t) => t.id === activeTab) || TABS[0];
      tab.render();
    }

    renderTabs();
    renderActive();

    unsubscribe = store.on("change", () => {
      if (activeTab === "paths") renderPaths();
    });

    return {
      destroy() {
        if (unsubscribe) unsubscribe();
      },
    };
  },
};
