// 统一 API 请求与公共 UI 辅助工具

export const PLATFORM_NAMES = {
  xiaomi: "小米",
  oppo: "OPPO",
  vivo: "vivo",
  rongyao: "荣耀",
  huawei: "华为",
  xxl_baidu: "百度信息流",
  xxl_oppo: "OPPO信息流",
  xxl_vivo1: "vivo信息流1",
  xxl_vivo2: "vivo信息流2",
  xxl_vivo3: "vivo信息流3",
  xxl_vivo4: "vivo信息流4",
  yingyongbao: "应用宝",
  chuanyin: "传音",
  harmony: "鸿蒙",
};

export const LISTING_STATUS_PRESETS = [
  "已上架",
  "已上架（权限问题）",
  "已上架（需整改）",
  "审核中",
  "需整改",
  "驳回",
  "驳回（权限问题）",
  "驳回（优化icon）",
  "重名",
  "被下架",
  "主动下架",
  "被下架冻结",
  "被拉黑下架（L3）",
  "被拉黑下架（L4）",
  "待验证",
  "审核不通过",
  "已解冻",
  "先不提",
];

export const ACCOUNT_STATUS_OPTIONS = [
  "正常",
  "账号风控受限",
  "无法登录",
  "已停用",
  "永久冻结",
  "已冻结",
  "未认证",
  "待验证",
  "异常",
  "待完善",
  "待核实",
];

export const PUBLIC_VIEW_PERMS = [
  "dashboard",
  "entities",
  "apps_view",
  "rectifications",
];

export const ALL_SPEND_CHANNELS = ["oppo", "vivo", "huawei", "rongyao", "xiaomi"];

export const state = {
  authenticated: false,
  userId: null,
  isAdmin: false,
  isSuperAdmin: false,
  username: "",
  displayName: "",
  role: "guest",
  roleLabel: "只读访客",
  permissions: [],
  spendChannels: [],
  spendChannelOptions: [],
  catalog: [],
  roles: [],
  guestPreview: false,
  activeTab: "dashboard",
  pendingSyncCount: 0,
  routeParams: {},
  onTabChange: null,
  showLoginScreen: null,
  invalidateSpendCache: null,
};

export function hasPerm(perm) {
  if (!perm) return true;
  if (state.authenticated) {
    if (state.isSuperAdmin || state.role === "super_admin") return true;
    return Array.isArray(state.permissions) && state.permissions.includes(perm);
  }
  return PUBLIC_VIEW_PERMS.includes(perm);
}

export function getAllowedSpendChannels() {
  if (!state.authenticated || !hasPerm("spend")) return [];
  if (state.isSuperAdmin || state.role === "super_admin") return [...ALL_SPEND_CHANNELS];
  return Array.isArray(state.spendChannels) ? [...state.spendChannels] : [];
}

export function hasSpendChannel(ch) {
  const key = String(ch || "").trim().toLowerCase();
  if (!key) return false;
  return getAllowedSpendChannels().includes(key);
}

export function esc(val) {
  if (val === null || val === undefined) return "";
  return String(val)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function statusBadgeClass(groupOrStatus) {
  const s = String(groupOrStatus || "");
  if (["已上架", "正常", "已解冻", "成功", "applied", "auto_applied"].includes(s)) return "st-green";
  if (["审核中", "投放中", "pending"].includes(s)) return "st-blue";
  if (["需整改", "待完善", "部分异常", "待核实", "待验证"].includes(s)) return "st-amber";
  if (["驳回", "审核不通过", "异常", "已停用", "账号风控受限", "无法登录", "已注销", "失败"].includes(s)) return "st-red";
  if (s.includes("冻结") || s.includes("拉黑") || s.includes("封禁")) return "st-purple";
  if (s.includes("无法登录") || s.includes("停用")) return "st-red";
  return "st-gray";
}

export function toast(msg, type = "info") {
  const container = document.getElementById("toastContainer");
  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.textContent = msg;
  container.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

export async function api(path, opts = {}) {
  const cleanPath = path.startsWith("./") ? path : `./${path.replace(/^\/+/, "")}`;
  const headers = { ...(opts.headers || {}) };
  let body = opts.body;
  if (body && !(body instanceof FormData) && typeof body === "object") {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const resp = await fetch(cleanPath, {
    ...opts,
    headers,
    body,
    credentials: "same-origin",
  });
  if (!resp.ok) {
    let detail = `请求失败 (${resp.status})`;
    try {
      const data = await resp.json();
      const rawDetail = data.detail !== undefined ? data.detail : data.message;
      if (Array.isArray(rawDetail)) {
        detail = rawDetail
          .map((x) =>
            typeof x === "string"
              ? x
              : [Array.isArray(x.loc) ? x.loc.join(".") : "", x.msg].filter(Boolean).join(": ")
          )
          .filter(Boolean)
          .join("；") || detail;
      } else if (rawDetail && typeof rawDetail === "object") {
        detail = JSON.stringify(rawDetail);
      } else if (rawDetail) {
        detail = String(rawDetail);
      }
    } catch (_) {}
    throw new Error(detail);
  }
  const ctype = resp.headers.get("content-type") || "";
  if (ctype.includes("application/json")) {
    return await resp.json();
  }
  return resp;
}

export async function downloadFile(path, fallbackFilename = "export.bin", triggerBtn = null) {
  const cleanPath = path.startsWith("./") ? path : `./${path.replace(/^\/+/, "")}`;
  const labelEl = triggerBtn ? triggerBtn.querySelector("span") : null;
  const origText = labelEl ? labelEl.textContent : "";
  if (triggerBtn) {
    triggerBtn.disabled = true;
    if (labelEl) labelEl.textContent = "导出中...";
  }
  try {
    const resp = await fetch(cleanPath, { credentials: "same-origin" });
    if (!resp.ok) {
      let detail = `导出失败 (${resp.status})`;
      try {
        const data = await resp.json();
        const rawDetail = data.detail !== undefined ? data.detail : data.message;
        if (Array.isArray(rawDetail)) {
          detail = rawDetail
            .map((x) =>
              typeof x === "string"
                ? x
                : [Array.isArray(x.loc) ? x.loc.join(".") : "", x.msg].filter(Boolean).join(": ")
            )
            .filter(Boolean)
            .join("；") || detail;
        } else if (rawDetail) {
          detail = typeof rawDetail === "object" ? JSON.stringify(rawDetail) : String(rawDetail);
        }
      } catch (_) {}
      throw new Error(detail);
    }

    const disp = resp.headers.get("content-disposition") || "";
    let filename = fallbackFilename;
    const utf8Match = disp.match(/filename\*\s*=\s*UTF-8''([^;\s]+)/i);
    if (utf8Match && utf8Match[1]) {
      try {
        filename = decodeURIComponent(utf8Match[1].replace(/^["']|["']$/g, ""));
      } catch (_) {}
    } else {
      const asciiMatch = disp.match(/filename\s*=\s*"([^"]+)"/i) || disp.match(/filename\s*=\s*([^;\s]+)/i);
      if (asciiMatch && asciiMatch[1]) {
        filename = asciiMatch[1].trim();
      }
    }

    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    try {
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      a.remove();
    } finally {
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    toast(`已导出：${filename}`, "ok");
  } catch (err) {
    toast(err?.message || "导出失败", "err");
  } finally {
    if (triggerBtn) {
      triggerBtn.disabled = false;
      if (labelEl) labelEl.textContent = origText;
    }
  }
}

export function openDrawer(title, sub, htmlContent) {
  document.getElementById("drawerTitle").textContent = title;
  document.getElementById("drawerSub").textContent = sub || "";
  const body = document.getElementById("drawerBody");
  body.innerHTML = htmlContent;
  document.getElementById("drawerBackdrop").classList.remove("hidden");
  document.getElementById("detailDrawer").classList.remove("hidden");
  return body;
}

export function closeDrawer() {
  document.getElementById("drawerBackdrop").classList.add("hidden");
  document.getElementById("detailDrawer").classList.add("hidden");
}

export function openModal(title, htmlContent) {
  document.getElementById("modalCard")?.classList.remove("is-wide");
  document.getElementById("modalTitle").textContent = title;
  const body = document.getElementById("modalBody");
  body.innerHTML = htmlContent;
  document.getElementById("modalBackdrop").classList.remove("hidden");
  return body;
}

export function closeModal() {
  document.getElementById("modalBackdrop").classList.add("hidden");
}

export function navigateTo(tab, params = {}) {
  state.routeParams = params;
  if (typeof state.onTabChange === "function") {
    state.onTabChange(tab, params);
  }
}
