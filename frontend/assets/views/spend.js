import { api, closeModal, downloadFile, esc, getAllowedSpendChannels, hasPerm, navigateTo, openDrawer, openModal, state, statusBadgeClass, toast } from "../api.js";
import { icon } from "../icons.js?v=20261204a";

let spChannel = "";
let spChannelInitialized = false;
let spStartDate = "";
let spEndDate = "";
let spAccountId = "";
let spQuery = "";
let spGroupBy = "detail"; // detail | account
let spSortBy = "cost_desc";
let spBalancePanelExpanded = false;

export function invalidateClientSpendCache() {
  spChannel = "";
  spChannelInitialized = false;
  spAccountId = "";
}

function toFen(val) {
  return Math.round(Number(val || 0) * 100);
}

function fromFen(fen) {
  return Number(fen || 0) / 100;
}

function fmtMoney(val) {
  const num = Number(val || 0);
  return `¥${num.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function fmtInt(val) {
  return Number(val || 0).toLocaleString("zh-CN");
}

function channelBadgeClass(ch) {
  const c = String(ch || "").toLowerCase();
  if (c === "oppo") return "st-green";
  if (c === "vivo") return "st-blue";
  if (c === "huawei") return "st-red";
  if (c === "rongyao") return "st-purple";
  if (c === "xiaomi") return "st-amber";
  return "st-gray";
}

function openRenameSpendAccountModal(accId, currentName, currentNotes, onSaved) {
  const m = openModal("修改代理账号名称", `
    <div class="form-row" style="margin-bottom:10px;">
      <label for="spRenameNameInp">代理账号自定义名称</label>
      <input type="text" id="spRenameNameInp" value="${esc(currentName || "")}" placeholder="例如：主体A-vivo主力 / demo_account" />
    </div>
    <div class="form-row" style="margin-bottom:14px;">
      <label for="spRenameNotesInp">备注说明（可选）</label>
      <input type="text" id="spRenameNotesInp" value="${esc(currentNotes || "")}" placeholder="填写代理主体或负责人备注..." />
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;">
      <button type="button" class="btn" id="spRenameCancelBtn">取消</button>
      <button type="button" class="btn btn-primary" id="spRenameSaveBtn">保存名称</button>
    </div>
  `);
  m.querySelector("#spRenameCancelBtn")?.addEventListener("click", () => closeModal());
  const doSave = async () => {
    const newName = m.querySelector("#spRenameNameInp").value.trim();
    const newNotes = m.querySelector("#spRenameNotesInp").value.trim();
    if (!newName) {
      toast("账号名称不能为空", "err");
      return;
    }
    const btn = m.querySelector("#spRenameSaveBtn");
    btn.disabled = true;
    btn.textContent = "保存中...";
    try {
      await api(`./api/spend/accounts/${accId}`, {
        method: "PATCH",
        body: { account_name: newName, notes: newNotes },
      });
      closeModal();
      toast(`已更名为「${newName}」`, "ok");
      invalidateClientSpendCache();
      if (typeof onSaved === "function") await onSaved();
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.textContent = "保存名称";
    }
  };
  m.querySelector("#spRenameSaveBtn")?.addEventListener("click", doSave);
  m.querySelector("#spRenameNameInp")?.addEventListener("keydown", (e) => { if (e.key === "Enter") doSave(); });
}

function getCnDateOffset(daysAgo) {
  const d = new Date(Date.now() + 8 * 3600 * 1000 - daysAgo * 86400 * 1000);
  return d.toISOString().slice(0, 10);
}

function fmtRangeTag(s, e) {
  if (!s && !e) return "";
  if (s === e) return s;
  if (s && e && s.slice(0, 4) === e.slice(0, 4)) return `${s.slice(5)}~${e.slice(5)}`;
  return `${s || ""}~${e || ""}`;
}

function sortHeaderHtml(label, ascKey, descKey, alignRight = false) {
  const isDesc = spSortBy === descKey || (descKey === "date_desc" && spSortBy === "latest");
  const isAsc = spSortBy === ascKey;
  const sortIcon = isDesc ? icon("sortDesc", 12) : isAsc ? icon("sortAsc", 12) : icon("sortBoth", 12);
  const nextSort = isDesc ? ascKey : descKey;
  const alignCls = alignRight ? " col-right" : "";
  return `<th class="sp-sort-th${alignCls}" data-sort="${esc(nextSort)}" style="cursor:pointer;user-select:none;white-space:nowrap;" title="点击切换排序"><span style="display:inline-flex;align-items:center;gap:3px;"><span>${label}</span><span style="color:${isDesc || isAsc ? "var(--primary)" : "var(--text-subtle)"};display:inline-flex;align-items:center;">${sortIcon}</span></span></th>`;
}

async function openAppTrendDrawer(channel, pkg, appName, startDate, endDate) {
  const title = `${appName || pkg} · 分日分账户消耗趋势`;
  const body = openDrawer(title, `${startDate} ~ ${endDate}（按日期倒序）`, '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>加载中...</span></div>');
  try {
    const qs = new URLSearchParams({ channel, start_date: startDate, end_date: endDate });
    if (pkg) qs.set("package_name", pkg);
    else qs.set("app_name", appName);
    const data = await api(`./api/spend/app-trend?${qs.toString()}`);
    const rowsHtml = (data.items || [])
      .map((it) => `
        <tr>
          <td class="mono" style="white-space:nowrap;">${esc(it.stat_date)}</td>
          <td><b>${esc(it.account_name)}</b></td>
          <td>
            <div style="font-size:12px;">${esc(it.sub_owner_name || "-")}</div>
            <div class="muted mono" style="font-size:10.5px;">ID: ${esc(it.sub_owner_id)}</div>
          </td>
          <td style="font-size:12px;">${esc(it.entity_name || "-")}</td>
          <td class="mono col-right" style="color:var(--red);font-weight:700;">${fmtMoney(it.cost_yuan)}</td>
          <td class="mono col-right">${fmtInt(it.download)}</td>
          <td class="mono col-right">${it.download > 0 ? fmtMoney(it.download_price_yuan) : "-"}</td>
          <td class="mono col-right">${fmtInt(it.expose)}</td>
          <td class="mono col-right">${fmtInt(it.click)}</td>
        </tr>`)
      .join("");
    body.innerHTML = `
      <div class="card card-flush">
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>日期</th><th>代理账号</th><th>投放子账号</th><th>主体公司</th><th class="col-right">消耗</th><th class="col-right">下载</th><th class="col-right">下载单价</th><th class="col-right">曝光</th><th class="col-right">点击</th></tr>
            </thead>
            <tbody>${rowsHtml || '<tr><td colspan="9" class="muted" style="text-align:center;padding:24px;">该区间暂无明细数据</td></tr>'}</tbody>
          </table>
        </div>
      </div>`;
  } catch (e) {
    body.innerHTML = `<div style="color:var(--red);">加载失败：${esc(e.message)}</div>`;
  }
}

export async function renderSpend(container, params = {}) {
  if (!hasPerm("spend")) {
    container.innerHTML = `
      <div class="no-access-card">
        <div class="no-access-icon">${icon("lock", 22)}</div>
        <h3 style="margin:0 0 8px;">消耗报表已归入管理权限</h3>
        <p class="muted" style="margin:0 0 18px;">多渠道消耗数据、转化出价与明细导出属于敏感管理数据，仅限已开通「消耗报表」权限的授权账号查看。</p>
        <button class="btn btn-primary" id="spendGoLoginBtn">${icon("logIn", 14)}<span>登录授权账号</span></button>
      </div>
    `;
    container.querySelector("#spendGoLoginBtn")?.addEventListener("click", () => {
      if (typeof state.showLoginScreen === "function") state.showLoginScreen();
    });
    return;
  }

  const allowedChs = getAllowedSpendChannels();
  if (!allowedChs.length) {
    container.innerHTML = `
      <div class="no-access-card">
        <div class="no-access-icon">${icon("lock", 22)}</div>
        <h3 style="margin:0 0 8px;">尚未分配可查看的消耗渠道</h3>
        <p class="muted" style="margin:0;">当前账号已开通消耗报表模块，但尚未配置具体可见渠道范围，请联系超级管理员在「用户与权限」中勾选对应渠道。</p>
      </div>
    `;
    return;
  }

  if (params.channel !== undefined) {
    const reqCh = String(params.channel || "").trim().toLowerCase();
    if (!reqCh || allowedChs.includes(reqCh)) {
      spChannel = reqCh;
      spChannelInitialized = true;
    }
  }
  if (!spChannelInitialized) {
    spChannel = allowedChs[0] || "";
    spChannelInitialized = true;
  } else if (spChannel && !allowedChs.includes(spChannel)) {
    spChannel = allowedChs[0] || "";
    spAccountId = "";
  }
  if (allowedChs.length === 1) {
    spChannel = allowedChs[0];
  }

  if (!spStartDate || !spEndDate) {
    spStartDate = getCnDateOffset(0);
    spEndDate = getCnDateOffset(0);
  }
  if (!["detail", "account"].includes(spGroupBy)) {
    spGroupBy = "detail";
  }

  if (spSortBy === "cash_desc" || spSortBy === "cash_asc") {
    spSortBy = "cost_desc";
  }

  const qs = new URLSearchParams();
  if (spChannel) qs.set("channel", spChannel);
  if (spStartDate) qs.set("start_date", spStartDate);
  if (spEndDate) qs.set("end_date", spEndDate);
  if (spAccountId) qs.set("account_id", spAccountId);
  if (spQuery) qs.set("q", spQuery);
  qs.set("group_by", spGroupBy);
  qs.set("sort_by", spSortBy);

  const data = await api(`./api/spend/summary?${qs.toString()}`);
  const dr = data.date_range || {};

  const byCh = data.by_channel || [];
  const totalAllChannels = byCh.reduce((acc, c) => acc + Number(c.cost_yuan || 0), 0);
  const totalAccAll = byCh.reduce((acc, c) => acc + Number(c.account_count || 0), 0);

  const chCardsList = [];
  if (byCh.length > 1) {
    chCardsList.push(
      `<div class="sp-ch-pill ${spChannel === "" ? "active" : ""}" data-sp-ch="" role="button" tabindex="0">
         <span class="sp-ch-pill-name">全部渠道</span>
         <span class="mono sp-ch-pill-amt">${fmtMoney(totalAllChannels)}</span>
         <span class="sp-ch-pill-cnt">${totalAccAll}账号</span>
       </div>`
    );
  }
  byCh.forEach((c) => {
    const isSel = spChannel === c.channel;
    chCardsList.push(`
      <div class="sp-ch-pill ${isSel ? "active" : ""}" data-sp-ch="${esc(c.channel)}" role="button" tabindex="0">
        <span class="sp-ch-pill-name">${esc(c.label)}</span>
        <span class="mono sp-ch-pill-amt ${c.cost_yuan > 0 ? "" : "zero"}">${fmtMoney(c.cost_yuan)}</span>
        <span class="sp-ch-pill-cnt ${c.account_count ? "ready" : ""}">${c.account_count ? `${c.account_count}账号` : "待接入"}</span>
      </div>`);
  });
  const chCardsHtml = chCardsList.join("");

  const accOpts = (data.by_account || [])
    .map((a) => `<option value="${a.account_id}" ${String(spAccountId) === String(a.account_id) ? "selected" : ""}>${esc(a.account_name)} (${fmtMoney(a.cost_yuan)})</option>`)
    .join("");

  const expQs = new URLSearchParams();
  if (spChannel) expQs.set("channel", spChannel);
  if (spStartDate) expQs.set("start_date", spStartDate);
  if (spEndDate) expQs.set("end_date", spEndDate);
  if (spAccountId !== "" && spAccountId !== null && spAccountId !== undefined) expQs.set("account_id", String(spAccountId));
  if (spQuery) expQs.set("q", spQuery);
  if (spSortBy) expQs.set("sort_by", spSortBy);
  const exportCsvUrl = `./api/spend/export?${expQs.toString()}`;
  const exportXlsxUrl = `./api/spend/export-xlsx?${expQs.toString()}`;

  const kpi = data.kpi || {};
  const allAccounts = data.by_account || [];
  const chOrder = ["oppo", "vivo", "rongyao"];
  const accByCh = new Map();
  allAccounts.forEach((a) => {
    const cKey = String(a.channel || "").toLowerCase();
    if (!accByCh.has(cKey)) accByCh.set(cKey, []);
    accByCh.get(cKey).push(a);
  });
  const orderedChKeys = [
    ...chOrder.filter((c) => accByCh.has(c)),
    ...[...accByCh.keys()].filter((c) => !chOrder.includes(c)),
  ];

  let agencyBalCardHtml = "";
  if (allAccounts.length) {
    let grandAgFen = 0;
    let grandSubFen = 0;
    let grandTotFen = 0;
    let grandSubCnt = 0;
    let grandPosCnt = 0;
    const panelRows = [];

    orderedChKeys.forEach((cKey) => {
      const chAccs = [...(accByCh.get(cKey) || [])].sort(
        (x, y) => toFen(y.total_balance_yuan) - toFen(x.total_balance_yuan) || x.account_id - y.account_id
      );
      let chAgFen = 0;
      let chSubFen = 0;
      let chTotFen = 0;
      let chSubCnt = 0;
      let chPosCnt = 0;
      let chLabel = cKey;
      chAccs.forEach((a) => {
        chLabel = a.channel_label || cKey;
        const agFen = toFen(a.agency_balance_yuan);
        const subFen = toFen(a.sub_balance_yuan);
        const totFen = toFen(a.total_balance_yuan != null ? a.total_balance_yuan : fromFen(agFen + subFen));
        const subCnt = Number(a.sub_balance_count || 0);
        const posCnt = Number(a.sub_positive_count || 0);
        chAgFen += agFen;
        chSubFen += subFen;
        chTotFen += totFen;
        chSubCnt += subCnt;
        chPosCnt += posCnt;
        const isSel = String(spAccountId) === String(a.account_id);
        panelRows.push(`
          <tr class="sp-agency-quick-row ${isSel ? "is-selected" : ""}" data-acc-id="${a.account_id}" title="点击${isSel ? "取消筛选" : "只看该代理户"}">
            <td><span class="badge ${channelBadgeClass(a.channel)}">${esc(chLabel)}</span></td>
            <td><b>${esc(a.account_name)}</b>${isSel ? ' <span class="badge st-blue">当前筛选</span>' : ""}</td>
            <td class="mono muted" style="font-size:11.5px;">${esc(a.owner_id || "-")}</td>
            <td class="mono col-right" style="color:var(--primary);font-weight:600;">${a.has_agency_balance !== false ? fmtMoney(fromFen(agFen)) : "-"}</td>
            <td class="mono col-right">${fmtMoney(fromFen(subFen))}</td>
            <td class="mono col-right" style="font-weight:700;">${fmtMoney(fromFen(totFen))}</td>
            <td class="mono col-right muted">${fmtInt(posCnt)} / ${fmtInt(subCnt)}</td>
            <td class="mono muted" style="font-size:11.5px;white-space:nowrap;">${esc(a.balance_synced_at || a.last_sync_at || "未同步")}</td>
          </tr>`);
      });

      grandAgFen += chAgFen;
      grandSubFen += chSubFen;
      grandTotFen += chTotFen;
      grandSubCnt += chSubCnt;
      grandPosCnt += chPosCnt;

      if (orderedChKeys.length > 1 || chAccs.length > 1) {
        panelRows.push(`
          <tr class="sp-agency-subtotal-row">
            <td colspan="3">${esc(chLabel)} 小计（${chAccs.length} 个代理户）</td>
            <td class="mono col-right" style="color:var(--primary);">${fmtMoney(fromFen(chAgFen))}</td>
            <td class="mono col-right">${fmtMoney(fromFen(chSubFen))}</td>
            <td class="mono col-right">${fmtMoney(fromFen(chTotFen))}</td>
            <td class="mono col-right muted">${fmtInt(chPosCnt)} / ${fmtInt(chSubCnt)}</td>
            <td></td>
          </tr>`);
      }
    });

    const bodyHtml = spBalancePanelExpanded
      ? `
        <div class="table-wrap">
          <table class="sp-agency-bal-table">
            <thead>
              <tr>
                <th>渠道</th>
                <th>代理账号</th>
                <th>ownerId / UUID</th>
                <th class="col-right">二代户余额</th>
                <th class="col-right">子账户余额</th>
                <th class="col-right">总余额</th>
                <th class="col-right">去重子户（有余额 / 总数）</th>
                <th>余额同步时间</th>
              </tr>
            </thead>
            <tbody>${panelRows.join("")}</tbody>
            <tfoot>
              <tr class="sp-agency-grand-row">
                <td colspan="3">全部合计（${allAccounts.length} 个代理户）</td>
                <td class="mono col-right" style="color:var(--primary);">${fmtMoney(fromFen(grandAgFen))}</td>
                <td class="mono col-right">${fmtMoney(fromFen(grandSubFen))}</td>
                <td class="mono col-right">${fmtMoney(fromFen(grandTotFen))}</td>
                <td class="mono col-right">${fmtInt(grandPosCnt)} / ${fmtInt(grandSubCnt)}</td>
                <td></td>
              </tr>
            </tfoot>
          </table>
        </div>`
      : "";

    agencyBalCardHtml = `
      <div class="card card-flush sp-agency-bal-card">
        <div class="sp-agency-bal-head ${spBalancePanelExpanded ? "" : "is-collapsed"}">
          <div class="sp-agency-bal-title-wrap">
            <span class="sp-agency-bal-title">分渠道代理户余额明细</span>
            <span class="sp-agency-bal-sub">逐户展示二代户余额与去重子账户余额，总余额 = 二代户 + 子账户（点击任意代理户行可筛选下方明细）</span>
          </div>
          <div class="sp-agency-bal-actions">
            ${spAccountId ? '<button type="button" class="btn btn-xs sp-clear-acc-btn">查看全部代理户</button>' : ""}
            <button type="button" class="btn btn-xs" id="spAgencyBalToggle">${spBalancePanelExpanded ? "收起明细" : "展开明细"}</button>
          </div>
        </div>
        ${bodyHtml}
      </div>`;
  }

  let mainTableHtml = "";
  if (spGroupBy === "account") {
    let accTabAgFen = 0;
    let accTabSubFen = 0;
    let accTabTotFen = 0;
    let accTabCust = 0;
    let accTabTodayFen = 0;
    let accTabYestFen = 0;
    const rowsHtml = (data.items || [])
      .map((a) => {
        const agFen = toFen(a.agency_balance_yuan);
        const subFen = toFen(a.sub_balance_yuan);
        const totFen = toFen(a.total_balance_yuan != null ? a.total_balance_yuan : fromFen(agFen + subFen));
        accTabAgFen += agFen;
        accTabSubFen += subFen;
        accTabTotFen += totFen;
        accTabCust += Number(a.customer_count || 0);
        accTabTodayFen += toFen(a.today_cost_yuan);
        accTabYestFen += toFen(a.yesterday_cost_yuan);
        return `
        <tr>
          <td><span class="badge ${channelBadgeClass(a.channel)}">${esc(a.channel_label)}</span></td>
          <td><b>${esc(a.account_name)}</b><div class="muted mono" style="font-size:11px;">${a.channel === "vivo" ? "UUID" : "ownerId"}: ${esc(a.owner_id)}</div></td>
          <td class="mono col-right">${a.customer_count}</td>
          <td class="mono col-right" style="color:var(--primary);font-weight:700;">${a.has_agency_balance !== false ? fmtMoney(fromFen(agFen)) : "-"}</td>
          <td class="mono col-right">${a.sub_balance_count ? `${fmtMoney(fromFen(subFen))}<div class="muted" style="font-size:10.5px;">去重 ${a.sub_balance_count}户（有余额 ${a.sub_positive_count || 0}户）</div>` : "-"}</td>
          <td class="mono col-right" style="font-weight:700;">${fmtMoney(fromFen(totFen))}</td>
          <td class="mono col-right" style="color:var(--amber);">${fmtMoney(a.today_cost_yuan)}</td>
          <td class="mono col-right">${fmtMoney(a.yesterday_cost_yuan)}</td>
          <td class="mono col-right">${a.app_count}</td>
          <td>
            <span class="badge ${a.last_status === "成功" || a.last_status === "已授权" ? "st-green" : a.last_status === "异常" ? "st-red" : "st-gray"}">${esc(a.last_status)}</span>
            <div class="muted mono" style="font-size:10.5px;margin-top:2px;">${esc(a.last_sync_at || "未同步")}</div>
            ${a.last_error ? `<div style="font-size:10.5px;color:var(--red);max-width:200px;">${esc(a.last_error)}</div>` : ""}
          </td>
          <td class="col-right">
            ${hasPerm("sync")
              ? `<div style="display:inline-flex;gap:5px;flex-wrap:nowrap;">
                   <button class="btn btn-xs sp-rename-acc-btn" data-id="${a.account_id}" data-name="${esc(a.account_name)}" data-notes="${esc(a.notes || "")}">改名</button>
                   <button class="btn btn-xs btn-primary sp-sync-acc-btn" data-id="${a.account_id}">同步该账号</button>
                 </div>`
              : '<span class="muted">-</span>'}
          </td>
        </tr>`;
      })
      .join("");
    const accFootHtml = (data.items || []).length
      ? `<tfoot>
          <tr class="sp-agency-grand-row">
            <td colspan="2">合计（${(data.items || []).length} 个代理户）</td>
            <td class="mono col-right">${fmtInt(accTabCust)}</td>
            <td class="mono col-right" style="color:var(--primary);">${fmtMoney(fromFen(accTabAgFen))}</td>
            <td class="mono col-right">${fmtMoney(fromFen(accTabSubFen))}</td>
            <td class="mono col-right">${fmtMoney(fromFen(accTabTotFen))}</td>
            <td class="mono col-right" style="color:var(--amber);">${fmtMoney(fromFen(accTabTodayFen))}</td>
            <td class="mono col-right">${fmtMoney(fromFen(accTabYestFen))}</td>
            <td colspan="3"></td>
          </tr>
        </tfoot>`
      : "";
    mainTableHtml = `
      <table>
        <thead>
          <tr>
            <th>渠道</th>
            <th>代理账号</th>
            ${sortHeaderHtml("客户数", "customer_asc", "customer_desc", true)}
            ${sortHeaderHtml("二代户余额", "balance_asc", "balance_desc", true)}
            ${sortHeaderHtml("子账户余额", "sub_balance_asc", "sub_balance_desc", true)}
            ${sortHeaderHtml("总余额", "total_balance_asc", "total_balance_desc", true)}
            ${sortHeaderHtml("今日消耗", "today_asc", "today_desc", true)}
            ${sortHeaderHtml("昨日消耗", "yest_asc", "yest_desc", true)}
            ${sortHeaderHtml("在投应用", "apps_asc", "apps_desc", true)}
            <th>同步状态</th>
            <th class="col-right">操作</th>
          </tr>
        </thead>
        <tbody>${rowsHtml || `<tr><td colspan="11" class="muted" style="text-align:center;padding:30px;">暂无账号数据，请前往「API 同步中心 → 推广平台 API」添加渠道凭证${hasPerm("sync") ? ` <button type="button" class="btn btn-xs" id="spGoPromoSyncBtn" style="margin-left:8px;">前往配置</button>` : ""}</td></tr>`}</tbody>
        ${accFootHtml}
      </table>`;
  } else {
    const rowsHtml = (data.items || [])
      .map((it) => `
        <tr>
          <td class="mono" style="white-space:nowrap;">${esc(it.stat_date)}</td>
          <td><span class="badge ${channelBadgeClass(it.channel)}">${esc(it.channel_label)}</span></td>
          <td><b>${esc(it.account_name)}</b><div class="muted" style="font-size:11px;">${esc(it.sub_owner_name || it.sub_owner_id)}</div></td>
          <td>
            <a href="javascript:void(0)" class="sp-app-trend-link" data-ch="${esc(it.channel)}" data-pkg="${esc(it.package_name)}" data-app="${esc(it.app_name)}" style="color:var(--text);text-decoration:none;"><b>${esc(it.app_name)}</b></a>
            <div class="muted mono" style="font-size:11px;">${esc(it.package_name || "待补充包名")}</div>
          </td>
          <td style="font-size:12px;">${esc(it.entity_name || "-")}</td>
          <td>${it.listing_status ? `<span class="badge ${statusBadgeClass(it.listing_status)}">${esc(it.listing_status)}</span>` : '<span class="muted">-</span>'}</td>
          <td class="mono col-right" style="color:var(--red);font-weight:700;">${fmtMoney(it.cost_yuan)}</td>
          <td class="mono col-right" style="color:var(--primary);font-weight:600;">${it.has_sub_balance ? fmtMoney(it.sub_balance_yuan) : "-"}</td>
          <td class="mono col-right" title="${esc(it.bid_groups_tip || "")}">${esc(it.convert_bid_display || (it.convert_bid_yuan > 0 ? fmtMoney(it.convert_bid_yuan) : "-"))}</td>
          <td><span class="badge st-blue">${esc(it.shallow_convert_name || "-")}</span></td>
        </tr>`)
      .join("");
    mainTableHtml = `
      <table>
        <thead>
          <tr>
            ${sortHeaderHtml("日期", "date_asc", "date_desc")}
            <th>渠道</th>
            <th>代理 / 子账户</th>
            <th>匹配应用 / 包名</th>
            <th>主体公司</th>
            <th>台账状态</th>
            ${sortHeaderHtml("消耗", "cost_asc", "cost_desc", true)}
            ${sortHeaderHtml("子账户余额", "balance_asc", "balance_desc", true)}
            <th class="col-right">目标转化出价</th>
            <th>浅层转化目标</th>
          </tr>
        </thead>
        <tbody>${rowsHtml || '<tr><td colspan="10" class="muted" style="text-align:center;padding:30px;">该日期暂无消耗明细，可切换其他日期查看</td></tr>'}</tbody>
      </table>`;
  }

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">多渠道消耗报表</h2>
        <div class="section-sub">直连开放营销 API 统计消耗、二代户余额、子账户余额与目标转化出价，自动关联本地应用台账</div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <button type="button" class="btn" id="spExportCsvBtn">${icon("download", 13)}<span>导出 CSV</span></button>
        <button type="button" class="btn btn-primary" id="spExportXlsxBtn">${icon("download", 13)}<span>导出表格 (.xlsx)</span></button>
      </div>
    </div>

    <div class="sp-ch-strip">
      ${chCardsHtml}
    </div>

    <div class="sp-balance-strip">
      <div class="sp-balance-item">
        <div class="sp-balance-meta">
          <span class="sp-balance-lbl">总余额</span>
          <span class="sp-balance-sub">二代户 ${fmtMoney(kpi.agency_total_balance_yuan)} + 子账户 ${fmtMoney(kpi.sub_total_balance_yuan)}</span>
        </div>
        <span class="mono sp-balance-val" style="color:var(--text);">${fmtMoney(kpi.grand_total_balance_yuan != null ? kpi.grand_total_balance_yuan : fromFen(toFen(kpi.agency_total_balance_yuan) + toFen(kpi.sub_total_balance_yuan)))}</span>
      </div>
      <div class="sp-balance-item">
        <div class="sp-balance-meta">
          <span class="sp-balance-lbl">二代户余额</span>
          <span class="sp-balance-sub">共 ${fmtInt(kpi.agency_account_count != null ? kpi.agency_account_count : allAccounts.length)} 个代理户</span>
        </div>
        <span class="mono sp-balance-val" style="color:var(--primary);">${fmtMoney(kpi.agency_total_balance_yuan)}</span>
      </div>
      <div class="sp-balance-item">
        <div class="sp-balance-meta">
          <span class="sp-balance-lbl">子账户余额</span>
          <span class="sp-balance-sub">去重 ${fmtInt(kpi.sub_balance_account_count)} 户 · 有余额 ${fmtInt(kpi.sub_positive_balance_count)} 户</span>
        </div>
        <span class="mono sp-balance-val" style="color:var(--text);">${fmtMoney(kpi.sub_total_balance_yuan)}</span>
      </div>
      <div class="sp-balance-item">
        <div class="sp-balance-meta">
          <span class="sp-balance-lbl">昨日总消耗 (${esc(dr.yesterday || "-")})</span>
          <span class="sp-balance-sub">今日消耗 ${fmtMoney(kpi.today_all_cost_yuan)}</span>
        </div>
        <span class="mono sp-balance-val" style="color:var(--red);">${fmtMoney(kpi.yesterday_all_cost_yuan)}</span>
      </div>
    </div>

    ${agencyBalCardHtml}

    <div class="filter-bar">
      <div class="quick-date-group">
        <button class="btn btn-xs sp-quick-date ${spStartDate === getCnDateOffset(0) && spEndDate === getCnDateOffset(0) ? "btn-primary" : ""}" data-days="1" data-rt="1">今日</button>
        <button class="btn btn-xs sp-quick-date ${spStartDate === getCnDateOffset(1) && spEndDate === getCnDateOffset(1) ? "btn-primary" : ""}" data-days="1" data-rt="0">昨日</button>
        <button class="btn btn-xs sp-quick-date ${spStartDate === getCnDateOffset(6) && spEndDate === getCnDateOffset(0) ? "btn-primary" : ""}" data-days="7">近7天</button>
        <button class="btn btn-xs sp-quick-date ${spStartDate === getCnDateOffset(14) && spEndDate === getCnDateOffset(0) ? "btn-primary" : ""}" data-days="15">近15天</button>
        <button class="btn btn-xs sp-quick-date ${spStartDate === getCnDateOffset(29) && spEndDate === getCnDateOffset(0) ? "btn-primary" : ""}" data-days="30">近30天</button>
      </div>
      <input type="date" id="spStartInp" value="${esc(spStartDate)}" aria-label="开始日期" />
      <span class="muted">~</span>
      <input type="date" id="spEndInp" value="${esc(spEndDate)}" aria-label="结束日期" />
      <select id="spAccSel" aria-label="代理账号筛选"><option value="">全部代理账号</option>${accOpts}</select>
      <select id="spSortSel" aria-label="排序方式">
        <option value="cost_desc" ${spSortBy === "cost_desc" ? "selected" : ""}>按消耗从高到低</option>
        <option value="cost_asc" ${spSortBy === "cost_asc" ? "selected" : ""}>按消耗从低到高</option>
        ${spGroupBy === "account"
          ? `<option value="total_balance_desc" ${spSortBy === "total_balance_desc" ? "selected" : ""}>按总余额从高到低</option>
             <option value="balance_desc" ${spSortBy === "balance_desc" ? "selected" : ""}>按二代户余额从高到低</option>
             <option value="sub_balance_desc" ${spSortBy === "sub_balance_desc" ? "selected" : ""}>按子账户余额从高到低</option>`
          : `<option value="balance_desc" ${spSortBy === "balance_desc" ? "selected" : ""}>按子账户余额从高到低</option>
             <option value="balance_asc" ${spSortBy === "balance_asc" ? "selected" : ""}>按子账户余额从低到高</option>`}
        <option value="date_desc" ${spSortBy === "date_desc" || spSortBy === "latest" ? "selected" : ""}>按日期倒序</option>
        <option value="yest_desc" ${spSortBy === "yest_desc" ? "selected" : ""}>按昨日消耗从高到低</option>
      </select>
      <input type="text" id="spQueryInp" value="${esc(spQuery)}" placeholder="搜应用名 / 包名 / 主体 / 代理..." style="min-width:185px;" />
      <button class="btn btn-sm btn-primary" id="spSearchBtn">${icon("search", 13)}<span>查询</span></button>
    </div>

    <div class="subtabs">
      <button class="subtab-btn ${spGroupBy === "detail" ? "active" : ""}" data-gb="detail">按日明细 (${spGroupBy === "detail" ? data.total_items : "-"})</button>
      <button class="subtab-btn ${spGroupBy === "account" ? "active" : ""}" data-gb="account">代理账号状态 (${(data.by_account || []).length})</button>
    </div>

    <div class="card card-flush">
      <div class="table-wrap">${mainTableHtml}</div>
    </div>
  `;

  container.querySelectorAll("[data-sp-ch]").forEach((card) => {
    card.addEventListener("click", () => {
      spChannel = card.dataset.spCh;
      spAccountId = "";
      renderSpend(container);
    });
  });

  container.querySelectorAll(".subtab-btn[data-gb]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nextGb = btn.dataset.gb;
      spGroupBy = nextGb === "account" ? "account" : "detail";
      if (spGroupBy === "account") {
        if (!["today_desc", "today_asc", "yest_desc", "yest_asc", "balance_desc", "balance_asc", "sub_balance_desc", "sub_balance_asc", "total_balance_desc", "total_balance_asc", "customer_desc", "customer_asc", "apps_desc", "apps_asc"].includes(spSortBy)) {
          spSortBy = "total_balance_desc";
        }
      } else {
        if (["today_desc", "today_asc", "yest_desc", "yest_asc", "sub_balance_desc", "sub_balance_asc", "total_balance_desc", "total_balance_asc", "customer_desc", "customer_asc", "apps_desc", "apps_asc"].includes(spSortBy)) {
          spSortBy = "cost_desc";
        }
      }
      renderSpend(container);
    });
  });

  container.querySelector("#spAgencyBalToggle")?.addEventListener("click", () => {
    spBalancePanelExpanded = !spBalancePanelExpanded;
    renderSpend(container);
  });

  container.querySelectorAll(".sp-clear-acc-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      spAccountId = "";
      renderSpend(container);
    });
  });

  container.querySelectorAll(".sp-agency-quick-row").forEach((row) => {
    row.addEventListener("click", () => {
      const clickedId = row.dataset.accId || "";
      spAccountId = String(spAccountId) === String(clickedId) ? "" : clickedId;
      renderSpend(container);
    });
  });

  container.querySelectorAll(".sp-sort-th").forEach((th) => {
    th.addEventListener("click", () => {
      spSortBy = th.dataset.sort || "cost_desc";
      renderSpend(container);
    });
  });

  container.querySelectorAll(".sp-quick-date").forEach((btn) => {
    btn.addEventListener("click", () => {
      const days = Number(btn.dataset.days || 7);
      if (days === 1 && btn.dataset.rt === "1") {
        spStartDate = getCnDateOffset(0);
        spEndDate = getCnDateOffset(0);
      } else if (days === 1 && btn.dataset.rt === "0") {
        spStartDate = getCnDateOffset(1);
        spEndDate = getCnDateOffset(1);
      } else if (btn.dataset.settled === "1") {
        spStartDate = getCnDateOffset(days);
        spEndDate = getCnDateOffset(1);
      } else {
        spStartDate = getCnDateOffset(days - 1);
        spEndDate = getCnDateOffset(0);
      }
      renderSpend(container);
    });
  });

  const applyFilter = () => {
    spStartDate = container.querySelector("#spStartInp").value;
    spEndDate = container.querySelector("#spEndInp").value;
    spAccountId = container.querySelector("#spAccSel").value;
    spSortBy = container.querySelector("#spSortSel").value;
    spQuery = container.querySelector("#spQueryInp").value.trim();
    renderSpend(container);
  };
  container.querySelector("#spSearchBtn").addEventListener("click", applyFilter);
  container.querySelector("#spAccSel").addEventListener("change", applyFilter);
  container.querySelector("#spSortSel").addEventListener("change", applyFilter);
  container.querySelector("#spQueryInp").addEventListener("keydown", (e) => { if (e.key === "Enter") applyFilter(); });

  container.querySelector("#spGoPromoSyncBtn")?.addEventListener("click", () => navigateTo("sync", { subtab: "promo" }));

  container.querySelectorAll(".sp-rename-acc-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      openRenameSpendAccountModal(
        Number(btn.dataset.id),
        btn.dataset.name || "",
        btn.dataset.notes || "",
        () => renderSpend(container)
      );
    });
  });

  container.querySelectorAll(".sp-sync-acc-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "同步中...";
      try {
        const res = await api("./api/spend/sync", {
          method: "POST",
          body: { account_id: Number(btn.dataset.id), start_date: spStartDate, end_date: spEndDate, include_today: true },
        });
        toast(`同步完成：成功 ${res.succeeded}/${res.total_accounts}`, res.failed ? "err" : "ok");
        invalidateClientSpendCache();
        renderSpend(container);
      } catch (e) {
        toast(e.message, "err");
        btn.disabled = false;
        btn.textContent = "同步该账号";
      }
    });
  });

  container.querySelector("#spExportCsvBtn")?.addEventListener("click", (e) => {
    downloadFile(exportCsvUrl, `spend_report_${spStartDate || "today"}.csv`, e.currentTarget);
  });
  container.querySelector("#spExportXlsxBtn")?.addEventListener("click", (e) => {
    downloadFile(exportXlsxUrl, `spend_report_${spStartDate || "today"}.xlsx`, e.currentTarget);
  });

  container.querySelectorAll(".sp-app-trend-link").forEach((lnk) => {
    lnk.addEventListener("click", () => {
      openAppTrendDrawer(lnk.dataset.ch, lnk.dataset.pkg, lnk.dataset.app, spStartDate, spEndDate);
    });
  });
}
