# -*- coding: utf-8 -*-
"""渠道名称、上架状态、账号状态、公司主体别名与日期标准化工具。"""

import re
from datetime import date, datetime, timedelta
from typing import Dict, Optional, Tuple

KNOWN_CHANNELS = {
    "xiaomi": "xiaomi",
    "小米": "xiaomi",
    "mi": "xiaomi",
    "oppo": "oppo",
    "heytap": "oppo",
    "欢太": "oppo",
    "vivo": "vivo",
    "rongyao": "rongyao",
    "honor": "rongyao",
    "荣耀": "rongyao",
    "huawei": "huawei",
    "华为": "huawei",
    "agc": "huawei",
    "xxl_baidu": "xxl_baidu",
    "baidu": "xxl_baidu",
    "百度": "xxl_baidu",
    "xxl_huawei": "xxl_huawei",
    "华为信息流": "xxl_huawei",
    "xxl_oppo": "xxl_oppo",
    "xxl_oppo1": "xxl_oppo1",
    "xxl_vivo1": "xxl_vivo1",
    "xxl-vivo1": "xxl_vivo1",
    "xxl_vivo2": "xxl_vivo2",
    "xxl-vivo2": "xxl_vivo2",
    "xxl_vivo3": "xxl_vivo3",
    "xxl_vivo4": "xxl_vivo4",
    "yingyongbao": "yingyongbao",
    "yongyingbao": "yingyongbao",
    "yinghyongbao": "yingyongbao",
    "应用宝": "yingyongbao",
    "chuanyin": "chuanyin",
    "传音": "chuanyin",
    "harmony": "harmony",
    "hongmeng": "harmony",
    "harmonyos": "harmony",
    "hm": "harmony",
    "鸿蒙": "harmony",
    "xxl_jl": "xxl_jl",
    "xl_jl": "xxl_jl",
}

def _load_known_company_shorts() -> dict:
    """从可选环境变量 JSON 文件加载全称->简称映射，内置仅保留示例项。"""
    defaults = {
        "示例甲科技有限公司": "示例甲",
        "示例乙信息技术有限公司": "示例乙",
    }
    alias_file = __import__("os").environ.get("APP_COMPANY_SHORTS_FILE", "").strip()
    if alias_file and __import__("pathlib").Path(alias_file).is_file():
        try:
            loaded = __import__("json").loads(__import__("pathlib").Path(alias_file).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                defaults.update({str(k): str(v) for k, v in loaded.items()})
        except Exception:
            pass
    return defaults


KNOWN_COMPANY_SHORTS = _load_known_company_shorts()


def normalize_channel(raw: Optional[str]) -> Tuple[str, str]:
    """标准化平台/渠道名，返回 `(standard_channel, extra_note)`。"""
    if not raw:
        return "", ""
    s = str(raw).strip()
    if not s:
        return "", ""
    note = ""
    # 剥离括号注释，如 huawei（邮箱验证主体A）
    m = re.match(r"^([^（(]+?)[（(]([^）)]+)[）)]$", s)
    base = s
    if m:
        base = m.group(1).strip()
        note = m.group(2).strip()
    low = base.lower().replace(" ", "")
    if low in KNOWN_CHANNELS:
        return KNOWN_CHANNELS[low], note
    if s.lower() in KNOWN_CHANNELS:
        return KNOWN_CHANNELS[s.lower()], note
    for k, v in KNOWN_CHANNELS.items():
        if low.startswith(k):
            return v, note
    return low, note


def normalize_listing_status_group(raw: Optional[str]) -> str:
    """将几十种细粒度上架状态归并为标准状态大类。"""
    s = (raw or "").strip()
    if not s:
        return "未提交/待定"
    low = s.lower()
    # 新状态规则优先：权限审核可忽略 / 待验证 / 已解冻
    if "权限审核可忽略" in s or "可忽略" in s:
        return "权限审核可忽略"
    if "待验证" in s:
        return "待验证"
    if "已解冻" in s:
        return "已解冻"
    if any(k in s for k in ("冻结", "拉黑", "L3", "L4", "永久下架", "封禁")):
        return "冻结拉黑"
    if s.startswith("已上架") or s in ("上架", "在架", "已发布", "发布成功"):
        return "已上架"
    if any(k in s for k in ("审核中", "待审核", "机审", "复审", "审核")):
        if "不通过" in s or "驳回" in s or "未通过" in s or "拒绝" in s:
            return "驳回"
        return "审核中"
    if "整改" in s:
        return "需整改"
    if any(k in s for k in ("驳回", "重名", "被占用", "不通过", "未通过", "拒绝")):
        return "驳回"
    if any(k in s for k in ("下架", "停架", "退市")):
        return "已下架"
    if any(k in s for k in ("先不提", "暂不上", "暂不", "待提", "未提", "待定", "不提", "未上架", "未发布", "草稿", "待上架")):
        return "未提交/待定"
    # 部分历史单元格里误填了版本号如 1.0.1
    if re.fullmatch(r"\d+\.\d+(?:\.\d+)?", low):
        return "其他"
    return "其他"


def normalize_account_status(raw_status: Optional[str], complaint_reason: Optional[str] = "") -> str:
    """结合状态列与被投诉原因推导账号健康状态。"""
    raw = (raw_status or "").strip()
    reason = (complaint_reason or "").strip()
    if any(w in reason for w in ("账号被冻结", "账号冻结", "已被冻结", "被冻结", "永久封禁", "账号封禁")):
        return "已冻结"
    if any(w in raw for w in ("冻结", "封禁", "拉黑", "封号")):
        return "已冻结"
    if raw in ("通过", "正常", "已认证"):
        return "正常"
    if any(w in raw for w in ("非正常", "不通过", "异常", "失败", "驳回")):
        return "异常"
    if raw:
        return "待完善"
    return "待核实"


def extract_company_short_name(full_name: str) -> str:
    """从企业全称提取默认简称。"""
    name = (full_name or "").strip()
    if name in KNOWN_COMPANY_SHORTS:
        return KNOWN_COMPANY_SHORTS[name]
    s = re.sub(r"^(杭州|广西|北京|上海|深圳|广州|浙江|广东|南京|成都|武汉|西安)", "", name)
    for suffix in (
        "空间科技有限公司",
        "信息技术有限公司",
        "网络科技有限公司",
        "数字科技有限公司",
        "科技有限公司",
        "信息科技有限公司",
        "有限公司",
    ):
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
            break
    return s or name


def extract_company_parts(raw_company: Optional[str]) -> Tuple[str, str]:
    """解析如 `启铂（斐桐）` 的主主体与括号内关联主体。"""
    s = (raw_company or "").strip()
    if not s:
        return "", ""
    m = re.match(r"^([^（(]+?)[（(]([^）)]+)[）)]$", s)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return s, ""


def parse_excel_date(val) -> str:
    """将 Excel 序列号或常见日期字符串统一转换为 YYYY-MM-DD。"""
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    if not s:
        return ""
    # Excel 1900 序列号（约 1995-2075 年）
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        num = float(s)
        if 35000 <= num <= 65000:
            base = datetime(1899, 12, 30)
            return (base + timedelta(days=int(num))).strftime("%Y-%m-%d")
    m = re.search(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s[:32]


def extract_freeze_until(text: Optional[str], base_date_str: Optional[str] = None) -> str:
    """从原因或通知正文中智能提取冻结截止日期 YYYY-MM-DD。"""
    if not text:
        return ""
    s = str(text)
    m = re.search(r"冻结至[“\"'\s]*(20\d{2}[-/年.]\d{1,2}[-/月.]\d{1,2})", s)
    if m:
        return parse_excel_date(m.group(1))
    m2 = re.search(r"(?:下架|冻结)\s*(\d{1,3})\s*天", s)
    if m2:
        days = int(m2.group(1))
        base = datetime.now()
        if base_date_str:
            parsed = parse_excel_date(base_date_str)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", parsed):
                base = datetime.strptime(parsed, "%Y-%m-%d")
        return (base + timedelta(days=days)).strftime("%Y-%m-%d")
    return ""


def is_offline_or_frozen_status(listing_status: Optional[str], status_group: Optional[str] = "") -> bool:
    """判断状态是否属于下架、冻结或整改等已失去/中断正常上架的明确状态。"""
    st = (listing_status or "").strip()
    grp = (status_group or "").strip() or normalize_listing_status_group(st)
    if grp in ("已下架", "冻结拉黑", "需整改"):
        return True
    if any(k in st for k in ("下架", "冻结", "拉黑", "封禁", "停架", "退市")):
        return True
    return False


def merge_online_priority_state(
    incoming_status: Optional[str],
    incoming_online_ver: Optional[str] = "",
    incoming_update_ver: Optional[str] = "",
    existing_status: Optional[str] = "",
    existing_group: Optional[str] = "",
    existing_online_ver: Optional[str] = "",
    existing_update_ver: Optional[str] = "",
    force_online_hint: bool = False,
) -> Dict[str, str]:
    """全渠道“在架优先”状态合并规则：已有在架版本且非下架/冻结时，优先保留在架并记录审核/驳回的新版。"""
    inc_st = (incoming_status or "").strip()
    inc_group = normalize_listing_status_group(inc_st) if inc_st else ""
    inc_on = (incoming_online_ver or "").strip()
    inc_up = (incoming_update_ver or "").strip()
    ex_st = (existing_status or "").strip()
    ex_group = (existing_group or "").strip() or (normalize_listing_status_group(ex_st) if ex_st else "")
    ex_on = (existing_online_ver or "").strip()
    ex_up = (existing_update_ver or "").strip()

    # 1. 明确下架/冻结/整改状态优先放行；下架与冻结同步清空在架版本
    if inc_st and is_offline_or_frozen_status(inc_st, inc_group):
        if inc_group in ("已下架", "冻结拉黑") or any(k in inc_st for k in ("下架", "冻结", "拉黑", "封禁", "停架", "退市")):
            return {
                "listing_status": inc_st,
                "status_group": inc_group,
                "online_version_name": "",
                "update_version_name": inc_up or ex_up,
            }
        return {
            "listing_status": inc_st,
            "status_group": inc_group,
            "online_version_name": inc_on or ex_on,
            "update_version_name": inc_up or ex_up,
        }

    # 2. 新状态本身即为已上架（含已上架（更新审核中）/ 已上架（更新驳回））
    if inc_group == "已上架":
        is_pure_online = "审核" not in inc_st and "驳回" not in inc_st and "不通过" not in inc_st
        if is_pure_online:
            online_ver = inc_on or inc_up or ex_on
            update_ver = inc_up or online_ver
        else:
            online_ver = inc_on or ex_on or (ex_up if ex_group == "已上架" else "")
            update_ver = inc_up or ex_up
        return {
            "listing_status": inc_st,
            "status_group": "已上架",
            "online_version_name": online_ver,
            "update_version_name": update_ver,
        }

    # 3. 已有在架版本 + 新态为审核中/驳回/草稿等非下架态 -> 在架优先，叠加更新审核/驳回状态
    ex_is_off = is_offline_or_frozen_status(ex_st, ex_group)
    has_existing_online = bool(inc_on) or bool(force_online_hint) or (
        not ex_is_off and (ex_group == "已上架" or bool(ex_on))
    )
    if has_existing_online and inc_group in ("审核中", "驳回", "未提交/待定"):
        online_ver = (
            inc_on
            or ex_on
            or (ex_up if ex_group == "已上架" else "")
            or (inc_up if force_online_hint else "")
        )
        if inc_group == "审核中":
            merged_st = "已上架（更新审核中）"
            update_ver = inc_up or ex_up
        elif inc_group == "驳回":
            merged_st = "已上架（更新驳回）"
            update_ver = inc_up or ex_up
        else:
            merged_st = "已上架"
            update_ver = inc_up or online_ver
        return {
            "listing_status": merged_st,
            "status_group": "已上架",
            "online_version_name": online_ver,
            "update_version_name": update_ver,
        }

    # 4. 从未上架的新包或其他状态：正常落地且不填在架版本
    return {
        "listing_status": inc_st,
        "status_group": inc_group,
        "online_version_name": "",
        "update_version_name": inc_up or ex_up,
    }
