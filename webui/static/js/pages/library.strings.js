/**
 * 素材库页专属文案（不改动共享 strings.js）。
 * 模块接口：默认导出中文文案对象。
 */

export default {
  title: "素材库",
  desc: "集中管理素材、产物与 AI 生成内容，支持预览、多选删除与回收站恢复。",

  toolbar: {
    sourceAll: "全部来源",
    sourceFootage: "素材目录",
    sourceOutput: "产物目录",
    sourceInput: "上传文件",
    sourceAi: "AI 生成",
    typeAll: "全部类型",
    typeVideo: "视频",
    typeImage: "图片",
    typeAudio: "音频",
    grid: "网格",
    list: "列表",
    upload: "上传",
    trash: "回收站",
    back: "返回素材库",
    refresh: "刷新",
  },

  guide: {
    noPaths: "尚未配置素材目录或产物目录，先在设置中补齐路径。",
    goPaths: "去设置",
  },

  tree: {
    all: "全部内容",
    footage: "素材目录",
    output: "产物目录",
    input: "上传文件",
    loading: "读取目录中…",
    empty: "暂无子目录",
  },

  grid: {
    empty: "没有符合条件的素材。",
    folder: "素材夹",
    count: "个",
    selected: "已选",
    batchDelete: "删除所选",
    unselect: "取消选择",
    folderNoDelete: "文件夹不能删除，请选择具体的文件",
    confirmBatchTitle: "删除所选素材？",
    confirmBatchMessage: (n) => `将把 ${n} 个文件移入回收站，之后可在回收站中恢复或彻底删除。`,
  },

  item: {
    preview: "预览",
    download: "下载",
    remove: "删除",
  },

  trash: {
    title: "回收站",
    location: "存放位置",
    hint: "删除的素材会先移到这里，不会立即从磁盘清除；「恢复」会放回原位置，「彻底删除」后不可找回。",
    empty: "回收站是空的。",
    files: "个文件",
    restoreAll: "全部恢复",
    emptyAll: "清空回收站",
    restoreBatch: "恢复整批",
    deleteBatch: "删除整批",
    restore: "恢复",
    purge: "彻底删除",
    original: "原位置",
    confirmEmptyTitle: "清空回收站？",
    confirmEmptyMessage: (n) => `将彻底删除回收站中的 ${n} 个文件，此操作不可恢复。`,
    confirmPurgeTitle: "彻底删除这个文件？",
    confirmPurgeMessage: (name) => `「${name}」将从磁盘永久删除，不可恢复。`,
    confirmBatchPurgeTitle: "彻底删除这一批？",
    confirmBatchPurgeMessage: (n) => `将永久删除这 ${n} 个文件，不可恢复。`,
  },

  toast: {
    uploaded: "上传成功",
    deleted: "已移入回收站，可在「回收站」中恢复",
    deleteFail: "删除失败",
    restored: (n) => `已恢复 ${n} 个文件到原位置`,
    restoredRenamed: (n, r) => `已恢复 ${n} 个文件，其中 ${r} 个因原位置已有同名文件而改名保留`,
    restoredWithIssues: (n, m) => `已恢复 ${n} 个文件，${m} 个未能恢复`,
    purged: (n) => `已彻底删除 ${n} 个文件`,
    trashEmpty: "回收站已清空",
    restoreFail: "恢复失败",
    purgeFail: "删除失败",
    nothingToRestore: "没有可恢复的文件",
  },
};
