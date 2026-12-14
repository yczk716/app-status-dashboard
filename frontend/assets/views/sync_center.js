import {
  ACCOUNT_STATUS_OPTIONS,
  api,
  closeModal,
  esc,
  hasPerm,
  openDrawer,
  openModal,
  state,
  statusBadgeClass,
  toast,
} from "../api.js";
import { icon } from "../icons.js?v=20261203e";

const STATUS_OVERRIDE_PRESETS = [
  "永久冻结",
  "无法登录",
  "已冻结",
  "已停用",
  "账号风控受限",
  "异常",
  "正常",
];

let activeSubtab = "open"; // open | promo | audits
let syncChannelFilter = "all";
let syncEntitySearch = "";
let promoChannelFilter = "all";
let promoSearch = "";

const ENTITY_CHANNELS = [
  { key: "vivo", label: "vivo", badge: "st-blue", guide: "vivo 开放平台 → 管理中心 → API 服务（access_key / access_secret）" },
  { key: "oppo", label: "OPPO", badge: "st-green", guide: "OPPO 开放平台 → 管理中心 → API 接入（client_id / client_secret）" },
  { key: "rongyao", label: "荣耀", badge: "st-purple", guide: "荣耀开发者服务平台 → 管理中心 → API 服务 → Publishing API（Client ID / Client Secret）" },
  { key: "huawei", label: "华为(含鸿蒙)", badge: "st-red", guide: "华为 AppGallery Connect → 用户与访问 → API 密钥 → Connect API（项目级/团队级 client_id / 密钥）" },
  { key: "xiaomi", label: "小米", badge: "st-amber", guide: "小米开放平台 → 开发者中心 → 查询密钥（client_id / public_secret）" },
];

const PROMO_CHANNELS = [
  { key: "oppo", label: "OPPO", badge: "st-green", guide: "OPPO 营销平台 (Omni API) → 代理账号 ownerId / apiId / apiKey（支持单条新增与 CSV 批量导入）" },
  { key: "vivo", label: "vivo", badge: "st-blue", guide: "vivo 商业开放平台 (Marketing API) → 推荐通过 OAuth 2.0 授权接入（二级代理授权 1 次拉取全量广告主与目标出价）" },
  { key: "rongyao", label: "荣耀", badge: "st-purple", guide: "荣耀商推 Marketing API → 填入服务商/广告主 ID（ownerId）、Client ID（apiId）与 Client Secret（apiKey），自动换取 Bearer Token 同步子客消耗、余额与广告组出价" },
  { key: "huawei", label: "华为", badge: "st-red", guide: "华为鲸鸿动能 Ads API（预留接入：Client ID / 密钥配置）" },
  { key: "xiaomi", label: "小米", badge: "st-amber", guide: "小米效果广告 API（预留接入：客户 ID / 签名密钥配置）" },
];

const API_GUIDE_HTML = `
  <div class="api-guide">
    <ul style="margin:0;padding-left:18px;">
      <li><b>华为 AGC</b>：AppGallery Connect → 用户与访问 → Connect API → 创建客户端（项目选 N/A）→ 获取 Client ID / Client Secret；App 另需 AppID。</li>
      <li><b>荣耀</b>：荣耀开发者服务平台 → 管理中心 → 开放能力 / 凭证 → 申请凭证 → Client ID / Client Secret。</li>
      <li><b>OPPO</b>：OPPO 开放平台 → 管理中心 → API 接入（我的 API）→ 创建服务端应用 → client_id / client_secret。</li>
      <li><b>vivo</b>：vivo 开放平台 → 管理中心 → 账号管理 → API 管理 → 立即开通 → access_key（填 Client ID）/ access_secret（填 Client Secret）。</li>
      <li><b>小米</b>：小米开发者站 → 应用分发 / 自动发布 API → 申请开通 → 获取公钥与私钥（访问密码）；userName 填 Client ID，私钥填 Secret。</li>
    </ul>
    <div class="secret-box" style="margin-top:12px;">
      各平台后台含滑块或短信二次验证，且 Secret 仅在创建或重置时展示一次，需在对应开放平台复制后填入一次，服务端将使用 Fernet 加密持久化并执行定时只读巡检。
    </div>
  </div>`;

const PROMO_API_GUIDE_HTML = `
  <div class="api-guide">
    <ul style="margin:0;padding-left:18px;">
      <li><b>OPPO 营销平台 (Omni API)</b>：在广告主/代理授权管理获取 <code>ownerId</code>、<code>apiId</code> 与 <code>apiKey</code>，支持单条新增或通过「CSV 批量导入」一次性加密入库。</li>
      <li><b>vivo 商业开放平台 (Marketing API)</b>：在「vivo OAuth 2.0 授权」弹窗配置独立应用 Client ID / Secret 后，点击一键授权或复制授权链接到对应代理商账号登录确认，即可获得 360 天长效 Token 并自动拉取子户消耗、余额与目标转化出价。</li>
      <li><b>授权备用通道（手动换票）</b>：若授权回调浏览器未自动跳转到管理台，可复制跳转地址栏中的 <code>code=xxx</code> 参数粘贴至 OAuth 弹窗底部「手动输入回调 code 换票」框完成接入。</li>
      <li><b>荣耀商推平台 (Marketing API v2)</b>：使用 OAuth 2.0 <code>client_credentials</code> 模式，依次填入服务商 ID（ownerId）、Client ID（apiId）与 Client Secret（apiKey），自动拉取服务商/子客余额、按日消耗与广告组二阶段转化出价。</li>
      <li><b>华为 / 小米</b>：已预留多渠道扩展表结构与管理入口，后续开通相应商业营销 API 凭证后即可按同构流程接入。</li>
    </ul>
    <div class="secret-box" style="margin-top:12px;">
      所有代理密钥、OAuth Client Secret 与长效 Token 均采用 Fernet 对称加密存储，仅用于服务端只读采集消耗、余额与广告组出价；消耗报表仅对已授权对应渠道的账号开放查看。
    </div>
  </div>`;

async function copyToClipboard(text, okMsg = "已复制到剪贴板") {
  if (!text) return false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      if (okMsg) toast(okMsg, "ok");
      return true;
    }
  } catch (_) {}
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    if (ok && okMsg) toast(okMsg, "ok");
    return ok;
  } catch (_) {
    window.prompt("请复制：", text);
    return false;
  }
}

function notifySpendCacheDirty() {
  if (typeof state.invalidateSpendCache === "function") {
    state.invalidateSpendCache();
  }
}

function fmtYuan(val) {
  const num = Number(val || 0);
  return `¥${num.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

async function openChannelSnapshotsDrawer(entityId, platform, entityName) {
  const chMeta = ENTITY_CHANNELS.find((c) => c.key === platform) || { label: platform };
  const body = openDrawer(`${entityName} · ${chMeta.label} 开放平台全量应用快照`, "正在加载最新快照...", '<div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>加载中...</span></div>');
  let q = "";
  let statusGroup = "";

  const loadList = async () => {
    const qs = new URLSearchParams();
    if (q) qs.set("q", q);
    if (statusGroup) qs.set("status_group", statusGroup);
    const data = await api(`./api/sync/entities/${entityId}/channels/${platform}/snapshots?${qs.toString()}`);
    document.getElementById("drawerSub").textContent = `共匹配 ${data.total} 款开放平台应用快照（按操作/同步时间倒序）`;

    const rowsHtml = (data.items || [])
      .map((item) => {
        const stText = item.listing_status || item.online_status || "-";
        const stCls = statusBadgeClass(item.status_group || stText);
        const typeTag = item.app_type && item.app_type !== "Android" ? `<span class="badge st-purple" style="margin-left:4px;">${esc(item.app_type)}</span>` : "";
        return `
          <tr>
            <td>
              <b>${esc(item.app_name || "-")}</b>${typeTag}
              <div class="muted mono" style="font-size:11px;">${esc(item.package_name || "-")}</div>
              <div class="muted mono" style="font-size:10.5px;">AppID: ${esc(item.app_id || "-")} ${item.extracted_app_code ? `· Code:${esc(item.extracted_app_code)}` : ""}</div>
            </td>
            <td>
              <span class="badge ${stCls}">${esc(stText)}</span>
              ${item.online_version_name ? `<div class="mono" style="font-size:11px;margin-top:2px;">在架 v${esc(item.online_version_name)}</div>` : ""}
              ${item.latest_version_name ? `<div class="muted mono" style="font-size:10.5px;">最新 v${esc(item.latest_version_name)}</div>` : ""}
            </td>
            <td class="mono" style="font-size:11px;white-space:nowrap;">${esc(item.operation_time || item.synced_at || "-")}</td>
            <td style="max-width:260px;font-size:11.5px;white-space:pre-line;">
              ${esc(item.reject_reason || item.modify_advice || "-")}
              ${item.privacy_url ? `<div style="margin-top:4px;"><a href="${esc(item.privacy_url)}" target="_blank" rel="noopener">隐私/合规链接 ${icon("externalLink", 11)}</a></div>` : ""}
            </td>
          </tr>`;
      })
      .join("");

    body.innerHTML = `
      <div class="filter-bar filter-bar-flat" style="margin-bottom:12px;">
        <input type="text" id="chSnapQ" value="${esc(q)}" placeholder="搜名称 / 包名 / AppID / 原因..." style="min-width:190px;" />
        <select id="chSnapGrp" aria-label="状态分类">
          <option value="">全部状态分类</option>
          <option value="已上架" ${statusGroup === "已上架" ? "selected" : ""}>已上架</option>
          <option value="审核中" ${statusGroup === "审核中" ? "selected" : ""}>审核中</option>
          <option value="驳回" ${statusGroup === "驳回" ? "selected" : ""}>驳回</option>
          <option value="需整改" ${statusGroup === "需整改" ? "selected" : ""}>需整改</option>
          <option value="已下架" ${statusGroup === "已下架" ? "selected" : ""}>已下架</option>
          <option value="冻结拉黑" ${statusGroup === "冻结拉黑" ? "selected" : ""}>冻结拉黑</option>
          <option value="未提交/待定" ${statusGroup === "未提交/待定" ? "selected" : ""}>未提交/待定</option>
        </select>
        <button class="btn btn-sm btn-primary" id="chSnapFilterBtn">${icon("search", 13)}<span>查询 (${data.total})</span></button>
      </div>
      <div class="card card-flush">
        <div class="table-wrap">
          <table>
            <thead><tr><th>应用 / 包名 / AppID</th><th>状态 & 版本</th><th>操作/更新时间</th><th>审核原因 / 链接</th></tr></thead>
            <tbody>${rowsHtml || '<tr><td colspan="4" class="muted" style="text-align:center;padding:24px;">暂无该渠道应用快照，请先配置 API 并执行同步</td></tr>'}</tbody>
          </table>
        </div>
      </div>`;

    const applyFilter = () => {
      q = body.querySelector("#chSnapQ").value.trim();
      statusGroup = body.querySelector("#chSnapGrp").value;
      loadList();
    };
    body.querySelector("#chSnapFilterBtn").addEventListener("click", applyFilter);
    body.querySelector("#chSnapQ").addEventListener("keydown", (e) => { if (e.key === "Enter") applyFilter(); });
  };

  await loadList();
}

function openSyncChannelOverrideModal(panel, item, plat) {
  const chMeta = ENTITY_CHANNELS.find((c) => c.key === plat) || { label: plat };
  const ch = (item.channels && item.channels[plat]) || {};
  const initStatus = ch.manual_status || (ch.is_manual_override ? ch.effective_status : "永久冻结");
  const initLocked = ch.is_manual_override ? Boolean(ch.manual_locked) : true;
  const presetsHtml = STATUS_OVERRIDE_PRESETS.map(
    (s) => `<button type="button" class="btn btn-xs sc-ov-preset-btn" data-val="${esc(s)}">${esc(s)}</button>`
  ).join("");
  const datalistHtml = ACCOUNT_STATUS_OPTIONS.map((s) => `<option value="${esc(s)}"></option>`).join("");

  const m = openModal(`${item.short_name} · ${chMeta.label} 自定义状态与锁定保护`, `
    <div class="secret-box" style="margin-top:0;margin-bottom:12px;">
      <div style="font-weight:600;color:var(--text);">针对永久冻结或无法登录的渠道账号，可手动指定状态并开启锁定保护（定时同步/邮件不覆写）。</div>
      <div class="muted" style="font-size:11.5px;margin-top:4px;">当前 API 状态：<b>${esc(ch.session_status || "未配置")}</b> · 当前展示：<b>${esc(ch.effective_status || ch.session_status || "未配置")}</b></div>
    </div>
    <div class="form-row">
      <label>快捷状态预设（点击即填入）</label>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">${presetsHtml}</div>
    </div>
    <div class="form-row">
      <label for="scOvStatusInp">自定义渠道状态 *</label>
      <input type="text" id="scOvStatusInp" list="scOvStatusOptions" value="${esc(initStatus)}" placeholder="输入状态（如：永久冻结、无法登录）..." />
      <datalist id="scOvStatusOptions">${datalistHtml}</datalist>
    </div>
    <div class="form-grid">
      <div class="form-row">
        <label for="scOvFreezeInp">冻结截止日期（可选）</label>
        <input type="date" id="scOvFreezeInp" value="${esc(ch.freeze_until || "")}" />
      </div>
      <div class="form-row" style="justify-content:flex-end;">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;height:34px;">
          <input type="checkbox" id="scOvLockedChk" ${initLocked ? "checked" : ""} /> 开启锁定保护（禁止自动/邮件覆写）
        </label>
      </div>
    </div>
    <div class="form-row">
      <label for="scOvNoteInp">备注说明</label>
      <input type="text" id="scOvNoteInp" value="${esc(ch.manual_note || "")}" placeholder="例如：主体永久封禁，开放平台已无法登录" />
    </div>
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-top:14px;">
      <div>
        ${ch.is_manual_override ? `<button type="button" class="btn btn-danger-ghost" id="scOvClearBtn">恢复自动状态</button>` : ""}
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button type="button" class="btn" id="scOvCancelBtn">取消</button>
        <button type="button" class="btn btn-primary" id="scOvSaveBtn">${icon("lock", 13)}<span>保存状态</span></button>
      </div>
    </div>
  `);

  const statusInp = m.querySelector("#scOvStatusInp");
  m.querySelectorAll(".sc-ov-preset-btn").forEach((b) => {
    b.addEventListener("click", () => {
      statusInp.value = b.dataset.val || "";
      statusInp.focus();
    });
  });
  m.querySelector("#scOvCancelBtn")?.addEventListener("click", closeModal);
  m.querySelector("#scOvClearBtn")?.addEventListener("click", async () => {
    try {
      await api(`./api/entities/${item.entity_id}/channels/${plat}/status-override`, { method: "DELETE" });
      closeModal();
      toast(`已清除 ${item.short_name} 的 ${chMeta.label} 锁定覆盖`, "ok");
      renderOpenApiTab(panel);
    } catch (e) { toast(e.message, "err"); }
  });
  m.querySelector("#scOvSaveBtn")?.addEventListener("click", async () => {
    const manual_status = statusInp.value.trim();
    if (!manual_status) {
      toast("请填写自定义状态或点击「恢复自动状态」", "err");
      return;
    }
    const btn = m.querySelector("#scOvSaveBtn");
    btn.disabled = true;
    try {
      await api(`./api/entities/${item.entity_id}/channels/${plat}/status-override`, {
        method: "PUT",
        body: {
          manual_status,
          manual_locked: m.querySelector("#scOvLockedChk").checked,
          freeze_until: m.querySelector("#scOvFreezeInp").value.trim(),
          manual_note: m.querySelector("#scOvNoteInp").value.trim(),
        },
      });
      closeModal();
      toast(`已设置 ${item.short_name} · ${chMeta.label} 为「${manual_status}」`, "ok");
      renderOpenApiTab(panel);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
    }
  });
}

function openChannelConfigModal(panel, item, plat) {
  const chMeta = ENTITY_CHANNELS.find((c) => c.key === plat) || { label: plat, guide: "" };
  const chData = (item.channels && item.channels[plat]) || {};
  const hasSaved = !!chData.has_credentials;
  const extraVal = chData.extra_config_json && chData.extra_config_json !== "{}" ? chData.extra_config_json : "";
  const m = openModal(`${item.short_name} · 配置 ${chMeta.label} OpenAPI 凭证`, `
    <div class="secret-box" style="margin-top:0;margin-bottom:12px;">
      <div style="font-weight:600;color:var(--text);">${esc(chMeta.guide)}</div>
      <div class="muted" style="font-size:11.5px;margin-top:3px;">密钥经 Fernet 对称加密存储，仅用于服务端只读同步。</div>
    </div>
    <div class="form-row"><label>Client ID / App Key *</label><input type="text" id="chCidInp" value="${esc(chData.client_id || "")}" placeholder="填入平台提供的 Client ID / Key..." /></div>
    <div class="form-row"><label>Client Secret / 密钥 ${hasSaved ? "(已加密保存，不修改可留空)" : "*"}</label><input type="password" id="chCsecInp" placeholder="填入平台 Client Secret..." /></div>
    <div class="form-grid">
      <div class="form-row"><label>绑定手机号（可选）</label><input type="text" id="chPhoneInp" value="${esc(chData.phone || "")}" placeholder="关联开发者账号手机号" /></div>
      <div class="form-row"><label>绑定邮箱（可选）</label><input type="text" id="chEmailInp" value="${esc(chData.email || "")}" placeholder="关联开发者账号邮箱" /></div>
    </div>
    <div class="form-row"><label>额外配置 JSON（可选，如 华为 team_id / 小米 特殊参数）</label><input type="text" id="chExtraInp" value="${esc(extraVal)}" placeholder='例如：{"team_id":"..."}' /></div>
    <div class="form-grid">
      <div class="form-row"><label>后台自动巡检间隔（分钟）</label><input type="number" id="chIntervalInp" value="${esc(String(chData.poll_interval_minutes || 30))}" min="5" /></div>
      <div class="form-row" style="justify-content:flex-end;">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="chEnabledChk" ${!hasSaved || chData.enabled ? "checked" : ""} /> 启用 7×24 自动定时同步</label>
      </div>
    </div>
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-top:12px;">
      <div>
        ${hasSaved ? `<button class="btn btn-danger-ghost" id="chDeleteBtn">${icon("trash", 13)}<span>删除 API 配置</span></button>` : ""}
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button class="btn" id="chTestModalBtn">测试连通性</button>
        <button class="btn" id="chSaveOnlyBtn">仅保存配置</button>
        <button class="btn btn-primary" id="chSaveRunBtn">${icon("sync", 13)}<span>保存并立即全量同步</span></button>
      </div>
    </div>
  `);

  m.querySelector("#chTestModalBtn").addEventListener("click", async () => {
    try {
      const res = await api(`./api/sync/entities/${item.entity_id}/channels/${plat}/test`, {
        method: "POST",
        body: {
          client_id: m.querySelector("#chCidInp").value.trim(),
          client_secret: m.querySelector("#chCsecInp").value.trim(),
          extra_config_json: m.querySelector("#chExtraInp").value.trim() || "{}",
        },
      });
      toast(res.ok ? (res.message || "鉴权成功") : (res.message || "鉴权失败"), res.ok ? "ok" : "err");
    } catch (e) { toast(e.message, "err"); }
  });

  m.querySelector("#chDeleteBtn")?.addEventListener("click", async () => {
    if (!window.confirm(`确认删除「${item.short_name}」的 ${chMeta.label} OpenAPI 凭证配置？`)) return;
    try {
      await api(`./api/sync/entities/${item.entity_id}/channels/${plat}/config`, { method: "DELETE" });
      closeModal();
      toast(`已移除 ${item.short_name} 的 ${chMeta.label} API 配置`, "ok");
      renderOpenApiTab(panel);
    } catch (e) { toast(e.message, "err"); }
  });

  const submitCfg = async (syncNow) => {
    try {
      const res = await api(`./api/sync/entities/${item.entity_id}/channels/${plat}/config`, {
        method: "POST",
        body: {
          client_id: m.querySelector("#chCidInp").value.trim(),
          client_secret: m.querySelector("#chCsecInp").value.trim(),
          extra_config_json: m.querySelector("#chExtraInp").value.trim() || "{}",
          phone: m.querySelector("#chPhoneInp").value.trim(),
          email: m.querySelector("#chEmailInp").value.trim(),
          enabled: m.querySelector("#chEnabledChk").checked,
          poll_interval_minutes: Number(m.querySelector("#chIntervalInp").value || 30),
          sync_now: syncNow,
        },
      });
      closeModal();
      if (syncNow && res.sync_result) {
        const sr = res.sync_result;
        toast(`同步完成：${sr.summary || "成功"}（更新 ${sr.listings_updated || 0} 条，新增 ${sr.listings_created || 0} 条）`, "ok");
      } else {
        toast(`${chMeta.label} API 凭证已加密保存`, "ok");
      }
      renderOpenApiTab(panel);
    } catch (e) { toast(e.message, "err"); }
  };
  m.querySelector("#chSaveRunBtn").addEventListener("click", () => submitCfg(true));
  m.querySelector("#chSaveOnlyBtn").addEventListener("click", () => submitCfg(false));
}

function openCreateEntityModal(panel) {
  const chOptsHtml = ENTITY_CHANNELS.map((c) => `<option value="${esc(c.key)}">${esc(c.label)}</option>`).join("");
  const m = openModal("新增主体与开放 API", `
    <p class="muted" style="margin-top:0;">创建新的公司主体档案；可按需勾选「同时配置首个开放平台 API」一步完成建档与接入。</p>
    <div class="form-grid">
      <div class="form-row form-full">
        <label for="newEntFullInp">主体公司全称 *</label>
        <input type="text" id="newEntFullInp" placeholder="例如：杭州示例科技有限公司" />
      </div>
      <div class="form-row">
        <label for="newEntShortInp">主体简称（留空自动提取）</label>
        <input type="text" id="newEntShortInp" placeholder="例如：示例" />
      </div>
      <div class="form-row">
        <label for="newEntNotesInp">备注说明</label>
        <input type="text" id="newEntNotesInp" placeholder="可选：主体用途或负责人说明" />
      </div>
    </div>

    <div style="margin:6px 0 10px;padding-top:10px;border-top:1px solid var(--border);">
      <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-weight:600;">
        <input type="checkbox" id="newEntWithApiChk" checked /> 同时配置首个开放平台 API
      </label>
    </div>

    <div id="newEntApiBox">
      <div class="form-grid">
        <div class="form-row">
          <label for="newEntPlatSel">开放平台渠道 *</label>
          <select id="newEntPlatSel">${chOptsHtml}</select>
        </div>
        <div class="form-row">
          <label for="newEntIntervalInp">自动巡检间隔（分钟）</label>
          <input type="number" id="newEntIntervalInp" value="30" min="5" />
        </div>
      </div>
      <div class="secret-box" id="newEntGuideBox" style="margin-top:0;margin-bottom:10px;font-size:12px;"></div>
      <div class="form-grid">
        <div class="form-row"><label>Client ID / App Key *</label><input type="text" id="newEntCidInp" placeholder="填入开放平台 Client ID / Key" /></div>
        <div class="form-row"><label>Client Secret / 密钥 *</label><input type="password" id="newEntCsecInp" placeholder="填入开放平台 Client Secret" /></div>
        <div class="form-row"><label>绑定手机号（可选）</label><input type="text" id="newEntPhoneInp" placeholder="开发者账号绑定手机号" /></div>
        <div class="form-row"><label>绑定邮箱（可选）</label><input type="text" id="newEntEmailInp" placeholder="开发者账号绑定邮箱" /></div>
        <div class="form-row form-full"><label>额外配置 JSON（可选）</label><input type="text" id="newEntExtraInp" placeholder='例如：{"team_id":"..."}' /></div>
      </div>
      <div style="display:flex;gap:14px;flex-wrap:wrap;margin-top:4px;">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-size:12.5px;"><input type="checkbox" id="newEntEnabledChk" checked /> 启用 7×24 自动定时同步</label>
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-size:12.5px;"><input type="checkbox" id="newEntSyncNowChk" /> 创建后立即执行一次全量同步</label>
      </div>
    </div>

    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:16px;">
      <button type="button" class="btn" id="newEntCancelBtn">取消</button>
      <button type="button" class="btn btn-primary" id="newEntSaveBtn">${icon("plus", 13)}<span>确认新增</span></button>
    </div>
  `);

  const withApiChk = m.querySelector("#newEntWithApiChk");
  const apiBox = m.querySelector("#newEntApiBox");
  const platSel = m.querySelector("#newEntPlatSel");
  const guideBox = m.querySelector("#newEntGuideBox");

  const refreshGuide = () => {
    const meta = ENTITY_CHANNELS.find((c) => c.key === platSel.value);
    guideBox.textContent = meta ? meta.guide : "";
  };
  refreshGuide();
  platSel.addEventListener("change", refreshGuide);
  withApiChk.addEventListener("change", () => {
    apiBox.classList.toggle("hidden", !withApiChk.checked);
  });

  m.querySelector("#newEntCancelBtn").addEventListener("click", closeModal);
  m.querySelector("#newEntSaveBtn").addEventListener("click", async () => {
    const body = {
      full_name: m.querySelector("#newEntFullInp").value.trim(),
      short_name: m.querySelector("#newEntShortInp").value.trim(),
      notes: m.querySelector("#newEntNotesInp").value.trim(),
    };
    if (withApiChk.checked) {
      body.platform = platSel.value;
      body.client_id = m.querySelector("#newEntCidInp").value.trim();
      body.client_secret = m.querySelector("#newEntCsecInp").value.trim();
      body.phone = m.querySelector("#newEntPhoneInp").value.trim();
      body.email = m.querySelector("#newEntEmailInp").value.trim();
      body.extra_config_json = m.querySelector("#newEntExtraInp").value.trim() || "{}";
      body.poll_interval_minutes = Number(m.querySelector("#newEntIntervalInp").value || 30);
      body.enabled = m.querySelector("#newEntEnabledChk").checked;
      body.sync_now = m.querySelector("#newEntSyncNowChk").checked;
    }
    const saveBtn = m.querySelector("#newEntSaveBtn");
    saveBtn.disabled = true;
    try {
      const res = await api("./api/sync/entities", { method: "POST", body });
      closeModal();
      if (res.sync_result && res.sync_result.summary) {
        toast(`已新增主体「${res.short_name}」并完成首次同步：${res.sync_result.summary}`, "ok");
      } else {
        toast(`已新增主体「${res.short_name}」${res.api_configured ? "并加密保存 OpenAPI 凭证" : ""}`, "ok");
      }
      renderOpenApiTab(panel);
    } catch (e) {
      toast(e.message, "err");
      saveBtn.disabled = false;
    }
  });
}

function openAddApiModal(panel, allItems, defaultPlat = "") {
  if (!allItems || !allItems.length) {
    toast("当前暂无主体，请先点击「新增主体」", "info");
    return;
  }
  const entOpts = allItems
    .map((it) => `<option value="${it.entity_id}">${esc(it.short_name)} · ${esc(it.full_name)}</option>`)
    .join("");
  const chOpts = ENTITY_CHANNELS
    .map((c) => `<option value="${esc(c.key)}" ${c.key === defaultPlat ? "selected" : ""}>${esc(c.label)}</option>`)
    .join("");

  const m = openModal("新增 / 配置开放平台 API", `
    <div class="form-grid">
      <div class="form-row">
        <label for="addApiEntSel">选择所属主体 *</label>
        <select id="addApiEntSel">${entOpts}</select>
      </div>
      <div class="form-row">
        <label for="addApiPlatSel">开放平台渠道 *</label>
        <select id="addApiPlatSel">${chOpts}</select>
      </div>
    </div>
    <div class="secret-box" id="addApiGuideBox" style="margin-top:0;margin-bottom:12px;">
      <div id="addApiGuideTxt" style="font-weight:600;color:var(--text);"></div>
      <div id="addApiStateHint" class="muted" style="font-size:11.5px;margin-top:4px;"></div>
    </div>
    <div class="form-row"><label>Client ID / App Key *</label><input type="text" id="addApiCidInp" placeholder="填入平台提供的 Client ID / Key..." /></div>
    <div class="form-row"><label id="addApiSecLabel">Client Secret / 密钥 *</label><input type="password" id="addApiCsecInp" placeholder="填入平台 Client Secret..." /></div>
    <div class="form-grid">
      <div class="form-row"><label>绑定手机号（可选）</label><input type="text" id="addApiPhoneInp" placeholder="关联开发者账号手机号" /></div>
      <div class="form-row"><label>绑定邮箱（可选）</label><input type="text" id="addApiEmailInp" placeholder="关联开发者账号邮箱" /></div>
    </div>
    <div class="form-row"><label>额外配置 JSON（可选）</label><input type="text" id="addApiExtraInp" placeholder='例如：{"team_id":"..."}' /></div>
    <div class="form-grid">
      <div class="form-row"><label>后台自动巡检间隔（分钟）</label><input type="number" id="addApiIntervalInp" value="30" min="5" /></div>
      <div class="form-row" style="justify-content:flex-end;">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" id="addApiEnabledChk" checked /> 启用 7×24 自动定时同步</label>
      </div>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-top:14px;">
      <button type="button" class="btn" id="addApiTestBtn">测试连通性</button>
      <button type="button" class="btn" id="addApiSaveOnlyBtn">仅保存配置</button>
      <button type="button" class="btn btn-primary" id="addApiSaveRunBtn">${icon("sync", 13)}<span>保存并立即全量同步</span></button>
    </div>
  `);

  const itemById = new Map(allItems.map((it) => [String(it.entity_id), it]));
  const entSel = m.querySelector("#addApiEntSel");
  const platSel = m.querySelector("#addApiPlatSel");

  const syncFormBySelection = () => {
    const it = itemById.get(entSel.value);
    const plat = platSel.value;
    const chMeta = ENTITY_CHANNELS.find((c) => c.key === plat) || { label: plat, guide: "" };
    const chData = (it && it.channels && it.channels[plat]) || {};
    const hasSaved = !!chData.has_credentials;

    m.querySelector("#addApiGuideTxt").textContent = chMeta.guide || "";
    m.querySelector("#addApiStateHint").textContent = hasSaved
      ? `该主体已配置 ${chMeta.label} API，保存将覆盖更新现有凭证（Secret 留空则保持不变）。`
      : `该主体尚未配置 ${chMeta.label} API，填写后将新增接入；密钥将经 Fernet 对称加密存储。`;
    m.querySelector("#addApiSecLabel").textContent = hasSaved ? "Client Secret / 密钥 (已加密保存，不修改可留空)" : "Client Secret / 密钥 *";
    m.querySelector("#addApiCidInp").value = chData.client_id || "";
    m.querySelector("#addApiCsecInp").value = "";
    m.querySelector("#addApiPhoneInp").value = chData.phone || "";
    m.querySelector("#addApiEmailInp").value = chData.email || "";
    m.querySelector("#addApiExtraInp").value = chData.extra_config_json && chData.extra_config_json !== "{}" ? chData.extra_config_json : "";
    m.querySelector("#addApiIntervalInp").value = String(chData.poll_interval_minutes || 30);
    m.querySelector("#addApiEnabledChk").checked = !hasSaved || Boolean(chData.enabled);
  };

  syncFormBySelection();
  entSel.addEventListener("change", syncFormBySelection);
  platSel.addEventListener("change", syncFormBySelection);

  m.querySelector("#addApiTestBtn").addEventListener("click", async () => {
    try {
      const res = await api(`./api/sync/entities/${entSel.value}/channels/${platSel.value}/test`, {
        method: "POST",
        body: {
          client_id: m.querySelector("#addApiCidInp").value.trim(),
          client_secret: m.querySelector("#addApiCsecInp").value.trim(),
          extra_config_json: m.querySelector("#addApiExtraInp").value.trim() || "{}",
        },
      });
      toast(res.ok ? (res.message || "鉴权成功") : (res.message || "鉴权失败"), res.ok ? "ok" : "err");
    } catch (e) { toast(e.message, "err"); }
  });

  const submitApi = async (syncNow) => {
    const it = itemById.get(entSel.value);
    const chMeta = ENTITY_CHANNELS.find((c) => c.key === platSel.value) || { label: platSel.value };
    try {
      const res = await api(`./api/sync/entities/${entSel.value}/channels/${platSel.value}/config`, {
        method: "POST",
        body: {
          client_id: m.querySelector("#addApiCidInp").value.trim(),
          client_secret: m.querySelector("#addApiCsecInp").value.trim(),
          extra_config_json: m.querySelector("#addApiExtraInp").value.trim() || "{}",
          phone: m.querySelector("#addApiPhoneInp").value.trim(),
          email: m.querySelector("#addApiEmailInp").value.trim(),
          enabled: m.querySelector("#addApiEnabledChk").checked,
          poll_interval_minutes: Number(m.querySelector("#addApiIntervalInp").value || 30),
          sync_now: syncNow,
        },
      });
      closeModal();
      if (syncNow && res.sync_result) {
        const sr = res.sync_result;
        toast(`同步完成：${sr.summary || "成功"}（更新 ${sr.listings_updated || 0} 条，新增 ${sr.listings_created || 0} 条）`, "ok");
      } else {
        toast(`已保存「${it ? it.short_name : ""}」的 ${chMeta.label} API 凭证`, "ok");
      }
      renderOpenApiTab(panel);
    } catch (e) { toast(e.message, "err"); }
  };

  m.querySelector("#addApiSaveOnlyBtn").addEventListener("click", () => submitApi(false));
  m.querySelector("#addApiSaveRunBtn").addEventListener("click", () => submitApi(true));
}

async function renderOpenApiTab(panel) {
  if (!hasPerm("sync")) {
    panel.innerHTML = `
      <div class="card">
        <div class="card-title">开放平台 API</div>
        <p class="muted" style="margin:0;">开放平台凭证管理与手动巡检属于管理权限，请先登录已授权账号。</p>
      </div>`;
    return;
  }

  const data = await api("./api/sync/entities/overview");
  const allItems = data.items || [];
  const kw = syncEntitySearch.trim().toLowerCase();
  const filteredItems = kw
    ? allItems.filter((i) => (i.short_name || "").toLowerCase().includes(kw) || (i.full_name || "").toLowerCase().includes(kw))
    : allItems;

  const chSums = data.channel_summaries || {};
  const pillsHtml = [
    `<button class="subtab-btn ${syncChannelFilter === "all" ? "active" : ""}" data-ch="all">全部主体概览 (${allItems.length})</button>`,
    ...ENTITY_CHANNELS.map((c) => {
      const s = chSums[c.key] || {};
      return `<button class="subtab-btn ${syncChannelFilter === c.key ? "active" : ""}" data-ch="${c.key}">${esc(c.label)} (${s.configured_entities || 0}家 · 在架${s.online_apps || 0})</button>`;
    }),
  ].join("");

  const itemMap = new Map(allItems.map((i) => [String(i.entity_id), i]));

  let tableHtml = "";
  if (syncChannelFilter === "all") {
    const rowsHtml = filteredItems.map((item) => {
      const chBadges = ENTITY_CHANNELS.map((c) => {
        const ch = item.channels[c.key] || {};
        const shortLbl = c.key === "huawei" ? "华为" : c.label;
        const lockIco = ch.manual_locked ? `${icon("lock", 10)} ` : "";
        if (!ch.has_credentials) {
          if (ch.is_manual_override) {
            const ovCls = statusBadgeClass(ch.manual_status || ch.effective_status);
            return `<div class="sync-ch-slot">
              <button class="badge ${ovCls} ent-ov-btn" data-eid="${item.entity_id}" data-plat="${c.key}" style="cursor:pointer;" title="${esc(ch.manual_note || ch.manual_status)}">${lockIco}${esc(shortLbl)} ${esc(ch.manual_status)}</button>
              <button class="btn btn-xs ent-cfg-btn" data-eid="${item.entity_id}" data-plat="${c.key}" title="配置 ${esc(c.label)} API">+</button>
            </div>`;
          }
          return `<div class="sync-ch-slot no-run">
            <button class="btn btn-xs ent-cfg-btn" data-eid="${item.entity_id}" data-plat="${c.key}" title="配置 ${esc(c.label)} API" style="opacity:0.78;">+ ${esc(c.label)}${ch.db_count ? `(${ch.db_count})` : ""}</button>
          </div>`;
        }
        const effSt = ch.is_manual_override ? (ch.manual_status || ch.effective_status) : ch.session_status;
        const cls = ch.is_manual_override
          ? statusBadgeClass(effSt)
          : (ch.session_status === "正常" ? "st-green" : ch.session_status === "异常" ? "st-red" : "st-blue");
        const cntTxt = ch.is_manual_override ? effSt : (ch.total_apps ? `${ch.online_apps}/${ch.total_apps}` : ch.session_status);
        return `<div class="sync-ch-slot">
          <button class="badge ${cls} ent-snap-btn" data-eid="${item.entity_id}" data-plat="${c.key}" style="cursor:pointer;" title="${esc(ch.manual_note || `点击查看 ${c.label} 明细`)}">${lockIco}${esc(shortLbl)} ${esc(cntTxt)}</button>
          <button class="btn btn-xs ent-run-btn" data-eid="${item.entity_id}" data-plat="${c.key}" title="立即同步 ${esc(c.label)}" style="padding:0;text-align:center;">${icon("sync", 12)}</button>
        </div>`;
      }).join("");

      const fmtNum = (val, color) => {
        const n = Number(val || 0);
        return n > 0 ? `<b style="color:${color};">${n}</b>` : '<span class="muted">0</span>';
      };
      const totalApps = Number(item.total_apps_all || 0);

      return `
        <tr>
          <td title="${esc(item.short_name)} · ${esc(item.full_name)}">
            <div class="sync-single-line"><b>${esc(item.short_name)}</b> <span class="muted" style="font-size:11px;">${esc(item.full_name)}</span></div>
          </td>
          <td><div class="sync-ch-grid">${chBadges}</div></td>
          <td class="mono sync-num-cell"><b>${totalApps}</b></td>
          <td class="mono sync-num-cell">${fmtNum(item.total_online_all, "var(--green)")}</td>
          <td class="mono sync-num-cell">${fmtNum(item.total_reviewing_all, "var(--blue)")}</td>
          <td class="mono sync-num-cell">${fmtNum(item.total_rejected_all, "var(--red)")}</td>
          <td class="mono sync-num-cell">${fmtNum(item.total_frozen_all, "var(--purple)")}</td>
          <td class="mono sync-num-cell">${fmtNum(item.total_offline_all, "var(--amber)")}</td>
        </tr>`;
    }).join("");

    tableHtml = `
      <table class="sync-fixed-table" style="min-width:1280px;">
        <colgroup>
          <col style="width:210px;" />
          <col style="width:655px;" />
          <col style="width:74px;" />
          <col style="width:70px;" />
          <col style="width:70px;" />
          <col style="width:70px;" />
          <col style="width:68px;" />
          <col style="width:68px;" />
        </colgroup>
        <thead>
          <tr>
            <th>主体（共 ${allItems.length} 家）</th>
            <th>5 大渠道 API 实时状态（点击明细 / 同步图标立即拉取 / + 配置）</th>
            <th class="col-right">API 总数</th>
            <th class="col-right" style="color:var(--green);">在架</th>
            <th class="col-right" style="color:var(--blue);">审核中</th>
            <th class="col-right" style="color:var(--red);">驳回</th>
            <th class="col-right" style="color:var(--purple);">冻结</th>
            <th class="col-right" style="color:var(--amber);">下架</th>
          </tr>
        </thead>
        <tbody>${rowsHtml || '<tr><td colspan="8" class="muted" style="text-align:center;padding:24px;">暂无匹配主体</td></tr>'}</tbody>
      </table>`;
  } else {
    const chMeta = ENTITY_CHANNELS.find((c) => c.key === syncChannelFilter) || ENTITY_CHANNELS[0];
    const plat = chMeta.key;
    const rowsHtml = filteredItems.map((item) => {
      const ch = item.channels[plat] || {};
      const stCls = ch.session_status === "正常" ? "st-green" : ch.session_status === "异常" ? "st-red" : ch.has_credentials ? "st-blue" : "st-gray";
      const cid = ch.client_id || "";
      const csec = ch.client_secret || "";
      const phoneTxt = ch.phone || ch.phone_masked || "-";
      const emailTxt = ch.email || ch.email_masked || "-";
      return `
        <tr>
          <td title="${esc(item.short_name)} · ${esc(item.full_name)}">
            <div class="sync-single-line"><b>${esc(item.short_name)}</b> <span class="muted" style="font-size:11px;">${esc(item.full_name)}</span></div>
          </td>
          <td class="mono" style="font-size:11.5px;">
            <div class="sync-cred-stack">
              <div class="sync-cred-row">
                <span class="muted">ID:</span>
                <span class="sync-cred-val" title="${esc(cid)}">${cid ? esc(cid) : '<span class="muted">未配置</span>'}</span>
                ${cid ? `<button class="btn btn-xs copy-api-btn" data-copy="${esc(cid)}" title="复制 Client ID">复制</button>` : "<span></span>"}
              </div>
              <div class="sync-cred-row">
                <span class="muted">Key:</span>
                <span class="sync-cred-val" title="${esc(csec)}">${csec ? esc(csec) : '<span class="muted">-</span>'}</span>
                ${csec ? `<button class="btn btn-xs copy-api-btn" data-copy="${esc(csec)}" title="复制 Client Secret / Key">复制</button>` : "<span></span>"}
              </div>
            </div>
          </td>
          <td class="mono" style="font-size:11.5px;">
            <div class="sync-cred-stack">
              <div class="sync-contact-row" title="${esc(phoneTxt)}">${esc(phoneTxt)}</div>
              <div class="sync-contact-row muted" title="${esc(emailTxt)}">${esc(emailTxt)}</div>
            </div>
          </td>
          <td title="${esc(ch.manual_note || ch.last_error || ch.session_status || "")}">
            <div class="sync-single-line" style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;">
              ${ch.is_manual_override
                ? `<span class="badge ${statusBadgeClass(ch.manual_status || ch.effective_status)}">${ch.manual_locked ? `${icon("lock", 10)} ` : ""}${esc(ch.manual_status)}</span>`
                : `<span class="badge ${stCls}">${esc(ch.session_status || "未配置")}</span>`}
              ${ch.has_credentials && ch.enabled ? `<span class="badge st-green">自动(${ch.poll_interval_minutes}m)</span>` : ""}
              ${ch.last_error ? `<span style="font-size:10.5px;color:var(--red);overflow:hidden;text-overflow:ellipsis;">${esc(ch.last_error)}</span>` : ""}
            </div>
          </td>
          <td class="mono sync-num-cell" style="font-size:12px;">
            <b style="color:var(--green);">${ch.online_apps || 0}</b> / <b>${ch.total_apps || 0}</b>
          </td>
          <td class="mono sync-num-cell" style="font-size:11.5px;">
            <span style="color:var(--blue);">${ch.reviewing_apps || 0}</span> /
            <span style="color:var(--red);">${ch.rejected_apps || 0}</span> /
            <span style="color:var(--purple);">${(ch.frozen_apps || 0) + (ch.offline_apps || 0)}</span>
          </td>
          <td class="mono" style="font-size:11px;">${esc(ch.last_sync_at || "未同步")}</td>
          <td class="col-right">
            <div class="sync-ops-row">
              <button class="btn btn-xs btn-primary ent-cfg-btn" data-eid="${item.entity_id}" data-plat="${plat}">配置 API</button>
              <button class="btn btn-xs ent-ov-btn" data-eid="${item.entity_id}" data-plat="${plat}">${icon("lock", 11)}<span>状态/锁定</span></button>
              ${ch.has_credentials ? `<button class="btn btn-xs ent-test-btn" data-eid="${item.entity_id}" data-plat="${plat}">测试</button>` : ""}
              ${ch.has_credentials ? `<button class="btn btn-xs ent-run-btn" data-eid="${item.entity_id}" data-plat="${plat}">立即同步</button>` : ""}
              <button class="btn btn-xs ent-snap-btn" data-eid="${item.entity_id}" data-plat="${plat}">明细快照</button>
            </div>
          </td>
        </tr>`;
    }).join("");

    tableHtml = `
      <table class="sync-fixed-table" style="min-width:1760px;">
        <colgroup>
          <col style="width:190px;" />
          <col style="width:550px;" />
          <col style="width:230px;" />
          <col style="width:170px;" />
          <col style="width:95px;" />
          <col style="width:115px;" />
          <col style="width:150px;" />
          <col style="width:260px;" />
        </colgroup>
        <thead>
          <tr>
            <th>主体</th><th>Client ID / Key</th><th>绑定手机 / 邮箱</th><th>状态与调度</th>
            <th class="col-right">在架 / 总数</th><th class="col-right">审 / 驳 / 冻下</th><th>最近同步时间</th><th class="col-right">操作</th>
          </tr>
        </thead>
        <tbody>${rowsHtml || '<tr><td colspan="8" class="muted" style="text-align:center;padding:24px;">暂无主体数据</td></tr>'}</tbody>
      </table>`;
  }

  panel.innerHTML = `
    <div class="filter-bar" style="justify-content:space-between;">
      <div class="subtabs" style="margin-bottom:0;">${pillsHtml}</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <input type="text" id="entitySyncSearchInp" value="${esc(syncEntitySearch)}" placeholder="搜主体简称/全称..." style="min-width:190px;" />
        <button class="btn btn-sm" id="addSyncEntityBtn">${icon("plus", 13)}<span>新增主体</span></button>
        <button class="btn btn-sm" id="addSyncApiBtn">${icon("key", 13)}<span>新增开放 API</span></button>
        <button class="btn btn-sm" id="openApiGuideBtn">${icon("bookOpen", 13)}<span>API 接入指南</span></button>
        <button class="btn btn-sm btn-primary" id="runAllChannelsBtn">${icon("sync", 13)}<span>${syncChannelFilter === "all" ? "一键同步全部渠道" : `同步当前渠道 (${(ENTITY_CHANNELS.find((c) => c.key === syncChannelFilter) || {}).label || ""})`}</span></button>
        <button class="btn btn-sm" id="refreshEntitySyncBtn">${icon("rotateCcw", 13)}<span>刷新</span></button>
      </div>
    </div>

    <div class="card card-flush">
      <div class="table-wrap">${tableHtml}</div>
    </div>`;

  panel.querySelector("#addSyncEntityBtn").addEventListener("click", () => openCreateEntityModal(panel));
  panel.querySelector("#addSyncApiBtn").addEventListener("click", () => {
    const defPlat = syncChannelFilter === "all" ? "oppo" : syncChannelFilter;
    openAddApiModal(panel, allItems, defPlat);
  });
  panel.querySelector("#openApiGuideBtn").addEventListener("click", () => {
    openModal("五大开发者平台开放 API 凭证获取速查", API_GUIDE_HTML);
  });

  panel.querySelectorAll(".copy-api-btn").forEach((btn) => {
    btn.addEventListener("click", () => copyToClipboard(btn.dataset.copy || ""));
  });

  panel.querySelectorAll(".subtab-btn[data-ch]").forEach((btn) => {
    btn.addEventListener("click", () => {
      syncChannelFilter = btn.dataset.ch;
      renderOpenApiTab(panel);
    });
  });

  panel.querySelector("#entitySyncSearchInp").addEventListener("input", (e) => {
    syncEntitySearch = e.target.value;
    renderOpenApiTab(panel);
  });

  panel.querySelector("#refreshEntitySyncBtn").addEventListener("click", () => renderOpenApiTab(panel));

  panel.querySelector("#runAllChannelsBtn").addEventListener("click", async () => {
    const btn = panel.querySelector("#runAllChannelsBtn");
    const oldHtml = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "正在执行批量同步...";
    try {
      const qs = syncChannelFilter === "all" ? "" : `?platform=${encodeURIComponent(syncChannelFilter)}`;
      const res = await api(`./api/sync/entities/run-all${qs}`, { method: "POST" });
      toast(`批量同步完成：共 ${res.total_jobs} 项任务，成功 ${res.succeeded}，失败 ${res.failed}`, res.failed ? "err" : "ok");
      renderOpenApiTab(panel);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.innerHTML = oldHtml;
    }
  });

  panel.querySelectorAll(".ent-cfg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const item = itemMap.get(btn.dataset.eid);
      if (item) openChannelConfigModal(panel, item, btn.dataset.plat);
    });
  });

  panel.querySelectorAll(".ent-ov-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const item = itemMap.get(btn.dataset.eid);
      if (item) openSyncChannelOverrideModal(panel, item, btn.dataset.plat);
    });
  });

  panel.querySelectorAll(".ent-snap-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const item = itemMap.get(btn.dataset.eid);
      openChannelSnapshotsDrawer(btn.dataset.eid, btn.dataset.plat, item ? item.short_name : "主体");
    });
  });

  panel.querySelectorAll(".ent-test-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const res = await api(`./api/sync/entities/${btn.dataset.eid}/channels/${btn.dataset.plat}/test`, { method: "POST", body: {} });
        toast(res.ok ? (res.message || "凭证有效") : (res.message || "验证失败"), res.ok ? "ok" : "err");
      } catch (e) { toast(e.message, "err"); }
    });
  });

  panel.querySelectorAll(".ent-run-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      const oldHtml = btn.innerHTML;
      btn.textContent = "...";
      try {
        const res = await api(`./api/sync/entities/${btn.dataset.eid}/channels/${btn.dataset.plat}/run`, { method: "POST" });
        toast(`同步完成：${res.summary || "成功"}`, "ok");
        renderOpenApiTab(panel);
      } catch (e) {
        toast(e.message, "err");
        btn.disabled = false;
        btn.innerHTML = oldHtml;
      }
    });
  });
}

// ================= 推广平台 API（参考开放平台 API 统一布局与交互） =================

function openPromoRenameModal(panel, acc) {
  const m = openModal(`修改推广代理名称 · ${acc.account_name}`, `
    <div class="form-row" style="margin-bottom:10px;">
      <label for="promoRenameNameInp">代理账号自定义名称 *</label>
      <input type="text" id="promoRenameNameInp" value="${esc(acc.account_name || "")}" placeholder="例如：代理商A / 主体A-vivo主力" />
    </div>
    <div class="form-row" style="margin-bottom:14px;">
      <label for="promoRenameNotesInp">备注说明（可选）</label>
      <input type="text" id="promoRenameNotesInp" value="${esc(acc.notes || "")}" placeholder="填写代理主体或负责人备注..." />
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;">
      <button type="button" class="btn" id="promoRenameCancelBtn">取消</button>
      <button type="button" class="btn btn-primary" id="promoRenameSaveBtn">保存名称</button>
    </div>
  `);
  m.querySelector("#promoRenameCancelBtn")?.addEventListener("click", closeModal);
  const doSave = async () => {
    const account_name = m.querySelector("#promoRenameNameInp").value.trim();
    const notes = m.querySelector("#promoRenameNotesInp").value.trim();
    if (!account_name) {
      toast("账号名称不能为空", "err");
      return;
    }
    const btn = m.querySelector("#promoRenameSaveBtn");
    btn.disabled = true;
    btn.textContent = "保存中...";
    try {
      await api(`./api/spend/accounts/${acc.id}`, {
        method: "PATCH",
        body: { account_name, notes },
      });
      closeModal();
      toast(`已更名为「${account_name}」`, "ok");
      notifySpendCacheDirty();
      renderPromoApiTab(panel);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.textContent = "保存名称";
    }
  };
  m.querySelector("#promoRenameSaveBtn")?.addEventListener("click", doSave);
  m.querySelector("#promoRenameNameInp")?.addEventListener("keydown", (e) => { if (e.key === "Enter") doSave(); });
}

function openPromoAccountModal(panel, existingAcc = null, defaultCh = "oppo") {
  const isEdit = Boolean(existingAcc);
  const initCh = isEdit ? existingAcc.channel : (defaultCh && defaultCh !== "all" ? defaultCh : "oppo");
  const chOptsHtml = PROMO_CHANNELS
    .map((c) => `<option value="${esc(c.key)}" ${c.key === initCh ? "selected" : ""}>${esc(c.label)}</option>`)
    .join("");
  const title = isEdit ? `配置推广平台 API · ${existingAcc.account_name}` : "新增推广平台 API 凭证";

  const m = openModal(title, `
    <div class="form-grid">
      <div class="form-row">
        <label for="promoAccChSel">推广平台渠道 *</label>
        <select id="promoAccChSel" ${isEdit ? "disabled" : ""}>${chOptsHtml}</select>
      </div>
      <div class="form-row">
        <label for="promoAccNameInp">代理账号名称 *</label>
        <input type="text" id="promoAccNameInp" value="${esc(existingAcc?.account_name || "")}" placeholder="例如：代理商A / 代理商B" />
      </div>
    </div>

    <div class="secret-box" id="promoAccGuideBox" style="margin-top:0;margin-bottom:12px;">
      <div id="promoAccGuideTxt" style="font-weight:600;color:var(--text);"></div>
      <div id="promoAccVivoHint" class="hidden" style="margin-top:6px;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <span class="muted" style="font-size:11.5px;">vivo 商业开放平台推荐使用 OAuth 2.0 一键授权接入长效 Token。</span>
        <button type="button" class="btn btn-xs btn-primary" id="promoAccGoVivoOauthBtn">打开 vivo OAuth 授权</button>
      </div>
    </div>

    <div class="form-grid">
      <div class="form-row">
        <label for="promoAccOwnerInp" id="promoAccOwnerLabel">代理 ID（ownerId / UUID）*</label>
        <input type="text" id="promoAccOwnerInp" value="${esc(existingAcc?.owner_id || "")}" placeholder="例如：1001062536" />
      </div>
      <div class="form-row">
        <label for="promoAccApiIdInp" id="promoAccApiIdLabel">应用 ID（apiId / clientId）*</label>
        <input type="text" id="promoAccApiIdInp" value="${esc(existingAcc?.api_id || "")}" placeholder="填入平台提供的 apiId 或 clientId" />
      </div>
    </div>
    <div class="form-row">
      <label for="promoAccKeyInp" id="promoAccKeyLabel">API 密钥 / Token ${isEdit && existingAcc?.has_key ? `（已保存 ${esc(existingAcc.api_key_masked)}，留空保持不变）` : "*"}</label>
      <input type="password" id="promoAccKeyInp" value="" placeholder="${isEdit ? "留空保持现有密钥不变" : "填入平台 apiKey 或授权凭证"}" autocomplete="off" />
    </div>
    <div class="form-grid">
      <div class="form-row">
        <label for="promoAccCustInp">预设子户数（可选）</label>
        <input type="number" id="promoAccCustInp" value="${esc(String(existingAcc?.customer_count || 0))}" min="0" />
      </div>
      <div class="form-row">
        <label for="promoAccIntervalInp">自动同步间隔（分钟）</label>
        <input type="number" id="promoAccIntervalInp" value="${esc(String(existingAcc?.poll_interval_minutes || 120))}" min="15" />
      </div>
    </div>
    <div class="form-grid">
      <div class="form-row">
        <label for="promoAccNotesInp">备注说明（可选）</label>
        <input type="text" id="promoAccNotesInp" value="${esc(existingAcc?.notes || "")}" placeholder="例如：代理主体或负责团队说明" />
      </div>
      <div class="form-row" style="justify-content:flex-end;">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;height:34px;">
          <input type="checkbox" id="promoAccEnabledChk" ${!isEdit || existingAcc?.enabled ? "checked" : ""} /> 启用 7×24 自动定时同步
        </label>
      </div>
    </div>

    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-top:14px;">
      <div>
        ${isEdit ? `<button type="button" class="btn btn-danger-ghost" id="promoAccDelBtn">${icon("trash", 13)}<span>删除账号</span></button>` : ""}
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button type="button" class="btn" id="promoAccCancelBtn">取消</button>
        <button type="button" class="btn" id="promoAccSaveOnlyBtn">仅保存配置</button>
        <button type="button" class="btn btn-primary" id="promoAccSaveSyncBtn">${icon("sync", 13)}<span>保存并立即同步</span></button>
      </div>
    </div>
  `);

  const chSel = m.querySelector("#promoAccChSel");
  const guideTxt = m.querySelector("#promoAccGuideTxt");
  const vivoHint = m.querySelector("#promoAccVivoHint");
  const refreshGuide = () => {
    const ch = chSel.value;
    const meta = PROMO_CHANNELS.find((c) => c.key === ch);
    guideTxt.textContent = meta ? meta.guide : "";
    if (vivoHint) vivoHint.classList.toggle("hidden", ch !== "vivo" || isEdit);
    const ownerLbl = m.querySelector("#promoAccOwnerLabel");
    const ownerInp = m.querySelector("#promoAccOwnerInp");
    const apiIdLbl = m.querySelector("#promoAccApiIdLabel");
    const apiIdInp = m.querySelector("#promoAccApiIdInp");
    const keyLbl = m.querySelector("#promoAccKeyLabel");
    if (ch === "rongyao") {
      if (ownerLbl) ownerLbl.textContent = "服务商 / 广告主 ID（ownerId）*";
      if (ownerInp && !isEdit) ownerInp.placeholder = "例如：285199";
      if (apiIdLbl) apiIdLbl.textContent = "Client ID（apiId）*";
      if (apiIdInp && !isEdit) apiIdInp.placeholder = "填入荣耀开发者平台 19 位 Client ID";
      if (keyLbl) keyLbl.textContent = `Client Secret（apiKey）${isEdit && existingAcc?.has_key ? `（已保存 ${existingAcc.api_key_masked}，留空保持不变）` : "*"}`;
    } else {
      if (ownerLbl) ownerLbl.textContent = "代理 ID（ownerId / UUID）*";
      if (ownerInp && !isEdit) ownerInp.placeholder = "例如：1001062536";
      if (apiIdLbl) apiIdLbl.textContent = "应用 ID（apiId / clientId）*";
      if (apiIdInp && !isEdit) apiIdInp.placeholder = "填入平台提供的 apiId 或 clientId";
      if (keyLbl) keyLbl.textContent = `API 密钥 / Token ${isEdit && existingAcc?.has_key ? `（已保存 ${existingAcc.api_key_masked}，留空保持不变）` : "*"}`;
    }
  };
  refreshGuide();
  chSel.addEventListener("change", refreshGuide);

  m.querySelector("#promoAccGoVivoOauthBtn")?.addEventListener("click", () => {
    closeModal();
    openVivoOauthModal(panel);
  });
  m.querySelector("#promoAccCancelBtn")?.addEventListener("click", closeModal);

  m.querySelector("#promoAccDelBtn")?.addEventListener("click", async () => {
    if (!window.confirm(`确认删除推广账号「${existingAcc.account_name}」？删除后将同时清理其关联日消耗明细。`)) return;
    try {
      await api(`./api/spend/accounts/${existingAcc.id}`, { method: "DELETE" });
      closeModal();
      toast(`已删除推广账号「${existingAcc.account_name}」`, "ok");
      notifySpendCacheDirty();
      renderPromoApiTab(panel);
    } catch (e) { toast(e.message, "err"); }
  });

  const doSubmit = async (syncNow) => {
    const btn = syncNow ? m.querySelector("#promoAccSaveSyncBtn") : m.querySelector("#promoAccSaveOnlyBtn");
    const oldText = btn.textContent;
    btn.disabled = true;
    btn.textContent = syncNow ? "保存并同步中..." : "保存中...";
    try {
      const res = await api("./api/spend/accounts", {
        method: "POST",
        body: {
          channel: chSel.value,
          account_name: m.querySelector("#promoAccNameInp").value.trim(),
          owner_id: m.querySelector("#promoAccOwnerInp").value.trim(),
          api_id: m.querySelector("#promoAccApiIdInp").value.trim(),
          api_key: m.querySelector("#promoAccKeyInp").value.trim(),
          customer_count: Number(m.querySelector("#promoAccCustInp").value || 0),
          poll_interval_minutes: Number(m.querySelector("#promoAccIntervalInp").value || 120),
          notes: m.querySelector("#promoAccNotesInp").value.trim(),
          enabled: m.querySelector("#promoAccEnabledChk").checked,
          sync_now: syncNow,
        },
      });
      closeModal();
      const sr = res.sync_result;
      toast(
        sr
          ? `已保存并完成同步（成功 ${sr.succeeded}/${sr.total_accounts}）`
          : "推广平台 API 凭证已加密保存",
        sr && sr.failed ? "err" : "ok"
      );
      notifySpendCacheDirty();
      renderPromoApiTab(panel);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.textContent = oldText;
    }
  };
  m.querySelector("#promoAccSaveOnlyBtn")?.addEventListener("click", () => doSubmit(false));
  m.querySelector("#promoAccSaveSyncBtn")?.addEventListener("click", () => doSubmit(true));
}

function openPromoCsvImportModal(panel, defaultCh = "oppo") {
  const initCh = defaultCh && defaultCh !== "all" ? defaultCh : "oppo";
  const chOptsHtml = PROMO_CHANNELS
    .map((c) => `<option value="${esc(c.key)}" ${c.key === initCh ? "selected" : ""}>${esc(c.label)}</option>`)
    .join("");
  const m = openModal("批量粘贴 CSV 导入推广平台账号", `
    <div class="secret-box" style="margin-top:0;margin-bottom:12px;font-size:12px;">
      标准列格式：<code>账号名,配置状态,ownerId,apiId,apiKey,客户数,备注</code>（支持按 ownerId 幂等更新，密钥全程 Fernet 加密保存）。
    </div>
    <div class="form-grid" style="margin-bottom:8px;">
      <div class="form-row">
        <label for="promoImportChSel">所属渠道 *</label>
        <select id="promoImportChSel">${chOptsHtml}</select>
      </div>
      <div class="form-row" style="justify-content:flex-end;">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;">
          <input type="checkbox" id="promoImportSyncChk" checked /> 导入后立即拉取近 7 天 + 今日实时消耗
        </label>
      </div>
    </div>
    <div class="form-row">
      <textarea id="promoImportCsv" rows="6" placeholder="粘贴 CSV 内容（支持含表头或纯数据行）..."></textarea>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px;">
      <button type="button" class="btn" id="promoImportCancelBtn">取消</button>
      <button type="button" class="btn btn-primary" id="promoImportSubmitBtn">加密导入并保存</button>
    </div>
  `);
  m.querySelector("#promoImportCancelBtn")?.addEventListener("click", closeModal);
  m.querySelector("#promoImportSubmitBtn")?.addEventListener("click", async () => {
    const csv_text = m.querySelector("#promoImportCsv").value.trim();
    if (!csv_text) {
      toast("请先粘贴 CSV 内容", "err");
      return;
    }
    const btn = m.querySelector("#promoImportSubmitBtn");
    btn.disabled = true;
    btn.textContent = "正在导入并拉取...";
    try {
      const res = await api("./api/spend/accounts/bulk-import", {
        method: "POST",
        body: {
          channel: m.querySelector("#promoImportChSel").value,
          csv_text,
          sync_now: m.querySelector("#promoImportSyncChk").checked,
        },
      });
      closeModal();
      const sr = res.sync_result;
      toast(
        sr
          ? `已导入 ${res.imported} 个账号，同步成功 ${sr.succeeded}/${sr.total_accounts}`
          : `已成功导入 ${res.imported} 个账号`,
        sr && sr.failed ? "err" : "ok"
      );
      notifySpendCacheDirty();
      renderPromoApiTab(panel);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.textContent = "加密导入并保存";
    }
  });
}

async function openVivoOauthModal(panel, preloadedCfg = null) {
  let vivoCfg = preloadedCfg || await api("./api/spend/vivo/oauth/config").catch(() => ({
    client_id: "",
    app_name: "拉取数据",
    redirect_uri: "https://example.com/app-status/api/spend/vivo/oauth/callback",
    has_secret: false,
    secret_masked: "",
    authorize_url: "",
  }));

  const m = openModal("vivo 商业开放平台 OAuth 2.0 授权接入", `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;flex-wrap:wrap;">
      <div style="display:flex;align-items:center;gap:8px;">
        <span class="badge st-blue">vivo Marketing API</span>
        <span class="muted" style="font-size:12px;">二级代理商（如 demo_agent_account）授权 1 次即可拉取名下全量广告主与目标出价</span>
      </div>
      <span id="vivoSecretBadge" class="badge ${vivoCfg.has_secret ? "st-green" : "st-amber"}">${vivoCfg.has_secret ? `Secret 已保存 (${esc(vivoCfg.secret_masked)})` : "待填写应用 Secret"}</span>
    </div>
    <div class="form-grid" style="margin-bottom:8px;">
      <div class="form-row">
        <label for="vivoClientIdInp">应用 Client ID（已过审独立应用）</label>
        <input type="text" id="vivoClientIdInp" value="${esc(vivoCfg.client_id || "")}" placeholder="请输入您的 vivo OAuth Client ID" />
      </div>
      <div class="form-row">
        <label for="vivoSecretInp">应用 Client Secret（加密保存）</label>
        <input type="password" id="vivoSecretInp" value="" placeholder="${vivoCfg.has_secret ? `已配置 ${esc(vivoCfg.secret_masked)}（留空保持不变）` : "点击开放平台卡片小眼睛复制 Secret 粘贴于此"}" autocomplete="off" />
      </div>
    </div>
    <div class="form-row" style="margin-bottom:12px;">
      <label for="vivoRedirectInp">回调地址（redirectUri）</label>
      <input type="text" id="vivoRedirectInp" value="${esc(vivoCfg.redirect_uri || "https://example.com/app-status/api/spend/vivo/oauth/callback")}" />
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-bottom:12px;">
      <button type="button" class="btn btn-sm" id="vivoSaveCfgBtn">保存应用配置</button>
      <button type="button" class="btn btn-sm" id="vivoCopyAuthUrlBtn" ${vivoCfg.has_secret ? "" : 'disabled title="请先填写并保存应用 Secret"'}>${icon("copy", 13)}<span>复制授权链接</span></button>
      <button type="button" class="btn btn-sm btn-primary" id="vivoAuthorizeBtn" ${vivoCfg.has_secret ? "" : 'disabled title="请先填写并保存应用 Secret"'}>前往 vivo 商业开放平台一键授权</button>
    </div>
    <details style="font-size:12px;border-top:1px solid var(--border);padding-top:10px;">
      <summary class="muted" style="cursor:pointer;user-select:none;">手动输入回调 code 换票（备用：无自动跳转时复制地址栏 code 填入）</summary>
      <div style="display:flex;gap:8px;margin-top:8px;align-items:center;">
        <input type="text" id="vivoManualCodeInp" placeholder="粘贴跳转 URL 中的 code 参数..." style="flex:1;" />
        <button type="button" class="btn btn-sm" id="vivoManualExchangeBtn">换票并同步</button>
      </div>
    </details>
  `);

  m.querySelector("#vivoSaveCfgBtn")?.addEventListener("click", async () => {
    const client_id = m.querySelector("#vivoClientIdInp").value.trim();
    const client_secret = m.querySelector("#vivoSecretInp").value.trim();
    const redirect_uri = m.querySelector("#vivoRedirectInp").value.trim();
    if (!client_id || !redirect_uri) {
      toast("请填写 Client ID 与回调地址", "err");
      return;
    }
    if (!vivoCfg.has_secret && !client_secret) {
      toast("首次保存请先填写应用 Client Secret", "err");
      return;
    }
    const btn = m.querySelector("#vivoSaveCfgBtn");
    btn.disabled = true;
    btn.textContent = "保存中...";
    try {
      const saved = await api("./api/spend/vivo/oauth/config", {
        method: "POST",
        body: { client_id, client_secret, redirect_uri, app_name: vivoCfg.app_name || "拉取数据" },
      });
      vivoCfg = saved;
      m.querySelector("#vivoSecretInp").value = "";
      m.querySelector("#vivoSecretInp").placeholder = saved.has_secret
        ? `已配置 ${saved.secret_masked}（留空保持不变）`
        : "请输入 Client Secret";
      const badge = m.querySelector("#vivoSecretBadge");
      if (badge && saved.has_secret) {
        badge.className = "badge st-green";
        badge.textContent = `Secret 已保存 (${saved.secret_masked})`;
      }
      ["#vivoAuthorizeBtn", "#vivoCopyAuthUrlBtn"].forEach((sel) => {
        const el = m.querySelector(sel);
        if (el) {
          el.disabled = !saved.has_secret;
          el.removeAttribute("title");
        }
      });
      toast("vivo 应用配置已加密保存，现在可以点击一键授权或复制授权链接", "ok");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "保存应用配置";
    }
  });

  m.querySelector("#vivoCopyAuthUrlBtn")?.addEventListener("click", async () => {
    try {
      const latest = await api("./api/spend/vivo/oauth/config");
      vivoCfg = latest;
      if (!latest.has_secret) {
        toast("请先填写并保存应用 Client Secret", "err");
        return;
      }
      await copyToClipboard(latest.authorize_url, "已复制 vivo OAuth 授权链接，可直接粘贴到任意浏览器登录对应代理账号授权");
    } catch (e) { toast(e.message, "err"); }
  });

  m.querySelector("#vivoAuthorizeBtn")?.addEventListener("click", async () => {
    try {
      const latest = await api("./api/spend/vivo/oauth/config");
      vivoCfg = latest;
      if (!latest.has_secret) {
        toast("请先填写并保存应用 Client Secret", "err");
        return;
      }
      window.open(latest.authorize_url, "_blank", "noopener");
    } catch (e) { toast(e.message, "err"); }
  });

  m.querySelector("#vivoManualExchangeBtn")?.addEventListener("click", async () => {
    const code = m.querySelector("#vivoManualCodeInp").value.trim();
    if (!code) {
      toast("请先粘贴回调 URL 中的 code", "err");
      return;
    }
    const btn = m.querySelector("#vivoManualExchangeBtn");
    btn.disabled = true;
    btn.textContent = "换票同步中...";
    try {
      const res = await api("./api/spend/vivo/oauth/exchange", {
        method: "POST",
        body: { code, sync_now: true },
      });
      closeModal();
      const sr = res.sync_result;
      toast(
        sr ? `已接入 ${res.account_name}，并完成首批数据同步` : `已成功接入 ${res.account_name}`,
        "ok"
      );
      notifySpendCacheDirty();
      renderPromoApiTab(panel);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.textContent = "换票并同步";
    }
  });
}

async function renderPromoApiTab(panel) {
  if (!hasPerm("sync")) {
    panel.innerHTML = `
      <div class="card">
        <div class="card-title">推广平台 API</div>
        <p class="muted" style="margin:0;">推广平台账号凭证与同步配置仅对授权管理员开放。</p>
      </div>`;
    return;
  }

  const [accRes, vivoCfgRes] = await Promise.all([
    api("./api/spend/accounts"),
    api("./api/spend/vivo/oauth/config").catch(() => null),
  ]);
  const allAccounts = accRes.items || [];
  const accById = new Map(allAccounts.map((a) => [String(a.id), a]));

  const countByCh = {};
  PROMO_CHANNELS.forEach((c) => { countByCh[c.key] = 0; });
  allAccounts.forEach((a) => {
    countByCh[a.channel] = (countByCh[a.channel] || 0) + 1;
  });

  const kw = promoSearch.trim().toLowerCase();
  const filteredAccounts = allAccounts.filter((a) => {
    if (promoChannelFilter !== "all" && a.channel !== promoChannelFilter) return false;
    if (!kw) return true;
    return (
      (a.account_name || "").toLowerCase().includes(kw) ||
      (a.owner_id || "").toLowerCase().includes(kw) ||
      (a.api_id || "").toLowerCase().includes(kw) ||
      (a.company_name || "").toLowerCase().includes(kw) ||
      (a.notes || "").toLowerCase().includes(kw)
    );
  });

  const pillsHtml = [
    `<button class="subtab-btn ${promoChannelFilter === "all" ? "active" : ""}" data-promo-ch="all">全部推广渠道 (${allAccounts.length})</button>`,
    ...PROMO_CHANNELS.map((c) => {
      const cnt = countByCh[c.key] || 0;
      return `<button class="subtab-btn ${promoChannelFilter === c.key ? "active" : ""}" data-promo-ch="${esc(c.key)}">${esc(c.label)} (${cnt})</button>`;
    }),
  ].join("");

  const vivoCfg = vivoCfgRes || {};
  const vivoBarHtml = promoChannelFilter === "vivo"
    ? `
      <div class="card" style="padding:12px 16px;margin-bottom:12px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <span class="badge st-blue">vivo OAuth 2.0</span>
          <span style="font-size:13px;">应用 <b>${esc(vivoCfg.app_name || "拉取数据")}</b> <span class="mono muted">(Client ID: ${esc(vivoCfg.client_id || "")})</span></span>
          <span class="badge ${vivoCfg.has_secret ? "st-green" : "st-amber"}">${vivoCfg.has_secret ? `Secret ${esc(vivoCfg.secret_masked)}` : "待配置 Secret"}</span>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" class="btn btn-sm" id="vivoBarConfigBtn">${icon("settings", 13)}<span>应用配置 / 手动换票</span></button>
          <button type="button" class="btn btn-sm" id="vivoBarCopyBtn" ${vivoCfg.has_secret ? "" : "disabled"}>${icon("copy", 13)}<span>复制授权链接</span></button>
          <button type="button" class="btn btn-sm btn-primary" id="vivoBarAuthBtn" ${vivoCfg.has_secret ? "" : "disabled"}>${icon("externalLink", 13)}<span>前往一键授权</span></button>
        </div>
      </div>`
    : "";

  const rowsHtml = filteredAccounts.map((a) => {
    const chMeta = PROMO_CHANNELS.find((c) => c.key === a.channel) || { label: a.channel_label || a.channel, badge: "st-gray" };
    const stCls = a.last_status === "成功" || a.last_status === "已授权" ? "st-green" : a.last_status === "异常" ? "st-red" : "st-gray";
    const idLabel = a.channel === "vivo" ? "UUID:" : a.channel === "rongyao" ? "服务商:" : "ID:";
    const keyLabel = (a.channel === "vivo" || a.channel === "rongyao") ? "CID:" : "Key:";
    const keyValDisplay = a.api_id ? `${a.api_id}${a.api_key_masked ? ` · ${a.api_key_masked}` : ""}` : (a.api_key_masked || "-");
    const subMetaParts = [a.account_level_label, a.company_name, a.notes].filter(Boolean);

    return `
      <tr>
        <td><span class="badge ${chMeta.badge}">${esc(chMeta.label)}</span></td>
        <td title="${esc(a.account_name)}${subMetaParts.length ? ` · ${esc(subMetaParts.join(" · "))}` : ""}">
          <div class="sync-single-line"><b>${esc(a.account_name)}</b></div>
          <div class="sync-single-line muted" style="font-size:11px;">${subMetaParts.length ? esc(subMetaParts.join(" · ")) : "未填写备注"}</div>
        </td>
        <td class="mono" style="font-size:11.5px;">
          <div class="sync-cred-stack">
            <div class="sync-cred-row">
              <span class="muted">${idLabel}</span>
              <span class="sync-cred-val" title="${esc(a.owner_id)}">${a.owner_id ? esc(a.owner_id) : '<span class="muted">-</span>'}</span>
              ${a.owner_id ? `<button class="btn btn-xs copy-api-btn" data-copy="${esc(a.owner_id)}" title="复制账号 ID">复制</button>` : "<span></span>"}
            </div>
            <div class="sync-cred-row">
              <span class="muted">${keyLabel}</span>
              <span class="sync-cred-val" title="${esc(keyValDisplay)}">${esc(keyValDisplay)}</span>
              ${a.api_id ? `<button class="btn btn-xs copy-api-btn" data-copy="${esc(a.api_id)}" title="复制应用 ID">复制</button>` : "<span></span>"}
            </div>
          </div>
        </td>
        <td title="${esc(a.last_error || a.last_status || "")}">
          <div class="sync-single-line" style="display:flex;align-items:center;gap:4px;">
            <span class="badge ${stCls}">${esc(a.last_status || "未同步")}</span>
            ${a.enabled ? `<span class="badge st-green">自动(${a.poll_interval_minutes}m)</span>` : '<span class="badge st-gray">已暂停</span>'}
          </div>
          <div class="sync-single-line muted" style="font-size:10.5px;margin-top:2px;">
            ${a.last_error
              ? `<span style="color:var(--red);">${esc(a.last_error)}</span>`
              : (a.token_expire_at ? `Token 有效期至 ${esc(a.token_expire_at.slice(0, 10))}` : "调度运行正常")}
          </div>
        </td>
        <td class="mono sync-num-cell" style="font-size:12px;">
          <div><b>${a.customer_count || 0}</b> 户</div>
          <div class="muted" style="font-size:11px;">${a.agency_balance_yuan > 0 || a.channel === "vivo" || a.channel === "rongyao" ? fmtYuan(a.agency_balance_yuan) : "-"}</div>
        </td>
        <td title="${esc(a.last_summary || "")}">
          <div class="sync-single-line mono" style="font-size:11px;">${esc(a.last_sync_at || "未同步")}</div>
          <div class="sync-single-line muted" style="font-size:11px;">${esc(a.last_summary || "尚未执行数据拉取")}</div>
        </td>
        <td class="col-right">
          <div class="sync-ops-row">
            ${a.channel === "vivo"
              ? `<button class="btn btn-xs promo-vivo-oauth-btn">OAuth</button>`
              : `<button class="btn btn-xs btn-primary promo-cfg-btn" data-id="${a.id}">配置</button>`}
            <button class="btn btn-xs promo-rename-btn" data-id="${a.id}">改名</button>
            <button class="btn btn-xs promo-sync-btn" data-id="${a.id}">立即同步</button>
            <button class="btn btn-xs btn-danger-ghost promo-del-btn" data-id="${a.id}">删除</button>
          </div>
        </td>
      </tr>`;
  }).join("");

  const curChMeta = PROMO_CHANNELS.find((c) => c.key === promoChannelFilter);

  panel.innerHTML = `
    <div class="filter-bar" style="justify-content:space-between;">
      <div class="subtabs" style="margin-bottom:0;">${pillsHtml}</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <input type="text" id="promoSearchInp" value="${esc(promoSearch)}" placeholder="搜账号名 / ID / 备注..." style="min-width:190px;" />
        <button class="btn btn-sm" id="addPromoApiBtn">${icon("plus", 13)}<span>新增推广 API</span></button>
        <button class="btn btn-sm" id="importPromoCsvBtn">${icon("download", 13)}<span>CSV 批量导入</span></button>
        <button class="btn btn-sm" id="openVivoOauthBtn">${icon("key", 13)}<span>vivo OAuth 授权</span></button>
        <button class="btn btn-sm" id="openPromoGuideBtn">${icon("bookOpen", 13)}<span>推广 API 指南</span></button>
        <button class="btn btn-sm btn-primary" id="runPromoAllBtn">${icon("sync", 13)}<span>${promoChannelFilter === "all" ? "一键同步全部渠道" : `同步当前渠道 (${curChMeta ? curChMeta.label : ""})`}</span></button>
        <button class="btn btn-sm" id="refreshPromoBtn">${icon("rotateCcw", 13)}<span>刷新</span></button>
      </div>
    </div>

    ${vivoBarHtml}

    <div class="card card-flush">
      <div class="table-wrap">
        <table class="sync-fixed-table" style="min-width:1420px;">
          <colgroup>
            <col style="width:86px;" />
            <col style="width:210px;" />
            <col style="width:310px;" />
            <col style="width:185px;" />
            <col style="width:120px;" />
            <col style="width:265px;" />
            <col style="width:244px;" />
          </colgroup>
          <thead>
            <tr>
              <th>渠道</th>
              <th>代理账号 / 备注</th>
              <th>ownerId / API 凭证</th>
              <th>状态与调度</th>
              <th class="col-right">子户 / 余额</th>
              <th>最近同步时间与摘要</th>
              <th class="col-right">操作</th>
            </tr>
          </thead>
          <tbody>${rowsHtml || '<tr><td colspan="7" class="muted" style="text-align:center;padding:28px;">该渠道暂无推广 API 账号，可点击上方「新增推广 API」「CSV 批量导入」或「vivo OAuth 授权」接入</td></tr>'}</tbody>
        </table>
      </div>
    </div>`;

  panel.querySelectorAll(".subtab-btn[data-promo-ch]").forEach((btn) => {
    btn.addEventListener("click", () => {
      promoChannelFilter = btn.dataset.promoCh;
      renderPromoApiTab(panel);
    });
  });

  panel.querySelector("#promoSearchInp")?.addEventListener("input", (e) => {
    promoSearch = e.target.value;
    renderPromoApiTab(panel);
  });

  panel.querySelector("#addPromoApiBtn")?.addEventListener("click", () => {
    openPromoAccountModal(panel, null, promoChannelFilter);
  });
  panel.querySelector("#importPromoCsvBtn")?.addEventListener("click", () => {
    openPromoCsvImportModal(panel, promoChannelFilter);
  });
  panel.querySelector("#openVivoOauthBtn")?.addEventListener("click", () => openVivoOauthModal(panel, vivoCfgRes));
  panel.querySelector("#openPromoGuideBtn")?.addEventListener("click", () => {
    openModal("多渠道推广平台 API 凭证与 OAuth 接入速查", PROMO_API_GUIDE_HTML);
  });
  panel.querySelector("#refreshPromoBtn")?.addEventListener("click", () => renderPromoApiTab(panel));

  panel.querySelector("#runPromoAllBtn")?.addEventListener("click", async () => {
    const btn = panel.querySelector("#runPromoAllBtn");
    const oldHtml = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "正在同步推广数据...";
    try {
      const body = promoChannelFilter === "all"
        ? { days: 7, include_today: true }
        : { channel: promoChannelFilter, days: 7, include_today: true };
      const res = await api("./api/spend/sync", { method: "POST", body });
      toast(`推广数据同步完成：成功 ${res.succeeded}/${res.total_accounts}`, res.failed ? "err" : "ok");
      notifySpendCacheDirty();
      renderPromoApiTab(panel);
    } catch (e) {
      toast(e.message, "err");
      btn.disabled = false;
      btn.innerHTML = oldHtml;
    }
  });

  panel.querySelector("#vivoBarConfigBtn")?.addEventListener("click", () => openVivoOauthModal(panel, vivoCfgRes));
  panel.querySelector("#vivoBarCopyBtn")?.addEventListener("click", async () => {
    const latest = await api("./api/spend/vivo/oauth/config").catch(() => vivoCfg);
    if (!latest.has_secret) {
      toast("请先配置并保存应用 Secret", "err");
      return;
    }
    await copyToClipboard(latest.authorize_url, "已复制 vivo OAuth 授权链接");
  });
  panel.querySelector("#vivoBarAuthBtn")?.addEventListener("click", async () => {
    const latest = await api("./api/spend/vivo/oauth/config").catch(() => vivoCfg);
    if (!latest.has_secret) {
      toast("请先配置并保存应用 Secret", "err");
      return;
    }
    window.open(latest.authorize_url, "_blank", "noopener");
  });

  panel.querySelectorAll(".copy-api-btn").forEach((btn) => {
    btn.addEventListener("click", () => copyToClipboard(btn.dataset.copy || ""));
  });
  panel.querySelectorAll(".promo-vivo-oauth-btn").forEach((btn) => {
    btn.addEventListener("click", () => openVivoOauthModal(panel, vivoCfgRes));
  });
  panel.querySelectorAll(".promo-cfg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const acc = accById.get(btn.dataset.id);
      if (acc) openPromoAccountModal(panel, acc, acc.channel);
    });
  });
  panel.querySelectorAll(".promo-rename-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const acc = accById.get(btn.dataset.id);
      if (acc) openPromoRenameModal(panel, acc);
    });
  });
  panel.querySelectorAll(".promo-sync-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      const oldText = btn.textContent;
      btn.textContent = "同步中...";
      try {
        const res = await api("./api/spend/sync", {
          method: "POST",
          body: { account_id: Number(btn.dataset.id), days: 7, include_today: true },
        });
        toast(`同步完成：成功 ${res.succeeded}/${res.total_accounts}`, res.failed ? "err" : "ok");
        notifySpendCacheDirty();
        renderPromoApiTab(panel);
      } catch (e) {
        toast(e.message, "err");
        btn.disabled = false;
        btn.textContent = oldText;
      }
    });
  });
  panel.querySelectorAll(".promo-del-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const acc = accById.get(btn.dataset.id);
      if (!acc) return;
      if (!window.confirm(`确认删除推广账号「${acc.account_name}」？删除后关联消耗记录将被移除。`)) return;
      try {
        await api(`./api/spend/accounts/${acc.id}`, { method: "DELETE" });
        toast(`已删除推广账号「${acc.account_name}」`, "ok");
        notifySpendCacheDirty();
        renderPromoApiTab(panel);
      } catch (e) { toast(e.message, "err"); }
    });
  });
}

async function renderAuditsTab(panel) {
  const data = await api("./api/audit-logs?page_size=80");
  const rows = data.items
    .map(
      (a) => `
      <tr>
        <td class="mono" style="font-size:11px;white-space:nowrap;">${esc(a.created_at)}</td>
        <td><span class="badge st-blue">${esc(a.actor)}</span></td>
        <td><span class="badge st-gray">${esc(a.target_type)}</span></td>
        <td><b>${esc(a.target_label)}</b></td>
        <td>${esc(a.summary)}</td>
      </tr>`
    )
    .join("");
  panel.innerHTML = `
    <div class="card card-flush">
      <div class="card-title" style="padding:14px 18px;margin:0;border-bottom:1px solid var(--border);">
        <span>实时操作与自动同步审计日志</span>
        <span class="badge st-gray">共 ${data.total} 条</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>时间</th><th>操作人 / 引擎</th><th>类型</th><th>对象</th><th>变更详情</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="5" class="muted" style="text-align:center;padding:24px;">暂无日志</td></tr>'}</tbody>
        </table>
      </div>
    </div>`;
}

export async function renderSyncCenter(container, params = {}) {
  if (!hasPerm("sync")) {
    container.innerHTML = `
      <div class="no-access-card">
        <div class="no-access-icon">${icon("sync", 22)}</div>
        <h3 style="margin:0 0 8px;">API 同步中心需要授权</h3>
        <p class="muted" style="margin:0 0 18px;">开放平台 API 与推广平台 API 凭证管理、手动巡检及审计日志属于管理权限，请先登录已授权账号。</p>
        <button class="btn btn-primary" id="syncGoLoginBtn">${icon("logIn", 14)}<span>登录授权账号</span></button>
      </div>
    `;
    container.querySelector("#syncGoLoginBtn")?.addEventListener("click", () => {
      if (typeof state.showLoginScreen === "function") state.showLoginScreen();
    });
    return;
  }

  if (params.subtab) {
    const mapped = params.subtab === "oppo" ? "open" : params.subtab;
    if (["open", "promo", "audits"].includes(mapped)) activeSubtab = mapped;
  }
  if (!["open", "promo", "audits"].includes(activeSubtab)) activeSubtab = "open";

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2 class="section-title">API 同步中心</h2>
        <div class="section-sub">统一管理应用商店「开放平台 API」与多渠道「推广平台 API」凭证、OAuth 授权、7×24 自动巡检与操作审计日志</div>
      </div>
      <div class="subtabs" style="margin-bottom:0;">
        <button class="subtab-btn ${activeSubtab === "open" ? "active" : ""}" data-sub="open">${icon("sync", 14)}<span>开放平台 API</span></button>
        <button class="subtab-btn ${activeSubtab === "promo" ? "active" : ""}" data-sub="promo">${icon("barChart", 14)}<span>推广平台 API</span></button>
        <button class="subtab-btn ${activeSubtab === "audits" ? "active" : ""}" data-sub="audits">${icon("activity", 14)}<span>操作审计日志</span></button>
      </div>
    </div>
    <div id="syncSubPanel"><div class="loading-box"><span class="spinner" aria-hidden="true"></span><span>加载中...</span></div></div>
  `;

  const panel = container.querySelector("#syncSubPanel");
  const loadSub = async () => {
    if (activeSubtab === "open") await renderOpenApiTab(panel);
    else if (activeSubtab === "promo") await renderPromoApiTab(panel);
    else await renderAuditsTab(panel);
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
