/**
 * 任务页：统一队列列表，进度 / 日志 / 取消 / 重试 / 结果预览。
 * 模块接口：export default { id, mount(root, ctx) }
 */

const STATUS_VARIANT = {
  queued: "info",
  running: "info",
  done: "ok",
  failed: "danger",
  cancelled: "warn",
};

const KIND_ICON = {
  video: "video",
  image: "image",
  music: "music",
  tts: "voice",
  edit: "scissors",
  export: "download",
};

function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", { hour12: false });
}

import strings from "../strings.js";

export default {
  id: "jobs",
  desc: strings.jobs.desc,

  mount(root, ctx) {
    const { h, ui, icons, strings, api } = ctx;
    let timer = null;
    let logOpen = {};

    root.appendChild(
      h("div", { class: "list-toolbar" }, [
        h("button", { class: "btn btn--ghost btn--sm", id: "jobs-refresh" }, [
          icons.svg("refresh", 14),
          strings.common.refresh,
        ]),
      ])
    );

    const listEl = h("div", { class: "grid", style: { gap: "16px" } });
    root.appendChild(listEl);

    function statusBadge(status) {
      const label = strings.jobs.status[status] || status;
      return ui.badge(label, STATUS_VARIANT[status] || "");
    }

    function renderJob(job) {
      const card = h("div", { class: "job-card" });

      const head = h("div", { class: "job-card__head" }, [
        h("div", { class: "job-card__icon" }, icons.svg(KIND_ICON[job.kind] || "file", 18)),
        h("div", {}, [
          // 标题即完整提示词：默认两行截断，点击查看全文并可复制
          h("div", { class: "job-card__title" }, ui.promptText(job.title || strings.jobs.kind[job.kind] || job.id)),
          h("div", { class: "job-card__meta", text: `${strings.jobs.kind[job.kind] || job.kind} · ${fmtTime(job.created_at)}` }),
        ]),
        h("div", { style: { marginLeft: "auto", display: "flex", gap: "10px", alignItems: "center" } }, [
          statusBadge(job.status),
          actionButtons(job),
        ]),
      ]);
      card.appendChild(head);

      const body = h("div", { class: "job-card__body" });

      if (job.status === "running" || job.status === "queued") {
        body.appendChild(ui.progress(job.progress || 0));
      }
      if (job.error) {
        body.appendChild(h("div", { class: "badge badge--danger", text: job.error }));
      }

      if (Array.isArray(job.log) && job.log.length) {
        const logBtn = h("button", { class: "btn btn--ghost btn--sm" }, [
          icons.svg("clock", 14),
          strings.jobs.log,
        ]);
        const logBox = h("div", { class: "job-card__log", style: { display: logOpen[job.id] ? "block" : "none" } },
          job.log.map((line) => h("div", { text: line }))
        );
        logBtn.onclick = () => {
          logOpen[job.id] = !logOpen[job.id];
          logBox.style.display = logOpen[job.id] ? "block" : "none";
        };
        body.appendChild(h("div", { style: { display: "flex", gap: "10px", alignItems: "center" } }, [logBtn]));
        body.appendChild(logBox);
      }

      if (job.result && Array.isArray(job.result.files) && job.result.files.length) {
        const results = h("div", { class: "job-card__results" });
        job.result.files.forEach((file) => {
          const href = api.mediaUrl(file.slot, file.path);
          const thumb = ui.thumbnail({
            slot: file.slot,
            path: file.path,
            name: file.name,
            icon: KIND_ICON[job.kind] || "file",
          });
          const link = h("a", { href, target: "_blank", rel: "noopener", title: file.name }, thumb);
          results.appendChild(link);
        });
        body.appendChild(h("div", {}, [h("div", { class: "job-card__meta", style: { marginBottom: "6px" }, text: strings.jobs.results }), results]));
      }

      card.appendChild(body);
      return card;
    }

    function actionButtons(job) {
      const wrap = h("div", { style: { display: "flex", gap: "8px" } });
      if (job.cancelable && (job.status === "queued" || job.status === "running")) {
        const cancel = h("button", { class: "btn btn--danger btn--sm" }, strings.jobs.cancel);
        cancel.onclick = async () => {
          cancel.disabled = true;
          const res = await api.post(`/api/jobs/${job.id}/cancel`);
          if (res.ok) ui.toast(strings.jobs.cancelOk, "ok");
          else ui.toast(res.error || strings.error.unknown, "danger");
          load();
        };
        wrap.appendChild(cancel);
      }
      if (job.status === "failed" || job.status === "cancelled") {
        const retry = h("button", { class: "btn btn--ghost btn--sm" }, [icons.svg("refresh", 14), strings.jobs.retry]);
        retry.onclick = async () => {
          retry.disabled = true;
          const res = await api.post(`/api/jobs/${job.id}/retry`);
          if (res.ok) ui.toast(strings.jobs.retryOk, "ok");
          else ui.toast(res.error || strings.error.unknown, "danger");
          load();
        };
        wrap.appendChild(retry);
      }
      return wrap;
    }

    async function load() {
      listEl.innerHTML = "";
      const res = await api.get("/api/jobs" + api.qs({ limit: 50 }));
      if (!res.ok) {
        listEl.appendChild(ui.emptyState("jobs", strings.error.notFound, res.error));
        return;
      }
      const items = (res.data && res.data.items) || [];
      if (!items.length) {
        listEl.appendChild(ui.emptyState("jobs", strings.jobs.empty));
        return;
      }
      items.forEach((job) => listEl.appendChild(renderJob(job)));
    }

    root.querySelector("#jobs-refresh").onclick = load;
    load();

    timer = setInterval(load, 5000);

    return {
      destroy() {
        if (timer) clearInterval(timer);
        timer = null;
      },
    };
  },
};
