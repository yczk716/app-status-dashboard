import { PLATFORM_NAMES, api, downloadFile, esc, navigateTo, statusBadgeClass } from "../api.js";
import { icon } from "../icons.js?v=20261203e";

const STATUS_COLORS = {
  "已上架": "#28cd41",
  "未提交/待定": "#8e8e93",
  "驳回": "#ff3b30",
  "已下架": "#636366",
  "审核中": "#0071e3",
  "需整改": "#ff9500",
  "冻结拉黑": "#af52de",
  "待验证": "#ff9f0a",
  "已解冻": "#30d158",
  "权限审核可忽略": "#aeaeb2",
  "其他": "#c7c7cc",
};

function renderDonutSvg(counts) {
  const entries = Object.entries(counts || {}).filter(([, v]) => v > 0);
  const total = entries.reduce((s, [, v]) => s + v, 0);
  if (!total) return '<div class="muted" style="padding:24px 0;text-align:center;">暂无数据</div>';

  const r = 56;
  const cx = 76;
  const cy = 76;
  const circumference = 2 * Math.PI * r;
  let offset = 0;

  const circles = entries
    .map(([label, val]) => {
      const frac = val / total;
      const dash = frac * circumference;
      const color = STATUS_COLORS[label] || "#8e8e93";
      const seg = `<circle cx="${cx}" cy="${cy}" r="${r}" fill="transparent" stroke="${color}" stroke-width="19" stroke-dasharray="${dash} ${circumference}" stroke-dashoffset="${-offset}" transform="rotate(-90 ${cx} ${cy})" />`;
      offset += dash;
      return seg;
    })
    .join("");

  const legend = entries
    .map(([label, val]) => {
      const pct = ((val * 100) / total).toFixed(1);
      const color = STATUS_COLORS[label] || "#8e8e93";
      return `
        <div class="donut-legend-row" data-group="${esc(label)}">
          <span style="display:inline-flex;align-items:center;gap:8px;font-weight:500;">
            <span style="width:9px;height:9px;border-radius:3px;background:${color};display:inline-block;flex-shrink:0;"></span>
            <span>${esc(label)}</span>
          </span>
          <span class="mono"><b>${val}</b> <span class="muted">(${pct}%)</span></span>
        </div>`;
    })
    .join("");

  return `
    <div style="display:flex;align-items:center;gap:22px;flex-wrap:wrap;">
      <svg width="152" height="152" viewBox="0 0 152 152" style="flex-shrink:0;">
        <circle cx="${cx}" cy="${cy}" r="${r}" fill="transparent" stroke="#f2f2f7" stroke-width="19" />
        ${circles}
        <text x="${cx}" y="73" text-anchor="middle" font-size="21" font-weight="700" fill="#1d1d1f">${total}</text>
        <text x="${cx}" y="91" text-anchor="middle" font-size="11" font-weight="500" fill="#6e6e73">渠道记录</text>
      </svg>
      <div style="flex:1;min-width:195px;display:flex;flex-direction:column;gap:2px;">${legend}</div>
    </div>`;
}

function renderChannelBars(channelStats) {
  if (!channelStats?.length) return '<div class="muted" style="padding:24px 0;text-align:center;">暂无渠道数据</div>';
  const top = channelStats.slice(0, 8);
  const maxTotal = Math.max(...top.map((c) => c.total || 0), 1);

  const legendBar = `
    <div style="display:flex;gap:14px;flex-wrap:wrap;font-size:11.5px;color:var(--text-subtle);margin-bottom:8px;padding:0 9px;">
      <span style="display:inline-flex;align-items:center;gap:5px;"><i style="width:8px;height:8px;border-radius:2px;background:#28cd41;display:inline-block;"></i>已上架</span>
      <span style="display:inline-flex;align-items:center;gap:5px;"><i style="width:8px;height:8px;border-radius:2px;background:#0071e3;display:inline-block;"></i>审核中</span>
      <span style="display:inline-flex;align-items:center;gap:5px;"><i style="width:8px;height:8px;border-radius:2px;background:#ff3b30;display:inline-block;"></i>驳回/整改</span>
      <span style="display:inline-flex;align-items:center;gap:5px;"><i style="width:8px;height:8px;border-radius:2px;background:#af52de;display:inline-block;"></i>下架/冻结</span>
    </div>`;

  const bars = top
    .map((c) => {
      const wTotal = (c.total / maxTotal) * 100;
      const pOnline = c.total ? (c.online / c.total) * 100 : 0;
      const pReview = c.total ? (c.reviewing / c.total) * 100 : 0;
      const pReject = c.total ? ((c.rejected + c.rectify) / c.total) * 100 : 0;
      const pOff = c.total ? ((c.offline + c.frozen) / c.total) * 100 : 0;
      return `
        <div class="ch-bar-row" data-ch="${esc(c.channel)}">
          <div style="display:flex;justify-content:space-between;align-items:center;font-size:12px;margin-bottom:5px;gap:8px;">
            <span style="font-weight:600;color:var(--text);">${esc(c.label)}</span>
            <span class="mono" style="font-size:11.5px;color:var(--text-secondary);">
              在架 <b style="color:var(--green)">${c.online}</b> · 驳/整 <b style="color:var(--red)">${c.rejected + c.rectify}</b> · 冻/下 <b style="color:var(--purple)">${c.offline + c.frozen}</b> · 共 <b>${c.total}</b>
            </span>
          </div>
          <div style="height:8px;background:var(--surface-muted);border-radius:999px;overflow:hidden;">
            <div style="width:${wTotal}%;height:100%;display:flex;border-radius:999px;overflow:hidden;">
              <div style="width:${pOnline}%;background:#28cd41;" title="已上架 ${c.online}"></div>
              <div style="width:${pReview}%;background:#0071e3;" title="审核中 ${c.reviewing}"></div>
              <div style="width:${pReject}%;background:#ff3b30;" title="驳回/需整改 ${c.rejected + c.rectify}"></div>
              <div style="width:${pOff}%;background:#af52de;" title="下架/冻结 ${c.offline + c.frozen}"></div>
            </div>
          </div>
        </div>`;
    })
    .join("");

  return legendBar + bars;
}

export async function renderDashboard(container) {
  container.innerHTML = '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>正在汇总主体与渠道状态...</span></div>';
  const data = await api("./api/dashboard/overview");
  const k = data.kpis;
  const sg = data.status_group_counts || {};
  const es = k.entity_status_counts || {};
  const ac = k.account_status_counts || {};
  const frozenAccCnt = Object.entries(ac).filter(([s]) => s.includes("冻结")).reduce((n, [, v]) => n + v, 0);

  const kpisHtml = `
    <div class="kpi-grid">
      <div class="kpi-card" data-nav="entities">
        <div>
          <div class="kpi-top">
            <span class="kpi-label">开放平台主体</span>
            <span class="kpi-icon" style="background:var(--blue-bg);color:var(--blue);">${icon("building", 15)}</span>
          </div>
          <div class="kpi-value">${k.total_entities}</div>
        </div>
        <div class="kpi-sub">正常 <b>${es["正常"] || 0}</b> · 部分异常 <b>${es["部分异常"] || 0}</b>${es["冻结预警"] ? ` · 冻结预警 <b>${es["冻结预警"]}</b>` : ""}</div>
      </div>

      <div class="kpi-card" data-nav="entities">
        <div>
          <div class="kpi-top">
            <span class="kpi-label">API 开发者账号</span>
            <span class="kpi-icon" style="background:var(--blue-bg);color:var(--blue);">${icon("userCheck", 15)}</span>
          </div>
          <div class="kpi-value">${k.total_accounts}</div>
        </div>
        <div class="kpi-sub">正常 <b>${ac["正常"] || 0}</b> · 风控 <b>${ac["账号风控受限"] || 0}</b>${frozenAccCnt ? ` · 冻结 <b>${frozenAccCnt}</b>` : ""}</div>
      </div>

      <div class="kpi-card" data-nav="apps" data-group="已上架">
        <div>
          <div class="kpi-top">
            <span class="kpi-label">独立 AppCode / 在架</span>
            <span class="kpi-icon" style="background:var(--green-bg);color:var(--green);">${icon("package", 15)}</span>
          </div>
          <div class="kpi-value" style="color:var(--green);">${k.unique_app_codes || 0} <span style="font-size:13px;color:var(--text-subtle);font-weight:600;">/ 在架 ${k.online_app_codes || 0}</span></div>
        </div>
        <div class="kpi-sub">渠道记录 <b>${k.total_listings}</b>（在架 ${sg["已上架"] || 0}）· 包名 ${k.unique_packages}</div>
      </div>

      <div class="kpi-card" data-nav="apps" data-group="审核中">
        <div>
          <div class="kpi-top">
            <span class="kpi-label">当前审核中</span>
            <span class="kpi-icon" style="background:var(--blue-bg);color:var(--blue);">${icon("clock", 15)}</span>
          </div>
          <div class="kpi-value" style="color:var(--blue);">${sg["审核中"] || 0}</div>
        </div>
        <div class="kpi-sub">点击下钻查看待审版本清单</div>
      </div>

      <div class="kpi-card" data-nav="apps" data-group="驳回">
        <div>
          <div class="kpi-top">
            <span class="kpi-label">驳回 / 需整改</span>
            <span class="kpi-icon" style="background:var(--red-bg);color:var(--red);">${icon("alertTriangle", 15)}</span>
          </div>
          <div class="kpi-value" style="color:var(--red);">${(sg["驳回"] || 0) + (sg["需整改"] || 0)}</div>
        </div>
        <div class="kpi-sub">驳回 <b>${sg["驳回"] || 0}</b> · 需整改 <b>${sg["需整改"] || 0}</b></div>
      </div>

      <div class="kpi-card" data-nav="rectifications">
        <div>
          <div class="kpi-top">
            <span class="kpi-label">下架 / 冻结拉黑</span>
            <span class="kpi-icon" style="background:var(--purple-bg);color:var(--purple);">${icon("shieldAlert", 15)}</span>
          </div>
          <div class="kpi-value" style="color:var(--purple);">${(sg["冻结拉黑"] || 0) + (sg["已下架"] || 0)}</div>
        </div>
        <div class="kpi-sub">冻结拉黑 <b>${sg["冻结拉黑"] || 0}</b> · 已下架 <b>${sg["已下架"] || 0}</b></div>
      </div>
    </div>`;

  const matrixList = data.matrix || [];
  const matrixRows = matrixList.map((m) => {
    const tds = ["vivo", "oppo", "rongyao", "huawei", "harmony", "xiaomi"]
      .map((p) => {
        const c = (m.cells && m.cells[p]) || { account_status: "未接入API", online: 0, total: 0, status_detail: "" };
        const bgClass = statusBadgeClass(c.account_status);
        const tipDetail = c.status_detail ? ` · ${c.status_detail}` : "";
        return `
          <td class="col-center">
            <div class="matrix-cell ${bgClass}" data-eid="${m.entity_id}" data-ch="${p}" title="${esc(m.full_name)} - ${PLATFORM_NAMES[p]}${esc(tipDetail)}">
              <span class="mc-top">${c.manual_locked ? `${icon("lock", 10)} ` : ""}${esc(c.account_status)}</span>
              <span class="mc-bot">在架 ${c.online}/${c.total}</span>
            </div>
          </td>`;
      })
      .join("");
    return `
      <tr>
        <td>
          <a href="javascript:void(0)" class="matrix-ent-link" data-eid="${m.entity_id}" style="font-weight:600;color:var(--text);text-decoration:none;">${esc(m.short_name)}</a>
          <div class="muted" style="font-size:11px;">${esc(m.full_name)}</div>
        </td>
        ${tds}
        <td class="mono col-right"><b>${m.app_cnt}</b></td>
      </tr>`;
  }).join("");

  const freezeRows = (data.freeze_alerts || []).slice(0, 10).map((f) => {
    const dayTxt =
      f.days_left === null
        ? "-"
        : f.days_left > 0
          ? `<span class="badge st-purple">剩 ${f.days_left} 天</span>`
          : f.days_left === 0
            ? `<span class="badge st-amber">今日解冻</span>`
            : `<span class="badge st-gray">已过 ${-f.days_left} 天</span>`;
    return `
      <tr>
        <td><b>${esc(f.app_name)}</b><div class="muted mono" style="font-size:11px;">${esc(f.package_name)}</div></td>
        <td>${esc(f.entity_short)}</td>
        <td><span class="badge st-gray">${esc(PLATFORM_NAMES[f.channel] || f.channel)}</span></td>
        <td class="mono">${esc(f.freeze_until)}</td>
        <td class="col-right">${dayTxt}</td>
      </tr>`;
  }).join("");

  const auditRows = (data.recent_audits || []).slice(0, 10).map((a) => `
    <tr>
      <td><span class="badge st-blue">${esc(a.actor)}</span></td>
      <td>${esc(a.summary || a.target_label)}</td>
      <td class="muted mono col-right" style="font-size:11px;white-space:nowrap;">${esc(a.created_at)}</td>
    </tr>`).join("");

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">全局运营与状态统计看板</h2>
        <div class="section-sub">五大开放平台 API 实时汇总 · 点击任意指标卡片、图表分类或矩阵单元即可下钻定位</div>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <button type="button" class="btn btn-sm" id="dashExportExcelBtn">${icon("download", 13)}<span>导出全量台账 (.xlsx)</span></button>
      </div>
    </div>

    ${kpisHtml}

    <div class="grid-2">
      <div class="card">
        <div class="card-title">
          <span>APP 上架状态分布</span>
          <span class="muted" style="font-size:11.5px;font-weight:500;">点击图例筛选</span>
        </div>
        ${renderDonutSvg(data.status_group_counts)}
      </div>
      <div class="card">
        <div class="card-title">
          <span>各应用市场健康分布</span>
          <span class="muted" style="font-size:11.5px;font-weight:500;">点击渠道下钻</span>
        </div>
        ${renderChannelBars(data.channel_stats)}
      </div>
    </div>

    <div class="card card-flush" style="margin-bottom:18px;">
      <div class="card-title" style="padding:15px 18px 13px;margin:0;border-bottom:1px solid var(--border);">
        <span>主体 × 渠道实时健康矩阵</span>
        <span class="badge st-blue">共 ${matrixList.length} 家主体</span>
      </div>
      <div class="table-wrap" style="max-height:460px;overflow-y:auto;">
        <table>
          <thead>
            <tr>
              <th>主体</th>
              <th class="col-center">vivo</th>
              <th class="col-center">OPPO</th>
              <th class="col-center">荣耀</th>
              <th class="col-center">华为</th>
              <th class="col-center">鸿蒙</th>
              <th class="col-center">小米</th>
              <th class="col-right">记录数</th>
            </tr>
          </thead>
          <tbody>${matrixRows}</tbody>
        </table>
      </div>
    </div>

    <div class="grid-equal-2">
      <div class="card card-flush">
        <div class="card-title" style="padding:14px 18px;margin:0;border-bottom:1px solid var(--border);">
          <span>冻结截止日期追踪</span>
          <button class="btn btn-xs" id="goRectBtn"><span>查看全部台账</span>${icon("arrowRight", 12)}</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>App / 包名</th><th>主体</th><th>渠道</th><th>冻结至</th><th class="col-right">状态</th></tr></thead>
            <tbody>${freezeRows || '<tr><td colspan="5" class="muted" style="text-align:center;padding:26px;">暂无冻结记录</td></tr>'}</tbody>
          </table>
        </div>
      </div>
      <div class="card card-flush">
        <div class="card-title" style="padding:14px 18px;margin:0;border-bottom:1px solid var(--border);">
          <span>最近状态修改与同步动态</span>
          <button class="btn btn-xs" id="goAuditBtn"><span>完整日志</span>${icon("arrowRight", 12)}</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>操作人/引擎</th><th>变更摘要</th><th class="col-right">时间</th></tr></thead>
            <tbody>${auditRows || '<tr><td colspan="3" class="muted" style="text-align:center;padding:26px;">暂无操作记录</td></tr>'}</tbody>
          </table>
        </div>
      </div>
    </div>
  `;

  container.querySelectorAll(".kpi-card").forEach((el) => {
    el.addEventListener("click", () => {
      const nav = el.dataset.nav;
      const group = el.dataset.group;
      navigateTo(nav, group ? { status_group: group } : {});
    });
  });
  container.querySelectorAll(".donut-legend-row").forEach((el) => {
    el.addEventListener("click", () => navigateTo("apps", { status_group: el.dataset.group }));
  });
  container.querySelectorAll(".ch-bar-row").forEach((el) => {
    el.addEventListener("click", () => navigateTo("apps", { channel: el.dataset.ch }));
  });
  container.querySelectorAll(".matrix-cell").forEach((el) => {
    el.addEventListener("click", () => navigateTo("apps", { entity_id: el.dataset.eid, channel: el.dataset.ch }));
  });
  container.querySelectorAll(".matrix-ent-link").forEach((el) => {
    el.addEventListener("click", () => navigateTo("entities", { open_entity_id: el.dataset.eid }));
  });
  document.getElementById("goRectBtn")?.addEventListener("click", () => navigateTo("rectifications"));
  document.getElementById("goAuditBtn")?.addEventListener("click", () => navigateTo("sync", { subtab: "audits" }));
  container.querySelector("#dashExportExcelBtn")?.addEventListener("click", (e) => {
    downloadFile("./api/excel/export", "APP与主体状态导出.xlsx", e.currentTarget);
  });
}
