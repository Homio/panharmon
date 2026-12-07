/**
 * 同源 fetch 封装。统一返回 { ok, status, data, error }，
 * 400/404/500 不抛裸异常；前端只访问同源 /api/* 与 /static/*。
 */

async function request(method, url, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }

  let res;
  try {
    res = await fetch(url, opts);
  } catch {
    return { ok: false, status: 0, data: null, error: "network" };
  }

  let data = null;
  const ct = res.headers.get("content-type") || "";
  if (ct.includes("application/json")) {
    try {
      data = await res.json();
    } catch {
      data = null;
    }
  } else {
    data = await res.text();
  }

  if (!res.ok) {
    const detail =
      (data && (data.detail || data.message)) || `HTTP ${res.status}`;
    return { ok: false, status: res.status, data, error: detail };
  }
  return { ok: true, status: res.status, data };
}

/** 把对象拼为 query string（跳过空值）。 */
function qs(params) {
  const entries = Object.entries(params || {}).filter(
    ([, v]) => v !== undefined && v !== null && v !== ""
  );
  if (!entries.length) return "";
  return "?" + entries.map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join("&");
}

/** 媒体预览地址（slot ∈ footage | output | input）。 */
function mediaUrl(slot, relPath) {
  return `/api/media/${slot}/${encodeURI(relPath)}`;
}

/** 媒体缩略图地址。 */
function thumbUrl(slot, relPath) {
  return `/api/media/thumb/${slot}/${encodeURI(relPath)}`;
}

export const api = {
  get: (url) => request("GET", url),
  post: (url, body) => request("POST", url, body ?? {}),
  put: (url, body) => request("PUT", url, body ?? {}),
  delete: (url, body) => request("DELETE", url, body),
  qs,
  mediaUrl,
  thumbUrl,
};

export default api;
