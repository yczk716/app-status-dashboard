import {
  LISTING_STATUS_PRESETS,
  PLATFORM_NAMES,
  api,
  closeModal,
  downloadFile,
  esc,
  hasPerm,
  openDrawer,
  openModal,
  state,
  statusBadgeClass,
  toast,
} from "../api.js";
import { icon } from "../icons.js?v=20261201i";

const MAIN_CH_COLS = [
  { key: "vivo", label: "vivo" },
  { key: "oppo", label: "OPPO" },
  { key: "rongyao", label: "荣耀" },
  { key: "huawei", label: "华为" },
  { key: "harmony", label: "鸿蒙" },
  { key: "xiaomi", label: "小米" },
];

let filtersCache = null;
let viewMode = "grouped"; // "grouped"（同App全渠道一行） | "flat"（渠道明细）
let appQuery = {
  q: "",
  entity_id: "",
  sheet_name: "",
  sheet_type: "商店",
  channel: "",
  status_group: "",
  promo_status: "",
  has_freeze: false,
  page: 1,
  page_size: 50,
};
let selectedIds = new Set();

async function ensureFilters() {
  if (!filtersCache) {
    filtersCache = await api("./api/apps/filters");
  }
  return filtersCache;
}

function buildSearchParams() {
  const qs = new URLSearchParams();
  if (appQuery.q) qs.set("q", appQuery.q);
  if (appQuery.entity_id !== "" && appQuery.entity_id !== null && appQuery.entity_id !== undefined) {
    qs.set("entity_id", String(appQuery.entity_id));
  }
  if (appQuery.sheet_name) qs.set("sheet_name", appQuery.sheet_name);
  if (appQuery.sheet_type) qs.set("sheet_type", appQuery.sheet_type);
  if (appQuery.channel) qs.set("channel", appQuery.channel);
  if (appQuery.status_group) qs.set("status_group", appQuery.status_group);
  if (appQuery.promo_status) qs.set("promo_status", appQuery.promo_status);
  if (appQuery.has_freeze) qs.set("has_freeze", "true");
  qs.set("page", String(appQuery.page));
  qs.set("page_size", String(appQuery.page_size));
  return qs;
}

function buildStatusOptionsHtml(currentVal) {
  const cur = currentVal || "";
  const list = cur && !LISTING_STATUS_PRESETS.includes(cur)
    ? [cur, ...LISTING_STATUS_PRESETS]
    : LISTING_STATUS_PRESETS;
  return [
    `<option value="" ${cur === "" ? "selected" : ""}>(未填写 / 待定)</option>`,
    ...list.map((s) => `<option value="${esc(s)}" ${cur === s ? "selected" : ""}>${esc(s)}</option>`),
  ].join("");
}

/**
 * 打开统一的「多渠道状态选择与审核/下架信息」抽屉（含 AppCode 统一修改保存）。
 */
async function openGroupChannelDrawer(appId, reloadFn, focusChannel = "") {
  const body = openDrawer("加载 App 多渠道详情...", "", '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>加载中...</span></div>');
  const [data, meta] = await Promise.all([api(`./api/apps/${appId}`), ensureFilters()]);
  const baseItem = data.item;
  const groupChannels = data.group_channels && data.group_channels.length ? data.group_channels : [baseItem];
  const rectByCh = {};
  (data.rectifications || []).forEach((r) => {
    const k = r.channel || "_all";
    if (!rectByCh[k]) rectByCh[k] = [];
    rectByCh[k].push(r);
  });

  const primaryCode = groupChannels.find((x) => x.app_code)?.app_code || baseItem.app_code || "";
  const primaryName = groupChannels[0]?.app_name || baseItem.app_name || "";
  const primaryPkg = groupChannels.find((x) => x.package_name)?.package_name || baseItem.package_name || "";
  const primaryEid = groupChannels.find((x) => x.entity_id)?.entity_id || baseItem.entity_id || "";

  document.getElementById("drawerTitle").textContent = `${primaryName} · 全渠道状态管理`;
  document.getElementById("drawerSub").textContent = `AppCode：${primaryCode || "-"} | 包名：${primaryPkg || "-"} | 品类：${baseItem.sheet_name}`;

  const channelSlots = [];
  const consumedIds = new Set();

  for (const chCol of MAIN_CH_COLS) {
    const matched = groupChannels.find((r) => r.channel === chCol.key && !consumedIds.has(r.id));
    if (matched) {
      consumedIds.add(matched.id);
      channelSlots.push({ isExisting: true, channel: chCol.key, label: chCol.label, rec: matched });
    } else {
      channelSlots.push({
        isExisting: false,
        channel: chCol.key,
        label: chCol.label,
        rec: {
          id: null,
          channel: chCol.key,
          listing_status: "",
          status_group: "未提交/待定",
          promo_status: "",
          online_version_name: "",
          freeze_until: "",
          reject_reason: "",
          rectify_reason: "",
        },
      });
    }
  }
  for (const r of groupChannels) {
    if (!consumedIds.has(r.id)) {
      consumedIds.add(r.id);
      channelSlots.push({
        isExisting: true,
        channel: r.channel,
        label: PLATFORM_NAMES[r.channel] || r.channel,
        rec: r,
      });
    }
  }

  const headerEditHtml = hasPerm("apps_edit")
    ? `
      <div class="card" style="background:var(--surface-alt);margin-bottom:14px;">
        <div class="card-title" style="margin-bottom:10px;">
          <span>基础档案（公共字段）</span>
          <button class="btn btn-sm btn-primary" id="saveAllChannelsTopBtn">保存全部修改</button>
        </div>
        <div class="form-grid">
          <div class="form-row"><label>AppCode</label><input type="text" id="grpAppCode" value="${esc(primaryCode)}" placeholder="输入 AppCode" /></div>
          <div class="form-row"><label>App名称</label><input type="text" id="grpAppName" value="${esc(primaryName)}" /></div>
          <div class="form-row"><label>包名</label><input type="text" id="grpPkg" value="${esc(primaryPkg)}" /></div>
          <div class="form-row"><label>归属主体</label>
            <select id="grpEntityId">
              <option value="">-- 未指定 --</option>
              ${meta.entities.map((e) => `<option value="${e.id}" ${String(primaryEid || "") === String(e.id) ? "selected" : ""}>${esc(e.short_name || e.full_name)}</option>`).join("")}
            </select>
          </div>
        </div>
        <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--text-muted);cursor:pointer;">
          <input type="checkbox" id="grpSyncNameChk" /> 保存时将上方「App名称」同步覆盖到该组所有渠道
        </label>
      </div>`
    : `
      <div class="card" style="background:var(--surface-alt);margin-bottom:14px;">
        <div class="card-title" style="margin-bottom:8px;">基础档案（访客只读）</div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:12.5px;">
          <div><span class="muted">AppCode：</span><span class="mono"><b>${esc(primaryCode || "-")}</b></span></div>
          <div><span class="muted">App名称：</span><b>${esc(primaryName)}</b></div>
          <div><span class="muted">包名：</span><span class="mono">${esc(primaryPkg || "-")}</span></div>
          <div><span class="muted">归属主体：</span><b>${esc(baseItem.entity_full || baseItem.raw_company || "-")}</b></div>
        </div>
      </div>`;

  const channelCardsHtml = channelSlots
    .map((slot, idx) => {
      const r = slot.rec;
      const isFocused = focusChannel && focusChannel === slot.channel;
      const chRects = rectByCh[slot.channel] || [];
      const rectHtml = chRects.length
        ? `<div class="ch-rect-box">
             <div style="font-weight:700;margin-bottom:4px;">关联整改/下架台账（${chRects.length} 条）</div>
             ${chRects
               .slice(0, 3)
               .map(
                 (rc) => `
                 <div class="ch-rect-item">
                   <span class="badge ${statusBadgeClass(rc.rectify_status)}">${esc(rc.rectify_status)}</span>
                   ${rc.event_time ? `<span class="mono muted">${esc(rc.event_time)}</span>` : ""}
                   ${rc.freeze_until ? `<span class="badge st-purple">冻结至 ${esc(rc.freeze_until)}</span>` : ""}
                   <div style="margin-top:3px;">${esc(rc.reason || "-")}</div>
                 </div>`
               )
               .join("")}
           </div>`
        : "";

      const oppoExtraBox =
        slot.channel === "oppo" && r.extra && (r.extra.oppo_online_status || r.extra.oppo_operation_time || r.extra.oppo_modify_advice)
          ? `<div class="ch-info-box" style="background:var(--blue-bg);color:var(--blue);border:1px solid var(--blue-border);">
               <b>OPPO OpenAPI 同步详情：</b>
               在架状态：<b>${esc(r.extra.oppo_online_status || "-")}</b>
               ${r.extra.oppo_online_version ? `（在架版本 <span class="mono">${esc(r.extra.oppo_online_version)}</span>）` : ""}
               | 最新审核：${esc(r.extra.oppo_audit_status || "-")} ${esc(r.extra.oppo_latest_version || "")}
               ${r.extra.oppo_online_time ? ` | 上架时间：<span class="mono">${esc(r.extra.oppo_online_time)}</span>` : ""}
               ${r.extra.oppo_operation_time ? ` | 操作时间：<span class="mono">${esc(r.extra.oppo_operation_time)}</span>` : ""}
               ${r.extra.oppo_modify_advice ? `<div style="margin-top:4px;"><b>修改建议：</b>${esc(r.extra.oppo_modify_advice)}</div>` : ""}
               ${r.extra.oppo_privacy_report ? `<div style="margin-top:4px;"><a href="${esc(r.extra.oppo_privacy_report)}" target="_blank" rel="noopener">查看 OPPO 隐私检测报告 ${icon("externalLink", 11)}</a></div>` : ""}
             </div>`
          : "";

      if (hasPerm("apps_edit")) {
        return `
          <div class="ch-drawer-card ${isFocused ? "focused" : ""} ${!slot.isExisting ? "unregistered" : ""}" data-slot-idx="${idx}" data-ch="${esc(slot.channel)}" data-id="${r.id || ""}">
            <div class="ch-drawer-head">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <b style="font-size:14px;">${esc(slot.label)}</b>
                <span class="muted mono" style="font-size:11px;">(${esc(slot.channel)})</span>
                ${slot.isExisting && (r.entity_short || r.raw_company) ? `<span class="badge st-blue" title="归属主体：${esc(r.entity_full || r.entity_short || r.raw_company)}">主体：${esc(r.entity_short || r.raw_company)}</span>` : ""}
                ${slot.isExisting && r.app_name ? `<span class="badge st-gray">${esc(slot.label)}名称：${esc(r.app_name)}</span>` : ""}
                ${!slot.isExisting ? '<span class="badge st-gray">未登记（选状态后可建档）</span>' : ""}
              </div>
              <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
                <span class="badge ${statusBadgeClass(r.display_status_group || r.status_group)} ch-head-badge">${esc(r.display_status || r.listing_status || "未填写")}${r.pending_status && r.online_version_label ? ` ${esc(r.online_version_label)}` : ""}</span>
                ${r.pending_status ? `<span class="badge ${r.pending_status === "审核不通过" ? "st-red" : "st-blue"}">${esc(r.pending_status)}${r.pending_version_label ? ` ${esc(r.pending_version_label)}` : ""}</span>` : ""}
              </div>
            </div>

            <div class="form-grid" style="margin-top:10px;">
              <div class="form-row">
                <label>快速选择状态</label>
                <select class="ch-preset-sel">${buildStatusOptionsHtml(r.listing_status)}</select>
              </div>
              <div class="form-row">
                <label>当前状态文本（可自定义细分状态）</label>
                <input type="text" class="ch-status-inp" value="${esc(r.listing_status)}" placeholder="选择左侧或直接输入..." />
              </div>
              <div class="form-row">
                <label>在架版本名</label>
                <input type="text" class="ch-ver-inp" value="${esc(r.online_version_name)}" placeholder="如：1.0.0" />
              </div>
              <div class="form-row">
                <label>推广 / 投放状态</label>
                <input type="text" class="ch-promo-inp" value="${esc(r.promo_status)}" placeholder="如：投放中 / 暂停" />
              </div>
              <div class="form-row">
                <label>冻结截止日期</label>
                <input type="date" class="ch-freeze-inp" value="${esc(r.freeze_until)}" />
              </div>
              <div class="form-row" style="justify-content:flex-end;">
                ${slot.isExisting ? `<label style="display:inline-flex;align-items:center;gap:5px;color:var(--red);cursor:pointer;"><input type="checkbox" class="ch-del-chk" /> 删除此渠道记录</label>` : '<span class="muted" style="font-size:11px;">留空将不创建记录</span>'}
              </div>
              <div class="form-row form-full">
                <label>审核 / 驳回信息</label>
                <textarea rows="2" class="ch-reject-inp" placeholder="填写审核驳回原因、审核反馈或驳回报告...">${esc(r.reject_reason)}</textarea>
              </div>
              <div class="form-row form-full">
                <label>整改 / 下架信息</label>
                <textarea rows="2" class="ch-rectify-inp" placeholder="填写下架通知、合规整改要求、违规等级及解冻说明...">${esc(r.rectify_reason)}</textarea>
              </div>
            </div>
            ${oppoExtraBox}
            ${rectHtml}
          </div>`;
      }

      return `
        <div class="ch-drawer-card ${isFocused ? "focused" : ""} ${!slot.isExisting ? "unregistered" : ""}" data-ch="${esc(slot.channel)}">
          <div class="ch-drawer-head">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <b style="font-size:14px;">${esc(slot.label)}</b>
              <span class="muted mono" style="font-size:11px;">(${esc(slot.channel)})</span>
              ${slot.isExisting && (r.entity_short || r.raw_company) ? `<span class="badge st-blue">主体：${esc(r.entity_short || r.raw_company)}</span>` : ""}
              ${slot.isExisting && r.app_name ? `<span class="badge st-gray">${esc(slot.label)}名称：${esc(r.app_name)}</span>` : ""}
            </div>
            <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
              <span class="badge ${statusBadgeClass(r.display_status_group || r.status_group)}">${esc(r.display_status || r.listing_status || (slot.isExisting ? "未填写" : "未登记"))}${r.pending_status && r.online_version_label ? ` ${esc(r.online_version_label)}` : ""}</span>
              ${r.pending_status ? `<span class="badge ${r.pending_status === "审核不通过" ? "st-red" : "st-blue"}">${esc(r.pending_status)}${r.pending_version_label ? ` ${esc(r.pending_version_label)}` : ""}</span>` : ""}
            </div>
          </div>
          ${
            slot.isExisting
              ? `
                <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:8px;font-size:12px;">
                  <div><span class="muted">在架版本：</span><span class="mono">${esc(r.online_version_name || "-")}</span></div>
                  <div><span class="muted">推广状态：</span><span>${esc(r.promo_status || "-")}</span></div>
                  <div><span class="muted">冻结截止：</span><span class="mono" style="color:${r.freeze_until ? "var(--purple)" : "var(--text-subtle)"}">${esc(r.freeze_until || "-")}</span></div>
                </div>
                ${oppoExtraBox}
                ${r.reject_reason ? `<div class="ch-info-box ch-info-reject"><b>审核/驳回信息：</b>${esc(r.reject_reason)}${r.mobile_report_url ? `<div class="opp-report-links" style="margin-top:4px;"><a href="${esc(r.mobile_report_url)}" target="_blank" rel="noopener noreferrer" class="opp-report-link">免登录移动端审核报告</a>${(r.evidence_urls || []).slice(0, 2).map((ev, i) => ev && ev.url ? `<a href="${esc(ev.url)}" target="_blank" rel="noopener noreferrer" class="opp-report-link">${esc(ev.name ? `证据:${ev.name}` : `测试录屏${i + 1}`)}</a>` : "").join("")}</div>` : (r.pc_report_url ? `<div class="opp-report-links" style="margin-top:4px;"><a href="${esc(r.pc_report_url)}" target="_blank" rel="noopener noreferrer" class="opp-report-link">后台审核报告（需登录）</a></div>` : "")}</div>` : ""}
                ${r.rectify_reason ? `<div class="ch-info-box ch-info-rectify"><b>整改/下架信息：</b>${esc(r.rectify_reason)}</div>` : ""}
                ${!r.reject_reason && !r.rectify_reason && !chRects.length ? '<div class="muted" style="margin-top:6px;font-size:12px;">暂无驳回或下架备注</div>' : ""}
                ${rectHtml}
              `
              : '<div class="muted" style="margin-top:6px;font-size:12px;">该渠道暂未提交上架</div>'
          }
        </div>`;
    })
    .join("");

  const auditHtml = (data.audits || [])
    .map(
      (a) => `
      <tr>
        <td><span class="badge st-blue">${esc(a.actor)}</span></td>
        <td>${esc(a.summary)}</td>
        <td class="muted mono col-right">${esc(a.created_at)}</td>
      </tr>`
    )
    .join("");

  body.innerHTML = `
    ${headerEditHtml}
    <div style="font-size:13px;font-weight:700;margin:4px 0 10px;">各渠道状态与审核/下架信息（共 ${groupChannels.length} 个已登记渠道）</div>
    <div id="channelCardsList">${channelCardsHtml}</div>
    ${
      hasPerm("apps_edit")
        ? `<div style="position:sticky;bottom:0;background:var(--surface);padding:12px 0;border-top:1px solid var(--border);display:flex;justify-content:flex-end;gap:8px;margin-top:10px;">
             <button class="btn btn-primary" id="saveAllChannelsBottomBtn">保存全部修改</button>
           </div>`
        : ""
    }
    <div class="card card-flush" style="margin-top:14px;">
      <div class="card-title" style="padding:12px 15px;margin:0;border-bottom:1px solid var(--border);">历史变更审计</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>操作人</th><th>变更摘要</th><th class="col-right">时间</th></tr></thead>
          <tbody>${auditHtml || '<tr><td colspan="3" class="muted" style="text-align:center;padding:20px;">暂无变更记录</td></tr>'}</tbody>
        </table>
      </div>
    </div>
  `;

  if (focusChannel) {
    const focusEl = body.querySelector(`.ch-drawer-card[data-ch="${CSS.escape(focusChannel)}"]`);
    if (focusEl) {
      setTimeout(() => focusEl.scrollIntoView({ behavior: "smooth", block: "center" }), 60);
    }
  }

  body.querySelectorAll(".ch-drawer-card").forEach((card) => {
    const sel = card.querySelector(".ch-preset-sel");
    const inp = card.querySelector(".ch-status-inp");
    const badge = card.querySelector(".ch-head-badge");
    if (sel && inp) {
      sel.addEventListener("change", () => {
        inp.value = sel.value;
        if (badge) badge.textContent = sel.value || "未填写";
      });
      inp.addEventListener("input", () => {
        if (badge) badge.textContent = inp.value.trim() || "未填写";
      });
    }
  });

  const handleSaveAll = async () => {
    const eidRaw = body.querySelector("#grpEntityId").value;
    const payload = {
      sheet_name: baseItem.sheet_name,
      sheet_type: baseItem.sheet_type,
      app_code: body.querySelector("#grpAppCode").value.trim(),
      app_name: body.querySelector("#grpAppName").value.trim(),
      package_name: body.querySelector("#grpPkg").value.trim(),
      entity_id: eidRaw ? Number(eidRaw) : null,
      sync_app_name: body.querySelector("#grpSyncNameChk").checked,
      channels: [],
    };
    body.querySelectorAll(".ch-drawer-card").forEach((card) => {
      const idStr = card.dataset.id;
      const delChk = card.querySelector(".ch-del-chk");
      payload.channels.push({
        id: idStr ? Number(idStr) : null,
        channel: card.dataset.ch,
        listing_status: card.querySelector(".ch-status-inp").value.trim(),
        online_version_name: card.querySelector(".ch-ver-inp").value.trim(),
        promo_status: card.querySelector(".ch-promo-inp").value.trim(),
        freeze_until: card.querySelector(".ch-freeze-inp").value.trim(),
        reject_reason: card.querySelector(".ch-reject-inp").value,
        rectify_reason: card.querySelector(".ch-rectify-inp").value,
        delete: delChk ? delChk.checked : false,
      });
    });

    try {
      const res = await api("./api/apps/save-group-channels", { method: "POST", body: payload });
      toast(`保存成功：更新 ${res.updated} 个渠道，新增 ${res.created} 个渠道${res.deleted ? `，删除 ${res.deleted} 个` : ""}`, "ok");
      await openGroupChannelDrawer(appId, reloadFn, focusChannel);
      if (reloadFn) reloadFn();
    } catch (e) {
      toast(e.message, "err");
    }
  };

  body.querySelector("#saveAllChannelsTopBtn")?.addEventListener("click", handleSaveAll);
  body.querySelector("#saveAllChannelsBottomBtn")?.addEventListener("click", handleSaveAll);
}

function renderGroupedCell(cell, chKey, isHit = false, isMultiEntity = false) {
  if (!cell) {
    return `<td class="col-center ${isHit ? "app-ch-cell-hit" : ""}"><span class="muted">-</span></td>`;
  }
  const dispStatus = cell.display_status || cell.listing_status || "未填";
  const dispGroup = cell.display_status_group || cell.status_group;
  const verText = cell.status_version_text || (cell.online_version_name ? `版本 ${cell.online_version_name}` : "");
  const verCompact = cell.compact_version_text || cell.online_version_name || "";
  const chLbl = cell.channel_label || PLATFORM_NAMES[chKey] || chKey;
  const entShort = String(cell.entity_short || "").trim();
  const entFull = String(cell.entity_full || entShort || "").trim();
  const hasPending = Boolean(cell.pending_status);
  const badgeText = hasPending && cell.online_version_label
    ? `${dispStatus} ${cell.online_version_label}`
    : dispStatus;

  const tip = [
    cell.app_name ? `${chLbl}名称: ${cell.app_name}` : "",
    entFull ? `归属主体: ${entFull}` : "",
    verText ? `状态版本: ${verText}` : "",
    cell.promo_status ? `推广: ${cell.promo_status}` : "",
    cell.promo_reason_tip ? `投放说明: ${cell.promo_reason_tip}` : "",
    cell.freeze_until ? `冻结至: ${cell.freeze_until}` : "",
    cell.reason ? `审核/下架信息: ${cell.reason}` : "",
  ].filter(Boolean).join("\n");

  const hasInfo = Boolean(cell.reason || cell.freeze_until);
  let subHtml = "";
  if (hasPending) {
    const pCls = cell.pending_status === "审核不通过" ? "is-reject" : "is-review";
    const pText = `${cell.pending_short || cell.pending_status}${cell.pending_version_label ? ` ${cell.pending_version_label}` : ""}`;
    subHtml = `
      <div class="ch-pending-row">
        <span class="ch-pending-pill ${pCls} mono">${esc(pText)}</span>
        ${cell.freeze_until ? `<span class="ch-sub-meta mono" style="color:var(--purple);">${icon("snowflake", 10)}${esc(cell.freeze_until)}</span>` : ""}
      </div>`;
  } else if (verCompact || cell.freeze_until) {
    subHtml = `
      <div class="ch-sub-meta mono">
        ${verCompact ? `<span>${esc(verCompact)}</span>` : ""}
        ${cell.freeze_until ? `<span style="color:var(--purple);display:inline-flex;align-items:center;gap:2px;">${verCompact ? "· " : ""}${icon("snowflake", 10)}${esc(cell.freeze_until)}</span>` : ""}
      </div>`;
  }

  const entHtml = entShort
    ? `<div class="ch-entity-meta${isMultiEntity ? " is-multi" : ""}" title="归属主体：${esc(entFull)}">${esc(entShort)}</div>`
    : "";

  return `
    <td class="col-center ${isHit ? "app-ch-cell-hit" : ""}">
      <div class="ch-cell-stack">
        <div class="ch-cell-badge app-open-link ${statusBadgeClass(dispGroup)}" data-id="${cell.id}" data-ch="${esc(chKey)}" data-ch-popover="${esc(tip)}">
          <span>${esc(badgeText)}</span>
          ${hasInfo ? '<span class="ch-info-dot"></span>' : ""}
        </div>
        ${subHtml}
        ${entHtml}
      </div>
    </td>`;
}

function renderAppCodeCell(appCode) {
  const val = String(appCode || "").trim();
  if (!val) return '<span class="muted">-</span>';
  return `<span class="appcode-tag mono">${esc(val)}</span>`;
}

function renderGroupedTable(data) {
  const actionLabel = hasPerm("apps_edit") ? "编辑" : "查看";
  const pq = data.parsed_query || null;
  const hitChannels = new Set();
  if (pq) {
    if (pq.channel) hitChannels.add(pq.channel);
    if (pq.base_channel) hitChannels.add(pq.base_channel);
  }
  const rowsHtml = data.items
    .map((g) => {
      const isMultiEntity = (g.entities || []).length > 1;
      const chCells = MAIN_CH_COLS.map((c) => renderGroupedCell(g.channels[c.key], c.key, hitChannels.has(c.key), isMultiEntity)).join("");
      const otherHtml = (g.other_channels || []).length
        ? `<div class="other-ch-list">${g.other_channels
            .map((oc) => {
              const ocDisp = oc.display_status || oc.listing_status || "未填";
              const ocGroup = oc.display_status_group || oc.status_group;
              const ocPend = oc.pending_short ? `+${oc.pending_short}` : "";
              const ocEnt = oc.entity_short ? `(${oc.entity_short})` : "";
              const ocVer = oc.online_version_label || oc.compact_version_text || "";
              const ocTip = [
                oc.app_name ? `${oc.channel_label}名称: ${oc.app_name}` : "",
                oc.entity_full || oc.entity_short ? `归属主体: ${oc.entity_full || oc.entity_short}` : "",
                oc.status_version_text ? `状态版本: ${oc.status_version_text}` : `${oc.channel_label}: ${ocDisp}`,
                oc.reason,
              ].filter(Boolean).join("\n");
              return `<span class="other-ch-pill app-open-link ${statusBadgeClass(ocGroup)} ${hitChannels.has(oc.channel) ? "app-ch-cell-hit" : ""}" data-id="${oc.id}" data-ch="${esc(oc.channel)}" data-ch-popover="${esc(ocTip)}">${esc(oc.channel_label)}${esc(ocEnt)}: ${esc(ocDisp)}${esc(ocPend)}${ocVer && !ocPend ? ` ${esc(ocVer)}` : ""}</span>`;
            })
            .join("")}</div>`
        : '<span class="muted">-</span>';

      const chNames = Array.isArray(g.channel_names) ? g.channel_names : [];
      const chNamesTip = chNames.length
        ? chNames.map((cn) => `${cn.channel_label}：${cn.app_name}`).join("\n")
        : (g.app_name || "");
      const diffNames = Array.isArray(g.diff_channel_names) ? g.diff_channel_names : [];
      const visibleDiffs = diffNames.slice(0, 3);
      const hiddenDiffCount = Math.max(0, diffNames.length - visibleDiffs.length);
      const diffNamesHtml = diffNames.length
        ? `<div class="appname-diff-list">
             ${visibleDiffs
               .map(
                 (d) => `
                   <div class="appname-diff-item" title="${esc(`${d.channel_text}：${d.app_name}`)}">
                     <span class="appname-diff-ch">${esc(d.channel_text)}</span>
                     <span class="appname-diff-val">${esc(d.app_name)}</span>
                   </div>`
               )
               .join("")}
             ${hiddenDiffCount > 0 ? `<div class="appname-diff-more" title="${esc(chNamesTip)}">+${hiddenDiffCount} 个渠道别名</div>` : ""}
           </div>`
        : "";
      return `
        <tr>
          <td>${renderAppCodeCell(g.app_code)}</td>
          <td class="appname-col">
            <a href="javascript:void(0)" class="app-open-link appname-main" data-id="${g.primary_id}" title="${esc(chNamesTip)}">${esc(g.app_name)}</a>
            ${diffNamesHtml}
          </td>
          <td class="pkg-col mono" title="${esc(g.package_name || "")}">${esc(g.package_name || "-")}</td>
          <td style="white-space:nowrap;"><span class="badge st-gray">${esc(g.sheet_name)}</span></td>
          <td style="white-space:nowrap;" title="${esc((g.entities || []).join(" / ") || "-")}">${esc((g.entities || []).join(" / ") || "-")}</td>
          ${chCells}
          <td>${otherHtml}</td>
          <td class="col-right">
            <button class="btn btn-xs ${hasPerm("apps_edit") ? "btn-primary" : ""} app-open-link" data-id="${g.primary_id}">${actionLabel}</button>
          </td>
        </tr>`;
    })
    .join("");

  return `
    <table>
      <thead>
        <tr>
          <th>AppCode</th>
          <th>App名称</th>
          <th>包名</th>
          <th>品类</th>
          <th>主体</th>
          <th class="col-center">vivo</th>
          <th class="col-center">OPPO</th>
          <th class="col-center">荣耀</th>
          <th class="col-center">华为</th>
          <th class="col-center">鸿蒙</th>
          <th class="col-center">小米</th>
          <th>其他 / 信息流</th>
          <th class="col-right">操作</th>
        </tr>
      </thead>
      <tbody>
        ${rowsHtml || '<tr><td colspan="13" class="muted" style="text-align:center;padding:36px;">暂无匹配的 APP 记录</td></tr>'}
      </tbody>
    </table>`;
}

function renderFlatTable(data) {
  const actionLabel = hasPerm("apps_edit") ? "编辑" : "查看";
  const rowsHtml = data.items
    .map((r) => {
      const checked = selectedIds.has(r.id) ? "checked" : "";
      const reasonTxt = r.rectify_reason || r.reject_reason || "";
      return `
        <tr>
          ${hasPerm("apps_edit") ? `<td><input type="checkbox" class="app-row-chk" data-id="${r.id}" ${checked} /></td>` : ""}
          <td>${renderAppCodeCell(r.app_code)}</td>
          <td class="appname-col">
            <a href="javascript:void(0)" class="app-open-link" data-id="${r.id}" data-ch="${esc(r.channel)}" style="font-weight:600;color:var(--text);text-decoration:none;">${esc(r.app_name)}</a>
          </td>
          <td class="pkg-col mono" title="${esc(r.package_name || "")}">${esc(r.package_name || "-")}</td>
          <td><span class="badge st-gray">${esc(r.sheet_name)}</span></td>
          <td>${esc(r.entity_short || "-")}</td>
          <td><b>${esc(r.channel_label || r.channel)}</b></td>
          <td>
            <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
              <span class="badge ${statusBadgeClass(r.display_status_group || r.status_group)}">${esc(r.display_status || r.listing_status || "未填写")}${r.pending_status && r.online_version_label ? ` ${esc(r.online_version_label)}` : ""}</span>
              ${r.pending_status ? `<span class="badge ${r.pending_status === "审核不通过" ? "st-red" : "st-blue"} mono">${esc(r.pending_status)}${r.pending_version_label ? ` ${esc(r.pending_version_label)}` : ""}</span>` : ""}
              ${!r.pending_status && r.status_version_text ? `<span class="badge st-gray mono">${esc(r.status_version_text)}</span>` : ""}
              ${r.freeze_until ? `<span class="badge st-purple mono" title="冻结截止日期">${icon("snowflake", 11)}<span>冻结至 ${esc(r.freeze_until)}</span></span>` : ""}
            </div>
          </td>
          <td title="${esc(r.promo_reason_tip || "")}">
            ${r.promo_status
              ? `<span class="badge ${r.promo_level === "active" ? "st-green" : (r.promo_level === "blocked" ? "st-red" : "st-gray")}">${esc(r.promo_status)}</span>`
              : '<span class="muted">-</span>'}
          </td>
          <td class="text-ellipsis" title="${esc(reasonTxt)}">${esc(reasonTxt || "-")}</td>
          <td class="col-right"><button class="btn btn-xs ${hasPerm("apps_edit") ? "btn-primary" : ""} app-open-link" data-id="${r.id}" data-ch="${esc(r.channel)}">${actionLabel}</button></td>
        </tr>`;
    })
    .join("");

  return `
    <table>
      <thead>
        <tr>
          ${hasPerm("apps_edit") ? `<th style="width:36px;"><input type="checkbox" id="appChkAll" aria-label="全选本页" /></th>` : ""}
          <th>AppCode</th>
          <th>App名称</th>
          <th>包名</th>
          <th>品类</th>
          <th>主体</th>
          <th>渠道</th>
          <th>上架状态</th>
          <th>推广/投放</th>
          <th>驳回 / 整改原因</th>
          <th class="col-right">操作</th>
        </tr>
      </thead>
      <tbody>
        ${rowsHtml || `<tr><td colspan="${hasPerm("apps_edit") ? 11 : 10}" class="muted" style="text-align:center;padding:36px;">暂无匹配的 APP 上架记录</td></tr>`}
      </tbody>
    </table>`;
}

export async function renderApps(container, params = {}) {
  const keys = ["q", "entity_id", "sheet_name", "sheet_type", "channel", "status_group", "promo_status"];
  if (Object.keys(params).length) {
    for (const k of keys) {
      if (params[k] !== undefined) appQuery[k] = params[k];
      else if (params.reset) appQuery[k] = k === "sheet_type" ? "商店" : "";
    }
    if (params.has_freeze !== undefined) appQuery.has_freeze = Boolean(params.has_freeze);
    if (params.viewMode) viewMode = params.viewMode;
    appQuery.page = 1;
  }

  const meta = await ensureFilters();
  const qs = buildSearchParams();
  const endpoint = viewMode === "grouped" ? `./api/apps/grouped?${qs.toString()}` : `./api/apps?${qs.toString()}`;
  const data = await api(endpoint);

  const groupChips = Object.entries(data.group_counts || {})
    .map(
      ([grp, cnt]) =>
        `<button class="filter-pill ${appQuery.status_group === grp ? "active" : ""}" data-quick-group="${esc(grp)}"><span class="pill-label">${esc(grp)}</span><span class="pill-count">${cnt}</span></button>`
    )
    .join("");

  const totalItems = data.total || 0;
  const totalPages = Math.max(1, Math.ceil(totalItems / appQuery.page_size));
  const tableHtml = viewMode === "grouped" ? renderGroupedTable(data) : renderFlatTable(data);

  const statSummary = viewMode === "grouped"
    ? `聚合 App <b>${data.total_apps}</b> 款 · 独立 AppCode <b style="color:var(--primary)">${data.unique_app_codes}</b> 个 · 渠道记录 <b>${data.total_listings}</b> 条 · 默认按 AppCode 倒排`
    : `渠道明细 <b>${data.total}</b> 条 · 独立 AppCode <b style="color:var(--primary)">${data.unique_app_codes}</b> 个 · 默认按 AppCode 倒排`;

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">APP 上架状态总表</h2>
        <div class="section-sub">${statSummary}</div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <div class="view-switch">
          <button class="btn btn-sm ${viewMode === "grouped" ? "btn-primary" : ""}" id="modeGroupedBtn">按 App 全渠道同行</button>
          <button class="btn btn-sm ${viewMode === "flat" ? "btn-primary" : ""}" id="modeFlatBtn">按渠道明细展开</button>
        </div>
        <button type="button" class="btn btn-sm" id="appsExportCsvBtn">${icon("download", 13)}<span>导出 CSV</span></button>
        <button type="button" class="btn btn-sm btn-primary" id="appsExportXlsxBtn">${icon("download", 13)}<span>导出表格 (.xlsx)</span></button>
        ${hasPerm("apps_edit") && viewMode === "flat" ? `<button class="btn btn-sm" id="batchAppBtn" ${selectedIds.size ? "" : "disabled"}>批量修改 (${selectedIds.size})</button>` : ""}
      </div>
    </div>

    <div class="filter-bar">
      <input type="text" id="appSearchQ" value="${esc(appQuery.q)}" placeholder="搜 AppCode / 96046-vivo / App名称 / 包名（回车检索）..." style="min-width:265px;" />
      <select id="appEntitySel" style="max-width:170px;" aria-label="主体筛选">
        <option value="">全部主体</option>
        ${meta.entities.map((e) => `<option value="${e.id}" ${String(appQuery.entity_id) === String(e.id) ? "selected" : ""}>${esc(e.short_name || e.full_name)} (${e.count})</option>`).join("")}
      </select>
      <select id="appSheetSel" style="max-width:165px;" aria-label="品类筛选">
        <option value="">全部品类 (${meta.sheets.length})</option>
        ${meta.sheets.map((s) => `<option value="${esc(s.sheet_name)}" ${appQuery.sheet_name === s.sheet_name ? "selected" : ""}>${esc(s.sheet_name)} (${s.count})</option>`).join("")}
      </select>
      <select id="appTypeSel" aria-label="应用类型">
        <option value="">商店+信息流</option>
        <option value="商店" ${appQuery.sheet_type === "商店" ? "selected" : ""}>仅应用商店</option>
        <option value="信息流" ${appQuery.sheet_type === "信息流" ? "selected" : ""}>仅信息流</option>
      </select>
      <select id="appChannelSel" aria-label="渠道筛选">
        <option value="">全部渠道</option>
        ${meta.channels.map((c) => `<option value="${esc(c.channel)}" ${appQuery.channel === c.channel ? "selected" : ""}>${esc(c.label)} (${c.count})</option>`).join("")}
      </select>
      <select id="appGroupSel" aria-label="状态大类">
        <option value="">全部状态大类</option>
        ${meta.status_groups.map((g) => `<option value="${esc(g.status_group)}" ${appQuery.status_group === g.status_group ? "selected" : ""}>${esc(g.status_group)} (${g.count})</option>`).join("")}
      </select>
      <label class="check-inline">
        <input type="checkbox" id="appFreezeChk" ${appQuery.has_freeze ? "checked" : ""} />
        <span>有冻结时间</span>
      </label>
      <button class="btn btn-sm" id="appResetBtn">${icon("rotateCcw", 13)}<span>重置</span></button>
    </div>

    ${
      data.parsed_query
        ? `<div class="app-compound-hint">
             <span class="badge st-blue">复合检索识别</span>
             <span>AppCode：<b class="mono">${esc(data.parsed_query.app_code)}</b></span>
             <span>·</span>
             <span>目标渠道：<b>${esc(data.parsed_query.label || data.parsed_query.channel)}</b>${data.parsed_query.raw_suffix && data.parsed_query.raw_suffix !== data.parsed_query.channel ? ` <span class="muted mono">(${esc(data.parsed_query.raw_suffix)})</span>` : ""}</span>
             ${data.parsed_query.is_feed ? `<span class="badge st-gray">已自动包含信息流数据</span>` : ""}
           </div>`
        : ""
    }

    <div class="pill-bar">
      <span class="pill-bar-prefix">状态速筛</span>
      <button class="filter-pill ${appQuery.status_group === "" ? "active" : ""}" data-quick-group=""><span class="pill-label">全部</span></button>
      ${groupChips}
    </div>

    <div class="card card-flush">
      <div class="table-wrap">${tableHtml}</div>
      <div class="pagination">
        <div class="muted">第 <b>${appQuery.page}</b> / ${totalPages} 页（共 ${totalItems} ${viewMode === "grouped" ? "款 App" : "条记录"}）</div>
        <div style="display:flex;gap:6px;">
          <button class="btn btn-sm" id="appPrevBtn" ${appQuery.page <= 1 ? "disabled" : ""}>上一页</button>
          <button class="btn btn-sm" id="appNextBtn" ${appQuery.page >= totalPages ? "disabled" : ""}>下一页</button>
        </div>
      </div>
    </div>
  `;

  const reload = () => renderApps(container);
  const applyFromInputs = () => {
    appQuery.q = container.querySelector("#appSearchQ").value.trim();
    appQuery.entity_id = container.querySelector("#appEntitySel").value;
    appQuery.sheet_name = container.querySelector("#appSheetSel").value;
    appQuery.sheet_type = container.querySelector("#appTypeSel").value;
    appQuery.channel = container.querySelector("#appChannelSel").value;
    appQuery.status_group = container.querySelector("#appGroupSel").value;
    appQuery.has_freeze = container.querySelector("#appFreezeChk").checked;
    appQuery.page = 1;
    reload();
  };

  container.querySelector("#modeGroupedBtn").addEventListener("click", () => {
    if (viewMode !== "grouped") { viewMode = "grouped"; appQuery.page = 1; reload(); }
  });
  container.querySelector("#modeFlatBtn").addEventListener("click", () => {
    if (viewMode !== "flat") { viewMode = "flat"; appQuery.page = 1; reload(); }
  });

  const buildExportUrl = (fmt) => {
    const expQs = buildSearchParams();
    expQs.delete("page");
    expQs.delete("page_size");
    expQs.set("mode", viewMode === "flat" ? "flat" : "grouped");
    expQs.set("format", fmt);
    return `./api/apps/export?${expQs.toString()}`;
  };
  container.querySelector("#appsExportCsvBtn")?.addEventListener("click", (e) => {
    downloadFile(buildExportUrl("csv"), `app_status_${viewMode}.csv`, e.currentTarget);
  });
  container.querySelector("#appsExportXlsxBtn")?.addEventListener("click", (e) => {
    downloadFile(buildExportUrl("xlsx"), `app_status_${viewMode}.xlsx`, e.currentTarget);
  });

  container.querySelector("#appSearchQ").addEventListener("keydown", (e) => {
    if (e.key === "Enter") applyFromInputs();
  });
  ["#appEntitySel", "#appSheetSel", "#appTypeSel", "#appChannelSel", "#appGroupSel", "#appFreezeChk"].forEach((sel) => {
    container.querySelector(sel)?.addEventListener("change", applyFromInputs);
  });
  container.querySelector("#appResetBtn").addEventListener("click", () => {
    appQuery = { q: "", entity_id: "", sheet_name: "", sheet_type: "商店", channel: "", status_group: "", promo_status: "", has_freeze: false, page: 1, page_size: 50 };
    selectedIds.clear();
    reload();
  });

  container.querySelectorAll("[data-quick-group]").forEach((btn) => {
    btn.addEventListener("click", () => {
      appQuery.status_group = btn.dataset.quickGroup;
      appQuery.page = 1;
      reload();
    });
  });

  container.querySelector("#appPrevBtn").addEventListener("click", () => {
    if (appQuery.page > 1) { appQuery.page--; reload(); }
  });
  container.querySelector("#appNextBtn").addEventListener("click", () => {
    if (appQuery.page < totalPages) { appQuery.page++; reload(); }
  });

  container.querySelectorAll(".app-open-link").forEach((el) => {
    el.addEventListener("click", () => openGroupChannelDrawer(el.dataset.id, reload, el.dataset.ch || ""));
  });

  container.querySelectorAll(".app-row-chk").forEach((chk) => {
    chk.addEventListener("change", () => {
      const id = Number(chk.dataset.id);
      if (chk.checked) selectedIds.add(id);
      else selectedIds.delete(id);
      const b = container.querySelector("#batchAppBtn");
      if (b) {
        b.disabled = selectedIds.size === 0;
        b.textContent = `批量修改 (${selectedIds.size})`;
      }
    });
  });

  container.querySelector("#appChkAll")?.addEventListener("change", (ev) => {
    const checked = ev.target.checked;
    container.querySelectorAll(".app-row-chk").forEach((chk) => {
      chk.checked = checked;
      const id = Number(chk.dataset.id);
      if (checked) selectedIds.add(id);
      else selectedIds.delete(id);
    });
    const b = container.querySelector("#batchAppBtn");
    if (b) {
      b.disabled = selectedIds.size === 0;
      b.textContent = `批量修改 (${selectedIds.size})`;
    }
  });

  container.querySelector("#batchAppBtn")?.addEventListener("click", () => {
    const m = openModal(`批量修改已选 ${selectedIds.size} 条 APP`, `
      <div class="form-row">
        <label>目标上架状态（留空不改）</label>
        <input type="text" list="batchPresetList" id="batchStatusInp" placeholder="如：已上架 / 需整改 / 驳回" />
        <datalist id="batchPresetList">${LISTING_STATUS_PRESETS.map((s) => `<option value="${esc(s)}"></option>`).join("")}</datalist>
      </div>
      <div class="form-row"><label>推广状态（留空不改）</label><input type="text" id="batchPromoInp" placeholder="如：投放中 / 暂停" /></div>
      <div class="form-row"><label>统一整改/下架原因（留空不改）</label><textarea rows="2" id="batchReasonInp"></textarea></div>
      <div style="display:flex;justify-content:flex-end;margin-top:12px;">
        <button class="btn btn-primary" id="confirmBatchBtn">确认批量保存</button>
      </div>
    `);
    m.querySelector("#confirmBatchBtn").addEventListener("click", async () => {
      const payload = { ids: Array.from(selectedIds) };
      const st = m.querySelector("#batchStatusInp").value.trim();
      const pr = m.querySelector("#batchPromoInp").value.trim();
      const rs = m.querySelector("#batchReasonInp").value.trim();
      if (st) payload.listing_status = st;
      if (pr) payload.promo_status = pr;
      if (rs) payload.rectify_reason = rs;
      try {
        await api("./api/apps/batch-update", { method: "POST", body: payload });
        selectedIds.clear();
        closeModal();
        toast("批量更新已完成", "ok");
        reload();
      } catch (e) {
        toast(e.message, "err");
      }
    });
  });
}
