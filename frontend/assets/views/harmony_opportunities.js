import { api, downloadFile, esc, navigateTo, openModal, toast } from "../api.js";
import { icon } from "../icons.js?v=20261204a";

let hmData = null;
let hmSubtab = "overview"; // overview | playable

// 子标签 2（鸿蒙可做待提审包）筛选状态
let plCatKey = "";
let plBucket = "all"; // all | unlisted_existing | unlisted_new
let plReasonCat = "";
let plHideTempFrozen = false;
let plQuery = "";

const COPY_SVG = '<svg class="ui-icon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>';

function statusCellBadge(txt) {
  const s = String(txt || "-").trim();
  if (!s || s === "-") return '<span class="muted">-</span>';
  if (s.startsWith("已上架")) {
    const cls = s.includes("审核不通过") || s.includes("驳回") ? "st-amber" : "st-green";
    return `<span class="badge opp-st-pill ${cls}" title="${esc(s)}">${esc(s)}</span>`;
  }
  if (s.startsWith("审核中")) {
    return `<span class="badge opp-st-pill st-blue" title="${esc(s)}">${esc(s)}</span>`;
  }
  if (s.includes("驳回") || s.includes("整改")) {
    return `<span class="badge opp-st-pill st-red" title="${esc(s)}">${esc(s)}</span>`;
  }
  if (s.includes("下架") || s.includes("冻结")) {
    return `<span class="badge opp-st-pill st-purple" title="${esc(s)}">${esc(s)}</span>`;
  }
  return `<span class="badge opp-st-pill st-gray" title="${esc(s)}">${esc(s)}</span>`;
}

function renderTargetStatusCell(it) {
  if (it.bucket === "unlisted_new" || it.cell_status === "未上架（该渠道未建档）" || it.cell_status === "该渠道未建档") {
    return '<span class="badge opp-st-pill st-gray">未上架（该渠道未建档）</span>';
  }
  return statusCellBadge(it.cell_status || it.bucket_label);
}

function freezeBadge(flag) {
  const f = String(flag || "正常");
  if (f === "正常") return '<span class="badge opp-st-pill st-green">正常</span>';
  if (f.includes("永久冻结")) return `<span class="badge opp-st-pill st-red">${esc(f)}</span>`;
  if (f.includes("已冻结")) return `<span class="badge opp-st-pill st-amber">${esc(f)}</span>`;
  return `<span class="badge opp-st-pill st-gray">${esc(f)}</span>`;
}

function renderEntityInline(entityText, freezeFlag) {
  const f = String(freezeFlag || "正常");
  const extra = f && f !== "正常" ? ` ${freezeBadge(f)}` : "";
  return `<span class="opp-nowrap">${esc(entityText || "-")}${extra}</span>`;
}

function reasonCatBadgeClass(cat) {
  const s = String(cat || "");
  if (!s || s === "该渠道未建档" || s === "未提审/无记录") return "st-gray";
  if (s.includes("广告") || s.includes("冻结") || s.includes("投诉")) return "st-red";
  if (s.includes("侵权") || s.includes("不规范") || s.includes("饱和") || s.includes("功能简单") || s.includes("评估")) return "st-amber";
  if (s.includes("隐私") || s.includes("权限") || s.includes("报告")) return "st-blue";
  return "st-gray";
}

function renderReasonCell(it, idx) {
  const cat = it.latest_reason_cat || "未提审/无记录";
  const rtime = it.latest_reason_time || "";
  const txt = it.latest_reason || "";
  const isPlain = cat === "该渠道未建档" || cat === "未提审/无记录";
  const hoverTip = [
    rtime ? `最新时间：${rtime}` : "",
    it.latest_reason_type && it.latest_reason_type !== "无记录" ? `来源：${it.latest_reason_type}` : "",
    txt || "",
    "（点击查看完整详情）",
  ]
    .filter(Boolean)
    .join("\n");

  if (isPlain) {
    return `<span class="badge opp-st-pill st-gray" title="${esc(txt || cat)}">${esc(cat)}</span>`;
  }
  return `
    <button type="button" class="badge opp-st-pill opp-reason-btn ${reasonCatBadgeClass(cat)}" data-hm-reason-idx="${idx}" title="${esc(hoverTip)}">
      <span>${esc(cat)}</span>
      <span class="opp-reason-dot" aria-hidden="true"></span>
    </button>`;
}

function openReasonDetailModal(it) {
  const cat = it.latest_reason_cat || "未提审/无记录";
  const rtime = it.latest_reason_time || "-";
  const rtype = it.latest_reason_type || "-";
  const txt = it.latest_reason || "暂无详细说明";
  const curStatus = it.cell_status || "未上架（该渠道未建档）";
  const entityStr = it.entity || "-";

  const bodyHtml = `
    <div class="opp-modal-meta">
      <div><span class="muted">应用名称：</span><b>${esc(it.app_name || "-")}</b>${it.app_code ? ` <span class="mono muted">(${esc(it.app_code)})</span>` : ""}</div>
      <div><span class="muted">包名：</span><span class="mono">${esc(it.package_name || "-")}</span></div>
      <div><span class="muted">归属主体：</span><span>${esc(entityStr)}</span> ${freezeBadge(it.freeze_flag)}</div>
      <div><span class="muted">鸿蒙当前状态：</span>${statusCellBadge(curStatus === "未建档" || curStatus === "该渠道未建档" ? "未上架（该渠道未建档）" : curStatus)}</div>
      <div><span class="muted">原因分类：</span><span class="badge opp-st-pill ${reasonCatBadgeClass(cat)}">${esc(cat)}</span> <span class="muted" style="margin-left:8px;">类型：${esc(rtype)}</span></div>
      <div><span class="muted">最新时间：</span><span class="mono">${esc(rtime)}</span></div>
    </div>
    <div class="opp-modal-reason-box">${esc(txt)}</div>
  `;
  openModal("鸿蒙最新驳回 / 未上架原因详情", bodyHtml);
}

async function copyPackages(pkgs, label) {
  const uniq = [...new Set(pkgs.map((p) => String(p || "").trim()).filter((p) => p && p !== "-"))];
  if (!uniq.length) {
    toast("当前筛选结果没有可复制的有效包名", "err");
    return;
  }
  const text = uniq.join("\n");
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    toast(`已复制 ${uniq.length} 个${label}包名`, "ok");
  } catch (_) {
    toast("复制失败，请手动复制或导出表格", "err");
  }
}

function getFilteredPlayableItems(data) {
  const q = plQuery.trim().toLowerCase();
  const bucketRank = { unlisted_existing: 0, unlisted_new: 1 };
  return (data.playable_items || [])
    .filter((it) => {
      if (plCatKey && it.cat_key !== plCatKey) return false;
      if (plBucket === "unlisted_existing" && it.bucket !== "unlisted_existing") return false;
      if (plBucket === "unlisted_new" && it.bucket !== "unlisted_new") return false;
      if (plReasonCat && (it.latest_reason_cat || "") !== plReasonCat) return false;
      if (plHideTempFrozen && String(it.freeze_flag || "").includes("已冻结")) return false;
      if (q) {
        const hay = `${it.app_code} ${it.app_name} ${it.base_name} ${it.diff_names} ${it.package_name} ${it.entity} ${it.cat_title} ${it.latest_reason_cat} ${it.latest_reason}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    })
    .sort((a, b) => {
      const br = (bucketRank[a.bucket] ?? 9) - (bucketRank[b.bucket] ?? 9);
      if (br !== 0) return br;
      if ((a.rank || 0) !== (b.rank || 0)) return (a.rank || 0) - (b.rank || 0);
      return String(b.app_code || "").localeCompare(String(a.app_code || ""), "zh-CN", { numeric: true });
    });
}

function renderOverviewTab(data) {
  const pt = data.playable_totals || {};
  const fe = data.freeze_entities || {};
  const permText = (fe.perm_frozen || []).map((e) => e.short_name).join("、") || "无";
  const tempText = (fe.temp_frozen || []).map((e) => e.short_name).join("、") || "无";

  const rowsHtml = (data.playable_summary || [])
    .map((s) => {
      const tempNote = s.unlisted_temp_frozen ? `含已冻主体(非永久) ${s.unlisted_temp_frozen} 款` : "主体正常";
      return `
      <tr>
        <td class="mono" style="font-weight:700;">#${s.rank}</td>
        <td>
          <b>${esc(s.cat_title)}</b>
          <div class="muted" style="font-size:11px;">统计口径：${esc(s.sheet_label)}</div>
        </td>
        <td><span class="badge opp-st-pill st-green">${esc(s.status_tag)}</span></td>
        <td style="font-size:12px;color:var(--text-secondary);min-width:220px;">${esc(s.note)}</td>
        <td class="mono col-right">${s.total_cat}</td>
        <td class="mono col-right muted">${s.perm_frozen}</td>
        <td class="mono col-right"><button type="button" class="btn btn-xs hm-drill-btn" data-cat="${esc(s.cat_key)}" data-bucket="all" style="font-weight:700;">${s.unlisted_total} 款</button></td>
        <td class="mono col-right"><button type="button" class="btn btn-xs hm-drill-btn" data-cat="${esc(s.cat_key)}" data-bucket="unlisted_existing">${s.unlisted_existing} 款</button></td>
        <td class="mono col-right"><button type="button" class="btn btn-xs hm-drill-btn" data-cat="${esc(s.cat_key)}" data-bucket="unlisted_new">${s.unlisted_new} 款</button></td>
        <td style="font-size:11.5px;color:var(--text-secondary);">${esc(tempNote)}</td>
      </tr>`;
    })
    .join("");

  const subtotalRow = `
    <tr class="opp-row-subtotal">
      <td class="mono" style="font-weight:700;">小计</td>
      <td>
        <b>鸿蒙可做 ${data.playable_count} 类待提审合计</b>
        <div class="muted" style="font-size:11px;">${esc((data.playable_names || []).join(" / "))}</div>
      </td>
      <td><span class="badge opp-st-pill st-green">不含鸿蒙在架</span></td>
      <td style="font-size:12px;color:var(--text-secondary);">已自动排除鸿蒙已在架包及永久冻结主体，不设友商在架数量限制</td>
      <td class="mono col-right"><b>${pt.total_cat || 0}</b></td>
      <td class="mono col-right"><b>${pt.perm_frozen || 0}</b></td>
      <td class="mono col-right"><b>${pt.unlisted_total || 0} 款</b></td>
      <td class="mono col-right"><b>${pt.unlisted_existing || 0} 款</b></td>
      <td class="mono col-right"><b>${pt.unlisted_new || 0} 款</b></td>
      <td style="font-size:11.5px;color:var(--text-secondary);">含已冻主体 ${pt.unlisted_temp_frozen || 0} 款</td>
    </tr>`;

  return `
    <div class="card card-flush" style="margin-bottom:14px;">
      <div class="opp-card-head">
        <div>
          <div class="opp-card-title">鸿蒙可做品类未上架待提审总览（已排除鸿蒙已在架包）</div>
          <div class="opp-card-sub">聚焦 AI视频、AI助手、AI翻译、翻译、水印相机 5 大品类（互斥不重复计数），点击数字可直接下钻明细</div>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th style="width:58px;">序号</th>
              <th style="width:185px;">鸿蒙可做品类</th>
              <th style="width:98px;">状态</th>
              <th>筛选口径说明</th>
              <th class="col-right">未在架候选</th>
              <th class="col-right">永久冻结排除</th>
              <th class="col-right">待提审可用</th>
              <th class="col-right">已有记录</th>
              <th class="col-right">未建档</th>
              <th>主体冻结提醒</th>
            </tr>
          </thead>
          <tbody>
            ${rowsHtml}
            ${subtotalRow}
          </tbody>
        </table>
      </div>
      <div class="opp-freeze-foot">
        <span><b>鸿蒙永久冻结主体（已自动剔除）</b>：${esc(permText)}</span>
        <span><b>鸿蒙已冻结(非永久)主体（保留并标注）</b>：${esc(tempText)}</span>
        <span class="muted">可在「主体与账号」页随时管理鸿蒙渠道锁定状态</span>
      </div>
    </div>
  `;
}

function renderPlayableTab(data) {
  const catOpts = (data.playable_summary || [])
    .map((c) => `<option value="${esc(c.cat_key)}" ${plCatKey === c.cat_key ? "selected" : ""}>#${c.rank} ${esc(c.cat_title)}（${c.unlisted_total}款）</option>`)
    .join("");

  const reasonCounts = new Map();
  for (const it of data.playable_items || []) {
    const rc = it.latest_reason_cat || "未提审/无记录";
    reasonCounts.set(rc, (reasonCounts.get(rc) || 0) + 1);
  }
  const reasonOpts = [...reasonCounts.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([rc, cnt]) => `<option value="${esc(rc)}" ${plReasonCat === rc ? "selected" : ""}>${esc(rc)}（${cnt}）</option>`)
    .join("");

  const list = getFilteredPlayableItems(data);
  const exCnt = list.filter((x) => x.bucket === "unlisted_existing").length;
  const newCnt = list.length - exCnt;

  const rowsHtml = list
    .map((it, idx) => `
      <tr>
        <td class="mono opp-nowrap">${esc(it.app_code || "-")}</td>
        <td class="opp-nowrap">
          <a href="javascript:void(0)" class="hm-jump-app" data-q="${esc(it.package_name || it.app_name)}" style="color:var(--text);text-decoration:none;" title="${esc(it.diff_names ? `差异名：${it.diff_names}` : it.app_name)}"><b>${esc(it.app_name)}</b></a>
          ${it.diff_names ? `<span class="muted" style="font-size:11px;margin-left:4px;" title="差异名：${esc(it.diff_names)}">(含差异名)</span>` : ""}
        </td>
        <td class="mono opp-nowrap" style="font-size:12px;">${esc(it.package_name || "-")}</td>
        <td class="opp-nowrap"><span class="badge opp-st-pill st-gray">#${it.rank} ${esc(it.cat_title)}</span></td>
        <td class="opp-nowrap">${renderEntityInline(it.entity, it.freeze_flag)}</td>
        <td class="opp-nowrap">${renderTargetStatusCell(it)}</td>
        <td class="opp-nowrap">${renderReasonCell(it, idx)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.huawei)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.vivo)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.oppo)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.rongyao)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.xiaomi)}</td>
      </tr>`)
    .join("");

  return `
    <div class="filter-bar">
      <select id="hmPlCatSel" aria-label="鸿蒙可做品类筛选">
        <option value="">全部鸿蒙可做 ${data.playable_count} 类（${esc((data.playable_names || []).join(" / "))}）</option>
        ${catOpts}
      </select>
      <select id="hmPlBucketSel" aria-label="待提审分组筛选">
        <option value="all" ${plBucket === "all" ? "selected" : ""}>全部待提审（已有记录 + 未建档）</option>
        <option value="unlisted_existing" ${plBucket === "unlisted_existing" ? "selected" : ""}>已有鸿蒙记录（草稿/驳回/下架）</option>
        <option value="unlisted_new" ${plBucket === "unlisted_new" ? "selected" : ""}>该渠道未建档（全新待提审）</option>
      </select>
      <select id="hmPlReasonSel" aria-label="最新原因筛选">
        <option value="">全部原因分类</option>
        ${reasonOpts}
      </select>
      <label class="opp-chk"><input type="checkbox" id="hmPlHideTempChk" ${plHideTempFrozen ? "checked" : ""} /><span>隐藏已冻结(非永久)主体</span></label>
      <input type="text" id="hmPlQueryInp" value="${esc(plQuery)}" placeholder="搜 AppCode / 名称 / 包名 / 原因..." style="min-width:190px;" />
      <button type="button" class="btn btn-sm" id="hmPlCopyBtn">${COPY_SVG}<span>复制包名 (${list.length})</span></button>
    </div>

    <div class="opp-result-meta">
      仅展示 <b>鸿蒙未上架且非永久冻结</b>的可做包（已剔除鸿蒙已在架包，不设友商在架限制）：当前共 <b>${list.length}</b> 款（<b>已有记录 ${exCnt} 款</b> · <b>未建档 ${newCnt} 款</b>），按鸿蒙已有记录优先、品类与 AppCode 排序
    </div>

    <div class="card card-flush">
      <div class="table-wrap">
        <table class="opp-compact-table">
          <thead>
            <tr>
              <th>AppCode</th>
              <th>App名称</th>
              <th>包名</th>
              <th>鸿蒙可做品类</th>
              <th>主体 / 鸿蒙冻结</th>
              <th>鸿蒙当前状态</th>
              <th>最新驳回 / 未上架原因</th>
              <th>华为</th>
              <th>vivo</th>
              <th>OPPO</th>
              <th>荣耀</th>
              <th>小米</th>
            </tr>
          </thead>
          <tbody>${rowsHtml || '<tr><td colspan="12" class="muted" style="text-align:center;padding:30px;">当前筛选条件下暂无待提审包体</td></tr>'}</tbody>
        </table>
      </div>
    </div>
  `;
}

export async function renderHarmonyOpportunities(container, params = {}) {
  if (params.subtab && ["overview", "playable"].includes(params.subtab)) {
    hmSubtab = params.subtab;
  }
  if (!hmData || params.forceRefresh) {
    container.innerHTML = '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>正在实时统计鸿蒙可做品类待提审池与最新审核原因...</span></div>';
    hmData = await api("./api/apps/harmony-opportunity-overview");
  }
  const data = hmData;
  const pt = data.playable_totals || {};

  const subBodyHtml = hmSubtab === "playable" ? renderPlayableTab(data) : renderOverviewTab(data);

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">鸿蒙可做与提审</h2>
        <div class="section-sub">聚焦鸿蒙 5 大可做品类（AI视频 / AI助手 / AI翻译 / 翻译 / 水印相机），仅统计未在鸿蒙在架且非永久冻结的待提审包（更新时间 ${esc(data.generated_at || "-")}）</div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <button type="button" class="btn btn-sm" id="hmRefreshBtn">${icon("rotateCcw", 13)}<span>刷新数据</span></button>
        <button type="button" class="btn btn-sm btn-primary" id="hmExportBtn">${icon("download", 13)}<span>导出鸿蒙待提审 (.xlsx)</span></button>
      </div>
    </div>

    <div class="opp-rule-banner is-vivo">
      <span class="opp-rule-badge">鸿蒙筛选口径</span>
      <span>${esc(data.channel_rule || "")}</span>
    </div>

    <div class="opp-kpi-strip">
      <div class="opp-kpi-card is-clickable" data-hm-jump-sub="overview">
        <div class="opp-kpi-lbl">鸿蒙可做品类</div>
        <div class="mono opp-kpi-val" style="color:var(--primary);">${data.playable_count || 5} 类</div>
        <div class="opp-kpi-sub">${esc((data.playable_names || []).join(" · "))}</div>
      </div>
      <div class="opp-kpi-card is-clickable" data-hm-jump-sub="playable" data-hm-jump-bucket="all">
        <div class="opp-kpi-lbl">鸿蒙可做待提审（非永冻）</div>
        <div class="mono opp-kpi-val">${pt.unlisted_total || 0} 款</div>
        <div class="opp-kpi-sub">已排除鸿蒙已在架包 · 永冻排除 ${pt.perm_frozen || 0} 款</div>
      </div>
      <div class="opp-kpi-card is-clickable" data-hm-jump-sub="playable" data-hm-jump-bucket="unlisted_existing">
        <div class="opp-kpi-lbl">已有鸿蒙记录（草稿/驳回/下架）</div>
        <div class="mono opp-kpi-val" style="color:var(--green);">${pt.unlisted_existing || 0} 款</div>
        <div class="opp-kpi-sub">已在鸿蒙建档，可直接跟进修改提审</div>
      </div>
      <div class="opp-kpi-card is-clickable" data-hm-jump-sub="playable" data-hm-jump-bucket="unlisted_new">
        <div class="opp-kpi-lbl">该渠道未建档（新包待提审）</div>
        <div class="mono opp-kpi-val">${pt.unlisted_new || 0} 款</div>
        <div class="opp-kpi-sub">尚未在鸿蒙创建记录的新增待提审包体</div>
      </div>
    </div>

    <div class="subtabs">
      <button type="button" class="subtab-btn ${hmSubtab === "overview" ? "active" : ""}" data-hm-sub="overview">鸿蒙可做品类待提审汇总</button>
      <button type="button" class="subtab-btn ${hmSubtab === "playable" ? "active" : ""}" data-hm-sub="playable">鸿蒙可做待提审包（${pt.unlisted_total || 0}）</button>
    </div>

    ${subBodyHtml}
  `;

  const rerender = () => renderHarmonyOpportunities(container);

  container.querySelector("#hmRefreshBtn")?.addEventListener("click", () => {
    hmData = null;
    renderHarmonyOpportunities(container, { forceRefresh: true });
  });
  container.querySelector("#hmExportBtn")?.addEventListener("click", (e) => {
    downloadFile("./api/apps/harmony-opportunity-export", "鸿蒙可做与提审机会.xlsx", e.currentTarget);
  });

  container.querySelectorAll(".subtab-btn[data-hm-sub]").forEach((btn) => {
    btn.addEventListener("click", () => {
      hmSubtab = btn.dataset.hmSub;
      rerender();
    });
  });

  container.querySelectorAll(".opp-kpi-card[data-hm-jump-sub]").forEach((card) => {
    card.addEventListener("click", () => {
      hmSubtab = card.dataset.hmJumpSub;
      if (card.dataset.hmJumpBucket) {
        plCatKey = "";
        plReasonCat = "";
        plBucket = card.dataset.hmJumpBucket;
      }
      rerender();
    });
  });

  container.querySelectorAll(".hm-drill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      hmSubtab = "playable";
      plCatKey = btn.dataset.cat || "";
      plReasonCat = "";
      plBucket = btn.dataset.bucket || "all";
      plQuery = "";
      rerender();
    });
  });

  // 子标签 2 筛选绑定
  container.querySelector("#hmPlCatSel")?.addEventListener("change", (e) => {
    plCatKey = e.target.value;
    rerender();
  });
  container.querySelector("#hmPlBucketSel")?.addEventListener("change", (e) => {
    plBucket = e.target.value;
    rerender();
  });
  container.querySelector("#hmPlReasonSel")?.addEventListener("change", (e) => {
    plReasonCat = e.target.value;
    rerender();
  });
  container.querySelector("#hmPlHideTempChk")?.addEventListener("change", (e) => {
    plHideTempFrozen = e.target.checked;
    rerender();
  });
  container.querySelector("#hmPlQueryInp")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      plQuery = e.target.value.trim();
      rerender();
    }
  });
  container.querySelector("#hmPlQueryInp")?.addEventListener("change", (e) => {
    plQuery = e.target.value.trim();
    rerender();
  });
  container.querySelector("#hmPlCopyBtn")?.addEventListener("click", () => {
    const items = getFilteredPlayableItems(data);
    copyPackages(items.map((x) => x.package_name), "鸿蒙可做待提审");
  });

  container.querySelectorAll(".hm-jump-app").forEach((a) => {
    a.addEventListener("click", () => {
      const q = a.dataset.q || "";
      if (q) navigateTo("apps", { q });
    });
  });

  container.querySelectorAll("[data-hm-reason-idx]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.dataset.hmReasonIdx);
      const list = getFilteredPlayableItems(data);
      const item = list[idx];
      if (item) openReasonDetailModal(item);
    });
  });
}
