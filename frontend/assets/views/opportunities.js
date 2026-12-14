import { api, downloadFile, esc, hasPerm, navigateTo, openModal, toast } from "../api.js";
import { icon } from "../icons.js?v=20261204a";

let oppData = null;
let activePlatform = "vivo"; // vivo | rongyao（一级隔离视角，两个渠道彻底独立统计）
let oppSubtab = "overview"; // overview | playable | missing

// 子标签 2（当前渠道可做待提审包：不含已在架）筛选状态
let plCatKey = "";
let plBucket = "all"; // all | unlisted_existing | unlisted_new
let plReasonCat = "";
let plOnlyGe2 = false;
let plHideTempFrozen = false;
let plQuery = "";

// 子标签 3（当前渠道不在架 · 友商 2-3 家缺口）筛选状态
let msCount = "all"; // all | 3 | 2
let msOnlyPlayable = false;
let msSheet = "";
let msExcludePermFrozen = true;
let msQuery = "";
let msCatsExpanded = true;

const COPY_SVG = '<svg class="ui-icon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>';

function toneToBadgeClass(tone) {
  if (tone === "green") return "st-green";
  if (tone === "blue") return "st-blue";
  if (tone === "amber") return "st-amber";
  if (tone === "red") return "st-red";
  if (tone === "purple") return "st-purple";
  return "st-gray";
}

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

function renderTargetStatusCell(it, isMissingPool = false) {
  if (!isMissingPool) {
    if (it.bucket === "unlisted_new" || it.cell_status === "该渠道未建档") {
      return '<span class="badge opp-st-pill st-gray">未上架（该渠道未建档）</span>';
    }
    return statusCellBadge(it.cell_status || it.bucket_label);
  }
  const st = String(it.target_status || "").trim();
  if (!st || st === "未建档" || st === "该渠道未建档") {
    return '<span class="badge opp-st-pill st-gray">未上架（该渠道未建档）</span>';
  }
  return statusCellBadge(st);
}

function renderEntityInline(entityText, freezeFlag) {
  const f = String(freezeFlag || "正常");
  const extra = f && f !== "正常" ? ` ${freezeBadge(f)}` : "";
  return `<span class="opp-nowrap">${esc(entityText || "-")}${extra}</span>`;
}

function freezeBadge(flag) {
  const f = String(flag || "正常");
  if (f === "正常") return '<span class="badge opp-st-pill st-green">正常</span>';
  if (f.includes("永久冻结")) return `<span class="badge opp-st-pill st-red">${esc(f)}</span>`;
  if (f.includes("已冻结")) return `<span class="badge opp-st-pill st-amber">${esc(f)}</span>`;
  return `<span class="badge opp-st-pill st-gray">${esc(f)}</span>`;
}

function reasonCatBadgeClass(cat) {
  const s = String(cat || "");
  if (!s || s === "该渠道未建档" || s === "未提审/无记录") return "st-gray";
  if (s.includes("广告") || s.includes("冻结") || s.includes("投诉")) return "st-red";
  if (s.includes("侵权") || s.includes("不规范") || s.includes("饱和") || s.includes("功能简单") || s.includes("评估")) return "st-amber";
  if (s.includes("隐私") || s.includes("权限") || s.includes("报告")) return "st-blue";
  return "st-gray";
}

function renderReasonCell(it, idx, sourceKey) {
  const cat = it.latest_reason_cat || "未提审/无记录";
  const rtime = it.latest_reason_time || "";
  const txt = it.latest_reason || "";
  const url = it.report_url || "";
  const isPlain = cat === "该渠道未建档" || cat === "未提审/无记录";
  const hasDetail = !isPlain || Boolean(url);
  const hoverTip = [
    rtime ? `最新时间：${rtime}` : "",
    it.latest_reason_type && it.latest_reason_type !== "无记录" ? `来源：${it.latest_reason_type}` : "",
    txt || "",
    url ? (it.report_is_mobile ? "（点击查看详情与免登录移动端报告）" : "（点击查看详情）") : "（点击查看完整详情）",
  ]
    .filter(Boolean)
    .join("\n");

  if (!hasDetail) {
    return `<span class="badge opp-st-pill st-gray" title="${esc(txt || cat)}">${esc(cat)}</span>`;
  }
  return `
    <button type="button" class="badge opp-st-pill opp-reason-btn ${reasonCatBadgeClass(cat)}" data-reason-src="${esc(sourceKey)}" data-reason-idx="${idx}" title="${esc(hoverTip)}">
      <span>${esc(cat)}</span>
      <span class="opp-reason-dot" aria-hidden="true"></span>
    </button>`;
}

async function copyPlainText(text, label) {
  const s = String(text || "").trim();
  if (!s) {
    toast(`暂无可复制的${label}`, "err");
    return;
  }
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(s);
    } else {
      const ta = document.createElement("textarea");
      ta.value = s;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    toast(`已复制${label}`, "ok");
  } catch (_) {
    toast("复制失败，请手动复制", "err");
  }
}

async function openVivoEntityBatchModal(container, opts = {}) {
  let scope = opts.scope === "all" ? "all" : "playable";
  let activeEntityName = String(opts.entityName || "").trim();
  const openedUrls = new Set();
  const revealedCreds = new Map();
  let expandedManualPkg = "";
  let lastImportResult = null;
  let dirtyMain = false;

  const canEdit = hasPerm("apps_edit");

  async function loadAndRender() {
    const body = openModal(
      "vivo 超 14 天审核报告 · 按主体一次登录工作台",
      '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>正在按主体聚合超 14 天 vivo 审核报告...</span></div>'
    );
    document.getElementById("modalCard")?.classList.add("is-wide");

    let res;
    try {
      res = await api(`./api/apps/vivo-expired-reports/by-entity?scope=${encodeURIComponent(scope)}`);
    } catch (err) {
      body.innerHTML = `<div class="empty-box">加载失败：${esc(err?.message || err)}</div>`;
      return;
    }

    const entities = res.entities || [];
    if (!entities.length) {
      body.innerHTML = `
        <div class="vb-top-bar">
          <div class="vb-scope-tabs">
            <button type="button" class="btn btn-sm ${scope === "playable" ? "btn-primary" : ""}" data-vb-scope="playable">IAA vivo 可做池</button>
            <button type="button" class="btn btn-sm ${scope === "all" ? "btn-primary" : ""}" data-vb-scope="all">全库未在架 vivo</button>
          </div>
        </div>
        <div class="empty-box">当前范围下所有 vivo 审核报告均已补全明文，暂无需要登录后台补看的超 14 天记录。</div>
      `;
      body.querySelectorAll("[data-vb-scope]").forEach((b) => {
        b.addEventListener("click", () => {
          scope = b.dataset.vbScope;
          activeEntityName = "";
          loadAndRender();
        });
      });
      return;
    }

    let curEnt = entities.find((e) => e.entity_name === activeEntityName) || entities[0];
    activeEntityName = curEnt.entity_name;

    const renderBody = () => {
      curEnt = entities.find((e) => e.entity_name === activeEntityName) || entities[0];
      const items = curEnt.items || [];
      const credKey = `${curEnt.entity_id || ""}:${curEnt.vivo_account_id || ""}`;
      const creds = revealedCreds.get(credKey) || null;
      const unopenedCount = items.filter((x) => !openedUrls.has(x.pc_report_url)).length;
      const batchBtnText =
        items.length <= 6
          ? `2. 一键打开「${curEnt.entity_name}」全部 ${items.length} 份报告`
          : unopenedCount > 0
            ? `2. 分批打开下 ${Math.min(5, unopenedCount)} 份报告（剩余 ${unopenedCount}/${items.length}）`
            : `2. 重新打开前 5 份报告（已全部打开 ${items.length}/${items.length}）`;

      const chipsHtml = entities
        .map(
          (e) => `
          <button type="button" class="vb-ent-chip ${e.entity_name === curEnt.entity_name ? "active" : ""}" data-vb-ent="${esc(e.entity_name)}">
            <span>${esc(e.entity_name)}</span>
            <span class="mono vb-ent-chip-cnt">${e.count}</span>
          </button>`
        )
        .join("");

      const credHtml = creds
        ? `
          <div class="vb-cred-box">
            <span><span class="muted">手机号：</span><b class="mono">${esc(creds.phone || "-")}</b> ${creds.phone ? `<button type="button" class="btn btn-xs" data-vb-copy="${esc(creds.phone)}" data-vb-copy-lbl="手机号">复制</button>` : ""}</span>
            <span><span class="muted">邮箱：</span><b class="mono">${esc(creds.email || "-")}</b> ${creds.email ? `<button type="button" class="btn btn-xs" data-vb-copy="${esc(creds.email)}" data-vb-copy-lbl="邮箱">复制</button>` : ""}</span>
            <span><span class="muted">密码：</span><b class="mono">${esc(creds.password || "-")}</b> ${creds.password ? `<button type="button" class="btn btn-xs" data-vb-copy="${esc(creds.password)}" data-vb-copy-lbl="密码">复制</button>` : ""}</span>
          </div>`
        : "";

      const rowsHtml = items
        .map((it) => {
          const isOpened = openedUrls.has(it.pc_report_url);
          const isManualOpen = expandedManualPkg === it.package_name;
          return `
            <tr>
              <td class="mono opp-nowrap">${esc(it.app_code || "-")}</td>
              <td class="opp-nowrap">
                <b>${esc(it.app_name || "-")}</b>
                <div class="mono muted" style="font-size:11px;">${esc(it.package_name || "-")}</div>
              </td>
              <td class="opp-nowrap"><span class="badge opp-st-pill st-gray">${esc(it.cat_title || "-")}</span></td>
              <td class="mono opp-nowrap" style="font-size:11.5px;">${esc(it.latest_reason_time || "-")}</td>
              <td class="opp-nowrap"><span class="badge opp-st-pill ${reasonCatBadgeClass(it.latest_reason_cat)}" title="${esc(it.latest_reason || "")}">${esc(it.latest_reason_cat || "-")}</span></td>
              <td class="opp-nowrap">
                <a href="${esc(it.pc_report_url)}" target="_blank" rel="noopener noreferrer" class="btn btn-xs ${isOpened ? "" : "btn-primary"} vb-open-one" data-vb-url="${esc(it.pc_report_url)}">${isOpened ? "已打开·再看" : "直达报告"}</a>
                ${canEdit ? `<button type="button" class="btn btn-xs vb-toggle-manual" data-vb-pkg="${esc(it.package_name)}" style="margin-left:4px;">${isManualOpen ? "收起" : "填原因"}</button>` : ""}
              </td>
            </tr>
            ${
              canEdit && isManualOpen
                ? `<tr><td colspan="6" style="background:var(--surface-subtle, rgba(0,0,0,0.02));padding:8px 10px;">
                    <div class="vb-manual-row">
                      <input type="text" class="vb-manual-inp" data-vb-pkg="${esc(it.package_name)}" data-vb-app="${esc(it.app_name)}" placeholder="粘贴或输入该包的审核驳回原因，保存后永久入库..." />
                      <button type="button" class="btn btn-xs btn-primary vb-save-manual" data-vb-pkg="${esc(it.package_name)}" data-vb-app="${esc(it.app_name)}">保存永久入库</button>
                    </div>
                  </td></tr>`
                : ""
            }`;
        })
        .join("");

      const importResultHtml = lastImportResult
        ? `
          <div class="vb-import-result">
            <div style="font-weight:600;color:var(--green);">
              本次共识别 ${lastImportResult.total_urls} 条免登录链接：成功入库 ${lastImportResult.saved} 条，已过期 ${lastImportResult.expired} 条，异常 ${lastImportResult.errors} 条
            </div>
            ${(lastImportResult.items || [])
              .map(
                (r) => `
                <div class="vb-import-item">
                  <span class="badge opp-st-pill ${r.fetch_status === "ok" ? "st-green" : "st-red"}">${esc(r.fetch_status === "ok" ? "已入库" : r.fetch_status)}</span>
                  <b style="margin-left:6px;">${esc(r.app_name || r.package_name || r.token)}</b>
                  ${r.package_name ? `<span class="mono muted" style="margin-left:4px;">(${esc(r.package_name)})</span>` : ""}
                  ${r.evidence_count ? `<span class="badge opp-st-pill st-blue" style="margin-left:4px;">含 ${r.evidence_count} 份证据</span>` : ""}
                  <div class="muted" style="margin-top:3px;">${esc(r.reject_summary || r.error || "无明细")}</div>
                </div>`
              )
              .join("")}
          </div>`
        : "";

      body.innerHTML = `
        <div class="vb-top-bar">
          <div class="vb-scope-tabs">
            <button type="button" class="btn btn-sm ${scope === "playable" ? "btn-primary" : ""}" data-vb-scope="playable">IAA vivo 可做池</button>
            <button type="button" class="btn btn-sm ${scope === "all" ? "btn-primary" : ""}" data-vb-scope="all">全库未在架 vivo</button>
          </div>
          <div class="muted" style="font-size:12px;">
            当前范围待查 <b>${res.total_items}</b> 款，涉及 <b>${res.total_entities}</b> 个主体（点击任意主体，登一次即可连续处理该主体下全部报告）
          </div>
        </div>

        <div class="vb-entity-chips">${chipsHtml}</div>

        <div class="vb-step-card">
          <div class="vb-step-head">
            <div class="vb-step-title">
              <span class="vb-step-num">1</span>
              <span>登录「${esc(curEnt.entity_name)}」vivo 开发者后台（主账号或已授权子账号均可）</span>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
              ${canEdit && curEnt.entity_id && curEnt.vivo_account_id ? `<button type="button" class="btn btn-xs" id="vbRevealCredBtn">${creds ? "隐藏凭据" : "查看/复制登录账号"}</button>` : ""}
              <a href="${esc(curEnt.login_url || "https://dev.vivo.com.cn/home")}" target="_blank" rel="noopener noreferrer" class="btn btn-sm btn-primary">1. 跳转 vivo 开发者后台登录</a>
            </div>
          </div>
          <div class="muted" style="font-size:12px;">
            主体全称：<b>${esc(curEnt.entity_full_name || curEnt.entity_name)}</b>
            ${curEnt.account_status ? ` · 账号状态：<span class="badge opp-st-pill ${curEnt.account_status.includes("冻") ? "st-amber" : "st-green"}">${esc(curEnt.account_status)}</span>` : ""}
            ${curEnt.phone_masked ? ` · 手机：<span class="mono">${esc(curEnt.phone_masked)}</span>` : ""}
            ${curEnt.email_masked ? ` · 邮箱：<span class="mono">${esc(curEnt.email_masked)}</span>` : ""}
          </div>
          ${credHtml}
        </div>

        <div class="vb-step-card">
          <div class="vb-step-head">
            <div class="vb-step-title">
              <span class="vb-step-num">2</span>
              <span>登录后一键连续打开「${esc(curEnt.entity_name)}」全部 ${items.length} 份审核报告</span>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
              <button type="button" class="btn btn-sm btn-primary" id="vbOpenBatchBtn">${esc(batchBtnText)}</button>
              ${items.length > 6 ? `<button type="button" class="btn btn-xs" id="vbOpenAllBtn">全部打开 (${items.length})</button>` : ""}
            </div>
          </div>
          <div class="muted" style="font-size:11.5px;margin-bottom:8px;">
            已在浏览器登录「${esc(curEnt.entity_name)}」后，点上方按钮或下方任意「直达报告」都会免搜索直达对应审核报告；若一次打开多个标签被浏览器拦截，请点击地址栏右侧允许弹窗。
          </div>
          <div class="vb-list-wrap">
            <table class="opp-compact-table">
              <thead>
                <tr>
                  <th>AppCode</th>
                  <th>应用名 / 包名</th>
                  <th>品类</th>
                  <th>最新驳回时间</th>
                  <th>当前邮件状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>${rowsHtml}</tbody>
            </table>
          </div>
        </div>

        ${
          canEdit
            ? `
            <div class="vb-step-card" style="margin-bottom:0;">
              <div class="vb-step-head">
                <div class="vb-step-title">
                  <span class="vb-step-num">3</span>
                  <span>在报告页点「复制免登录链接」粘贴到此，一键批量解析永久入库（不再过期）</span>
                </div>
                <button type="button" class="btn btn-sm btn-primary" id="vbImportLinksBtn">批量解析并永久入库</button>
              </div>
              <textarea id="vbImportLinksInp" class="vb-import-area" placeholder="把刚打开的审核报告页中点击「复制免登录链接」得到的 1 条或多条链接整段粘贴进来（支持夹杂 vivo 提示文字，系统自动正则提取 https://dev.vivo.com.cn/wap/auditReport?code=... 并自动匹配对应包名入库）"></textarea>
              ${importResultHtml}
            </div>`
            : ""
        }
      `;

      body.querySelectorAll("[data-vb-scope]").forEach((b) => {
        b.addEventListener("click", () => {
          const ns = b.dataset.vbScope;
          if (ns && ns !== scope) {
            scope = ns;
            expandedManualPkg = "";
            loadAndRender();
          }
        });
      });

      body.querySelectorAll("[data-vb-ent]").forEach((b) => {
        b.addEventListener("click", () => {
          activeEntityName = b.dataset.vbEnt || "";
          expandedManualPkg = "";
          renderBody();
        });
      });

      body.querySelector("#vbRevealCredBtn")?.addEventListener("click", async (e) => {
        if (revealedCreds.has(credKey)) {
          revealedCreds.delete(credKey);
          renderBody();
          return;
        }
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = "读取中...";
        try {
          const sec = await api(`./api/entities/${curEnt.entity_id}/accounts/${curEnt.vivo_account_id}/secrets`);
          revealedCreds.set(credKey, sec);
          renderBody();
        } catch (err) {
          toast(`读取凭据失败：${err.message || err}`, "err");
          btn.disabled = false;
          btn.textContent = "查看/复制登录账号";
        }
      });

      body.querySelectorAll("[data-vb-copy]").forEach((b) => {
        b.addEventListener("click", () => copyPlainText(b.dataset.vbCopy, b.dataset.vbCopyLbl || "内容"));
      });

      const openUrlList = (urls) => {
        let blocked = 0;
        let opened = 0;
        for (const u of urls) {
          const w = window.open(u, "_blank", "noopener,noreferrer");
          if (!w) {
            blocked += 1;
          } else {
            opened += 1;
            openedUrls.add(u);
          }
        }
        if (blocked > 0) {
          toast(`已打开 ${opened} 份报告，另有 ${blocked} 份被浏览器拦截；请允许本站点弹窗后再点一次，或直接逐条点「直达报告」`, "err");
        } else if (opened > 0) {
          toast(`已打开 ${opened} 份「${curEnt.entity_name}」审核报告标签页`, "ok");
        }
        renderBody();
      };

      body.querySelector("#vbOpenBatchBtn")?.addEventListener("click", () => {
        if (items.length <= 6) {
          openUrlList(items.map((x) => x.pc_report_url));
        } else {
          const pending = items.filter((x) => !openedUrls.has(x.pc_report_url));
          const slice = (pending.length ? pending : items).slice(0, 5);
          openUrlList(slice.map((x) => x.pc_report_url));
        }
      });

      body.querySelector("#vbOpenAllBtn")?.addEventListener("click", () => {
        openUrlList(items.map((x) => x.pc_report_url));
      });

      body.querySelectorAll(".vb-open-one").forEach((a) => {
        a.addEventListener("click", () => {
          const u = a.dataset.vbUrl;
          if (u) openedUrls.add(u);
          setTimeout(renderBody, 120);
        });
      });

      body.querySelectorAll(".vb-toggle-manual").forEach((b) => {
        b.addEventListener("click", () => {
          const pkg = b.dataset.vbPkg || "";
          expandedManualPkg = expandedManualPkg === pkg ? "" : pkg;
          renderBody();
        });
      });

      body.querySelectorAll(".vb-save-manual").forEach((b) => {
        b.addEventListener("click", async () => {
          const pkg = b.dataset.vbPkg || "";
          const appName = b.dataset.vbApp || "";
          const inp = body.querySelector(`.vb-manual-inp[data-vb-pkg="${CSS.escape(pkg)}"]`);
          const reasonText = (inp?.value || "").trim();
          if (!reasonText) {
            toast("请先输入或粘贴审核驳回原因", "err");
            return;
          }
          b.disabled = true;
          b.textContent = "保存中...";
          try {
            await api("./api/apps/vivo-expired-reports/manual-reason", {
              method: "POST",
              body: { package_name: pkg, app_name: appName, reason_text: reasonText },
            });
            toast(`已永久保存「${appName || pkg}」的审核驳回原因`, "ok");
            expandedManualPkg = "";
            dirtyMain = true;
            oppData = null;
            await loadAndRender();
            if (container) renderOpportunities(container, { forceRefresh: true });
          } catch (err) {
            toast(`保存失败：${err.message || err}`, "err");
            b.disabled = false;
            b.textContent = "保存永久入库";
          }
        });
      });

      body.querySelector("#vbImportLinksBtn")?.addEventListener("click", async (e) => {
        const inp = body.querySelector("#vbImportLinksInp");
        const rawText = (inp?.value || "").trim();
        if (!rawText) {
          toast("请先粘贴至少一条 vivo 免登录审核报告链接", "err");
          return;
        }
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = "正在解析入库...";
        try {
          const imp = await api("./api/apps/vivo-mobile-reports/import-links", {
            method: "POST",
            body: { raw_text: rawText },
          });
          lastImportResult = imp;
          toast(`批量解析完成：成功永久入库 ${imp.saved || 0} 份审核报告`, imp.saved > 0 ? "ok" : "err");
          if (imp.saved > 0) {
            dirtyMain = true;
            oppData = null;
            await loadAndRender();
            if (container) renderOpportunities(container, { forceRefresh: true });
          } else {
            renderBody();
          }
        } catch (err) {
          toast(`导入失败：${err.message || err}`, "err");
          btn.disabled = false;
          btn.textContent = "批量解析并永久入库";
        }
      });
    };

    renderBody();
  }

  await loadAndRender();
  if (dirtyMain && container) {
    renderOpportunities(container, { forceRefresh: true });
  }
}

function openReasonDetailModal(it, plabel, container = null, ch = null) {
  const cat = it.latest_reason_cat || "未提审/无记录";
  const rtime = it.latest_reason_time || "-";
  const rtype = it.latest_reason_type || "-";
  const txt = it.latest_reason || "暂无详细说明";
  const url = it.report_url || "";
  const isMobile = Boolean(it.report_is_mobile);
  const evs = Array.isArray(it.evidence_urls) ? it.evidence_urls : [];
  const curStatus = it.cell_status || it.target_status || "未上架（该渠道未建档）";
  const entityStr = it.entity || it.entities || "-";
  const isVivoPcOnly = (it.platform === "vivo" || plabel === "vivo") && !isMobile && url.includes("reviewReport");

  const actionLinks = [];
  if (url) {
    actionLinks.push(
      isMobile
        ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm btn-primary">免登录打开移动端审核报告</a>`
        : `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm">打开当前 PC 端审核报告（需登录）</a>`
    );
  }
  evs.forEach((ev, idx) => {
    if (ev && ev.url) {
      actionLinks.push(
        `<a href="${esc(ev.url)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm">${esc(ev.name ? `查看测试证据：${ev.name}` : `查看测试录屏 ${idx + 1}`)}</a>`
      );
    }
  });

  let sameEntityCta = "";
  if (isVivoPcOnly) {
    const sameCnt = (ch?.playable_items || []).filter(
      (x) =>
        (x.entity || "-") === entityStr &&
        !x.report_is_mobile &&
        String(x.report_url || "").includes("reviewReport")
    ).length;
    sameEntityCta = `
      <div class="vb-entity-cta">
        <div class="vb-entity-cta-txt">
          <b>同主体一次登录全部搞定：</b>主体 <b>${esc(entityStr)}</b>${sameCnt > 1 ? ` 在 vivo 可做池中共有 <b>${sameCnt}</b> 款超 14 天待查报告` : " 的超 14 天审核报告"}。登一次该主体后台即可一键连开全部报告，并把复制的免登录分享链接批量解析永久入库。
        </div>
        <button type="button" class="btn btn-sm btn-primary" id="oppOpenSameEntityBatchBtn">登录并处理「${esc(entityStr)}」全部报告</button>
      </div>`;
  }

  const bodyHtml = `
    <div class="opp-modal-meta">
      <div><span class="muted">应用名称：</span><b>${esc(it.app_name || "-")}</b>${it.app_code ? ` <span class="mono muted">(${esc(it.app_code)})</span>` : ""}</div>
      <div><span class="muted">包名：</span><span class="mono">${esc(it.package_name || "-")}</span></div>
      <div><span class="muted">归属主体：</span><span>${esc(entityStr)}</span> ${freezeBadge(it.freeze_flag)}</div>
      <div><span class="muted">${esc(plabel)} 当前状态：</span>${statusCellBadge(curStatus === "未建档" || curStatus === "该渠道未建档" ? "未上架（该渠道未建档）" : curStatus)}</div>
      <div><span class="muted">原因分类：</span><span class="badge opp-st-pill ${reasonCatBadgeClass(cat)}">${esc(cat)}</span> <span class="muted" style="margin-left:8px;">类型：${esc(rtype)}</span></div>
      <div><span class="muted">最新时间：</span><span class="mono">${esc(rtime)}</span></div>
    </div>
    <div class="opp-modal-reason-box">${esc(txt)}</div>
    ${actionLinks.length ? `<div class="opp-modal-actions">${actionLinks.join("")}</div>` : ""}
    ${sameEntityCta}
  `;
  const modalBody = openModal(`${plabel} 最新驳回 / 未上架原因详情`, bodyHtml);
  modalBody.querySelector("#oppOpenSameEntityBatchBtn")?.addEventListener("click", () => {
    openVivoEntityBatchModal(container, { entityName: entityStr, scope: "playable" });
  });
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

function resetChannelFilters() {
  plCatKey = "";
  plBucket = "all";
  plReasonCat = "";
  plOnlyGe2 = false;
  plQuery = "";
  msCount = "all";
  msOnlyPlayable = false;
  msSheet = "";
  msQuery = "";
}

function getFilteredPlayableItems(ch) {
  const q = plQuery.trim().toLowerCase();
  const bucketRank = { unlisted_existing: 0, unlisted_new: 1 };
  return (ch.playable_items || [])
    .filter((it) => {
      if (plCatKey && it.cat_key !== plCatKey) return false;
      if (plBucket === "unlisted_existing" && it.bucket !== "unlisted_existing") return false;
      if (plBucket === "unlisted_new" && it.bucket !== "unlisted_new") return false;
      if (plReasonCat && (it.latest_reason_cat || "") !== plReasonCat) return false;
      if (plOnlyGe2 && Number(it.other_on_cnt || 0) < 2) return false;
      if (plHideTempFrozen && String(it.freeze_flag || "").includes("已冻结")) return false;
      if (q) {
        const hay = `${it.app_code} ${it.app_name} ${it.base_name} ${it.diff_names} ${it.package_name} ${it.entity} ${it.cat_title} ${it.latest_reason_cat} ${it.latest_reason}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    })
    .sort((a, b) => {
      if (b.other_on_cnt !== a.other_on_cnt) return b.other_on_cnt - a.other_on_cnt;
      const br = (bucketRank[a.bucket] ?? 9) - (bucketRank[b.bucket] ?? 9);
      if (br !== 0) return br;
      return String(b.app_code || "").localeCompare(String(a.app_code || ""), "zh-CN", { numeric: true });
    });
}

function getFilteredMissingItems(ch) {
  const pool = ch.missing_pool || { items: [], categories: [] };
  const q = msQuery.trim().toLowerCase();
  return (pool.items || []).filter((it) => {
    if (msCount === "3" && Number(it.other_cnt) < 3) return false;
    if (msCount === "2" && Number(it.other_cnt) !== 2) return false;
    if (msOnlyPlayable && !it.is_playable) return false;
    if (msSheet && it.sheet_name !== msSheet) return false;
    if (msExcludePermFrozen && it.freeze_flag === "永久冻结") return false;
    if (q) {
      const hay = `${it.app_code} ${it.app_name} ${it.package_name} ${it.entities} ${it.sheet_name} ${it.other_combo} ${it.top8_note} ${it.latest_reason_cat} ${it.latest_reason}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function renderOverviewTab(ch) {
  const plabel = ch.label;
  const pt = ch.playable_totals || {};
  const fe = ch.freeze_entities || {};
  const permText = (fe.perm_frozen || []).map((e) => e.short_name).join("、") || "无";
  const tempText = (fe.temp_frozen || []).map((e) => e.short_name).join("、") || "无";

  const rowsHtml = (ch.top8 || [])
    .map((s) => {
      const tempNote = s.unlisted_temp_frozen ? `含已冻主体(非永久) ${s.unlisted_temp_frozen} 款` : "主体正常";
      const rowCls = s.is_playable ? "" : "opp-row-restricted";
      const totalAvailCell = s.is_playable
        ? `<button type="button" class="btn btn-xs opp-drill-btn" data-cat="${esc(s.cat_key)}" data-bucket="all" data-ge2="0" style="font-weight:700;">${s.unlisted_total} 款</button>`
        : `<span class="muted">${s.unlisted_total} 款</span>`;
      const existCell = s.is_playable
        ? `<button type="button" class="btn btn-xs opp-drill-btn" data-cat="${esc(s.cat_key)}" data-bucket="unlisted_existing" data-ge2="0">${s.unlisted_existing} 款</button>`
        : `<span class="muted">${s.unlisted_existing} 款</span>`;
      const newCell = s.is_playable
        ? `<button type="button" class="btn btn-xs opp-drill-btn" data-cat="${esc(s.cat_key)}" data-bucket="unlisted_new" data-ge2="0">${s.unlisted_new} 款</button>`
        : `<span class="muted">${s.unlisted_new} 款</span>`;
      const ge2Cell = s.is_playable
        ? (s.unlisted_other_ge2 > 0
            ? `<button type="button" class="btn btn-xs btn-primary opp-drill-btn" data-cat="${esc(s.cat_key)}" data-bucket="all" data-ge2="1">${s.unlisted_other_ge2} 款</button>`
            : '<span class="muted">0</span>')
        : `<span class="muted">${s.unlisted_other_ge2}</span>`;

      return `
      <tr class="${rowCls}">
        <td class="mono" style="font-weight:700;">#${s.rank}</td>
        <td>
          <b>${esc(s.top8_name)}</b>
          <div class="muted" style="font-size:11px;">统计口径：${esc(s.sheet_label)}</div>
        </td>
        <td><span class="badge ${toneToBadgeClass(s.status_tone)}">${esc(s.status_tag)}</span></td>
        <td style="font-size:12px;color:var(--text-secondary);min-width:220px;">${esc(s.restriction)}</td>
        <td class="mono col-right">${s.total_cat}</td>
        <td class="mono col-right muted">${s.perm_frozen}</td>
        <td class="mono col-right">${totalAvailCell}</td>
        <td class="mono col-right">${existCell}</td>
        <td class="mono col-right">${newCell}</td>
        <td class="mono col-right">${ge2Cell}</td>
        <td style="font-size:11.5px;color:var(--text-secondary);">${esc(tempNote)}</td>
      </tr>`;
    })
    .join("");

  const subtotalRow = `
    <tr class="opp-row-subtotal">
      <td class="mono" style="font-weight:700;">小计</td>
      <td>
        <b>仅 ${esc(plabel)} 可做 ${ch.playable_count} 类待提审合计</b>
        <div class="muted" style="font-size:11px;">${esc((ch.playable_names || []).join(" / "))}</div>
      </td>
      <td><span class="badge st-green">不含在架与受限</span></td>
      <td style="font-size:12px;color:var(--text-secondary);">已自动排除本渠道已在架包及永久冻结主体，仅汇总 ${esc(plabel)} 可做待提审池</td>
      <td class="mono col-right"><b>${pt.total_cat || 0}</b></td>
      <td class="mono col-right"><b>${pt.perm_frozen || 0}</b></td>
      <td class="mono col-right"><b>${pt.unlisted_total || 0} 款</b></td>
      <td class="mono col-right"><b>${pt.unlisted_existing || 0} 款</b></td>
      <td class="mono col-right"><b>${pt.unlisted_new || 0} 款</b></td>
      <td class="mono col-right"><b style="color:var(--primary);">${pt.unlisted_other_ge2 || 0} 款</b></td>
      <td style="font-size:11.5px;color:var(--text-secondary);">含已冻主体 ${pt.unlisted_temp_frozen || 0} 款</td>
    </tr>`;

  return `
    <div class="card card-flush" style="margin-bottom:14px;">
      <div class="opp-card-head">
        <div>
          <div class="opp-card-title">${esc(plabel)} Top 8 限制与未上架待提审总览（已排除本渠道已在架包）</div>
          <div class="opp-card-sub">白色行为 ${esc(plabel)} 可做品类（点击数字直接下钻待提审明细与最新驳回/下架原因）；浅灰行为受限 / 不可做品类，不计入可做小计</div>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th style="width:58px;">Top 8</th>
              <th style="width:180px;">品类（库内匹配）</th>
              <th style="width:118px;">策略判定</th>
              <th>${esc(plabel)} 限制与跑量说明</th>
              <th class="col-right">未在架候选</th>
              <th class="col-right">永久冻结排除</th>
              <th class="col-right">待提审可用</th>
              <th class="col-right">已有记录</th>
              <th class="col-right">未建档</th>
              <th class="col-right">友商 ≥2 家在架</th>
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
        <span><b>${esc(plabel)} 永久冻结主体（已自动剔除）</b>：${esc(permText)}</span>
        <span><b>${esc(plabel)} 已冻结(非永久)主体（保留并标注）</b>：${esc(tempText)}</span>
        <span class="muted">可在「主体管理」页随时查看或解除锁定状态</span>
      </div>
    </div>
  `;
}

function renderPlayableTab(ch) {
  const plabel = ch.label;
  const catOpts = (ch.playable_summary || [])
    .map((c) => `<option value="${esc(c.cat_key)}" ${plCatKey === c.cat_key ? "selected" : ""}>#${c.rank} ${esc(c.cat_title)}（${c.unlisted_total}款）</option>`)
    .join("");

  const reasonCounts = new Map();
  for (const it of ch.playable_items || []) {
    const rc = it.latest_reason_cat || "未提审/无记录";
    reasonCounts.set(rc, (reasonCounts.get(rc) || 0) + 1);
  }
  const reasonOpts = [...reasonCounts.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([rc, cnt]) => `<option value="${esc(rc)}" ${plReasonCat === rc ? "selected" : ""}>${esc(rc)}（${cnt}）</option>`)
    .join("");

  const list = getFilteredPlayableItems(ch);
  const exCnt = list.filter((x) => x.bucket === "unlisted_existing").length;
  const newCnt = list.length - exCnt;

  const rowsHtml = list
    .map((it, idx) => `
      <tr>
        <td class="mono opp-nowrap">${esc(it.app_code || "-")}</td>
        <td class="opp-nowrap">
          <a href="javascript:void(0)" class="opp-jump-app" data-q="${esc(it.package_name || it.app_name)}" style="color:var(--text);text-decoration:none;" title="${esc(it.diff_names ? `差异名：${it.diff_names}` : it.app_name)}"><b>${esc(it.app_name)}</b></a>
          ${it.diff_names ? `<span class="muted" style="font-size:11px;margin-left:4px;" title="差异名：${esc(it.diff_names)}">(含差异名)</span>` : ""}
        </td>
        <td class="mono opp-nowrap" style="font-size:12px;">${esc(it.package_name || "-")}</td>
        <td class="opp-nowrap"><span class="badge opp-st-pill st-gray">#${it.top8_rank} ${esc(it.cat_title.replace(/（.*?）/g, ""))}</span></td>
        <td class="opp-nowrap">${renderEntityInline(it.entity, it.freeze_flag)}</td>
        <td class="opp-nowrap">${renderTargetStatusCell(it, false)}</td>
        <td class="opp-nowrap">${renderReasonCell(it, idx, "playable")}</td>
        <td class="mono col-right opp-nowrap" title="${esc(it.other_on_str || "-")}">
          ${it.other_on_cnt >= 2 ? `<span class="badge opp-st-pill st-green">${it.other_on_cnt} 家</span>` : `<span class="muted">${it.other_on_cnt} 家</span>`}
          ${it.other_on_str && it.other_on_str !== "-" ? `<span class="muted" style="font-size:11px;margin-left:4px;">${esc(it.other_on_str)}</span>` : ""}
        </td>
        <td class="opp-nowrap">${statusCellBadge(it.vivo)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.oppo)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.rongyao)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.huawei)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.xiaomi)}</td>
      </tr>`)
    .join("");

  return `
    <div class="filter-bar">
      <select id="oppPlCatSel" aria-label="${esc(plabel)} 可做品类筛选">
        <option value="">全部 ${esc(plabel)} 可做 ${ch.playable_count} 类（${esc((ch.playable_names || []).join(" / "))}）</option>
        ${catOpts}
      </select>
      <select id="oppPlBucketSel" aria-label="待提审分组筛选">
        <option value="all" ${plBucket === "all" ? "selected" : ""}>全部待提审（已有记录 + 未建档）</option>
        <option value="unlisted_existing" ${plBucket === "unlisted_existing" ? "selected" : ""}>已有渠道记录（驳回/下架/未上架/审核中）</option>
        <option value="unlisted_new" ${plBucket === "unlisted_new" ? "selected" : ""}>该渠道未建档（全新待提审）</option>
      </select>
      <select id="oppPlReasonSel" aria-label="最新原因筛选">
        <option value="">全部原因分类</option>
        ${reasonOpts}
      </select>
      <label class="opp-chk"><input type="checkbox" id="oppPlGe2Chk" ${plOnlyGe2 ? "checked" : ""} /><span>仅看友商 ≥2 家在架</span></label>
      <label class="opp-chk"><input type="checkbox" id="oppPlHideTempChk" ${plHideTempFrozen ? "checked" : ""} /><span>隐藏已冻结(非永久)主体</span></label>
      <input type="text" id="oppPlQueryInp" value="${esc(plQuery)}" placeholder="搜 AppCode / 名称 / 包名 / 原因..." style="min-width:190px;" />
      <button type="button" class="btn btn-sm" id="oppPlCopyBtn">${COPY_SVG}<span>复制包名 (${list.length})</span></button>
    </div>

    <div class="opp-result-meta">
      仅展示 <b>${esc(plabel)} 未上架且非永久冻结</b>的可做包（已剔除本渠道已在架包）：当前共 <b>${list.length}</b> 款（<b>已有记录 ${exCnt} 款</b> · <b>未建档 ${newCnt} 款</b>），按友商在架数倒序排列
    </div>

    <div class="card card-flush">
      <div class="table-wrap">
        <table class="opp-compact-table">
          <thead>
            <tr>
              <th>AppCode</th>
              <th>App名称</th>
              <th>包名</th>
              <th>${esc(plabel)} 可做品类</th>
              <th>主体 / ${esc(plabel)}冻结</th>
              <th>${esc(plabel)} 当前状态</th>
              <th>最新驳回 / 未上架原因</th>
              <th class="col-right">友商在架</th>
              <th>vivo</th>
              <th>OPPO</th>
              <th>荣耀</th>
              <th>华为</th>
              <th>小米</th>
            </tr>
          </thead>
          <tbody>${rowsHtml || '<tr><td colspan="13" class="muted" style="text-align:center;padding:30px;">当前筛选条件下暂无待提审包体</td></tr>'}</tbody>
        </table>
      </div>
    </div>
  `;
}

function renderMissingTab(ch) {
  const plabel = ch.label;
  const pool = ch.missing_pool || { count_3: 0, count_2: 0, total: 0, playable_total: 0, categories: [], items: [] };
  const list = getFilteredMissingItems(ch);

  const visibleCats = (pool.categories || []).filter((c) => {
    if (msOnlyPlayable && !c.is_playable) return false;
    if (msCount === "3" && c.count_3 <= 0) return false;
    if (msCount === "2" && c.count_2 <= 0) return false;
    return true;
  });

  const catChipsHtml = visibleCats
    .map((c) => {
      const cnt = msCount === "3" ? c.count_3 : msCount === "2" ? c.count_2 : c.total;
      const isActive = msSheet === c.sheet_name;
      const isRestricted = !c.is_playable && Boolean(c.top8_note);
      const chipCls = c.is_playable ? "is-playable" : isRestricted ? "is-restricted" : "";
      const tagHtml = c.is_playable
        ? `<span class="opp-cat-tag">${esc(plabel)}可做</span>`
        : isRestricted
          ? `<span class="opp-cat-tag is-warn">受限</span>`
          : "";
      return `
        <button type="button" class="opp-cat-chip ${isActive ? "active" : ""} ${chipCls}" data-ms-sheet="${esc(c.sheet_name)}" title="${esc(c.top8_note || c.sheet_name)}">
          <span>${esc(c.sheet_name)}</span>
          ${tagHtml}
          <span class="mono opp-cat-cnt">${c.count_3 > 0 && msCount === "all" ? `3家:${c.count_3} / 2家:${c.count_2}` : `${cnt}款`}</span>
        </button>`;
    })
    .join("");

  const catSelectOpts = visibleCats
    .map((c) => `<option value="${esc(c.sheet_name)}" ${msSheet === c.sheet_name ? "selected" : ""}>${esc(c.sheet_name)}${c.is_playable ? ` [${plabel}可做]` : c.top8_note ? ` [${c.top8_note}]` : ""}（3家:${c.count_3} / 2家:${c.count_2}）</option>`)
    .join("");

  const rowsHtml = list
    .map((it, idx) => {
      const policyHtml = it.top8_note
        ? `<span class="badge opp-st-pill ${toneToBadgeClass(it.top8_tone)}">${esc(it.top8_note)}</span>`
        : '<span class="muted">非 Top 8</span>';
      return `
      <tr>
        <td class="opp-nowrap"><b>${esc(it.sheet_name)}</b></td>
        <td class="opp-nowrap">${policyHtml}</td>
        <td class="mono opp-nowrap">${esc(it.app_code || "-")}</td>
        <td class="opp-nowrap"><a href="javascript:void(0)" class="opp-jump-app" data-q="${esc(it.package_name || it.app_name)}" style="color:var(--text);text-decoration:none;"><b>${esc(it.app_name)}</b></a></td>
        <td class="mono opp-nowrap" style="font-size:12px;">${esc(it.package_name || "-")}</td>
        <td class="opp-nowrap">${renderEntityInline(it.entities, it.freeze_flag)}</td>
        <td class="opp-nowrap">${renderTargetStatusCell(it, true)}</td>
        <td class="opp-nowrap">${renderReasonCell(it, idx, "missing")}</td>
        <td class="opp-nowrap" title="${esc(it.other_combo || "-")}">
          <span class="badge opp-st-pill ${it.other_cnt >= 3 ? "st-blue" : "st-green"}">${it.other_cnt} 家在架</span>
          <span class="muted" style="font-size:11px;margin-left:4px;">${esc(it.other_combo)}</span>
        </td>
        <td class="opp-nowrap">${statusCellBadge(it.vivo)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.oppo)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.rongyao)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.huawei)}</td>
        <td class="opp-nowrap">${statusCellBadge(it.xiaomi)}</td>
      </tr>`;
    })
    .join("");

  return `
    <div class="filter-bar">
      <select id="oppMsCountSel" aria-label="友商在架数量">
        <option value="all" ${msCount === "all" ? "selected" : ""}>全部（友商 3 家:${pool.count_3} + 2 家:${pool.count_2}）</option>
        <option value="3" ${msCount === "3" ? "selected" : ""}>仅看其他 3 渠道在架（${pool.count_3} 款）</option>
        <option value="2" ${msCount === "2" ? "selected" : ""}>仅看其他 2 渠道在架（${pool.count_2} 款）</option>
      </select>
      <select id="oppMsSheetSel" aria-label="品类筛选">
        <option value="">全部命中品类（${visibleCats.length} 类）</option>
        ${catSelectOpts}
      </select>
      <label class="opp-chk"><input type="checkbox" id="oppMsPlayableChk" ${msOnlyPlayable ? "checked" : ""} /><span>仅看 ${esc(plabel)} 可做 ${ch.playable_count} 类（${pool.playable_total || 0} 款）</span></label>
      <label class="opp-chk"><input type="checkbox" id="oppMsNoPermChk" ${msExcludePermFrozen ? "checked" : ""} /><span>排除 ${esc(plabel)} 永久冻结主体</span></label>
      <input type="text" id="oppMsQueryInp" value="${esc(msQuery)}" placeholder="搜 AppCode / 名称 / 包名 / 原因..." style="min-width:180px;" />
      <button type="button" class="btn btn-sm" id="oppMsCopyBtn">${COPY_SVG}<span>复制包名 (${list.length})</span></button>
    </div>

    <div class="card card-flush" style="margin-bottom:12px;">
      <div class="opp-card-head ${msCatsExpanded ? "" : "is-collapsed"}">
        <div>
          <span class="opp-card-title">${esc(plabel)} 不在架 · 命中的品类分布（共 ${visibleCats.length} 个品类）</span>
          <span class="opp-card-sub" style="margin-left:8px;">仅按 <b>${esc(plabel)}</b> 自身政策标记可做（绿）或 Top 8 受限（琥珀），绝不混入另一渠道可做口径</span>
        </div>
        <div style="display:inline-flex;gap:6px;align-items:center;">
          ${msSheet ? '<button type="button" class="btn btn-xs" id="oppMsClearSheetBtn">查看全部品类</button>' : ""}
          <button type="button" class="btn btn-xs" id="oppMsToggleCatsBtn">${msCatsExpanded ? "收起品类" : "展开品类"}</button>
        </div>
      </div>
      ${msCatsExpanded ? `<div class="opp-cat-chip-wrap">${catChipsHtml || '<span class="muted">暂无命中品类</span>'}</div>` : ""}
    </div>

    <div class="opp-result-meta">
      当前展示 <b>${esc(plabel)} 不在架</b> 且其他友商在架的包共 <b>${list.length}</b> 款（3 渠道在架 <b>${list.filter((x) => x.other_cnt >= 3).length}</b> 款 · 2 渠道在架 <b>${list.filter((x) => x.other_cnt === 2).length}</b> 款）
    </div>

    <div class="card card-flush">
      <div class="table-wrap">
        <table class="opp-compact-table">
          <thead>
            <tr>
              <th>品类</th>
              <th>${esc(plabel)} Top 8 策略</th>
              <th>AppCode</th>
              <th>App名称</th>
              <th>包名</th>
              <th>主体 / ${esc(plabel)}冻结</th>
              <th>${esc(plabel)} 当前状态</th>
              <th>最新驳回 / 未上架原因</th>
              <th>在架友商</th>
              <th>vivo</th>
              <th>OPPO</th>
              <th>荣耀</th>
              <th>华为</th>
              <th>小米</th>
            </tr>
          </thead>
          <tbody>${rowsHtml || '<tr><td colspan="14" class="muted" style="text-align:center;padding:30px;">当前筛选条件下暂无满足友商 2–3 家在架的包体</td></tr>'}</tbody>
        </table>
      </div>
    </div>
  `;
}

export async function renderOpportunities(container, params = {}) {
  if (params.platform && ["vivo", "rongyao"].includes(params.platform)) {
    if (params.platform !== activePlatform) {
      activePlatform = params.platform;
      resetChannelFilters();
    }
  }
  if (params.subtab && ["overview", "playable", "missing"].includes(params.subtab)) {
    oppSubtab = params.subtab;
  }
  if (!oppData || params.forceRefresh) {
    container.innerHTML = '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>正在按 vivo / 荣耀分渠道实时统计待提审包与最新官方原因...</span></div>';
    oppData = await api("./api/apps/opportunity-overview");
  }
  const data = oppData;
  const vv = data.channels?.vivo;
  const ry = data.channels?.rongyao;
  const ch = activePlatform === "rongyao" ? ry : vv;
  if (!ch) {
    container.innerHTML = '<div class="empty-box">暂未获取到分渠道统计数据，请刷新重试。</div>';
    return;
  }

  const plabel = ch.label;
  const pt = ch.playable_totals || {};
  const mp = ch.missing_pool || { count_3: 0, count_2: 0, total: 0, playable_total: 0 };
  const vivoExpiredPcCnt =
    activePlatform === "vivo"
      ? (vv?.playable_items || []).filter((x) => !x.report_is_mobile && String(x.report_url || "").includes("reviewReport")).length
      : 0;

  let subBodyHtml = "";
  if (oppSubtab === "playable") subBodyHtml = renderPlayableTab(ch);
  else if (oppSubtab === "missing") subBodyHtml = renderMissingTab(ch);
  else subBodyHtml = renderOverviewTab(ch);

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">IAA可做与提审</h2>
        <div class="section-sub">仅统计 <b>未在本渠道在架</b> 且非永久冻结的待提审包，并实时关联官方邮件展示最新驳回 / 下架原因（更新时间 ${esc(data.generated_at || "-")}）</div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        ${activePlatform === "vivo" ? `<button type="button" class="btn btn-sm" id="oppVivoEntityBatchBtn">${icon("externalLink", 13)}<span>按主体查超14天报告${vivoExpiredPcCnt > 0 ? ` (${vivoExpiredPcCnt})` : ""}</span></button>` : ""}
        ${activePlatform === "vivo" && hasPerm("apps_edit") ? `<button type="button" class="btn btn-sm" id="oppSyncVivoMobBtn">${icon("rotateCcw", 13)}<span>同步 vivo 移动端报告</span></button>` : ""}
        <button type="button" class="btn btn-sm" id="oppRefreshBtn">${icon("rotateCcw", 13)}<span>刷新数据</span></button>
        <button type="button" class="btn btn-sm" id="oppExportSingleBtn">${icon("download", 13)}<span>导出 ${esc(plabel)} (.xlsx)</span></button>
        <button type="button" class="btn btn-sm btn-primary" id="oppExportAllBtn">${icon("download", 13)}<span>导出双渠道分表 (.xlsx)</span></button>
      </div>
    </div>

    <div class="opp-channel-bar" role="tablist" aria-label="渠道独立统计切换">
      <button type="button" class="opp-channel-tab ${activePlatform === "vivo" ? "active" : ""}" data-opp-plat="vivo">
        <div class="opp-ch-top">
          <span class="opp-ch-name">vivo 渠道独立统计</span>
          <span class="badge ${activePlatform === "vivo" ? "st-blue" : "st-gray"}">Top 8：${vv?.playable_count || 4} 可做 / ${vv?.restricted_count || 4} 受限</span>
        </div>
        <div class="opp-ch-meta">可做：${esc((vv?.playable_names || []).join(" · "))}｜待提审非永冻 <b>${vv?.playable_totals?.unlisted_total || 0}</b> 款（已有记录 ${vv?.playable_totals?.unlisted_existing || 0} / 未建档 ${vv?.playable_totals?.unlisted_new || 0}，不含已在架）</div>
      </button>
      <button type="button" class="opp-channel-tab ${activePlatform === "rongyao" ? "active" : ""}" data-opp-plat="rongyao">
        <div class="opp-ch-top">
          <span class="opp-ch-name">荣耀渠道独立统计</span>
          <span class="badge ${activePlatform === "rongyao" ? "st-purple" : "st-gray"}">Top 8：${ry?.playable_count || 4} 可做 / ${ry?.restricted_count || 4} 受限</span>
        </div>
        <div class="opp-ch-meta">可做：${esc((ry?.playable_names || []).join(" · "))}（需友商 2–3 家报备）｜待提审非永冻 <b>${ry?.playable_totals?.unlisted_total || 0}</b> 款（已有记录 ${ry?.playable_totals?.unlisted_existing || 0} / 未建档 ${ry?.playable_totals?.unlisted_new || 0}，不含已在架）</div>
      </button>
    </div>

    <div class="opp-rule-banner ${activePlatform === "rongyao" ? "is-ry" : "is-vivo"}">
      <span class="opp-rule-badge">${esc(plabel)} 渠道准入限制</span>
      <span>${esc(ch.channel_rule || "")}</span>
    </div>

    <div class="opp-kpi-strip">
      <div class="opp-kpi-card is-clickable" data-jump-sub="overview">
        <div class="opp-kpi-lbl">${esc(plabel)} Top 8 品类拆解</div>
        <div class="mono opp-kpi-val" style="color:var(--primary);">${ch.playable_count} 可做 / ${ch.restricted_count} 受限</div>
        <div class="opp-kpi-sub">${esc(plabel)} 可做：${esc((ch.playable_names || []).join("、"))}</div>
      </div>
      <div class="opp-kpi-card is-clickable" data-jump-sub="playable" data-jump-bucket="all">
        <div class="opp-kpi-lbl">${esc(plabel)} 可做待提审（非永冻）</div>
        <div class="mono opp-kpi-val">${pt.unlisted_total || 0} 款</div>
        <div class="opp-kpi-sub">已有记录 ${pt.unlisted_existing || 0} · 未建档 ${pt.unlisted_new || 0} · 永冻排除 ${pt.perm_frozen || 0}（不含在架）</div>
      </div>
      <div class="opp-kpi-card is-clickable" data-jump-sub="playable" data-jump-bucket="all" data-jump-ge2="1">
        <div class="opp-kpi-lbl">${esc(plabel)} 待提审且友商 ≥2 家</div>
        <div class="mono opp-kpi-val" style="color:var(--green);">${pt.unlisted_other_ge2 || 0} 款</div>
        <div class="opp-kpi-sub">${activePlatform === "rongyao" ? "优先满足荣耀报备门槛的真机会包" : "已在其他 2–3 渠道验证在架的待提审包"}</div>
      </div>
      <div class="opp-kpi-card is-clickable" data-jump-sub="missing">
        <div class="opp-kpi-lbl">${esc(plabel)} 不在架 · 友商 2–3 家缺口</div>
        <div class="mono opp-kpi-val">${mp.total || 0} 款</div>
        <div class="opp-kpi-sub">3家在架:${mp.count_3 || 0} · 2家在架:${mp.count_2 || 0} · 属 ${esc(plabel)} 可做品类 ${mp.playable_total || 0} 款</div>
      </div>
    </div>

    <div class="subtabs">
      <button type="button" class="subtab-btn ${oppSubtab === "overview" ? "active" : ""}" data-opp-sub="overview">${esc(plabel)} Top 8 限制与待提审汇总</button>
      <button type="button" class="subtab-btn ${oppSubtab === "playable" ? "active" : ""}" data-opp-sub="playable">${esc(plabel)} 可做待提审包（${pt.unlisted_total || 0}）</button>
      <button type="button" class="subtab-btn ${oppSubtab === "missing" ? "active" : ""}" data-opp-sub="missing">${esc(plabel)} 不在架 · 友商 2–3 家缺口（${mp.total || 0}）</button>
    </div>

    ${subBodyHtml}
  `;

  const rerender = () => renderOpportunities(container);

  container.querySelector("#oppVivoEntityBatchBtn")?.addEventListener("click", () => {
    openVivoEntityBatchModal(container, { scope: "playable" });
  });
  container.querySelector("#oppSyncVivoMobBtn")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    const orig = btn.innerHTML;
    btn.innerHTML = '<span class="spinner" aria-hidden="true"></span><span>正在拉取免登录报告...</span>';
    try {
      const res = await api("./api/apps/vivo-mobile-reports/sync?days=16", { method: "POST" });
      toast(`vivo 移动端报告同步完成：新增解析 ${res.fetched_new || 0} 份，命中缓存 ${res.cached_hit || 0} 份`, "ok");
      oppData = null;
      await renderOpportunities(container, { forceRefresh: true });
    } catch (err) {
      toast(`同步失败：${err.message || err}`, "err");
      btn.disabled = false;
      btn.innerHTML = orig;
    }
  });
  container.querySelector("#oppRefreshBtn")?.addEventListener("click", () => {
    oppData = null;
    renderOpportunities(container, { forceRefresh: true });
  });
  container.querySelector("#oppExportSingleBtn")?.addEventListener("click", (e) => {
    downloadFile(`./api/apps/opportunity-export?platform=${encodeURIComponent(activePlatform)}`, `${plabel}可做待提审与原因明细.xlsx`, e.currentTarget);
  });
  container.querySelector("#oppExportAllBtn")?.addEventListener("click", (e) => {
    downloadFile("./api/apps/opportunity-export", "vivo与荣耀分渠道待提审与原因明细.xlsx", e.currentTarget);
  });

  container.querySelectorAll(".opp-channel-tab[data-opp-plat]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nextPlat = btn.dataset.oppPlat;
      if (nextPlat && nextPlat !== activePlatform) {
        activePlatform = nextPlat;
        resetChannelFilters();
        rerender();
      }
    });
  });

  container.querySelectorAll(".subtab-btn[data-opp-sub]").forEach((btn) => {
    btn.addEventListener("click", () => {
      oppSubtab = btn.dataset.oppSub;
      rerender();
    });
  });

  container.querySelectorAll(".opp-kpi-card[data-jump-sub]").forEach((card) => {
    card.addEventListener("click", () => {
      oppSubtab = card.dataset.jumpSub;
      if (card.dataset.jumpBucket) {
        plCatKey = "";
        plReasonCat = "";
        plBucket = card.dataset.jumpBucket;
        plOnlyGe2 = card.dataset.jumpGe2 === "1";
      }
      rerender();
    });
  });

  container.querySelectorAll(".opp-drill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      oppSubtab = "playable";
      plCatKey = btn.dataset.cat || "";
      plReasonCat = "";
      plBucket = btn.dataset.bucket || "all";
      plOnlyGe2 = btn.dataset.ge2 === "1";
      plQuery = "";
      rerender();
    });
  });

  // 子标签 2：本渠道可做待提审包筛选绑定
  container.querySelector("#oppPlCatSel")?.addEventListener("change", (e) => {
    plCatKey = e.target.value;
    rerender();
  });
  container.querySelector("#oppPlBucketSel")?.addEventListener("change", (e) => {
    plBucket = e.target.value;
    rerender();
  });
  container.querySelector("#oppPlReasonSel")?.addEventListener("change", (e) => {
    plReasonCat = e.target.value;
    rerender();
  });
  container.querySelector("#oppPlGe2Chk")?.addEventListener("change", (e) => {
    plOnlyGe2 = e.target.checked;
    rerender();
  });
  container.querySelector("#oppPlHideTempChk")?.addEventListener("change", (e) => {
    plHideTempFrozen = e.target.checked;
    rerender();
  });
  container.querySelector("#oppPlQueryInp")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      plQuery = e.target.value.trim();
      rerender();
    }
  });
  container.querySelector("#oppPlQueryInp")?.addEventListener("change", (e) => {
    plQuery = e.target.value.trim();
    rerender();
  });
  container.querySelector("#oppPlCopyBtn")?.addEventListener("click", () => {
    const items = getFilteredPlayableItems(ch);
    copyPackages(items.map((x) => x.package_name), `${plabel}可做待提审`);
  });

  // 子标签 3：本渠道不在架 · 友商 2-3 家缺口筛选绑定
  container.querySelector("#oppMsCountSel")?.addEventListener("change", (e) => {
    msCount = e.target.value;
    rerender();
  });
  container.querySelector("#oppMsSheetSel")?.addEventListener("change", (e) => {
    msSheet = e.target.value;
    rerender();
  });
  container.querySelector("#oppMsPlayableChk")?.addEventListener("change", (e) => {
    msOnlyPlayable = e.target.checked;
    if (msOnlyPlayable && msSheet) {
      const hit = (ch.missing_pool?.categories || []).find((c) => c.sheet_name === msSheet);
      if (!hit || !hit.is_playable) msSheet = "";
    }
    rerender();
  });
  container.querySelector("#oppMsNoPermChk")?.addEventListener("change", (e) => {
    msExcludePermFrozen = e.target.checked;
    rerender();
  });
  container.querySelector("#oppMsQueryInp")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      msQuery = e.target.value.trim();
      rerender();
    }
  });
  container.querySelector("#oppMsQueryInp")?.addEventListener("change", (e) => {
    msQuery = e.target.value.trim();
    rerender();
  });
  container.querySelectorAll("[data-ms-sheet]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const s = btn.dataset.msSheet || "";
      msSheet = msSheet === s ? "" : s;
      rerender();
    });
  });
  container.querySelector("#oppMsClearSheetBtn")?.addEventListener("click", () => {
    msSheet = "";
    rerender();
  });
  container.querySelector("#oppMsToggleCatsBtn")?.addEventListener("click", () => {
    msCatsExpanded = !msCatsExpanded;
    rerender();
  });
  container.querySelector("#oppMsCopyBtn")?.addEventListener("click", () => {
    const items = getFilteredMissingItems(ch);
    copyPackages(items.map((x) => x.package_name), `${plabel}不在架友商缺口`);
  });

  container.querySelectorAll(".opp-jump-app").forEach((a) => {
    a.addEventListener("click", () => {
      const q = a.dataset.q || "";
      if (q) navigateTo("apps", { q });
    });
  });

  container.querySelectorAll(".opp-reason-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const src = btn.dataset.reasonSrc;
      const idx = Number(btn.dataset.reasonIdx);
      const list = src === "missing" ? getFilteredMissingItems(ch) : getFilteredPlayableItems(ch);
      const item = list[idx];
      if (item) openReasonDetailModal(item, plabel, container, ch);
    });
  });
}
