/**
 * 全局状态：配置 / 解析路径 / 校验 / 引擎状态。
 * 启动时拉取；设置保存后调用 refresh() 并广播 change。
 * 轻量事件总线：store.on('change', cb)。
 */

import api from "./api.js";

// 认为“工作室可开工”所需的核心路径：三类模型目录 + 素材 / 产物目录
const CORE_KEYS = ["h3_model_dir", "image_model_dir", "music_model_dir", "footage_root", "output_root"];

const state = {
  config: { paths: {}, comfyui: {}, gpu: {} },
  resolved: {},
  validation: [],
  engine: { comfyui: { reachable: false, version: null }, gpu: null },
  loaded: false,
};

const listeners = { change: [] };

function emit(event) {
  (listeners[event] || []).forEach((cb) => {
    try {
      cb(state);
    } catch (err) {
      console.error("[store] listener error", err);
    }
  });
}

function applyConfig(payload) {
  if (!payload) return;
  if (payload.config) state.config = payload.config;
  if (payload.resolved) state.resolved = payload.resolved;
  if (payload.validation) state.validation = payload.validation;
}

async function refresh() {
  const [cfgRes, engineRes] = await Promise.all([
    api.get("/api/config"),
    api.get("/api/engine/status"),
  ]);
  if (cfgRes.ok) applyConfig(cfgRes.data);
  if (engineRes.ok && engineRes.data) {
    state.engine = engineRes.data;
  }
  state.loaded = true;
  emit("change");
  return { config: cfgRes, engine: engineRes };
}

function validateEntry(key) {
  return state.validation.find((v) => v.key === key) || null;
}

function isConfigured(key) {
  const entry = validateEntry(key);
  return Boolean(entry && entry.configured && entry.path);
}

/** 尚未配置的核心路径键列表。 */
function missingCore() {
  return CORE_KEYS.filter((key) => !isConfigured(key));
}

function configReady() {
  return missingCore().length === 0;
}

function engineOnline() {
  return Boolean(state.engine.comfyui && state.engine.comfyui.reachable);
}

export const store = {
  state,
  on(event, cb) {
    (listeners[event] ||= []).push(cb);
    return () => {
      const idx = listeners[event].indexOf(cb);
      if (idx >= 0) listeners[event].splice(idx, 1);
    };
  },
  refresh,
  applyConfig,
  validateEntry,
  isConfigured,
  missingCore,
  configReady,
  engineOnline,
};

export default store;
