import {
  ACCOUNT_STATUS_OPTIONS,
  PLATFORM_NAMES,
  api,
  closeModal,
  esc,
  hasPerm,
  navigateTo,
  openDrawer,
  openModal,
  statusBadgeClass,
  toast,
} from "../api.js";
import { icon } from "../icons.js?v=20261203e";

let filters = { q: "", entity_status: "", platform: "", account_status: "", only_with_accounts: true };

const STATUS_OVERRIDE_PRESETS = [
  "永久冻结",
  "无法登录",
  "已冻结",
  "已停用",
  "账号风控受限",
  "异常",
  "正常",
];

function openChannelOverrideModal(entityId, entName, card, onDone) {
  const plat = card.platform;
  const platLabel = card.platform_label || PLATFORM_NAMES[plat] || plat;
  const initStatus = card.manual_status || (card.is_manual_override ? card.account_status : "永久冻结");
  const initLocked = card.is_manual_override ? Boolean(card.manual_locked) : true;
  const presetsHtml = STATUS_OVERRIDE_PRESETS.map(
    (s) => `<button type="button" class="btn btn-xs ov-preset-btn" data-val="${esc(s)}">${esc(s)}</button>`
  ).join("");
  const datalistHtml = ACCOUNT_STATUS_OPTIONS.map((s) => `<option value="${esc(s)}"></option>`).join("");

  const m = openModal(`${entName} · ${platLabel} 状态自定义与锁定保护`, `
    <div class="secret-box" style="margin-top:0;margin-bottom:12px;">
      <div style="font-weight:600;color:var(--text);">针对永久冻结、无法登录或未配 API 的渠道账号，可手动指定展示状态并开启锁定保护。</div>
      <div class="muted" style="font-size:11.5px;margin-top:4px;">当前真实状态：<b>${esc(card.account_status || "未接入API")}</b>${card.raw_api_status ? ` · 原 API 状态：<b>${esc(card.raw_api_status)}</b>` : ""}</div>
    </div>
    <div class="form-row">
      <label>快捷状态预设（点击即填入）</label>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">${presetsHtml}</div>
    </div>
    <div class="form-row">
      <label for="ovStatusInp">自定义渠道状态 *</label>
      <input type="text" id="ovStatusInp" list="ovStatusOptions" value="${esc(initStatus)}" placeholder="输入状态（如：永久冻结、无法登录）..." />
      <datalist id="ovStatusOptions">${datalistHtml}</datalist>
    </div>
    <div class="form-grid">
      <div class="form-row">
        <label for="ovFreezeDateInp">冻结截止日期（可选）</label>
        <input type="date" id="ovFreezeDateInp" value="${esc(card.freeze_until || "")}" />
      </div>
      <div class="form-row" style="justify-content:flex-end;">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;height:34px;">
          <input type="checkbox" id="ovLockedChk" ${initLocked ? "checked" : ""} /> 开启锁定保护（禁止自动/邮件覆写）
        </label>
      </div>
    </div>
    <div class="form-row">
      <label for="ovNoteInp">备注说明（原因 / 处置说明）</label>
      <input type="text" id="ovNoteInp" value="${esc(card.manual_note || "")}" placeholder="例如：主体资质失效永久封禁，后台已无法登录" />
    </div>
    <details style="margin-top:6px;padding-top:8px;border-top:1px solid var(--border);font-size:12px;">
      <summary class="muted" style="cursor:pointer;user-select:none;">可选：同时联动更新该主体在此渠道的未下架 App 状态（默认不联动）</summary>
      <div class="form-row" style="margin-top:8px;margin-bottom:0;">
        <select id="ovSyncAppsSel">
          <option value="">不联动更新名下 App 状态（仅设置渠道账号状态）</option>
          <option value="被下架冻结">将该渠道在架/审核中/驳回 App 一并标为「被下架冻结」</option>
          <option value="被下架">将该渠道在架/审核中/驳回 App 一并标为「被下架」</option>
          <option value="主动下架">将该渠道在架/审核中/驳回 App 一并标为「主动下架」</option>
        </select>
      </div>
    </details>
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-top:14px;">
      <div>
        ${card.is_manual_override ? `<button type="button" class="btn btn-danger-ghost" id="ovClearBtn">恢复自动状态</button>` : ""}
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button type="button" class="btn" id="ovCancelBtn">取消</button>
        <button type="button" class="btn btn-primary" id="ovSaveBtn">${icon("lock", 13)}<span>保存状态</span></button>
      </div>
    </div>
  `);

  const statusInp = m.querySelector("#ovStatusInp");
  m.querySelectorAll(".ov-preset-btn").forEach((b) => {
    b.addEventListener("click", () => {
      statusInp.value = b.dataset.val || "";
      statusInp.focus();
    });
  });
  m.querySelector("#ovCancelBtn")?.addEventListener("click", closeModal);

  m.querySelector("#ovClearBtn")?.addEventListener("click", async () => {
    try {
      await api(`./api/entities/${entityId}/channels/${plat}/status-override`, { method: "DELETE" });
      closeModal();
      toast(`已解除 ${platLabel} 人工状态锁定，恢复自动同步`, "ok");
      if (typeof onDone === "function") onDone();
    } catch (e) { toast(e.message, "err"); }
  });

  m.querySelector("#ovSaveBtn")?.addEventListener("click", async () => {
    const manual_status = statusInp.value.trim();
    if (!manual_status) {
      toast("请填写自定义渠道状态，或点击「恢复自动状态」", "err");
      return;
    }
    const btn = m.querySelector("#ovSaveBtn");
    btn.disabled = true;
    try {
      const res = await api(`./api/entities/${entityId}/channels/${plat}/status-override`, {
        method: "PUT",
        body: {
          manual_status,
          manual_locked: m.querySelector("#ovLockedChk").checked,
          freeze_until: m.querySelector("#ovFreezeDateInp").value.trim(),
          manual_note: m.querySelector("#ovNoteInp").value.trim(),
          sync_apps_status: m.querySelector("#ovSyncAppsSel").value,
        },
      });
      closeModal();
      const extra = res.apps_synced ? `（联动更新 ${res.apps_synced} 款 App）` : "";
      toast(`已保存 ${platLabel} 状态为「${manual_status}」${extra}`, "ok");
      if (typeof onDone === "function") onDone();
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
    }
  });
}

async function openEntityDrawer(entityId, onChanged = null) {
  const body = openDrawer("正在加载主体详情...", "", '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>加载中...</span></div>');
  const data = await api(`./api/entities/${entityId}`);
  const ent = data.entity;
  const canEditStatus = hasPerm("apps_edit") || hasPerm("sync");
  document.getElementById("drawerTitle").textContent = `${ent.short_name} · ${ent.full_name}`;
  document.getElementById("drawerSub").textContent = `综合状态：${ent.entity_status} | 最近同步更新：${ent.updated_at || "-"}`;

  const cardList = (data.channel_cards && data.channel_cards.length) ? data.channel_cards : (data.accounts || []);
  const cardByPlat = new Map(cardList.map((c) => [c.platform, c]));

  const accCards = cardList.map((a) => {
    const lockTag = a.manual_locked
      ? `<span class="badge st-purple">${icon("lock", 11)} 已锁定</span>`
      : a.is_manual_override
        ? `<span class="badge st-amber">人工自定义</span>`
        : "";
    return `
      <div class="card" style="padding:14px 16px;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding-bottom:8px;border-bottom:1px solid var(--border);">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <b style="font-size:13.5px;">${esc(a.platform_label || PLATFORM_NAMES[a.platform] || a.platform)}</b>
            ${a.has_credentials ? '<span class="badge st-blue">已配 API</span>' : '<span class="badge st-gray">未配凭证</span>'}
            ${lockTag}
          </div>
          <div style="display:flex;align-items:center;gap:6px;">
            <span class="badge ${statusBadgeClass(a.account_status)}">${esc(a.account_status)}</span>
            ${canEditStatus ? `<button type="button" class="btn btn-xs ent-ov-edit-btn" data-plat="${esc(a.platform)}">自定义状态</button>` : ""}
          </div>
        </div>
        <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px;font-size:12px;">
          <div><span class="muted">在架/总数：</span><span class="mono"><b style="color:var(--green);">${a.api_online_apps || 0}</b> / <b>${a.api_total_apps || 0}</b></span></div>
          <div><span class="muted">审/驳/冻下：</span><span class="mono">${a.api_reviewing_apps || 0} / ${a.api_rejected_apps || 0} / ${(a.api_frozen_apps || 0) + (a.api_offline_apps || 0)}</span></div>
          <div><span class="muted">同步：</span><span class="mono">${esc(a.last_sync_at || "未同步")}</span></div>
          ${a.freeze_until ? `<div class="muted" style="grid-column:1 / -1;font-size:11.5px;">冻结截止：<b>${esc(a.freeze_until)}</b></div>` : ""}
          ${a.account_status_detail ? `<div class="muted" style="grid-column:1 / -1;font-size:11.5px;">${esc(a.account_status_detail)}</div>` : ""}
        </div>
      </div>`;
  }).join("");

  const chRows = (data.channel_summary || []).map((c) => `
    <tr>
      <td><b>${esc(PLATFORM_NAMES[c.channel] || c.channel)}</b></td>
      <td class="mono col-right">${c.total}</td>
      <td class="mono col-right" style="color:var(--green);"><b>${c.online}</b></td>
      <td class="mono col-right" style="color:var(--red);">${c.rejected}</td>
      <td class="mono col-right" style="color:var(--amber);">${c.rectify}</td>
      <td class="mono col-right" style="color:var(--purple);">${c.offline + c.frozen}</td>
      <td class="col-right"><button class="btn btn-xs drill-app-btn" data-ch="${esc(c.channel)}"><span>查看 App</span>${icon("arrowRight", 12)}</button></td>
    </tr>`).join("");

  body.innerHTML = `
    <div style="font-size:13px;font-weight:700;margin:0 0 10px;">开放平台渠道账号与锁定保护（共 ${cardList.length} 个主流渠道）</div>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:10px;margin-bottom:18px;">
      ${accCards || '<div class="muted">暂无渠道记录</div>'}
    </div>

    <div style="font-size:13px;font-weight:700;margin:0 0 10px;">名下 APP 各渠道状态汇总</div>
    <div class="card card-flush">
      <div class="table-wrap">
        <table>
          <thead><tr><th>渠道</th><th class="col-right">总数</th><th class="col-right">已上架</th><th class="col-right">驳回</th><th class="col-right">需整改</th><th class="col-right">下架/冻结</th><th class="col-right">操作</th></tr></thead>
          <tbody>${chRows || '<tr><td colspan="7" class="muted" style="text-align:center;padding:24px;">名下暂无 App 记录</td></tr>'}</tbody>
        </table>
      </div>
    </div>
  `;

  body.querySelectorAll(".ent-ov-edit-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const card = cardByPlat.get(btn.dataset.plat);
      if (!card) return;
      openChannelOverrideModal(entityId, ent.short_name || ent.full_name, card, () => {
        openEntityDrawer(entityId, onChanged);
        if (typeof onChanged === "function") onChanged();
      });
    });
  });

  body.querySelectorAll(".drill-app-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.getElementById("drawerCloseBtn").click();
      navigateTo("apps", { entity_id: String(entityId), channel: btn.dataset.ch });
    });
  });
}

export async function renderEntities(container, params = {}) {
  if (params.q !== undefined) filters.q = params.q;
  if (params.only_with_accounts !== undefined) filters.only_with_accounts = params.only_with_accounts;

  const qs = new URLSearchParams({
    q: filters.q,
    entity_status: filters.entity_status,
    platform: filters.platform,
    account_status: filters.account_status,
    only_with_accounts: filters.only_with_accounts ? "true" : "false",
    include_unconfigured: filters.only_with_accounts ? "false" : "true",
  });
  const data = await api(`./api/entities?${qs.toString()}`);

  const ENT_PLATFORMS = ["vivo", "oppo", "rongyao", "huawei", "harmony", "xiaomi"];
  const cardsHtml = data.items
    .map((e) => {
      const accByPlat = {};
      (e.accounts || []).forEach((a) => { accByPlat[a.platform] = a; });
      const chStat = e.channel_statuses || {};
      const chips = ENT_PLATFORMS.map((p) => {
        const cs = chStat[p] || {};
        const acc = accByPlat[p] || {};
        const st = cs.account_status || acc.account_status || "未接入API";
        const tip = cs.detail || acc.account_status_detail || acc.complaint_reason_safe || acc.raw_status || "";
        const lockPrefix = cs.manual_locked ? `${icon("lock", 11)} ` : "";
        return `<span class="plat-chip ${statusBadgeClass(st)}" title="${esc(tip || PLATFORM_NAMES[p])}">${lockPrefix}${esc(PLATFORM_NAMES[p])} · ${esc(st)}</span>`;
      }).join("");
      const st = e.app_stats || {};
      return `
        <div class="entity-card" data-eid="${e.id}">
          <div class="entity-card__main">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span style="font-size:15px;font-weight:700;color:var(--text);">${esc(e.short_name)}</span>
              <span class="badge ${statusBadgeClass(e.entity_status)}">${esc(e.entity_status || "正常")}</span>
            </div>
            <div class="muted" style="font-size:11.5px;margin-top:3px;">${esc(e.full_name)}</div>
          </div>
          <div class="entity-card__plats">
            <div class="platform-pills">${chips}</div>
          </div>
          <div class="entity-card__stats">
            <div class="ent-stat-item"><span>总App</span><b>${st.total || 0}</b></div>
            <div class="ent-stat-item"><span>在架</span><b style="color:var(--green);">${st.online || 0}</b></div>
            <div class="ent-stat-item"><span>驳回</span><b style="color:var(--red);">${st.rejected || 0}</b></div>
            <div class="ent-stat-item"><span>整改</span><b style="color:var(--amber);">${st.rectify || 0}</b></div>
            <div class="ent-stat-item"><span>冻/下</span><b style="color:var(--purple);">${(st.offline || 0) + (st.frozen || 0)}</b></div>
          </div>
        </div>`;
    })
    .join("");

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">主体与开放平台 API 账号 <span class="badge st-blue">${data.total} 家</span></h2>
        <div class="section-sub">点击任一主体卡片可展开各渠道 API 同步明细与名下应用分布</div>
      </div>
    </div>

    <div class="filter-bar">
      <input type="text" id="entSearchInput" value="${esc(filters.q)}" placeholder="搜索主体全称、简称或别名..." style="min-width:220px;" />
      <select id="entStatusFilter" aria-label="主体状态筛选">
        <option value="">全部主体状态</option>
        <option value="正常" ${filters.entity_status === "正常" ? "selected" : ""}>正常</option>
        <option value="冻结预警" ${filters.entity_status === "冻结预警" ? "selected" : ""}>冻结预警</option>
        <option value="部分异常" ${filters.entity_status === "部分异常" ? "selected" : ""}>部分异常</option>
        <option value="待完善" ${filters.entity_status === "待完善" ? "selected" : ""}>待完善</option>
      </select>
      <select id="entPlatFilter" aria-label="平台筛选">
        <option value="">全部平台</option>
        <option value="xiaomi" ${filters.platform === "xiaomi" ? "selected" : ""}>小米</option>
        <option value="oppo" ${filters.platform === "oppo" ? "selected" : ""}>OPPO</option>
        <option value="vivo" ${filters.platform === "vivo" ? "selected" : ""}>vivo</option>
        <option value="rongyao" ${filters.platform === "rongyao" ? "selected" : ""}>荣耀</option>
        <option value="huawei" ${filters.platform === "huawei" ? "selected" : ""}>华为</option>
      </select>
      <select id="entAccStatusFilter" aria-label="账号状态筛选">
        <option value="">全部 API 账号状态</option>
        <option value="正常" ${filters.account_status === "正常" ? "selected" : ""}>正常</option>
        <option value="账号风控受限" ${filters.account_status === "账号风控受限" ? "selected" : ""}>账号风控受限</option>
        <option value="无法登录" ${filters.account_status === "无法登录" ? "selected" : ""}>无法登录</option>
        <option value="已停用" ${filters.account_status === "已停用" ? "selected" : ""}>已停用</option>
        <option value="永久冻结" ${filters.account_status === "永久冻结" ? "selected" : ""}>永久冻结</option>
        <option value="已冻结" ${filters.account_status === "已冻结" ? "selected" : ""}>已冻结</option>
        <option value="未认证" ${filters.account_status === "未认证" ? "selected" : ""}>未认证</option>
        <option value="异常" ${filters.account_status === "异常" ? "selected" : ""}>异常</option>
      </select>
      <label class="check-inline" title="关闭后可搜索未接入 API 的主体并为其自定义渠道状态">
        <input type="checkbox" id="onlyHasAccChk" ${filters.only_with_accounts ? "checked" : ""} />
        <span>仅看已接入 API/已标状态</span>
      </label>
      <button class="btn btn-sm btn-primary" id="entApplyFilterBtn">${icon("search", 13)}<span>筛选</span></button>
    </div>

    <div class="entity-grid">${cardsHtml || '<div class="card muted" style="text-align:center;padding:34px;">未匹配到符合条件的主体</div>'}</div>
  `;

  const reload = () => renderEntities(container);
  container.querySelector("#entApplyFilterBtn").addEventListener("click", () => {
    filters.q = container.querySelector("#entSearchInput").value.trim();
    filters.entity_status = container.querySelector("#entStatusFilter").value;
    filters.platform = container.querySelector("#entPlatFilter").value;
    filters.account_status = container.querySelector("#entAccStatusFilter").value;
    filters.only_with_accounts = container.querySelector("#onlyHasAccChk").checked;
    reload();
  });
  container.querySelector("#entSearchInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") container.querySelector("#entApplyFilterBtn").click();
  });
  container.querySelectorAll(".entity-card").forEach((card) => {
    card.addEventListener("click", () => openEntityDrawer(card.dataset.eid, reload));
  });

  if (params.open_entity_id) {
    openEntityDrawer(params.open_entity_id, reload);
  }
}
