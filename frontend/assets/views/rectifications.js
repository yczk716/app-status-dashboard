import {
  api,
  esc,
  openModal,
  statusBadgeClass,
} from "../api.js";
import { icon } from "../icons.js?v=20261201i";

let rectQuery = { q: "", channel: "", freeze_state: "all", page: 1 };

export async function renderRectifications(container) {
  const qs = new URLSearchParams({
    q: rectQuery.q,
    channel: rectQuery.channel,
    freeze_state: rectQuery.freeze_state,
    page: String(rectQuery.page),
    page_size: "50",
  });
  const data = await api(`./api/rectifications?${qs.toString()}`);
  const totalPages = Math.max(1, Math.ceil((data.total || 0) / 50));

  const rowsHtml = data.items
    .map((r) => {
      const cleanReason = (r.reason || "").replace(/\s+/g, " ").trim();
      const freezeDetail = r.freeze_until
        ? `<span class="badge ${r.days_left !== null && r.days_left >= 0 ? "st-purple" : "st-gray"} mono">${icon("snowflake", 11)}<span>冻结至 ${esc(r.freeze_until)}${r.freeze_badge && r.freeze_badge !== "无期限" ? ` · ${esc(r.freeze_badge)}` : ""}</span></span>`
        : "";
      return `
        <tr>
          <td>
            <div style="font-weight:600;color:var(--text);">${esc(r.app_name)}</div>
            <div class="muted mono" style="font-size:11px;">${esc(r.package_name || r.app_code || "-")}</div>
          </td>
          <td>${esc(r.entity_short || r.raw_company || "-")}</td>
          <td><span class="badge st-gray">${esc(r.channel_label || r.channel)}</span></td>
          <td>
            <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
              <span class="badge ${statusBadgeClass(r.rectify_status)}">${esc(r.rectify_status)}</span>
              ${freezeDetail}
            </div>
          </td>
          <td class="mono" style="white-space:nowrap;">${esc(r.event_time || "-")}</td>
          <td style="max-width:420px;font-size:12px;color:var(--text-secondary);">
            ${
              cleanReason.length > 56 || (r.reason || "").includes("\n")
                ? `<div style="display:flex;align-items:center;gap:6px;">
                     <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(cleanReason.slice(0, 56))}...</span>
                     <button type="button" class="btn btn-xs btn-soft rect-reason-more" data-app="${esc(r.app_name)}" data-reason="${esc(r.reason || "")}">全文</button>
                   </div>`
                : esc(r.reason || "-")
            }
          </td>
        </tr>`;
    })
    .join("");

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">整改、下架与冻结台账 <span class="badge st-purple">${data.total} 条</span></h2>
        <div class="section-sub">开放平台 API 实时同步的需整改、冻结拉黑及下架记录追踪 · 按最新时间倒排</div>
      </div>
    </div>

    <div class="filter-bar">
      <input type="text" id="rectQ" value="${esc(rectQuery.q)}" placeholder="搜 App名 / 包名 / 主体 / 原因..." style="min-width:230px;" />
      <select id="rectCh" aria-label="渠道筛选">
        <option value="">全部渠道</option>
        <option value="xiaomi" ${rectQuery.channel === "xiaomi" ? "selected" : ""}>小米</option>
        <option value="oppo" ${rectQuery.channel === "oppo" ? "selected" : ""}>OPPO</option>
        <option value="vivo" ${rectQuery.channel === "vivo" ? "selected" : ""}>vivo</option>
        <option value="rongyao" ${rectQuery.channel === "rongyao" ? "selected" : ""}>荣耀</option>
        <option value="huawei" ${rectQuery.channel === "huawei" ? "selected" : ""}>华为</option>
        <option value="harmony" ${rectQuery.channel === "harmony" ? "selected" : ""}>鸿蒙</option>
      </select>
      <select id="rectFreeze" aria-label="冻结状态筛选">
        <option value="all" ${rectQuery.freeze_state === "all" ? "selected" : ""}>全部冻结状态</option>
        <option value="freezing" ${rectQuery.freeze_state === "freezing" ? "selected" : ""}>当前冻结中</option>
        <option value="expired" ${rectQuery.freeze_state === "expired" ? "selected" : ""}>已过冻结期</option>
      </select>
      <button class="btn btn-sm btn-primary" id="rectSearchBtn">${icon("search", 13)}<span>筛选</span></button>
      <button class="btn btn-sm" id="rectResetBtn">${icon("rotateCcw", 13)}<span>重置</span></button>
    </div>

    <div class="card card-flush">
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>App名称 / 包名</th>
              <th>主体</th>
              <th>渠道</th>
              <th>整改/下架状态</th>
              <th>发生时间</th>
              <th>具体原因</th>
            </tr>
          </thead>
          <tbody>${rowsHtml || '<tr><td colspan="6" class="muted" style="text-align:center;padding:36px;">暂无匹配的整改或冻结记录</td></tr>'}</tbody>
        </table>
      </div>
      <div class="pagination">
        <div class="muted">第 <b>${rectQuery.page}</b> / ${totalPages} 页（共 ${data.total} 条）</div>
        <div style="display:flex;gap:6px;">
          <button class="btn btn-sm" id="rectPrev" ${rectQuery.page <= 1 ? "disabled" : ""}>上一页</button>
          <button class="btn btn-sm" id="rectNext" ${rectQuery.page >= totalPages ? "disabled" : ""}>下一页</button>
        </div>
      </div>
    </div>
  `;

  const reload = () => renderRectifications(container);
  const applyFilter = () => {
    rectQuery.q = container.querySelector("#rectQ").value.trim();
    rectQuery.channel = container.querySelector("#rectCh").value;
    rectQuery.freeze_state = container.querySelector("#rectFreeze").value;
    rectQuery.page = 1;
    reload();
  };
  container.querySelector("#rectSearchBtn").addEventListener("click", applyFilter);
  container.querySelector("#rectCh").addEventListener("change", applyFilter);
  container.querySelector("#rectFreeze").addEventListener("change", applyFilter);
  container.querySelector("#rectResetBtn").addEventListener("click", () => {
    rectQuery = { q: "", channel: "", freeze_state: "all", page: 1 };
    reload();
  });
  container.querySelector("#rectQ").addEventListener("keydown", (e) => {
    if (e.key === "Enter") applyFilter();
  });
  container.querySelector("#rectPrev").addEventListener("click", () => { if (rectQuery.page > 1) { rectQuery.page--; reload(); } });
  container.querySelector("#rectNext").addEventListener("click", () => { if (rectQuery.page < totalPages) { rectQuery.page++; reload(); } });

  container.querySelectorAll(".rect-reason-more").forEach((btn) => {
    btn.addEventListener("click", () => {
      openModal(`${btn.dataset.app || "应用"} · 具体原因详情`, `
        <pre style="white-space:pre-wrap;word-break:break-word;font-size:12.5px;line-height:1.65;margin:0;padding:12px;background:var(--surface-alt);border:1px solid var(--border);border-radius:10px;max-height:62vh;overflow-y:auto;">${esc(btn.dataset.reason || "")}</pre>
      `);
    });
  });
}
