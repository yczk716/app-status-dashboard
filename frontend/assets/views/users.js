import { api, closeModal, esc, hasPerm, openModal, state, toast } from "../api.js";
import { icon } from "../icons.js?v=20261201i";

let usersRoleFilter = "";
let usersKeyword = "";
let usersMetaCache = null;

function roleBadgeClass(role) {
  if (role === "super_admin") return "st-purple";
  if (role === "admin") return "st-blue";
  if (role === "operator") return "st-green";
  return "st-gray";
}

const DEFAULT_SPEND_CHANNEL_OPTS = [
  { code: "oppo", label: "OPPO" },
  { code: "vivo", label: "vivo" },
  { code: "huawei", label: "华为" },
  { code: "rongyao", label: "荣耀" },
  { code: "xiaomi", label: "小米" },
];

function formatPermChips(perms, catalog, spendChannels = null, spendOpts = DEFAULT_SPEND_CHANNEL_OPTS, role = "") {
  const permMap = new Map((catalog || []).map((c) => [c.code, c]));
  const chLabelMap = new Map((spendOpts || DEFAULT_SPEND_CHANNEL_OPTS).map((c) => [c.code, c.label]));
  const list = Array.isArray(perms) ? perms : [];
  if (!list.length) return `<span class="muted">无可用模块权限</span>`;
  return list
    .map((code) => {
      const meta = permMap.get(code) || { label: code, group: "view" };
      let cls = "perm-chip";
      let labelText = meta.label;
      if (code === "spend") {
        cls += " perm-chip-spend";
        if (role === "super_admin") {
          labelText = `${meta.label} · 全渠道`;
        } else if (Array.isArray(spendChannels)) {
          if (!spendChannels.length) {
            labelText = `${meta.label} · 未分配渠道`;
          } else if (spendChannels.length >= (spendOpts || DEFAULT_SPEND_CHANNEL_OPTS).length) {
            labelText = `${meta.label} · 全渠道`;
          } else {
            labelText = `${meta.label} · ${spendChannels.map((c) => chLabelMap.get(c) || c).join("/")}`;
          }
        }
      } else if (meta.group === "admin") {
        cls += " perm-chip-admin";
      }
      return `<span class="${cls}" title="${esc(meta.description || meta.label)}">${esc(labelText)}</span>`;
    })
    .join("");
}

function buildSpendChannelCheckboxesHtml(selectedChannels, spendOpts = DEFAULT_SPEND_CHANNEL_OPTS) {
  const sel = new Set(Array.isArray(selectedChannels) ? selectedChannels : []);
  return (spendOpts || DEFAULT_SPEND_CHANNEL_OPTS)
    .map(
      (opt) => `
      <label class="perm-check-item" style="min-width:110px;flex:0 0 auto;padding:6px 10px;">
        <input type="checkbox" class="u-spend-ch-chk" value="${esc(opt.code)}" ${sel.has(opt.code) ? "checked" : ""} />
        <span class="perm-check-meta">
          <span class="perm-check-name">${esc(opt.label)}</span>
        </span>
      </label>
    `
    )
    .join("");
}

const SUPER_ADMIN_ONLY_PERMS = new Set(["sync", "users_manage"]);

function buildPermCheckboxesHtml(selectedPerms, catalog, roleCode = "viewer") {
  const lockedAll = roleCode === "super_admin";
  const sel = new Set(Array.isArray(selectedPerms) ? selectedPerms : []);
  const viewPerms = (catalog || []).filter((p) => p.group === "view");
  const adminPerms = (catalog || []).filter((p) => p.group === "admin");

  const renderItem = (p) => {
    const isSuperOnly = SUPER_ADMIN_ONLY_PERMS.has(p.code);
    const disabled = lockedAll || isSuperOnly;
    const checked = lockedAll || (!isSuperOnly && sel.has(p.code));
    const tagHtml = p.code === "spend"
      ? ' <span class="badge st-purple" style="margin-left:4px;font-size:10px;padding:1px 6px;">管理权限</span>'
      : isSuperOnly
        ? ' <span class="badge st-gray" style="margin-left:4px;font-size:10px;padding:1px 6px;">仅超级管理员</span>'
        : "";
    return `
      <label class="perm-check-item" style="${isSuperOnly && !lockedAll ? "opacity:0.55;cursor:not-allowed;" : ""}">
        <input type="checkbox" class="u-perm-chk" value="${esc(p.code)}" ${checked ? "checked" : ""} ${disabled ? "disabled" : ""} />
        <span class="perm-check-meta">
          <span class="perm-check-name">${esc(p.label)}${tagHtml}</span>
          <span class="perm-check-desc">${esc(p.description || "")}</span>
        </span>
      </label>
    `;
  };

  return `
    <div class="perm-matrix-grid">
      <div class="perm-group-card">
        <div class="perm-group-title"><span>基础看板查看权限</span><span class="muted">${viewPerms.length} 项</span></div>
        ${viewPerms.map(renderItem).join("")}
      </div>
      <div class="perm-group-card">
        <div class="perm-group-title"><span>业务管理与敏感权限</span><span class="muted">${adminPerms.length} 项</span></div>
        ${adminPerms.map(renderItem).join("")}
      </div>
    </div>
  `;
}

function openUserEditorModal(container, meta, existingUser = null) {
  const isEdit = Boolean(existingUser);
  const catalog = meta.permissions || [];
  const roles = meta.roles || [];
  const spendOpts = meta.spend_channels || DEFAULT_SPEND_CHANNEL_OPTS;
  const actorIsSuper = state.isSuperAdmin || state.role === "super_admin";

  const availableRoles = roles.filter((r) => actorIsSuper || r.code !== "super_admin");
  const initialRole = existingUser ? existingUser.role : "viewer";
  const roleMap = new Map(roles.map((r) => [r.code, r]));
  const initialPerms = existingUser
    ? (existingUser.permissions || [])
    : ((roleMap.get(initialRole) || {}).default_permissions || []);
  const initialSpendChannels = existingUser && Array.isArray(existingUser.spend_channels) && existingUser.spend_channels.length
    ? existingUser.spend_channels
    : (existingUser && (existingUser.permissions || []).includes("spend") ? existingUser.spend_channels || [] : spendOpts.map((c) => c.code));

  const roleOptionsHtml = availableRoles
    .map((r) => `<option value="${esc(r.code)}" ${r.code === initialRole ? "selected" : ""}>${esc(r.label)}</option>`)
    .join("");

  const title = isEdit ? `编辑用户 · ${existingUser.username}` : "新增系统用户";
  const m = openModal(title, `
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
      <div class="form-row">
        <label for="uUsernameInp">登录账号</label>
        <input type="text" id="uUsernameInp" value="${esc(existingUser?.username || "")}" placeholder="3~32位字母/数字/下划线" ${isEdit ? "disabled" : ""} />
      </div>
      <div class="form-row">
        <label for="uDisplayInp">显示姓名</label>
        <input type="text" id="uDisplayInp" value="${esc(existingUser?.display_name || "")}" placeholder="例如：投放-张三" />
      </div>
    </div>

    ${isEdit ? "" : `
    <div class="form-row">
      <label for="uPasswordInp">初始登录密码（至少6位）</label>
      <input type="password" id="uPasswordInp" placeholder="请输入初始密码" />
    </div>`}

    <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:end;">
      <div class="form-row">
        <label for="uRoleSel">账号角色模板</label>
        <select id="uRoleSel">${roleOptionsHtml}</select>
      </div>
      <div class="form-row">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;height:34px;">
          <input type="checkbox" id="uEnabledChk" ${!existingUser || existingUser.enabled ? "checked" : ""} />
          <span>启用该账号（停用后立即踢下线且禁止登录）</span>
        </label>
      </div>
    </div>

    <div class="muted" id="uRoleDescText" style="font-size:12px;margin:-4px 0 8px;">${esc((roleMap.get(initialRole) || {}).description || "")}</div>

    <div class="form-row">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
        <label style="margin:0;">模块与功能权限分配</label>
        <div style="display:flex;gap:6px;" id="uPermQuickActions">
          <button type="button" class="btn btn-xs" id="uPermTplBtn">套用角色默认</button>
          <button type="button" class="btn btn-xs" id="uPermViewOnlyBtn">仅基础查看</button>
          <button type="button" class="btn btn-xs" id="uPermAllBtn">全选权限</button>
        </div>
      </div>
      <div id="uPermMatrixBox">${buildPermCheckboxesHtml(initialPerms, catalog, initialRole)}</div>
    </div>

    <div class="form-row" id="uSpendChannelsWrap" style="margin-top:8px;">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
        <label style="margin:0;">消耗报表可见渠道范围</label>
        <button type="button" class="btn btn-xs" id="uSpendChAllBtn">全选渠道</button>
      </div>
      <div id="uSpendChannelsBox" style="display:flex;flex-wrap:wrap;gap:8px;margin-top:4px;">${buildSpendChannelCheckboxesHtml(initialSpendChannels, spendOpts)}</div>
    </div>

    <div class="form-row" style="margin-top:8px;">
      <label for="uNotesInp">备注说明</label>
      <input type="text" id="uNotesInp" value="${esc(existingUser?.notes || "")}" placeholder="例如：负责OPPO投放消耗核对 / 只读查看" />
    </div>

    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:14px;">
      <button type="button" class="btn" id="uCancelBtn">取消</button>
      <button type="button" class="btn btn-primary" id="uSaveBtn">${isEdit ? "保存修改" : "创建用户"}</button>
    </div>
  `);

  const roleSel = m.querySelector("#uRoleSel");
  const descEl = m.querySelector("#uRoleDescText");
  const matrixBox = m.querySelector("#uPermMatrixBox");
  const quickBox = m.querySelector("#uPermQuickActions");
  const spendWrap = m.querySelector("#uSpendChannelsWrap");

  const syncSpendChannelsVisibility = (roleCode) => {
    if (!spendWrap) return;
    const spendChk = matrixBox.querySelector('.u-perm-chk[value="spend"]');
    const show = roleCode !== "super_admin" && Boolean(spendChk && spendChk.checked);
    spendWrap.classList.toggle("hidden", !show);
  };

  const applyPermsToUI = (permsList, roleCode) => {
    matrixBox.innerHTML = buildPermCheckboxesHtml(permsList, catalog, roleCode);
    quickBox.classList.toggle("hidden", roleCode === "super_admin");
    syncSpendChannelsVisibility(roleCode);
  };

  if (initialRole === "super_admin") {
    quickBox.classList.add("hidden");
  }
  syncSpendChannelsVisibility(initialRole);

  matrixBox.addEventListener("change", (e) => {
    if (e.target && e.target.classList.contains("u-perm-chk")) {
      syncSpendChannelsVisibility(roleSel.value);
    }
  });

  m.querySelector("#uSpendChAllBtn")?.addEventListener("click", () => {
    m.querySelectorAll(".u-spend-ch-chk").forEach((el) => {
      el.checked = true;
    });
  });

  roleSel.addEventListener("change", () => {
    const rCode = roleSel.value;
    const rMeta = roleMap.get(rCode) || {};
    descEl.textContent = rMeta.description || "";
    const defPerms = rMeta.default_permissions || [];
    applyPermsToUI(defPerms, rCode);
  });

  m.querySelector("#uPermTplBtn")?.addEventListener("click", () => {
    const rCode = roleSel.value;
    const rMeta = roleMap.get(rCode) || {};
    applyPermsToUI(rMeta.default_permissions || [], rCode);
  });
  m.querySelector("#uPermViewOnlyBtn")?.addEventListener("click", () => {
    const viewOnly = catalog.filter((c) => c.group === "view").map((c) => c.code);
    applyPermsToUI(viewOnly, roleSel.value);
  });
  m.querySelector("#uPermAllBtn")?.addEventListener("click", () => {
    const rCode = roleSel.value;
    const allowedAll = catalog
      .filter((c) => rCode === "super_admin" || !SUPER_ADMIN_ONLY_PERMS.has(c.code))
      .map((c) => c.code);
    applyPermsToUI(allowedAll, rCode);
  });

  m.querySelector("#uCancelBtn").addEventListener("click", closeModal);
  m.querySelector("#uSaveBtn").addEventListener("click", async () => {
    const rCode = roleSel.value;
    const checkedPerms = Array.from(m.querySelectorAll(".u-perm-chk:checked")).map((el) => el.value);
    const checkedSpendChs = Array.from(m.querySelectorAll(".u-spend-ch-chk:checked")).map((el) => el.value);
    const body = {
      display_name: m.querySelector("#uDisplayInp").value.trim(),
      role: rCode,
      permissions: rCode === "super_admin" ? catalog.map((c) => c.code) : checkedPerms,
      spend_channels: rCode === "super_admin"
        ? spendOpts.map((c) => c.code)
        : (checkedPerms.includes("spend") ? checkedSpendChs : []),
      enabled: m.querySelector("#uEnabledChk").checked,
      notes: m.querySelector("#uNotesInp").value.trim(),
    };

    try {
      if (isEdit) {
        await api(`./api/users/${existingUser.id}`, { method: "PATCH", body });
        toast(`已更新用户 ${existingUser.username} 的角色与权限`, "ok");
      } else {
        body.username = m.querySelector("#uUsernameInp").value.trim();
        body.password = m.querySelector("#uPasswordInp").value;
        await api("./api/users", { method: "POST", body });
        toast(`已创建用户 ${body.username}`, "ok");
      }
      closeModal();
      await renderUsers(container);
    } catch (e) {
      toast(e.message, "err");
    }
  });
}

function openResetPwdModal(userItem) {
  const m = openModal(`重置密码 · ${userItem.username}`, `
    <p class="muted" style="margin-top:0;">重置他人密码后将自动清理该账号现有登录会话，对方需使用新密码重新登录。</p>
    <div class="form-row">
      <label for="uResetPwdInp">新密码（至少 6 位）</label>
      <input type="password" id="uResetPwdInp" placeholder="请输入新登录密码" />
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:14px;">
      <button type="button" class="btn" id="uResetCancel">取消</button>
      <button type="button" class="btn btn-primary" id="uResetSubmit">确认重置</button>
    </div>
  `);
  const inp = m.querySelector("#uResetPwdInp");
  setTimeout(() => inp?.focus(), 40);
  m.querySelector("#uResetCancel").addEventListener("click", closeModal);
  m.querySelector("#uResetSubmit").addEventListener("click", async () => {
    try {
      await api(`./api/users/${userItem.id}/reset-password`, {
        method: "POST",
        body: { new_password: inp.value },
      });
      closeModal();
      toast(`已重置 ${userItem.username} 的登录密码`, "ok");
    } catch (e) {
      toast(e.message, "err");
    }
  });
}

export async function renderUsers(container) {
  if (!hasPerm("users_manage")) {
    container.innerHTML = `
      <div class="no-access-card">
        <div class="no-access-icon">${icon("shield", 22)}</div>
        <h3 style="margin:0 0 8px;">暂无用户与权限管理权限</h3>
        <p class="muted" style="margin:0 0 18px;">此模块仅限具备「用户与权限管理」权限的管理员访问。</p>
        <button class="btn btn-primary" id="usersGoLoginBtn">${icon("logIn", 14)}<span>登录授权账号</span></button>
      </div>
    `;
    container.querySelector("#usersGoLoginBtn")?.addEventListener("click", () => {
      if (typeof state.showLoginScreen === "function") state.showLoginScreen();
    });
    return;
  }

  container.innerHTML = `<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>正在加载用户与权限列表...</span></div>`;

  const qs = new URLSearchParams();
  if (usersRoleFilter) qs.set("role", usersRoleFilter);
  if (usersKeyword.trim()) qs.set("q", usersKeyword.trim());

  const [data, meta] = await Promise.all([
    api(`./api/users?${qs.toString()}`),
    usersMetaCache ? Promise.resolve(usersMetaCache) : api("./api/users/meta"),
  ]);
  usersMetaCache = meta;

  const items = data.items || [];
  const summary = data.summary || {};
  const catalog = meta.permissions || [];
  const roles = meta.roles || [];
  const spendOpts = meta.spend_channels || DEFAULT_SPEND_CHANNEL_OPTS;
  const byRole = summary.by_role || {};
  const actorIsSuper = state.isSuperAdmin || state.role === "super_admin";

  const rolePillsHtml = [
    `<button class="subtab-btn ${usersRoleFilter === "" ? "active" : ""}" data-role="">全部用户 (${summary.total || 0})</button>`,
    ...roles.map((r) => `<button class="subtab-btn ${usersRoleFilter === r.code ? "active" : ""}" data-role="${esc(r.code)}">${esc(r.label)} (${byRole[r.code] || 0})</button>`),
  ].join("");

  const rowsHtml = items
    .map((u) => {
      const isSelf = u.id === state.userId || u.username === state.username;
      const lockedTarget = u.role === "super_admin" && !actorIsSuper;
      const statusBadge = u.enabled
        ? `<span class="badge st-green">已启用</span>`
        : `<span class="badge st-red">已停用</span>`;

      return `
        <tr>
          <td>
            <div style="display:flex;align-items:center;gap:8px;">
              <div>
                <div style="font-weight:600;">${esc(u.display_name)}${isSelf ? ' <span class="badge st-blue" style="margin-left:4px;">当前账号</span>' : ""}</div>
                <div class="muted mono" style="font-size:11.5px;">@${esc(u.username)}</div>
              </div>
            </div>
          </td>
          <td><span class="badge ${roleBadgeClass(u.role)}">${esc(u.role_label)}</span></td>
          <td style="min-width:260px;">
            <div class="perm-chips-wrap">${formatPermChips(u.permissions, catalog, u.spend_channels, spendOpts, u.role)}</div>
          </td>
          <td>${statusBadge}</td>
          <td class="muted" style="white-space:nowrap;">
            <div>活跃会话：<strong style="color:var(--text);">${u.active_sessions || 0}</strong></div>
            <div style="font-size:11.5px;">${u.last_login_at ? `最近登录 ${esc(u.last_login_at)}` : "尚未登录"}</div>
          </td>
          <td class="muted" style="max-width:180px;">${esc(u.notes || "-")}</td>
          <td class="col-right" style="white-space:nowrap;">
            <div style="display:inline-flex;gap:5px;align-items:center;">
              <button class="btn btn-xs btn-primary u-edit-btn" data-id="${u.id}" ${lockedTarget ? "disabled title='仅超级管理员可修改超级管理员'" : ""}>${icon("edit", 12)}<span>权限/编辑</span></button>
              <button class="btn btn-xs u-pwd-btn" data-id="${u.id}" ${lockedTarget ? "disabled" : ""}>${icon("key", 12)}<span>重设密码</span></button>
              <button class="btn btn-xs u-toggle-btn" data-id="${u.id}" ${lockedTarget || isSelf ? "disabled" : ""}>${icon("power", 12)}<span>${u.enabled ? "停用" : "启用"}</span></button>
              <button class="btn btn-xs u-kick-btn" data-id="${u.id}" ${lockedTarget || (u.active_sessions || 0) === 0 ? "disabled" : ""}>踢下线</button>
              <button class="btn btn-xs btn-danger u-del-btn" data-id="${u.id}" ${lockedTarget || isSelf ? "disabled" : ""}>${icon("trash", 12)}</button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");

  const roleMatrixRows = roles
    .map((r) => `
      <tr>
        <td><span class="badge ${roleBadgeClass(r.code)}">${esc(r.label)}</span></td>
        <td class="muted">${esc(r.description)}</td>
        <td><div class="perm-chips-wrap">${formatPermChips(r.default_permissions, catalog)}</div></td>
      </tr>
    `)
    .join("");

  container.innerHTML = `
    <div class="page-head">
      <div class="page-title-group">
        <h2>用户与权限管理</h2>
        <div class="page-sub">支持多账号角色分级与模块级细粒度授权；「消耗报表」「验证码与邮箱」「API 同步中心」「用户管理」均已归入管理权限体系。</div>
      </div>
      <div style="display:flex;gap:8px;align-items:center;">
        <button class="btn btn-primary" id="uAddUserBtn">${icon("userPlus", 14)}<span>新增用户</span></button>
      </div>
    </div>

    <div class="users-kpi-strip">
      <div class="users-kpi-pill"><span class="muted">系统总账号</span><strong>${summary.total || 0}</strong></div>
      <div class="users-kpi-pill"><span class="muted">已启用</span><strong style="color:var(--green);">${summary.enabled || 0}</strong></div>
      <div class="users-kpi-pill"><span class="muted">已停用</span><strong style="color:var(--red);">${summary.disabled || 0}</strong></div>
      <div class="users-kpi-pill"><span class="muted">消耗报表已授权人数</span><strong style="color:var(--purple);">${summary.spend_enabled || 0}</strong></div>
    </div>

    <div class="card">
      <div class="filter-bar" style="justify-content:space-between;">
        <div class="subtabs" style="margin:0;">${rolePillsHtml}</div>
        <div style="display:flex;gap:8px;align-items:center;">
          <input type="search" id="uSearchInp" value="${esc(usersKeyword)}" placeholder="搜索账号 / 姓名 / 备注..." style="min-width:220px;" />
          <button class="btn btn-sm" id="uSearchBtn">${icon("search", 13)}<span>搜索</span></button>
        </div>
      </div>

      <div class="table-wrap" style="margin-top:12px;">
        <table class="table">
          <thead>
            <tr>
              <th>账号与姓名</th>
              <th>角色</th>
              <th>已授权模块与管理权限</th>
              <th>状态</th>
              <th>会话与登录</th>
              <th>备注</th>
              <th class="col-right">操作</th>
            </tr>
          </thead>
          <tbody>
            ${rowsHtml || `<tr><td colspan="7" class="muted" style="text-align:center;padding:32px;">暂无匹配的用户记录</td></tr>`}
          </tbody>
        </table>
      </div>
    </div>

    <div class="card" style="margin-top:14px;">
      <div class="card-title">${icon("shield", 15)}<span>系统角色与默认权限矩阵说明</span></div>
      <div class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th style="width:130px;">角色</th>
              <th style="width:280px;">定位说明</th>
              <th>默认授权范围</th>
            </tr>
          </thead>
          <tbody>${roleMatrixRows}</tbody>
        </table>
      </div>
    </div>
  `;

  const userMap = new Map(items.map((u) => [String(u.id), u]));

  container.querySelector("#uAddUserBtn")?.addEventListener("click", () => openUserEditorModal(container, meta, null));

  container.querySelectorAll(".subtab-btn[data-role]").forEach((btn) => {
    btn.addEventListener("click", () => {
      usersRoleFilter = btn.dataset.role || "";
      renderUsers(container);
    });
  });

  const doSearch = () => {
    usersKeyword = container.querySelector("#uSearchInp")?.value || "";
    renderUsers(container);
  };
  container.querySelector("#uSearchBtn")?.addEventListener("click", doSearch);
  container.querySelector("#uSearchInp")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") doSearch();
  });

  container.querySelectorAll(".u-edit-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = userMap.get(btn.dataset.id);
      if (target) openUserEditorModal(container, meta, target);
    });
  });

  container.querySelectorAll(".u-pwd-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = userMap.get(btn.dataset.id);
      if (target) openResetPwdModal(target);
    });
  });

  container.querySelectorAll(".u-toggle-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = userMap.get(btn.dataset.id);
      if (!target) return;
      const nextEnabled = !target.enabled;
      if (!nextEnabled && !window.confirm(`确认停用账号「${target.username}」？停用后该账号当前活跃会话将立即下线。`)) return;
      try {
        await api(`./api/users/${target.id}`, { method: "PATCH", body: { enabled: nextEnabled } });
        toast(nextEnabled ? `已启用账号 ${target.username}` : `已停用账号 ${target.username}`, "ok");
        renderUsers(container);
      } catch (e) {
        toast(e.message, "err");
      }
    });
  });

  container.querySelectorAll(".u-kick-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = userMap.get(btn.dataset.id);
      if (!target) return;
      try {
        const res = await api(`./api/users/${target.id}/revoke-sessions`, { method: "POST" });
        toast(`已强制下线 ${target.username}（清理 ${res.revoked_sessions || 0} 个会话）`, "ok");
        renderUsers(container);
      } catch (e) {
        toast(e.message, "err");
      }
    });
  });

  container.querySelectorAll(".u-del-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = userMap.get(btn.dataset.id);
      if (!target) return;
      if (!window.confirm(`确定彻底删除用户「${target.username}」？该操作不可恢复。`)) return;
      try {
        await api(`./api/users/${target.id}`, { method: "DELETE" });
        toast(`已删除用户 ${target.username}`, "ok");
        renderUsers(container);
      } catch (e) {
        toast(e.message, "err");
      }
    });
  });
}
