/**
 * 剪辑页专属文案（不改动共享 strings.js）。
 * 模块接口：默认导出中文文案对象。
 */

export default {
  common: {
    cancel: "取消",
  },

  title: "剪辑",
  desc: "素材箱、预览、属性与多轨时间线，组装后提交 AI 剪辑任务。",

  tabs: {
    footage: "素材",
    generated: "AI 生成素材",
  },

  bin: {
    searchPh: "搜索素材…",
    refresh: "刷新",
    supplement: "生成补充片段",
    emptyFootage: "素材目录还没有素材，先在设置中配置素材目录并放入视频。",
    emptyGenerated: "还没有 AI 生成产物，去创作页提交一个任务。",
    running: "生成中",
    videoCount: "个视频",
    back: "返回上一级",
    dropHint: "拖片段到下方时间线",
    draftBanner: "有 {n} 个新素材来自创作页",
    draftImport: "导入素材箱",
    imported: "已导入 {n} 个素材",
  },

  guide: {
    missing: "尚未配置「素材目录 / 产物目录」，剪辑功能不可用。",
    goPaths: "去设置",
    noModel: "对应生成模型尚未绑定，暂无法提交补充片段。",
    goModels: "去绑定模型",
  },

  preview: {
    noSelect: "从素材箱选择一个片段预览，或在时间线中点选片段。",
    current: "当前",
    duration: "总时长",
    play: "播放",
    pause: "暂停",
  },

  inspector: {
    title: "片段属性",
    empty: "未选中片段",
    inPoint: "入点（秒）",
    outPoint: "出点（秒）",
    speed: "倍速",
    volume: "音量",
    subtitle: "字幕样式",
    fontSize: "字号",
    color: "颜色",
    position: "位置",
    posTop: "顶部",
    posMid: "居中",
    posBottom: "底部",
    stroke: "描边颜色",
    remove: "删除片段",
  },

  timeline: {
    V2: "V2",
    V1: "V1",
    A1: "A1",
    A2: "A2",
    T1: "T1",
    zoom: "缩放",
    split: "切割",
    remove: "删除选中",
    snap: "磁吸",
    empty: "时间线为空，从素材箱拖入片段开始组装。",
    time: "时间",
  },

  toolbar: {
    subtitle: "智能字幕",
    tts: "AI 配音",
    music: "配乐",
    cover: "封面",
    introOutro: "片头片尾",
    export: "导出",
    soon: "即将接入",
  },

  tts: {
    title: "AI 配音",
    text: "朗读文本",
    textPh: "输入要配音的文字…",
    engine: "合成引擎",
    voice: "音色",
    voicePh: "缺省晓晓",
    speed: "语速倍率",
    submit: "生成并插入 A2",
    inserted: "配音已插入 A2 轨道",
  },

  music: {
    title: "选择配乐",
    empty: "还没有可用的 AI 音乐产物。",
    insert: "插入 A1",
    inserted: "配乐已插入 A1 轨道",
  },

  supplement: {
    title: "生成补充片段",
    kind: "类型",
    video: "视频",
    music: "音乐",
    tts: "语音",
    prompt: "提示词 / 描述",
    promptPh: "描述画面、音乐风格或朗读内容…",
    duration: "时长（秒）",
    ratio: "画幅",
    submit: "提交任务",
  },

  export: {
    title: "导出剪辑",
    platform: "平台预设",
    prompt: "剪辑要求（大白话）",
    promptPh: "例如：保留高光镜头，节奏明快，配旁白…",
    target: "目标时长（秒）",
    folder: "素材夹",
    submit: "提交剪辑任务",
    submitting: "提交中…",
    noClip: "时间线还没有视频片段，无法导出。",
    noFolder: "请选择要参与剪辑的素材夹。",
    submitted: "剪辑任务已提交，可在任务页查看进度",
    mappingNote: "AI 自动剪辑：按素材夹整体生成；片段级的入出点、倍速、音量与多轨编排暂不随该任务下发。",
    timelineExport: "精编导出（按时间线）",
    timelineSubmitted: "精编导出任务已提交，可在任务页查看进度",
    timelineNote: "精编导出按当前时间线的片段、入出点、倍速与音量直接合成；未加转场 / 调色的片段走快档拼接。",
  },

  platform: {
    douyin: "抖音 · 9:16",
    bilibili: "B 站 · 16:9",
    xhs34: "小红书 · 3:4",
    xhs11: "小红书 · 1:1",
    channels: "视频号 · 9:16",
  },

  toast: {
    soon: "该能力即将接入，敬请期待",
    split: "已在播放头处切割",
    removed: "已删除选中片段",
    dropFirst: "请先从素材箱选择素材",
    importFail: "导入失败",
    submitted: "任务已提交，可在素材箱查看进度",
  },
};
