import { api, closeDrawer, closeModal, esc, hasPerm, openModal, state, toast } from "./api.js";
import { icon } from "./icons.js?v=20261203e";
import { renderDashboard } from "./views/dashboard.js?v=20261204d";
import { renderEntities } from "./views/entities.js?v=20261203e";
import { renderApps } from "./views/apps.js?v=20261214g";
import { renderOpportunities } from "./views/opportunities.js?v=20261214h";
import { renderHarmonyOpportunities } from "./views/harmony_opportunities.js?v=20261214f";
import { renderRectifications } from "./views/rectifications.js?v=20261201m";
import { invalidateClientSpendCache, renderSpend } from "./views/spend.js?v=20261204d";
import { renderMail, renderOtp } from "./views/inbox.js?v=20261201q";
import { renderSyncCenter } from "./views/sync_center.js?v=20261203e";
import { renderUsers } from "./views/users.js?v=20261203a";

const GUEST_PREVIEW_KEY = "app_status_guest_preview";

const TAB_PERM_MAP = {
  dashboard: "dashboard",
  entities: "entities",
  apps: "apps_view",
  opportunities: "apps_view",
  harmony_opportunities: "apps_view",
  rectifications: "rectifications",
  mail: "inbox",
  otp: "inbox",
  spend: "spend",
  sync: "sync",
  users: "users_manage",
};

function getFirstAllowedTab() {
  for (const [tab, perm] of Object.entries(TAB_PERM_MAP)) {
    if (hasPerm(perm)) return tab;
  }
  return "dashboard";
}

function updateNavVisibility() {
  document.querySelectorAll("#mainNav .nav-btn").forEach((btn) => {
    const reqPerm = btn.dataset.perm || TAB_PERM_MAP[btn.dataset.tab] || "";
    const allowed = hasPerm(reqPerm);
    btn.classList.toggle("hidden", !allowed);
  });
}

function updateAuthUI() {
  const pill = document.getElementById("rolePill");
  const loginBtn = document.getElementById("openLoginBtn");
  const pwdBtn = document.getElementById("openPwdBtn");
  const logoutBtn = document.getElementById("logoutBtn");
  if (state.authenticated) {
    const labelText = `${state.roleLabel || "已登录"} · ${state.displayName || state.username}`;
    pill.innerHTML = `${icon("userCheck", 13)}<span>${esc(labelText)}</span>`;
    pill.className = state.isAdmin ? "role-pill role-admin" : "role-pill role-guest";
    loginBtn.classList.add("hidden");
    pwdBtn.classList.remove("hidden");
    logoutBtn.classList.remove("hidden");
  } else {
    pill.textContent = "只读访客";
    pill.className = "role-pill role-guest";
    loginBtn.classList.remove("hidden");
    pwdBtn.classList.add("hidden");
    logoutBtn.classList.add("hidden");
  }
  updateNavVisibility();
}

function showLoginScreen(errMsg = "") {
  if (typeof window.__clearInboxTimer === "function") {
    window.__clearInboxTimer();
  }
  closeDrawer();
  closeModal();
  const screen = document.getElementById("loginScreen");
  const shell = document.getElementById("appShell");
  const errBox = document.getElementById("loginErrorBox");
  const userInp = document.getElementById("loginUsernameInput");
  const pwdInp = document.getElementById("loginPasswordInput");

  shell.classList.add("hidden");
  screen.classList.remove("hidden");
  if (errMsg) {
    errBox.textContent = errMsg;
    errBox.classList.remove("hidden");
  } else {
    errBox.textContent = "";
    errBox.classList.add("hidden");
  }
  if (pwdInp) pwdInp.value = "";
  setTimeout(() => {
    if (userInp && !userInp.value.trim()) userInp.focus();
    else pwdInp?.focus();
  }, 40);
}

function hideLoginScreen() {
  document.getElementById("loginScreen")?.classList.add("hidden");
  document.getElementById("appShell")?.classList.remove("hidden");
}

state.showLoginScreen = showLoginScreen;
state.invalidateSpendCache = invalidateClientSpendCache;

async function refreshAuth() {
  try {
    const me = await api("./api/auth/me");
    state.authenticated = Boolean(me.authenticated);
    state.userId = me.user_id || null;
    state.isAdmin = Boolean(me.is_admin);
    state.isSuperAdmin = Boolean(me.is_super_admin);
    state.username = me.username || "";
    state.displayName = me.display_name || me.username || "";
    state.role = me.role || "guest";
    state.roleLabel = me.role_label || (me.authenticated ? "已登录" : "只读访客");
    state.permissions = Array.isArray(me.permissions) ? me.permissions : [];
    state.spendChannels = Array.isArray(me.spend_channels) ? me.spend_channels : [];
    state.spendChannelOptions = Array.isArray(me.spend_channel_options) ? me.spend_channel_options : [];
    state.catalog = Array.isArray(me.catalog) ? me.catalog : [];
    state.roles = Array.isArray(me.roles) ? me.roles : [];
  } catch (_) {
    state.authenticated = false;
    state.userId = null;
    state.isAdmin = false;
    state.isSuperAdmin = false;
    state.username = "";
    state.displayName = "";
    state.role = "guest";
    state.roleLabel = "只读访客";
    state.permissions = [];
    state.spendChannels = [];
    state.spendChannelOptions = [];
  }
  updateAuthUI();
}

async function switchTab(tab, params = {}) {
  let targetTab = tab === "inbox" ? (params.subtab === "otp" ? "otp" : "mail") : tab;
  if (targetTab !== "otp" && typeof window.__clearInboxTimer === "function") {
    window.__clearInboxTimer();
  }
  const reqPerm = TAB_PERM_MAP[targetTab] || "";
  if (reqPerm && !hasPerm(reqPerm)) {
    document.getElementById("globalHoverPopover")?.classList.add("hidden");
  state.activeTab = targetTab;
    document.querySelectorAll(".nav-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === targetTab);
    });
    const main = document.getElementById("mainView");
    main.innerHTML = `
      <div class="no-access-card">
        <div class="no-access-icon">${icon("lock", 22)}</div>
        <h3 style="margin:0 0 8px;">暂无该功能访问权限</h3>
        <p class="muted" style="margin:0 0 18px;">${
          state.authenticated
            ? "当前登录账号未获授此模块权限，请联系超级管理员在「用户与权限」中开通。"
            : "该模块已归入管理权限，请登录授权账号后访问。"
        }</p>
        <div style="display:flex;justify-content:center;gap:8px;">
          ${state.authenticated ? "" : `<button class="btn btn-primary" id="noAccessLoginBtn">${icon("logIn", 14)}<span>登录授权账号</span></button>`}
          <button class="btn" id="noAccessHomeBtn">返回可用看板</button>
        </div>
      </div>
    `;
    main.querySelector("#noAccessLoginBtn")?.addEventListener("click", () => showLoginScreen());
    main.querySelector("#noAccessHomeBtn")?.addEventListener("click", () => switchTab(getFirstAllowedTab()));
    return;
  }

  document.getElementById("globalHoverPopover")?.classList.add("hidden");
  state.activeTab = targetTab;
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === targetTab);
  });
  const main = document.getElementById("mainView");
  try {
    if (targetTab === "dashboard") await renderDashboard(main, params);
    else if (targetTab === "entities") await renderEntities(main, params);
    else if (targetTab === "apps") await renderApps(main, params);
    else if (targetTab === "opportunities") await renderOpportunities(main, params);
    else if (targetTab === "harmony_opportunities") await renderHarmonyOpportunities(main, params);
    else if (targetTab === "rectifications") await renderRectifications(main, params);
    else if (targetTab === "spend") await renderSpend(main, params);
    else if (targetTab === "mail") await renderMail(main, params);
    else if (targetTab === "otp") await renderOtp(main, params);
    else if (targetTab === "sync") await renderSyncCenter(main, params);
    else if (targetTab === "users") await renderUsers(main, params);
  } catch (err) {
    main.innerHTML = `<div class="card" style="color:var(--red);border-color:var(--red-border);background:var(--red-bg);">加载失败：${esc(err.message)}</div>`;
  }
}

state.onTabChange = switchTab;

function showChangePwdModal() {
  const m = openModal("修改登录密码", `
    <div class="form-row"><label for="oldPwdInp">原密码</label><input type="password" id="oldPwdInp" /></div>
    <div class="form-row"><label for="newPwdInp">新密码（至少6位）</label><input type="password" id="newPwdInp" /></div>
    <div style="display:flex;justify-content:flex-end;margin-top:14px;">
      <button class="btn btn-primary" id="savePwdBtn">确认修改</button>
    </div>
  `);
  m.querySelector("#savePwdBtn").addEventListener("click", async () => {
    try {
      await api("./api/auth/change-password", {
        method: "POST",
        body: {
          old_password: m.querySelector("#oldPwdInp").value,
          new_password: m.querySelector("#newPwdInp").value,
        },
      });
      closeModal();
      toast("登录密码已修改", "ok");
    } catch (e) { toast(e.message, "err"); }
  });
}

function initHoverPopover() {
  if (document.getElementById("globalHoverPopover")) return;
  const pop = document.createElement("div");
  pop.id = "globalHoverPopover";
  pop.className = "hover-popover hidden";
  pop.innerHTML = `
    <div class="hover-popover-head">
      <span>详情（可拖动选中）</span>
      <div style="display:flex;gap:4px;align-items:center;">
        <button type="button" class="btn btn-xs" id="hoverPopCopyBtn" style="padding:0 8px;">${icon("copy", 12)}<span>复制</span></button>
        <button type="button" class="btn btn-xs btn-ghost" id="hoverPopCloseBtn" style="padding:0 5px;" aria-label="关闭提示">${icon("x", 13)}</button>
      </div>
    </div>
    <div class="hover-popover-body" id="hoverPopBody"></div>
  `;
  document.body.appendChild(pop);

  const bodyEl = pop.querySelector("#hoverPopBody");
  let activeTrigger = null;
  let showTimer = null;
  let hideTimer = null;
  let isOverPop = false;
  let isSelecting = false;

  const hasSelectionInPopover = () => {
    const sel = window.getSelection();
    return Boolean(sel && !sel.isCollapsed && sel.anchorNode && pop.contains(sel.anchorNode));
  };

  const hideNow = () => {
    clearTimeout(showTimer);
    clearTimeout(hideTimer);
    pop.classList.add("hidden");
    activeTrigger = null;
  };

  const scheduleHide = () => {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      if (isOverPop || isSelecting || hasSelectionInPopover()) return;
      hideNow();
    }, 280);
  };

  const positionPopover = (trigger) => {
    const rect = trigger.getBoundingClientRect();
    pop.style.left = "0px";
    pop.style.top = "0px";
    pop.classList.remove("hidden");
    const pw = pop.offsetWidth || 320;
    const ph = pop.offsetHeight || 120;
    let left = rect.left;
    if (left + pw > window.innerWidth - 12) {
      left = Math.max(12, window.innerWidth - pw - 12);
    }
    let top = rect.bottom + 6;
    if (top + ph > window.innerHeight - 12 && rect.top - ph - 6 >= 12) {
      top = rect.top - ph - 6;
    }
    pop.style.left = `${Math.max(12, Math.round(left))}px`;
    pop.style.top = `${Math.max(12, Math.round(top))}px`;
  };

  pop.addEventListener("mouseenter", () => {
    isOverPop = true;
    clearTimeout(hideTimer);
  });
  pop.addEventListener("mouseleave", () => {
    isOverPop = false;
    scheduleHide();
  });
  pop.addEventListener("mousedown", () => {
    isSelecting = true;
  });
  document.addEventListener("mouseup", () => {
    if (isSelecting) isSelecting = false;
  });

  pop.querySelector("#hoverPopCloseBtn").addEventListener("click", hideNow);
  pop.querySelector("#hoverPopCopyBtn").addEventListener("click", async () => {
    const txt = bodyEl.textContent || "";
    try {
      await navigator.clipboard.writeText(txt);
      toast("已复制到剪贴板", "ok");
    } catch (_) {
      window.prompt("请复制：", txt);
    }
  });

  document.addEventListener("mouseover", (e) => {
    if (pop.contains(e.target)) return;
    const el = e.target.closest("[data-ch-popover]");
    if (!el) return;
    const tip = (el.getAttribute("data-ch-popover") || "").trim();
    if (!tip) return;
    clearTimeout(hideTimer);
    if (activeTrigger === el && !pop.classList.contains("hidden")) return;
    clearTimeout(showTimer);
    showTimer = setTimeout(() => {
      if (isSelecting || hasSelectionInPopover()) return;
      activeTrigger = el;
      bodyEl.textContent = tip;
      positionPopover(el);
    }, 150);
  });

  document.addEventListener("mouseout", (e) => {
    if (pop.contains(e.target)) return;
    const el = e.target.closest("[data-ch-popover]");
    if (!el) return;
    if (e.relatedTarget && (el.contains(e.relatedTarget) || pop.contains(e.relatedTarget))) return;
    clearTimeout(showTimer);
    scheduleHide();
  });

  document.addEventListener("mousedown", (e) => {
    if (!pop.classList.contains("hidden") && !pop.contains(e.target) && (!activeTrigger || !activeTrigger.contains(e.target))) {
      hideNow();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      hideNow();
      closeDrawer();
      closeModal();
    }
  });
}

function bindLoginScreenEvents() {
  const form = document.getElementById("loginForm");
  const userInp = document.getElementById("loginUsernameInput");
  const pwdInp = document.getElementById("loginPasswordInput");
  const pwdToggle = document.getElementById("loginPwdToggle");
  const errBox = document.getElementById("loginErrorBox");
  const submitBtn = document.getElementById("loginSubmitMainBtn");
  const guestBtn = document.getElementById("guestPreviewBtn");

  pwdToggle?.addEventListener("click", () => {
    const nextType = pwdInp.type === "password" ? "text" : "password";
    pwdInp.type = nextType;
    pwdToggle.innerHTML = icon(nextType === "text" ? "eyeOff" : "eye", 15);
  });

  form?.addEventListener("submit", async (e) => {
    e.preventDefault();
    errBox.classList.add("hidden");
    const username = (userInp?.value || "").trim();
    const password = pwdInp?.value || "";
    if (!username || !password) {
      errBox.textContent = "请输入账号和登录密码";
      errBox.classList.remove("hidden");
      return;
    }
    submitBtn.disabled = true;
    try {
      await api("./api/auth/login", { method: "POST", body: { username, password } });
      try { sessionStorage.removeItem(GUEST_PREVIEW_KEY); } catch (_) {}
      invalidateClientSpendCache();
      await refreshAuth();
      hideLoginScreen();
      toast(`欢迎回来，${state.displayName || state.username}（${state.roleLabel}）`, "ok");
      const reqPerm = TAB_PERM_MAP[state.activeTab] || "";
      const nextTab = reqPerm && hasPerm(reqPerm) ? state.activeTab : getFirstAllowedTab();
      await switchTab(nextTab);
    } catch (err) {
      errBox.textContent = err.message || "登录失败，请检查账号或密码";
      errBox.classList.remove("hidden");
    } finally {
      submitBtn.disabled = false;
    }
  });

  guestBtn?.addEventListener("click", async () => {
    try { sessionStorage.setItem(GUEST_PREVIEW_KEY, "1"); } catch (_) {}
    invalidateClientSpendCache();
    hideLoginScreen();
    await switchTab(getFirstAllowedTab());
  });
}

async function init() {
  initHoverPopover();
  bindLoginScreenEvents();
  await refreshAuth();

  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  const brandBtn = document.getElementById("brandHomeBtn");
  brandBtn.addEventListener("click", () => switchTab(getFirstAllowedTab()));
  brandBtn.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      switchTab(getFirstAllowedTab());
    }
  });
  document.getElementById("openLoginBtn").addEventListener("click", () => showLoginScreen());
  document.getElementById("openPwdBtn").addEventListener("click", showChangePwdModal);
  document.getElementById("logoutBtn").addEventListener("click", async () => {
    await api("./api/auth/logout", { method: "POST" });
    invalidateClientSpendCache();
    try { sessionStorage.removeItem(GUEST_PREVIEW_KEY); } catch (_) {}
    await refreshAuth();
    showLoginScreen();
    toast("已退出系统登录", "info");
  });

  document.getElementById("drawerCloseBtn").addEventListener("click", closeDrawer);
  document.getElementById("drawerBackdrop").addEventListener("click", closeDrawer);
  document.getElementById("modalCloseBtn").addEventListener("click", closeModal);
  document.getElementById("modalBackdrop").addEventListener("click", (e) => {
    if (e.target.id === "modalBackdrop") closeModal();
  });

  let isGuestPreview = false;
  try { isGuestPreview = sessionStorage.getItem(GUEST_PREVIEW_KEY) === "1"; } catch (_) {}

  if (state.authenticated || isGuestPreview) {
    hideLoginScreen();
    await switchTab(getFirstAllowedTab());
  } else {
    showLoginScreen();
  }
}

init();
