import { api, closeModal, esc, hasPerm, navigateTo, openDrawer, openModal, state, toast } from "../api.js";
import { icon } from "../icons.js?v=20261201i";

const CHANNEL_LABELS = {
  vivo: "vivo",
  oppo: "OPPO",
  rongyao: "荣耀",
  huawei: "华为",
  xiaomi: "小米",
  csj: "穿山甲 CSJ",
  icp: "备案/工信部",
  other: "其他/通用",
};

const CHANNEL_BADGE_CLASS = {
  vivo: "st-blue",
  oppo: "st-green",
  rongyao: "st-purple",
  huawei: "st-red",
  xiaomi: "st-amber",
  csj: "st-amber",
  icp: "st-purple",
  other: "st-gray",
};

const CATEGORY_BADGE_CLASS = {
  verification_code: "st-blue",
  compliance_offline: "st-red",
  review_result: "st-green",
  account_notice: "st-purple",
  other: "st-gray",
};

function judgmentBadgeClass(judgment, category) {
  const j = String(judgment || "");
  if (j.includes("高风险") || j.includes("下架") || j.includes("冻结") || j.includes("驳回")) return "st-red";
  if (j.includes("通过") || j.includes("上架") || j.includes("解冻")) return "st-green";
  if (j.includes("忽略")) return "st-gray";
  if (j.includes("验证码")) return "st-blue";
  return CATEGORY_BADGE_CLASS[category] || "st-gray";
}

let activeSubtab = "summary";
let otpChannel = "";
let otpQuery = "";
let otpEventSource = null;
let isPulling = false;
let seenOtpIds = new Set();
let justArrivedOtpIds = new Set();
let otpInitialized = false;

let msgChannel = "";
let msgCategory = "";
let msgCategoryLabel = "";
let msgJudgmentLabel = "";
let msgRuleId = "";
let msgIncludeOtp = false;
let msgQuery = "";
let msgPage = 1;

function clearInboxTimer() {
  if (otpEventSource) {
    try {
      otpEventSource.close();
    } catch (_) {}
    otpEventSource = null;
  }
}

window.__clearInboxTimer = clearInboxTimer;

function calcAgeSeconds(receivedAt, serverNow) {
  if (!receivedAt) return Infinity;
  const parseTs = (s) => Date.parse(String(s).trim().replace(" ", "T") + "+08:00");
  const dtMs = parseTs(receivedAt);
  const nowMs = serverNow ? parseTs(serverNow) : Date.now();
  if (Number.isNaN(dtMs) || Number.isNaN(nowMs)) return Infinity;
  return Math.max(0, Math.floor((nowMs - dtMs) / 1000));
}

function formatAgo(receivedAt, serverNow) {
  const diff = calcAgeSeconds(receivedAt, serverNow);
  if (!Number.isFinite(diff)) return "";
  if (diff < 60) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  return `${Math.floor(diff / 86400)} 天前`;
}

async function copyOtpCode(code) {
  if (!code) {
    toast("该邮件未能直接提取纯验证码，请点击「查看原文」查看", "info");
    return;
  }
  try {
    await navigator.clipboard.writeText(code);
    toast(`验证码 ${code} 已复制到剪贴板`, "ok");
  } catch (_) {
    window.prompt("请复制验证码：", code);
  }
}

function openRuleModal(onSaved, rule = null, prefill = null) {
  const isEdit = Boolean(rule && rule.id);
  const r = rule || prefill || {};
  const m = openModal(isEdit ? `编辑邮件规则：${r.name || ""}` : "新建自定义邮件归类与判定规则", `
    <div class="secret-box" style="margin-top:0;margin-bottom:12px;line-height:1.6;">
      <b>匹配语法：</b>多关键词可用 <span class="mono">|</span>、逗号或换行分隔（任一命中即匹配）；以 <span class="mono">regex:</span> 开头支持正则表达式。
    </div>
    <div class="form-grid">
      <div class="form-row"><label>规则名称 *</label><input type="text" id="rlName" value="${esc(r.name || "")}" placeholder="如：华为联运合规预警" /></div>
      <div class="form-row"><label>优先级（数字越小越先匹配）</label><input type="number" id="rlPrio" value="${esc(String(r.priority ?? 100))}" /></div>
      <div class="form-row">
        <label>条件组合方式</label>
        <select id="rlMode">
          <option value="any" ${(r.match_mode || "any") === "any" ? "selected" : ""}>满足任意一项已填条件 (OR)</option>
          <option value="all" ${r.match_mode === "all" ? "selected" : ""}>必须同时满足全部已填条件 (AND)</option>
        </select>
      </div>
      <div class="form-row" style="justify-content:flex-end;">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="rlEnabled" ${!isEdit || r.enabled ? "checked" : ""} /> 启用该规则</label>
      </div>
      <div class="form-row"><label>发件人匹配（Sender）</label><input type="text" id="rlSender" value="${esc(r.sender_pattern || "")}" placeholder="如：noreply@vivo.com|developer@oppo.com" /></div>
      <div class="form-row"><label>收件人匹配（Recipient）</label><input type="text" id="rlRecipient" value="${esc(r.recipient_pattern || "")}" placeholder="如：alerts@example.com" /></div>
      <div class="form-row form-full"><label>邮件标题包含（Subject）</label><input type="text" id="rlSubject" value="${esc(r.subject_pattern || "")}" placeholder="如：审核不通过|强制下架" /></div>
      <div class="form-row form-full"><label>邮件正文原文包含（Body）</label><textarea rows="2" id="rlBody" placeholder="正文原文包含关键词或 regex:...">${esc(r.body_pattern || "")}</textarea></div>
      <div class="form-row form-full"><label>排除词（命中则跳过该规则）</label><input type="text" id="rlExclude" value="${esc(r.exclude_pattern || "")}" placeholder="如：权限审核|积分活动" /></div>
      <div class="form-row">
        <label>覆盖渠道（留空则沿用自动识别）</label>
        <select id="rlChannel">
          <option value="" ${!r.target_channel ? "selected" : ""}>自动识别</option>
          <option value="vivo" ${r.target_channel === "vivo" ? "selected" : ""}>vivo</option>
          <option value="oppo" ${r.target_channel === "oppo" ? "selected" : ""}>OPPO</option>
          <option value="rongyao" ${r.target_channel === "rongyao" ? "selected" : ""}>荣耀</option>
          <option value="huawei" ${r.target_channel === "huawei" ? "selected" : ""}>华为</option>
          <option value="xiaomi" ${r.target_channel === "xiaomi" ? "selected" : ""}>小米</option>
          <option value="csj" ${r.target_channel === "csj" ? "selected" : ""}>穿山甲 CSJ</option>
          <option value="icp" ${r.target_channel === "icp" ? "selected" : ""}>备案/工信部</option>
          <option value="other" ${r.target_channel === "other" ? "selected" : ""}>其他/通用</option>
        </select>
      </div>
      <div class="form-row">
        <label>归类大类</label>
        <select id="rlCat">
          <option value="review_result" ${r.target_category === "review_result" ? "selected" : ""}>审核/上架结果</option>
          <option value="compliance_offline" ${r.target_category === "compliance_offline" ? "selected" : ""}>下架/冻结/整改</option>
          <option value="account_notice" ${r.target_category === "account_notice" ? "selected" : ""}>账号/资质通知</option>
          <option value="verification_code" ${r.target_category === "verification_code" ? "selected" : ""}>验证码</option>
          <option value="other" ${!r.target_category || r.target_category === "other" ? "selected" : ""}>其他通知</option>
        </select>
      </div>
      <div class="form-row"><label>自定义归类标签</label><input type="text" id="rlCatLabel" value="${esc(r.target_category_label || "")}" placeholder="如：营销与活动 / 版权投诉 / 审核驳回" /></div>
      <div class="form-row"><label>自定义判定结果 *</label><input type="text" id="rlJudgment" value="${esc(r.target_judgment || "")}" placeholder="如：高风险预警 / 可忽略通知 / 需立即处理" /></div>
      <div class="form-row form-full"><label>规则说明备注</label><input type="text" id="rlNotes" value="${esc(r.notes || "")}" /></div>
      <div class="form-row form-full">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;">
          <input type="checkbox" id="rlAutoReapply" checked /> 保存后立即按最新规则重算历史邮件
        </label>
      </div>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px;">
      <button type="button" class="btn" id="rlCancelBtn">取消</button>
      <button type="button" class="btn btn-primary" id="rlSaveBtn">${isEdit ? "保存修改" : "创建规则"}</button>
    </div>
  `);

  m.querySelector("#rlCancelBtn").addEventListener("click", () => closeModal());
  m.querySelector("#rlSaveBtn").addEventListener("click", async () => {
    const payload = {
      name: m.querySelector("#rlName").value.trim(),
      priority: Number(m.querySelector("#rlPrio").value || 100),
      enabled: m.querySelector("#rlEnabled").checked,
      match_mode: m.querySelector("#rlMode").value,
      sender_pattern: m.querySelector("#rlSender").value.trim(),
      recipient_pattern: m.querySelector("#rlRecipient").value.trim(),
      subject_pattern: m.querySelector("#rlSubject").value.trim(),
      body_pattern: m.querySelector("#rlBody").value.trim(),
      exclude_pattern: m.querySelector("#rlExclude").value.trim(),
      target_channel: m.querySelector("#rlChannel").value,
      target_category: m.querySelector("#rlCat").value,
      target_category_label: m.querySelector("#rlCatLabel").value.trim(),
      target_judgment: m.querySelector("#rlJudgment").value.trim(),
      notes: m.querySelector("#rlNotes").value.trim(),
    };
    const autoReapply = m.querySelector("#rlAutoReapply")?.checked;
    try {
      if (isEdit) await api(`./api/sync/inbox/rules/${rule.id}`, { method: "PATCH", body: payload });
      else await api("./api/sync/inbox/rules", { method: "POST", body: payload });
      if (autoReapply) {
        const rs = await api("./api/sync/inbox/rules/reapply", { method: "POST", body: { limit: 0 } });
        toast(`规则已保存并完成重算（命中 ${rs.matched || 0} 封）`, "ok");
      } else {
        toast("邮件规则已保存", "ok");
      }
      closeModal();
      if (onSaved) onSaved();
    } catch (e) {
      toast(e.message, "err");
    }
  });
}

async function openMessageDetailDrawer(msgId, onRuleSaved = null) {
  const body = openDrawer("邮件原文详情", "正在加载...", '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>加载中...</span></div>');
  try {
    const m = await api(`./api/sync/inbox/messages/${msgId}`);
    const chLabel = CHANNEL_LABELS[m.channel] || m.channel || "其他";
    document.getElementById("drawerTitle").textContent = m.subject || "（无主题）";
    document.getElementById("drawerSub").textContent = `${chLabel} · ${m.category_label} · 收信时间：${m.received_at || "-"}`;

    body.innerHTML = `
      ${
        m.verification_code
          ? `<div class="otp-code-box" style="margin-bottom:14px;">
               <div>
                 <div class="muted" style="font-size:11px;">提取到的验证码</div>
                 <div class="mono otp-code-digits">${esc(m.verification_code)}</div>
               </div>
               <button class="btn btn-primary" id="drawerCopyOtpBtn">${icon("copy", 13)}<span>复制验证码</span></button>
             </div>`
          : ""
      }
      <div style="display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-bottom:14px;font-size:12px;background:var(--surface-alt);border:1px solid var(--border);border-radius:12px;padding:12px 14px;">
        <div><b>渠道：</b><span class="badge ${CHANNEL_BADGE_CLASS[m.channel] || "st-gray"}">${esc(chLabel)}</span></div>
        <div><b>归类标签：</b><span class="badge ${CATEGORY_BADGE_CLASS[m.category] || "st-gray"}">${esc(m.category_label || "-")}</span></div>
        <div><b>规则判定：</b><span class="badge ${judgmentBadgeClass(m.judgment_label, m.category)}">${esc(m.judgment_label || m.category_label || "-")}</span></div>
        <div><b>命中规则：</b>${esc(m.matched_rule_name || "默认内置识别")}</div>
        <div><b>识别主体/App：</b>${esc(m.entity_full_label || m.entity_name || "-")} ${m.app_name ? `· ${esc(m.app_name)}` : ""}</div>
        <div><b>包名：</b><span class="mono">${esc(m.package_name || "-")}</span></div>
        <div style="grid-column:1 / -1;"><b>发件人：</b><span class="mono">${esc(m.sender || "-")}</span></div>
        <div style="grid-column:1 / -1;"><b>收件 / 原收件邮箱：</b><span class="mono">${esc(m.original_recipients || "-")}</span></div>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
        <span style="font-weight:700;">邮件正文内容</span>
        <button class="btn btn-xs btn-primary" id="drawerMakeRuleBtn">${icon("plus", 12)}<span>按此邮件信息建规则</span></button>
      </div>
      <pre style="white-space:pre-wrap;word-break:break-word;background:#1d1d1f;color:#f5f5f7;padding:14px;border-radius:12px;font-size:12px;line-height:1.65;max-height:520px;overflow-y:auto;margin:0;">${esc(m.body_text || m.snippet || "（空）")}</pre>
    `;

    body.querySelector("#drawerCopyOtpBtn")?.addEventListener("click", () => copyOtpCode(m.verification_code));
    body.querySelector("#drawerMakeRuleBtn")?.addEventListener("click", () => {
      openRuleModal(onRuleSaved, null, {
        name: `${chLabel}-${(m.subject || "").slice(0, 14)}`,
        sender_pattern: m.sender || "",
        recipient_pattern: m.original_recipients || "",
        subject_pattern: m.subject || "",
        target_channel: m.channel || "",
        target_category: m.category || "other",
        target_category_label: m.category_label || "",
        target_judgment: m.judgment_label || "",
      });
    });
  } catch (e) {
    body.innerHTML = `<div style="color:var(--red);">加载失败：${esc(e.message)}</div>`;
  }
}

function formatRealtimeBadgeText(listening, mode, hbAt) {
  const shortHb = hbAt ? ` · 心跳 ${hbAt.slice(11)}` : "";
  if (listening) {
    return `● QQ 7×24 实时长连接推送中${mode ? ` (${mode})` : ""}${shortHb}`;
  }
  return "● QQ 长连接重连中...";
}

function connectOtpStream(panel, hostContainer) {
  clearInboxTimer();
  if (typeof window.EventSource !== "function") return;
  const es = new EventSource("./api/sync/inbox/stream");
  otpEventSource = es;

  const updateBadge = (listening, mode, hbAt) => {
    const badge = panel.querySelector("#otpRtStatusBadge");
    if (!badge) return;
    if (listening) {
      badge.className = "badge st-green";
      badge.textContent = formatRealtimeBadgeText(true, mode, hbAt);
    } else {
      badge.className = "badge st-amber";
      badge.textContent = formatRealtimeBadgeText(false, mode, hbAt);
    }
  };

  es.addEventListener("connected", (ev) => {
    try {
      const d = JSON.parse(ev.data || "{}");
      updateBadge(Boolean(d.realtime_listening), d.realtime_mode, d.realtime_heartbeat_at);
    } catch (_) {}
  });
  es.addEventListener("ping", (ev) => {
    try {
      const d = JSON.parse(ev.data || "{}");
      updateBadge(Boolean(d.realtime_listening), d.realtime_mode, d.realtime_heartbeat_at);
    } catch (_) {}
  });
  es.addEventListener("watcher_status", (ev) => {
    try {
      const d = JSON.parse(ev.data || "{}");
      updateBadge(d.state === "监听中", d.mode, d.last_heartbeat_at);
    } catch (_) {}
  });
  es.addEventListener("new_otp", async (ev) => {
    if (state.activeTab !== "otp") {
      clearInboxTimer();
      return;
    }
    try {
      const d = JSON.parse(ev.data || "{}");
      toast(`实时收到 ${d.otp_count || 1} 条新验证码`, "ok");
    } catch (_) {}
    await renderOtpSubtab(panel, hostContainer, true);
  });
  es.addEventListener("new_mail", async () => {
    if (state.activeTab !== "otp") {
      clearInboxTimer();
      return;
    }
    await renderOtpSubtab(panel, hostContainer, true);
  });
  es.onerror = () => {
    const badge = panel.querySelector("#otpRtStatusBadge");
    if (badge) {
      badge.className = "badge st-amber";
      badge.textContent = "● 实时推送重连中...";
    }
  };
}

async function renderOtpSubtab(panel, hostContainer, keepStream = false) {
  const qs = new URLSearchParams();
  if (otpChannel) qs.set("channel", otpChannel);
  if (otpQuery) qs.set("q", otpQuery);
  qs.set("limit", "60");

  const data = await api(`./api/sync/inbox/otp?${qs.toString()}`);
  const items = data.items || [];

  if (!otpInitialized) {
    items.forEach((it) => seenOtpIds.add(it.id));
    otpInitialized = true;
  } else {
    items.forEach((it) => {
      if (!seenOtpIds.has(it.id)) {
        seenOtpIds.add(it.id);
        justArrivedOtpIds.add(it.id);
        setTimeout(() => justArrivedOtpIds.delete(it.id), 60000);
      }
    });
  }

  let hasActiveRows = false;
  let dividerInserted = false;
  const cardsHtml = items
    .map((item, idx) => {
      const chLabel = CHANNEL_LABELS[item.channel] || item.channel || "其他";
      const chCls = CHANNEL_BADGE_CLASS[item.channel] || "st-gray";
      const ageSec = calcAgeSeconds(item.received_at, data.server_now);
      const ago = formatAgo(item.received_at, data.server_now);
      const isJustArrived = justArrivedOtpIds.has(item.id);
      const isFresh = isJustArrived || ageSec <= 180;
      const isRecent = !isFresh && ageSec <= 600;
      const tierCls = isFresh ? "is-fresh" : (isRecent ? "is-recent" : "is-expired");
      if (isFresh || isRecent) hasActiveRows = true;

      let dividerHtml = "";
      if (!isFresh && !isRecent && hasActiveRows && !dividerInserted) {
        dividerInserted = true;
        dividerHtml = `<div class="otp-history-divider"><span>10 分钟前及更早的历史验证码</span></div>`;
      }

      const freshTag = isJustArrived
        ? `<span class="badge st-green" style="font-size:10.5px;">新收到</span>`
        : isFresh
          ? `<span class="badge st-blue" style="font-size:10.5px;">最新有效</span>`
          : isRecent
            ? `<span class="badge st-blue" style="font-size:10.5px;opacity:0.85;">近期</span>`
            : "";

      const codeText = item.verification_code || "待查原文";
      const rowHtml = `
        <div class="otp-row ${tierCls} ${isJustArrived ? "is-just-arrived" : ""}" data-id="${item.id}">
          <div class="otp-row-left">
            <div class="otp-code-clickable" data-code="${esc(item.verification_code || "")}" title="${item.verification_code ? "点击直接复制验证码" : "请点击右侧查看原文"}">
              <span class="mono otp-code-digits">${esc(codeText)}</span>
            </div>
            <div class="otp-row-tags">
              <span class="badge ${chCls}">${esc(chLabel)}</span>
              ${item.entity_name ? `<span class="badge st-green">${esc(item.entity_name)}</span>` : '<span class="badge st-gray">独立收件</span>'}
            </div>
          </div>

          <div class="otp-row-mid">
            <div class="otp-row-subj-line">
              ${freshTag}
              <span class="otp-row-subj" title="${esc(item.subject || "（无主题）")}">${esc(item.subject || "（无主题）")}</span>
            </div>
            <div class="otp-row-meta">
              <span>收信时间：<span class="mono">${esc(item.received_at || "-")}</span></span>
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:460px;" title="${esc(item.original_recipients || "")}">原收件人：<span class="mono">${esc(item.original_recipients || "-")}</span></span>
            </div>
            ${item.snippet ? `<div class="otp-row-snippet" title="${esc(item.snippet)}">${esc(item.snippet.slice(0, 140))}</div>` : ""}
          </div>

          <div class="otp-row-right">
            <div class="otp-age-pill otp-ago" data-received="${esc(item.received_at)}" title="${esc(item.received_at)}">
              ${isFresh ? '<span class="otp-live-dot" aria-hidden="true"></span>' : ""}
              <span>${esc(ago || item.received_at || "-")}</span>
            </div>
            <div class="otp-row-actions">
              <button class="btn btn-sm ${isFresh || isRecent || idx === 0 ? "btn-primary" : ""} otp-copy-btn" data-code="${esc(item.verification_code || "")}">${icon("copy", 13)}<span>复制</span></button>
              <button class="btn btn-sm inbox-detail-btn" data-id="${item.id}">查看原文</button>
            </div>
          </div>
        </div>`;

      return dividerHtml + rowHtml;
    })
    .join("");

  panel.innerHTML = `
    ${
      !data.enabled_mailboxes
        ? `<div class="card" style="margin-bottom:14px;background:var(--amber-bg);border-color:var(--amber-border);">
             <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
               <div style="color:var(--amber);">
                 <b>尚未启用监听邮箱：</b>${hasPerm("sync") ? "请先前往「邮件 -> 监听邮箱设置」配置 QQ 邮箱 IMAP 授权码即可实时收码。" : "请联系超级管理员配置 QQ 监听邮箱后即可实时收码。"}
               </div>
               ${hasPerm("sync") ? `<button class="btn btn-sm btn-primary" id="goConfigQqBtn"><span>去配置 QQ 监听邮箱</span>${icon("arrowRight", 13)}</button>` : ""}
             </div>
           </div>`
        : ""
    }

    <div class="filter-bar" style="justify-content:space-between;">
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        ${
          data.realtime_listening
            ? `<span id="otpRtStatusBadge" class="badge st-green">${esc(formatRealtimeBadgeText(true, data.realtime_mode, data.realtime_heartbeat_at))}</span>`
            : data.enabled_mailboxes
              ? '<span id="otpRtStatusBadge" class="badge st-amber">● QQ 长连接重连中...</span>'
              : '<span id="otpRtStatusBadge" class="badge st-gray">● 尚未启用 QQ 监听</span>'
        }
        <button class="btn btn-sm btn-primary" id="otpPullNowBtn">${icon("sync", 13)}<span>手动立即同步</span></button>
        <span class="muted" style="font-size:11.5px;">SSE 实时推送已就绪 · 已启用监听邮箱 ${data.enabled_mailboxes}/${data.total_mailboxes}</span>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <select id="otpChannelSel" aria-label="渠道筛选">
          <option value="">全部渠道</option>
          <option value="vivo" ${otpChannel === "vivo" ? "selected" : ""}>vivo</option>
          <option value="oppo" ${otpChannel === "oppo" ? "selected" : ""}>OPPO</option>
          <option value="rongyao" ${otpChannel === "rongyao" ? "selected" : ""}>荣耀</option>
          <option value="huawei" ${otpChannel === "huawei" ? "selected" : ""}>华为</option>
          <option value="xiaomi" ${otpChannel === "xiaomi" ? "selected" : ""}>小米</option>
          <option value="csj" ${otpChannel === "csj" ? "selected" : ""}>穿山甲 CSJ</option>
          <option value="icp" ${otpChannel === "icp" ? "selected" : ""}>备案/工信部</option>
          <option value="other" ${otpChannel === "other" ? "selected" : ""}>其他/通用</option>
        </select>
        <input type="text" id="otpQueryInp" value="${esc(otpQuery)}" placeholder="搜验证码 / 主体 / 原收件邮箱..." style="min-width:210px;" />
        <button class="btn btn-sm" id="otpSearchBtn">${icon("search", 13)}<span>查询</span></button>
        ${hasPerm("sync") ? `<button class="btn btn-sm" id="otpGoMailboxBtn">${icon("settings", 13)}<span>邮箱设置</span></button>` : ""}
      </div>
    </div>

    <div class="otp-list">
      ${cardsHtml || '<div class="card muted" style="text-align:center;padding:38px;">暂无验证码记录。点击「手动立即同步」或开启实时监听后，验证码将自动置顶展示。</div>'}
    </div>
  `;

  panel.querySelector("#goConfigQqBtn")?.addEventListener("click", () => navigateTo("mail", { subtab: "mailboxes" }));
  panel.querySelector("#otpGoMailboxBtn")?.addEventListener("click", () => navigateTo("mail", { subtab: "mailboxes" }));

  const doPull = async (silent = false) => {
    if (isPulling) return;
    isPulling = true;
    const pullBtn = panel.querySelector("#otpPullNowBtn");
    const oldHtml = pullBtn ? pullBtn.innerHTML : "";
    if (pullBtn && !silent) {
      pullBtn.disabled = true;
      pullBtn.textContent = "正在拉取邮箱...";
    }
    try {
      const res = await api("./api/sync/inbox/pull-now", { method: "POST", body: { max_messages: 30 } });
      if (!silent) {
        if (res.errors && res.errors.length) {
          toast(`拉取遇到异常：${res.errors.map((e) => e.error).join("；")}`, "err");
        } else {
          toast(`已检查 ${res.synced_configs} 个邮箱：抓取 ${res.fetched} 封，新归档 ${res.archived_messages} 封（新增验证码 ${res.otp_count} 条）`, "ok");
        }
      }
      if (state.activeTab === "otp") {
        await renderOtpSubtab(panel, hostContainer, true);
      }
    } catch (e) {
      if (!silent) toast(e.message, "err");
      if (pullBtn) {
        pullBtn.disabled = false;
        pullBtn.innerHTML = oldHtml;
      }
    } finally {
      isPulling = false;
    }
  };

  panel.querySelector("#otpPullNowBtn").addEventListener("click", () => doPull(false));

  if (!keepStream || !otpEventSource || otpEventSource.readyState === 2) {
    if (data.enabled_mailboxes > 0) {
      connectOtpStream(panel, hostContainer);
    }
  }

  panel.querySelector("#otpChannelSel").addEventListener("change", (e) => {
    otpChannel = e.target.value;
    renderOtpSubtab(panel, hostContainer, true);
  });

  const applyOtpSearch = () => {
    otpQuery = panel.querySelector("#otpQueryInp").value.trim();
    renderOtpSubtab(panel, hostContainer, true);
  };
  panel.querySelector("#otpSearchBtn").addEventListener("click", applyOtpSearch);
  panel.querySelector("#otpQueryInp").addEventListener("keydown", (e) => { if (e.key === "Enter") applyOtpSearch(); });

  panel.querySelectorAll(".otp-copy-btn, .otp-code-clickable").forEach((btn) => {
    btn.addEventListener("click", () => copyOtpCode(btn.dataset.code));
  });
  panel.querySelectorAll(".inbox-detail-btn").forEach((btn) => {
    btn.addEventListener("click", () => openMessageDetailDrawer(btn.dataset.id));
  });
}

async function renderSummarySubtab(panel, hostContainer) {
  clearInboxTimer();

  const qs = new URLSearchParams();
  if (msgChannel) qs.set("channel", msgChannel);
  if (msgCategory) qs.set("category", msgCategory);
  if (msgCategoryLabel) qs.set("category_label", msgCategoryLabel);
  if (msgJudgmentLabel) qs.set("judgment_label", msgJudgmentLabel);
  if (msgRuleId) qs.set("rule_id", msgRuleId);
  if (msgIncludeOtp) qs.set("include_otp", "true");
  if (msgQuery) qs.set("q", msgQuery);
  qs.set("page", String(msgPage));
  qs.set("page_size", "30");

  const [sum, list, rulesRes] = await Promise.all([
    api("./api/sync/inbox/summary"),
    api(`./api/sync/inbox/messages?${qs.toString()}`),
    api("./api/sync/inbox/rules"),
  ]);

  const rulesList = rulesRes.items || [];
  const fmtNum = (n) => Number(n || 0).toLocaleString("zh-CN");
  const channelCards = (sum.channels || [])
    .map((c) => {
      const active = msgChannel === c.channel;
      const cats = c.categories || {};
      const total = Number(c.business_total || 0);
      const reviewCnt = Number(cats.review_result || 0);
      const offlineCnt = Number(cats.compliance_offline || 0);
      const accountCnt = Number(cats.account_notice || 0);
      const otherCnt = Number(cats.other || 0);
      const otpCnt = Number(c.otp_count || 0);
      const todayCnt = Number(c.today_count || 0);

      const barSegments = total > 0
        ? [
            { cls: "seg-review", cnt: reviewCnt },
            { cls: "seg-offline", cnt: offlineCnt },
            { cls: "seg-account", cnt: accountCnt },
            { cls: "seg-other", cnt: otherCnt },
          ]
            .filter((s) => s.cnt > 0)
            .map((s) => `<span class="${s.cls}" style="width:${((s.cnt / total) * 100).toFixed(2)}%"></span>`)
            .join("")
        : "";

      return `
        <div class="card inbox-ch-card ${active ? "active" : ""}" data-ch="${esc(c.channel)}" role="button" tabindex="0" aria-pressed="${active ? "true" : "false"}" title="${esc(c.label)}：共 ${fmtNum(total)} 封业务邮件（点击筛选）">
          <div class="inbox-ch-head">
            <span class="badge inbox-ch-badge ${CHANNEL_BADGE_CLASS[c.channel] || "st-gray"}" title="${esc(c.label)}">${esc(c.label)}</span>
            <span class="inbox-ch-today ${todayCnt > 0 ? "has-today" : ""}" title="今日新增 ${fmtNum(todayCnt)} 封"><span class="inbox-ch-today-lbl">今日</span>+${fmtNum(todayCnt)}</span>
          </div>
          <div class="inbox-ch-hero" title="共 ${fmtNum(total)} 封业务邮件">
            <span class="inbox-ch-total">${fmtNum(total)}</span>
            <span class="inbox-ch-unit">封业务</span>
          </div>
          <div class="inbox-ch-bar" aria-hidden="true">${barSegments}</div>
          <div class="inbox-ch-metrics">
            <div class="inbox-ch-row">
              <span class="inbox-ch-k"><i class="inbox-ch-dot dot-review"></i>审核上架</span>
              <span class="inbox-ch-v val-review ${reviewCnt ? "" : "is-zero"}">${fmtNum(reviewCnt)}</span>
            </div>
            <div class="inbox-ch-row">
              <span class="inbox-ch-k"><i class="inbox-ch-dot dot-offline"></i>下架整改</span>
              <span class="inbox-ch-v val-offline ${offlineCnt ? "" : "is-zero"}">${fmtNum(offlineCnt)}</span>
            </div>
            <div class="inbox-ch-row">
              <span class="inbox-ch-k"><i class="inbox-ch-dot dot-account"></i>账号资质</span>
              <span class="inbox-ch-v val-account ${accountCnt ? "" : "is-zero"}">${fmtNum(accountCnt)}</span>
            </div>
            <div class="inbox-ch-row" title="其他通知 ${fmtNum(otherCnt)} 封 / 验证码 ${fmtNum(otpCnt)} 封">
              <span class="inbox-ch-k"><i class="inbox-ch-dot dot-other"></i>其他/收码</span>
              <span class="inbox-ch-v ${(otherCnt || otpCnt) ? "" : "is-zero"}">${fmtNum(otherCnt)}<span class="inbox-ch-slash">/</span>${fmtNum(otpCnt)}</span>
            </div>
          </div>
        </div>`;
    })
    .join("");

  const judgmentCountMap = new Map();
  (sum.by_judgment || []).forEach((j) => {
    const lbl = (j.judgment_label || "").trim();
    if (lbl) judgmentCountMap.set(lbl, j.cnt || 0);
  });
  const rulesByJudgment = new Map();
  rulesList.forEach((r) => {
    const lbl = (r.target_judgment || r.target_category_label || "").trim();
    if (!lbl) return;
    if (!rulesByJudgment.has(lbl)) rulesByJudgment.set(lbl, []);
    rulesByJudgment.get(lbl).push(r);
    if (!judgmentCountMap.has(lbl)) judgmentCountMap.set(lbl, 0);
  });
  if (msgJudgmentLabel && !judgmentCountMap.has(msgJudgmentLabel)) {
    judgmentCountMap.set(msgJudgmentLabel, 0);
  }
  const judgmentOptionsHtml = Array.from(judgmentCountMap.entries())
    .map(([lbl, cnt]) => {
      const rCnt = (rulesByJudgment.get(lbl) || []).length;
      const suffix = rCnt ? ` (${cnt}封 · ${rCnt}条规则)` : ` (${cnt}封)`;
      return `<option value="${esc(lbl)}" ${msgJudgmentLabel === lbl ? "selected" : ""}>${esc(lbl)}${suffix}</option>`;
    })
    .join("");
  const selectedMatchedRules = msgJudgmentLabel ? (rulesByJudgment.get(msgJudgmentLabel) || []) : [];

  const catLabelPills = (sum.by_category_label || [])
    .map((c) => `<button class="filter-pill ${msgCategoryLabel === c.category_label ? "active" : ""} inbox-catlbl-pill" data-cl="${esc(c.category_label)}"><span class="pill-label">${esc(c.category_label)}</span><span class="pill-count">${c.cnt}</span></button>`)
    .join("");

  const rowsHtml = (list.items || [])
    .map((m) => {
      const chLabel = CHANNEL_LABELS[m.channel] || m.channel || "其他";
      const jCls = judgmentBadgeClass(m.judgment_label, m.category);
      return `
        <tr>
          <td class="mono" style="font-size:11px;white-space:nowrap;">${esc(m.received_at || "-")}</td>
          <td><span class="badge ${CHANNEL_BADGE_CLASS[m.channel] || "st-gray"}">${esc(chLabel)}</span></td>
          <td style="max-width:225px;font-size:11.5px;">
            <div class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(m.sender || "")}">发：${esc(m.sender || "-")}</div>
            <div class="muted mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(m.original_recipients || "")}">收：${esc(m.original_recipients || "-")}</div>
          </td>
          <td>
            <div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center;">
              <span class="badge ${CATEGORY_BADGE_CLASS[m.category] || "st-gray"}">${esc(m.category_label || "-")}</span>
              <span class="badge ${jCls}">${esc(m.judgment_label || m.category_label || "-")}</span>
            </div>
            ${m.matched_rule_name ? `<div class="muted" style="font-size:11px;margin-top:3px;">规则：${esc(m.matched_rule_name)}</div>` : ""}
          </td>
          <td style="max-width:340px;">
            <div style="font-weight:600;color:var(--text);">${esc(m.subject || "（无主题）")}</div>
            <div class="muted" style="font-size:11px;">${esc((m.snippet || "").slice(0, 95))}</div>
          </td>
          <td class="col-right">
            <div style="display:inline-flex;gap:5px;flex-wrap:nowrap;align-items:center;">
              <button class="btn btn-xs inbox-detail-btn" data-id="${m.id}">原文</button>
              <button class="btn btn-xs btn-soft inbox-quick-rule-btn" data-msg='${esc(JSON.stringify({
                channel: m.channel,
                category: m.category,
                category_label: m.category_label,
                judgment_label: m.judgment_label,
                sender: m.sender,
                original_recipients: m.original_recipients,
                subject: m.subject,
              }))}'>建规则</button>
            </div>
          </td>
        </tr>`;
    })
    .join("");

  const totalPages = Math.max(1, Math.ceil((list.total || 0) / 30));
  const dr = sum.date_range || {};
  const rangeTxt = dr.min_at && dr.max_at ? ` · ${dr.min_at.slice(0, 10)} ~ ${dr.max_at.slice(0, 10)}` : "";

  panel.innerHTML = `
    <div class="inbox-ch-grid">
      ${channelCards}
    </div>

    <div class="card" style="margin-bottom:14px;padding:15px 18px;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px;">
        <span style="font-weight:600;font-size:13.5px;">自定义判定与归类分布 <span class="muted" style="font-weight:500;">（已启用规则 ${sum.active_rules_count || 0}/${sum.rules_count || 0}）</span></span>
        <div style="display:flex;gap:6px;align-items:center;">
          <button class="btn btn-xs" id="goRulesFromSummaryBtn">${icon("settings", 12)}<span>全部规则列表</span></button>
          <button class="btn btn-xs btn-primary" id="reapplyFromSummaryBtn">${icon("sync", 12)}<span>按最新规则重算全部邮件</span></button>
        </div>
      </div>
      <div class="filter-bar filter-bar-flat" style="margin-bottom:10px;gap:8px;">
        <span class="pill-bar-prefix">判定结果</span>
        <select id="summaryJudgmentSel" aria-label="判定结果筛选" style="min-width:240px;">
          <option value="">全部判定结果 (${sum.total_business || 0}封)</option>
          ${judgmentOptionsHtml}
        </select>
        <button type="button" class="btn btn-sm btn-primary" id="summaryAddRuleBtn">${icon("plus", 13)}<span>添加自定义规则</span></button>
        <button type="button" class="btn btn-sm" id="summaryEditRuleBtn" ${selectedMatchedRules.length ? "" : 'disabled title="请先选择关联了自定义规则的判定结果"'}>${icon("edit", 13)}<span>编辑规则${selectedMatchedRules.length > 1 ? ` (${selectedMatchedRules.length})` : ""}</span></button>
        <button type="button" class="btn btn-sm btn-danger-ghost" id="summaryDelRuleBtn" ${selectedMatchedRules.length ? "" : 'disabled title="请先选择关联了自定义规则的判定结果"'}>${icon("trash", 13)}<span>删除规则</span></button>
      </div>
      <div class="pill-bar" style="margin-bottom:0;">
        <span class="pill-bar-prefix">归类标签</span>${catLabelPills || '<span class="muted">-</span>'}
      </div>
    </div>

    <div class="card card-flush">
      <div style="padding:15px 18px;border-bottom:1px solid var(--border);">
        <div class="card-title" style="margin-bottom:12px;">
          <span>邮件归类与判定明细 <span class="muted" style="font-weight:500;">（业务 ${sum.total_business} 封 · 验证码 ${sum.total_otp} 封 · 今日 +${sum.today_total}${esc(rangeTxt)}）</span></span>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button class="btn btn-sm btn-primary" id="summaryPullBtn">${icon("sync", 13)}<span>立即拉取邮箱</span></button>
            <button class="btn btn-sm" id="summaryClearChBtn">${icon("rotateCcw", 13)}<span>重置筛选</span></button>
          </div>
        </div>

        <div class="filter-bar filter-bar-flat" style="margin-bottom:0;">
          <select id="msgChSel" aria-label="渠道筛选">
            <option value="">全部渠道</option>
            <option value="vivo" ${msgChannel === "vivo" ? "selected" : ""}>vivo</option>
            <option value="oppo" ${msgChannel === "oppo" ? "selected" : ""}>OPPO</option>
            <option value="rongyao" ${msgChannel === "rongyao" ? "selected" : ""}>荣耀</option>
            <option value="huawei" ${msgChannel === "huawei" ? "selected" : ""}>华为</option>
            <option value="xiaomi" ${msgChannel === "xiaomi" ? "selected" : ""}>小米</option>
            <option value="csj" ${msgChannel === "csj" ? "selected" : ""}>穿山甲 CSJ</option>
            <option value="icp" ${msgChannel === "icp" ? "selected" : ""}>备案/工信部</option>
            <option value="other" ${msgChannel === "other" ? "selected" : ""}>其他/通用</option>
          </select>
          <select id="msgCatSel" aria-label="大类筛选">
            <option value="">全部大类</option>
            <option value="review_result" ${msgCategory === "review_result" ? "selected" : ""}>审核/上架结果</option>
            <option value="compliance_offline" ${msgCategory === "compliance_offline" ? "selected" : ""}>下架/冻结/整改</option>
            <option value="account_notice" ${msgCategory === "account_notice" ? "selected" : ""}>账号/资质通知</option>
            <option value="other" ${msgCategory === "other" ? "selected" : ""}>其他通知</option>
            <option value="verification_code" ${msgCategory === "verification_code" ? "selected" : ""}>验证码</option>
          </select>
          <select id="msgRuleSel" aria-label="命中规则筛选">
            <option value="">全部规则</option>
            ${rulesList.map((r) => `<option value="${r.id}" ${String(msgRuleId) === String(r.id) ? "selected" : ""}>${esc(r.name)} (${r.hit_count || 0})</option>`).join("")}
          </select>
          <label class="check-inline">
            <input type="checkbox" id="msgIncludeOtpChk" ${msgIncludeOtp ? "checked" : ""} /> <span>包含验证码</span>
          </label>
          <input type="text" id="msgQueryInp" value="${esc(msgQuery)}" placeholder="搜发件人 / 收件人 / 主题 / 正文 / 判定..." style="min-width:220px;" />
          <button class="btn btn-sm btn-primary" id="msgSearchBtn">${icon("search", 13)}<span>查询 (${list.total})</span></button>
        </div>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>收信时间</th>
              <th>渠道</th>
              <th>发件人 / 收件人</th>
              <th>归类 / 判定结果 / 规则</th>
              <th>主题与摘要</th>
              <th class="col-right">操作</th>
            </tr>
          </thead>
          <tbody>${rowsHtml || '<tr><td colspan="6" class="muted" style="text-align:center;padding:30px;">暂无匹配的归档邮件</td></tr>'}</tbody>
        </table>
      </div>

      <div class="pagination">
        <span class="muted">第 <b>${msgPage}</b> / ${totalPages} 页（共 ${list.total} 封）</span>
        <div style="display:flex;gap:6px;">
          <button class="btn btn-sm" id="msgPrevBtn" ${msgPage <= 1 ? "disabled" : ""}>上一页</button>
          <button class="btn btn-sm" id="msgNextBtn" ${msgPage >= totalPages ? "disabled" : ""}>下一页</button>
        </div>
      </div>
    </div>
  `;

  panel.querySelectorAll(".inbox-ch-card").forEach((card) => {
    const toggleChannel = () => {
      const ch = card.dataset.ch;
      msgChannel = msgChannel === ch ? "" : ch;
      msgPage = 1;
      renderSummarySubtab(panel, hostContainer);
    };
    card.addEventListener("click", toggleChannel);
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        toggleChannel();
      }
    });
  });

  panel.querySelector("#summaryJudgmentSel")?.addEventListener("change", (e) => {
    msgJudgmentLabel = e.target.value;
    msgPage = 1;
    renderSummarySubtab(panel, hostContainer);
  });

  panel.querySelector("#summaryAddRuleBtn")?.addEventListener("click", () => {
    openRuleModal(
      () => renderSummarySubtab(panel, hostContainer),
      null,
      msgJudgmentLabel ? { target_judgment: msgJudgmentLabel } : null
    );
  });

  panel.querySelector("#summaryEditRuleBtn")?.addEventListener("click", () => {
    if (!selectedMatchedRules.length) return;
    if (selectedMatchedRules.length === 1) {
      openRuleModal(() => renderSummarySubtab(panel, hostContainer), selectedMatchedRules[0]);
      return;
    }
    const m = openModal(`选择要编辑的规则（${msgJudgmentLabel}）`, `
      <div style="display:flex;flex-direction:column;gap:8px;">
        ${selectedMatchedRules
          .map(
            (r) => `<button type="button" class="btn summary-pick-edit" data-rid="${r.id}" style="justify-content:space-between;"><span><b>${esc(r.name)}</b> <span class="muted">(优先级 ${r.priority})</span></span><span>编辑</span></button>`
          )
          .join("")}
      </div>
    `);
    const rMap = new Map(selectedMatchedRules.map((r) => [String(r.id), r]));
    m.querySelectorAll(".summary-pick-edit").forEach((b) => {
      b.addEventListener("click", () => {
        const picked = rMap.get(b.dataset.rid);
        closeModal();
        if (picked) openRuleModal(() => renderSummarySubtab(panel, hostContainer), picked);
      });
    });
  });

  panel.querySelector("#summaryDelRuleBtn")?.addEventListener("click", async () => {
    if (!selectedMatchedRules.length) return;
    if (selectedMatchedRules.length === 1) {
      const target = selectedMatchedRules[0];
      if (!window.confirm(`确认删除自定义规则「${target.name}」（判定结果：${msgJudgmentLabel}）？`)) return;
      try {
        await api(`./api/sync/inbox/rules/${target.id}`, { method: "DELETE" });
        await api("./api/sync/inbox/rules/reapply", { method: "POST", body: { limit: 0 } });
        msgJudgmentLabel = "";
        toast(`已删除规则「${target.name}」并重算邮件判定`, "ok");
        renderSummarySubtab(panel, hostContainer);
      } catch (e) {
        toast(e.message, "err");
      }
      return;
    }
    const m = openModal(`删除自定义规则（${msgJudgmentLabel}）`, `
      <p class="muted" style="margin-top:0;">当前判定结果关联了多条规则，请勾选要删除的规则：</p>
      <div style="display:flex;flex-direction:column;gap:8px;margin-bottom:14px;">
        ${selectedMatchedRules
          .map(
            (r) => `<label style="display:flex;align-items:center;gap:8px;cursor:pointer;"><input type="checkbox" class="summary-del-chk" value="${r.id}" checked /><span><b>${esc(r.name)}</b> <span class="muted">(优先级 ${r.priority})</span></span></label>`
          )
          .join("")}
      </div>
      <div style="display:flex;justify-content:flex-end;gap:8px;">
        <button type="button" class="btn" id="summaryDelCancel">取消</button>
        <button type="button" class="btn btn-danger" id="summaryDelConfirm">确认删除并重算</button>
      </div>
    `);
    m.querySelector("#summaryDelCancel").addEventListener("click", closeModal);
    m.querySelector("#summaryDelConfirm").addEventListener("click", async () => {
      const ids = Array.from(m.querySelectorAll(".summary-del-chk:checked")).map((c) => c.value);
      if (!ids.length) {
        toast("请至少选择一条要删除的规则", "info");
        return;
      }
      try {
        for (const id of ids) {
          await api(`./api/sync/inbox/rules/${id}`, { method: "DELETE" });
        }
        await api("./api/sync/inbox/rules/reapply", { method: "POST", body: { limit: 0 } });
        closeModal();
        if (ids.length === selectedMatchedRules.length) msgJudgmentLabel = "";
        toast(`已删除 ${ids.length} 条规则并重算邮件判定`, "ok");
        renderSummarySubtab(panel, hostContainer);
      } catch (e) {
        toast(e.message, "err");
      }
    });
  });

  panel.querySelectorAll(".inbox-catlbl-pill").forEach((b) => {
    b.addEventListener("click", () => {
      msgCategoryLabel = msgCategoryLabel === b.dataset.cl ? "" : b.dataset.cl;
      msgPage = 1;
      renderSummarySubtab(panel, hostContainer);
    });
  });

  panel.querySelector("#goRulesFromSummaryBtn").addEventListener("click", () => renderMail(hostContainer, { subtab: "rules" }));
  panel.querySelector("#reapplyFromSummaryBtn").addEventListener("click", async () => {
    const btn = panel.querySelector("#reapplyFromSummaryBtn");
    const oldHtml = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "正在重算...";
    try {
      const res = await api("./api/sync/inbox/rules/reapply", { method: "POST", body: { limit: 0 } });
      toast(`重算完成：扫描 ${res.scanned} 封，命中规则 ${res.matched} 封，更新 ${res.updated} 封`, "ok");
      renderSummarySubtab(panel, hostContainer);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.innerHTML = oldHtml;
    }
  });

  panel.querySelector("#summaryClearChBtn").addEventListener("click", () => {
    msgChannel = "";
    msgCategory = "";
    msgCategoryLabel = "";
    msgJudgmentLabel = "";
    msgRuleId = "";
    msgIncludeOtp = false;
    msgQuery = "";
    msgPage = 1;
    renderSummarySubtab(panel, hostContainer);
  });

  panel.querySelector("#summaryPullBtn").addEventListener("click", async () => {
    try {
      const res = await api("./api/sync/inbox/pull-now", { method: "POST", body: { max_messages: 30 } });
      toast(`已检查 ${res.synced_configs} 个邮箱：新增归档 ${res.archived_messages} 封`, "ok");
      renderSummarySubtab(panel, hostContainer);
    } catch (e) { toast(e.message, "err"); }
  });

  panel.querySelector("#msgChSel").addEventListener("change", (e) => { msgChannel = e.target.value; msgPage = 1; renderSummarySubtab(panel, hostContainer); });
  panel.querySelector("#msgCatSel").addEventListener("change", (e) => { msgCategory = e.target.value; msgPage = 1; renderSummarySubtab(panel, hostContainer); });
  panel.querySelector("#msgRuleSel").addEventListener("change", (e) => { msgRuleId = e.target.value; msgPage = 1; renderSummarySubtab(panel, hostContainer); });
  panel.querySelector("#msgIncludeOtpChk").addEventListener("change", (e) => { msgIncludeOtp = e.target.checked; msgPage = 1; renderSummarySubtab(panel, hostContainer); });

  const doSearch = () => {
    msgQuery = panel.querySelector("#msgQueryInp").value.trim();
    msgPage = 1;
    renderSummarySubtab(panel, hostContainer);
  };
  panel.querySelector("#msgSearchBtn").addEventListener("click", doSearch);
  panel.querySelector("#msgQueryInp").addEventListener("keydown", (e) => { if (e.key === "Enter") doSearch(); });

  panel.querySelector("#msgPrevBtn").addEventListener("click", () => { if (msgPage > 1) { msgPage -= 1; renderSummarySubtab(panel, hostContainer); } });
  panel.querySelector("#msgNextBtn").addEventListener("click", () => { if (msgPage < totalPages) { msgPage += 1; renderSummarySubtab(panel, hostContainer); } });
  panel.querySelectorAll(".inbox-detail-btn").forEach((btn) => {
    btn.addEventListener("click", () => openMessageDetailDrawer(btn.dataset.id, () => renderSummarySubtab(panel, hostContainer)));
  });
  panel.querySelectorAll(".inbox-quick-rule-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const info = JSON.parse(btn.dataset.msg || "{}");
      openRuleModal(() => renderSummarySubtab(panel, hostContainer), null, {
        name: `规则-${(info.subject || "").slice(0, 14)}`,
        sender_pattern: info.sender || "",
        recipient_pattern: info.original_recipients || "",
        subject_pattern: info.subject || "",
        target_channel: info.channel || "",
        target_category: info.category || "other",
        target_category_label: info.category_label || "",
        target_judgment: info.judgment_label || "",
      });
    });
  });
}

async function renderRulesSubtab(panel) {
  clearInboxTimer();
  const data = await api("./api/sync/inbox/rules");
  const rules = data.items || [];

  const rowsHtml = rules
    .map((r) => {
      const conds = [
        r.sender_pattern ? `发件人: ${r.sender_pattern}` : "",
        r.recipient_pattern ? `收件人: ${r.recipient_pattern}` : "",
        r.subject_pattern ? `标题: ${r.subject_pattern}` : "",
        r.body_pattern ? `正文: ${r.body_pattern}` : "",
        r.exclude_pattern ? `排除: ${r.exclude_pattern}` : "",
      ].filter(Boolean);
      return `
        <tr>
          <td class="mono col-right"><b>${r.priority}</b></td>
          <td>
            <div style="display:flex;align-items:center;gap:6px;"><b>${esc(r.name)}</b> <span class="badge st-gray">${r.match_mode === "all" ? "AND" : "OR"}</span></div>
            ${r.notes ? `<div class="muted" style="font-size:11px;margin-top:2px;">${esc(r.notes)}</div>` : ""}
          </td>
          <td style="max-width:340px;font-size:11.5px;">
            ${conds.map((c) => `<div style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${esc(c)}">${esc(c)}</div>`).join("") || "-"}
          </td>
          <td>
            <div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center;">
              ${r.target_channel ? `<span class="badge ${CHANNEL_BADGE_CLASS[r.target_channel] || "st-gray"}">${esc(CHANNEL_LABELS[r.target_channel] || r.target_channel)}</span>` : ""}
              <span class="badge ${CATEGORY_BADGE_CLASS[r.target_category] || "st-gray"}">${esc(r.target_category_label || r.target_category)}</span>
              <span class="badge ${judgmentBadgeClass(r.target_judgment, r.target_category)}">${esc(r.target_judgment || "-")}</span>
            </div>
          </td>
          <td class="mono col-right"><b>${r.hit_count || 0}</b></td>
          <td>
            <label style="cursor:pointer;display:inline-flex;align-items:center;gap:6px;">
              <input type="checkbox" class="rl-toggle-chk" data-id="${r.id}" ${r.enabled ? "checked" : ""} />
              <span class="badge ${r.enabled ? "st-green" : "st-gray"}">${r.enabled ? "启用" : "停用"}</span>
            </label>
          </td>
          <td class="col-right">
            <div style="display:inline-flex;gap:5px;align-items:center;">
              <button class="btn btn-xs rl-edit-btn" data-rule='${esc(JSON.stringify(r))}'>编辑</button>
              <button class="btn btn-xs btn-danger-ghost rl-del-btn" data-id="${r.id}">删除</button>
            </div>
          </td>
        </tr>`;
    })
    .join("");

  panel.innerHTML = `
    <div class="card card-flush" style="margin-bottom:16px;">
      <div class="card-title" style="padding:15px 18px;margin:0;border-bottom:1px solid var(--border);">
        <span>自定义邮件归类与判定规则（共 ${rules.length} 条 · 按优先级升序命中首条）</span>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button class="btn btn-sm btn-primary" id="rlNewBtn">${icon("plus", 13)}<span>新建规则</span></button>
          <button class="btn btn-sm btn-soft" id="rlReapplyAllBtn">${icon("sync", 13)}<span>一键重算全部历史邮件</span></button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th class="col-right">优先级</th><th>规则名称</th><th>匹配条件（发件人/收件人/标题/原文）</th><th>命中后归类与判定</th><th class="col-right">命中数</th><th>状态</th><th class="col-right">操作</th></tr>
          </thead>
          <tbody>${rowsHtml || '<tr><td colspan="7" class="muted" style="text-align:center;padding:28px;">暂无自定义规则</td></tr>'}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-title">在线规则试跑测试器</div>
      <div class="form-grid">
        <div class="form-row"><label>发件人（Sender）</label><input type="text" id="rtSender" placeholder="如：developer08@oppo.com" /></div>
        <div class="form-row"><label>收件人（Recipient）</label><input type="text" id="rtRecipient" placeholder="如：alerts@example.com" /></div>
        <div class="form-row form-full"><label>邮件标题（Subject）</label><input type="text" id="rtSubject" placeholder="如：关于权限合规审核结果的通知" /></div>
        <div class="form-row form-full"><label>邮件正文原文（Body）</label><textarea rows="3" id="rtBody" placeholder="粘贴邮件正文原文测试命中哪条规则..."></textarea></div>
      </div>
      <button class="btn btn-sm btn-primary" id="rtRunBtn">${icon("activity", 13)}<span>试跑规则判定</span></button>
      <div id="rtResultBox" style="margin-top:10px;"></div>
    </div>
  `;

  panel.querySelector("#rlNewBtn").addEventListener("click", () => openRuleModal(() => renderRulesSubtab(panel)));
  panel.querySelector("#rlReapplyAllBtn").addEventListener("click", async () => {
    const btn = panel.querySelector("#rlReapplyAllBtn");
    const oldHtml = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "正在重算历史邮件...";
    try {
      const res = await api("./api/sync/inbox/rules/reapply", { method: "POST", body: { limit: 0 } });
      toast(`重算完成：扫描 ${res.scanned} 封，命中 ${res.matched} 封，更新 ${res.updated} 封`, "ok");
      renderRulesSubtab(panel);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.innerHTML = oldHtml;
    }
  });

  panel.querySelectorAll(".rl-toggle-chk").forEach((chk) => {
    chk.addEventListener("change", async () => {
      try {
        await api(`./api/sync/inbox/rules/${chk.dataset.id}`, { method: "PATCH", body: { enabled: chk.checked } });
        toast(chk.checked ? "规则已启用" : "规则已停用", "ok");
        renderRulesSubtab(panel);
      } catch (e) { toast(e.message, "err"); }
    });
  });

  panel.querySelectorAll(".rl-edit-btn").forEach((btn) => {
    btn.addEventListener("click", () => openRuleModal(() => renderRulesSubtab(panel), JSON.parse(btn.dataset.rule)));
  });
  panel.querySelectorAll(".rl-del-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("确认删除该邮件规则？")) return;
      try {
        await api(`./api/sync/inbox/rules/${btn.dataset.id}`, { method: "DELETE" });
        toast("规则已删除", "ok");
        renderRulesSubtab(panel);
      } catch (e) { toast(e.message, "err"); }
    });
  });

  panel.querySelector("#rtRunBtn").addEventListener("click", async () => {
    try {
      const res = await api("./api/sync/inbox/rules/test", {
        method: "POST",
        body: {
          sender: panel.querySelector("#rtSender").value.trim(),
          recipient: panel.querySelector("#rtRecipient").value.trim(),
          subject: panel.querySelector("#rtSubject").value.trim(),
          body: panel.querySelector("#rtBody").value,
        },
      });
      const r = res.result || {};
      panel.querySelector("#rtResultBox").innerHTML = `
        <div class="secret-box">
          <div><b>命中规则：</b>${r.matched_rule_name ? `<span class="badge st-green">${esc(r.matched_rule_name)}</span>` : '<span class="badge st-gray">未命中自定义规则（走内置默认归类）</span>'}</div>
          <div style="margin-top:6px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
            <span>渠道：<b>${esc(CHANNEL_LABELS[r.channel] || r.channel || "-")}</b></span>
            <span>归类标签：<span class="badge ${CATEGORY_BADGE_CLASS[r.category] || "st-gray"}">${esc(r.category_label || "-")}</span></span>
            <span>判定结果：<span class="badge ${judgmentBadgeClass(r.judgment_label, r.category)}">${esc(r.judgment_label || "-")}</span></span>
          </div>
        </div>`;
    } catch (e) { toast(e.message, "err"); }
  });
}

async function renderMailboxesSubtab(panel) {
  clearInboxTimer();
  const data = await api("./api/sync/email-configs");
  const rows = (data.items || [])
    .map((c) => {
      const rt = c.realtime_status || {};
      const rtState = c.realtime_state || rt.state || (c.enabled ? "连接中" : "已停用");
      const rtMode = c.realtime_mode || rt.mode || (c.enabled ? "IMAP IDLE 7×24 长连接" : "已停用");
      const stCls = rtState === "监听中" ? "st-green" : c.enabled ? "st-amber" : "st-gray";
      const hbTxt = rt.last_heartbeat_at ? ` · 心跳 ${esc(rt.last_heartbeat_at)}` : "";
      const errTxt = rt.last_error ? `<div class="muted" style="color:var(--red);font-size:11px;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(rt.last_error)}">${esc(rt.last_error)}</div>` : "";
      return `
        <tr>
          <td><b>${esc(c.name)}</b></td>
          <td class="mono">${esc(c.username)}</td>
          <td>
            <span class="badge ${c.enabled ? "st-green" : "st-gray"}">${esc(rtMode)}</span>
            <div class="muted mono" style="font-size:11px;margin-top:3px;">累计实时收信 ${rt.total_received || 0} 封</div>
          </td>
          <td>
            <span class="badge ${stCls}">${esc(rtState)}</span>
            <div class="muted mono" style="font-size:11px;margin-top:3px;">${rt.connected_since ? `连线于 ${esc(rt.connected_since)}${hbTxt}` : (hbTxt || "-")}</div>
            ${errTxt}
          </td>
          <td class="mono" style="font-size:11px;">${esc(c.last_sync_at || "待触发")}</td>
          <td class="col-right">
            <div style="display:inline-flex;gap:5px;flex-wrap:wrap;align-items:center;">
              <button class="btn btn-xs toggle-em-btn" data-id="${c.id}" data-enabled="${c.enabled ? "1" : "0"}">${c.enabled ? "停用长连接" : "启用 7×24 监听"}</button>
              <button class="btn btn-xs test-em-btn" data-id="${c.id}">测试</button>
              <button class="btn btn-xs btn-primary run-em-btn" data-id="${c.id}">立即拉取</button>
              <button class="btn btn-xs edit-em-btn" data-cfg='${esc(JSON.stringify(c))}'>编辑</button>
              <button class="btn btn-xs btn-danger-ghost del-em-btn" data-id="${c.id}">删除</button>
            </div>
          </td>
        </tr>`;
    })
    .join("");

  panel.innerHTML = `
    <div class="card card-flush">
      <div class="card-title" style="padding:15px 18px;margin:0;border-bottom:1px solid var(--border);">
        <span>QQ 监听邮箱设置（imap.qq.com:993 SSL）</span>
        <div style="display:flex;gap:8px;align-items:center;">
          <button class="btn btn-sm" id="refreshQqCfgBtn">${icon("rotateCcw", 13)}<span>刷新状态</span></button>
          <button class="btn btn-sm btn-primary" id="addEmailCfgBtn">${icon("plus", 13)}<span>新增 QQ 监听邮箱</span></button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>配置名称</th><th>QQ 邮箱账号</th><th>监听模式</th><th>实时连接状态</th><th>上次拉取时间</th><th class="col-right">操作</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="6" class="muted" style="text-align:center;padding:28px;">尚未配置 QQ 监听邮箱</td></tr>'}</tbody>
        </table>
      </div>
    </div>
  `;

  panel.querySelector("#refreshQqCfgBtn").addEventListener("click", () => renderMailboxesSubtab(panel));
  const openEmailModal = (cfg = null) => {
    const isEdit = Boolean(cfg && cfg.id);
    const m = openModal(isEdit ? `编辑 QQ 监听邮箱：${cfg.name}` : "新增 QQ 实时监听邮箱", `
      <p class="muted" style="margin-top:0;">拉取邮件仅进入独立邮箱模块归档与规则判定。</p>
      <div class="form-grid">
        <div class="form-row"><label>配置名称 *</label><input type="text" id="emName" value="${esc(cfg?.name || "QQ统一收码与通知监听箱")}" /></div>
        <div class="form-row"><label>QQ 邮箱账号 *</label><input type="text" id="emUser" value="${esc(cfg?.username || "")}" placeholder="如：alerts@example.com" /></div>
        <div class="form-row form-full"><label>16 位 IMAP 授权码 ${isEdit ? "(不修改请留空)" : "*"}</label><input type="password" id="emPass" placeholder="QQ 邮箱开启 IMAP 后生成的 16 位授权码" /></div>
        <div class="form-row form-full"><label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="emEnabled" ${!isEdit || cfg?.enabled ? "checked" : ""} /> 启用 7×24 实时长连接监听</label></div>
      </div>
      <div style="display:flex;justify-content:flex-end;margin-top:12px;">
        <button class="btn btn-primary" id="saveEmCfgBtn">保存并应用</button>
      </div>
    `);
    m.querySelector("#saveEmCfgBtn").addEventListener("click", async () => {
      const payload = {
        name: m.querySelector("#emName").value.trim() || "QQ统一收码与通知监听箱",
        protocol: "IMAP",
        host: "imap.qq.com",
        port: 993,
        use_ssl: true,
        username: m.querySelector("#emUser").value.trim(),
        poll_interval_minutes: 0,
        enabled: m.querySelector("#emEnabled").checked,
        auto_apply: false,
      };
      const pwd = m.querySelector("#emPass").value;
      if (pwd) payload.password = pwd;
      try {
        if (isEdit) await api(`./api/sync/email-configs/${cfg.id}`, { method: "PATCH", body: payload });
        else await api("./api/sync/email-configs", { method: "POST", body: payload });
        closeModal();
        toast("QQ 监听邮箱配置已保存", "ok");
        renderMailboxesSubtab(panel);
      } catch (e) { toast(e.message, "err"); }
    });
  };

  panel.querySelector("#addEmailCfgBtn").addEventListener("click", () => openEmailModal(null));
  panel.querySelectorAll(".toggle-em-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const nextEnabled = btn.dataset.enabled !== "1";
      try {
        await api(`./api/sync/email-configs/${btn.dataset.id}`, { method: "PATCH", body: { enabled: nextEnabled } });
        toast(nextEnabled ? "已开启 7×24 实时长连接监听" : "已停用实时长连接监听", "ok");
        setTimeout(() => renderMailboxesSubtab(panel), 500);
      } catch (e) { toast(e.message, "err"); }
    });
  });
  panel.querySelectorAll(".edit-em-btn").forEach((btn) => btn.addEventListener("click", () => openEmailModal(JSON.parse(btn.dataset.cfg))));
  panel.querySelectorAll(".test-em-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await api(`./api/sync/email-configs/${btn.dataset.id}/test`, { method: "POST" });
        toast(res.message, res.ok ? "ok" : "err");
      } catch (e) { toast(e.message, "err"); }
    });
  });
  panel.querySelectorAll(".run-em-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await api(`./api/sync/email-configs/${btn.dataset.id}/run`, { method: "POST" });
        if (res.ok) toast(`拉取 ${res.fetched} 封，新归档 ${res.archived_messages} 封`, "ok");
        else toast(res.error || "同步失败", "err");
        renderMailboxesSubtab(panel);
      } catch (e) { toast(e.message, "err"); }
    });
  });
  panel.querySelectorAll(".del-em-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("确认删除该邮箱配置？")) return;
      await api(`./api/sync/email-configs/${btn.dataset.id}`, { method: "DELETE" });
      renderMailboxesSubtab(panel);
    });
  });
}

function renderInboxNoAccess(container, title, desc) {
  container.innerHTML = `
    <div class="no-access-card">
      <div class="no-access-icon">${icon("mail", 22)}</div>
      <h3 style="margin:0 0 8px;">${esc(title)}</h3>
      <p class="muted" style="margin:0 0 18px;">${esc(desc)}</p>
      <button class="btn btn-primary" id="inboxGoLoginBtn">${icon("logIn", 14)}<span>登录授权账号</span></button>
    </div>
  `;
  container.querySelector("#inboxGoLoginBtn")?.addEventListener("click", () => {
    if (typeof state.showLoginScreen === "function") state.showLoginScreen();
  });
}

export async function renderMail(container, params = {}) {
  clearInboxTimer();
  const canMailboxes = hasPerm("sync");
  const allowedSubs = canMailboxes ? ["summary", "rules", "mailboxes"] : ["summary", "rules"];
  if (params.subtab && allowedSubs.includes(params.subtab)) {
    activeSubtab = params.subtab;
  } else if (!allowedSubs.includes(activeSubtab)) {
    activeSubtab = "summary";
  }

  if (!hasPerm("inbox")) {
    renderInboxNoAccess(
      container,
      "独立邮件中心需要授权",
      "独立归档邮件原文与自定义归类规则属于内部工作台模块，请先登录已授权账号。"
    );
    return;
  }

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">独立邮件归类与判定</h2>
        <div class="section-sub">按发件人、收件人、主题及正文原文自定义归类与判定规则（与核心开放平台台账独立隔离）</div>
      </div>
      <div class="subtabs" style="margin-bottom:0;">
        <button class="subtab-btn ${activeSubtab === "summary" ? "active" : ""}" data-sub="summary">邮件归类与判定</button>
        <button class="subtab-btn ${activeSubtab === "rules" ? "active" : ""}" data-sub="rules">自定义规则管理</button>
        ${canMailboxes ? `<button class="subtab-btn ${activeSubtab === "mailboxes" ? "active" : ""}" data-sub="mailboxes">监听邮箱设置</button>` : ""}
      </div>
    </div>
    <div id="inboxSubPanel"><div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>加载中...</span></div></div>
  `;

  const panel = container.querySelector("#inboxSubPanel");
  const loadSub = async () => {
    if (activeSubtab === "rules") await renderRulesSubtab(panel);
    else if (activeSubtab === "mailboxes" && canMailboxes) await renderMailboxesSubtab(panel);
    else await renderSummarySubtab(panel, container);
  };

  container.querySelectorAll(".subtab-btn[data-sub]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeSubtab = btn.dataset.sub;
      container.querySelectorAll(".subtab-btn[data-sub]").forEach((b) => b.classList.toggle("active", b === btn));
      loadSub();
    });
  });

  await loadSub();
}

export async function renderOtp(container) {
  clearInboxTimer();
  if (!hasPerm("inbox")) {
    renderInboxNoAccess(
      container,
      "验证码收码台需要授权",
      "QQ 实时验证码收码工具属于内部工作台模块，请先登录已授权账号。"
    );
    return;
  }

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">验证码收码台</h2>
        <div class="section-sub">QQ 邮箱秒级监听与各渠道登录/审核验证码实时提取</div>
      </div>
    </div>
    <div id="otpMainPanel"><div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>加载中...</span></div></div>
  `;

  const panel = container.querySelector("#otpMainPanel");
  await renderOtpSubtab(panel, container);
}

export async function renderInbox(container, params = {}) {
  if (params.subtab === "otp") return renderOtp(container, params);
  return renderMail(container, params);
}
