#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🎁 ZCode 领套餐（国内版 / 国际版通用）· GitHub Actions 单文件脚本
------------------------------------------------------------
ZCode 没有传统意义的「签到」，对应的是限时套餐领取：
  1. GET  {zcode}/api/v1/zcode-plan/billing/preview?app_version=&platform=   计费侧套餐
  2. GET  {zcode}/api/v1/marketing/touch?seq=0                               运营活动位里的套餐
  3. 两个来源合并，按 priority 选可领套餐（同优先取最先出现的）
  4. POST {zcode}/api/v1/zcode-plan/billing/claim   body {"plan_id": "..."}
领取前会补报两条客户端激活事件（app_launch / app_daily_active）：运营系统据此发放领取资格。

⚠️ 验证码：领取接口通常要求 X-Aliyun-Captcha-Verify-Param（阿里云无痕验证），脚本无法自动求解。
   上游回 3007 时，需要在浏览器里抓一次 claim 请求，把这个头的值填到账号行第 4 段
   （或环境变量 ZCODE_CAPTCHA_PARAM），通常是当天一次性。

🔑 环境变量
  ZCODE_TOKENS        【必填】多账号用换行或 & 分隔，每条：
      [备注|]jwt[|device_mid[|captcha_param]]
      jwt 由 zcode_login.py 获取。国内版（bigmodel）和国际版（z.ai）账号都放这里，服务端按 jwt 区分。
  ZCODE_FORCE_PUSH    【可选】=1 时即使全部「已领 / 无套餐」也推送（手动自测用）
  ZCODE_PLAN_ID       【可选】强制领取指定 plan_id
  ZCODE_APP_VERSION   【可选】客户端版本，默认 3.18.0
  ZCODE_CAPTCHA_PARAM 【可选】全局验证码参数（账号行没填时使用）
  ZCODE_ACTIVATION    【可选】=0 关闭激活事件上报

  推送通道（均可选）：FEISHU_WEBHOOK / PUSHPLUS_TOKEN / BARK_URL /
                     WECOM_WEBHOOK / DINGTALK_WEBHOOK / DINGTALK_SECRET

⌨️ 命令
  python zcode_daily.py               预览并领取
  python zcode_daily.py --preview     只预览不领取
  python zcode_daily.py --only 2      只跑第 2 个账号
  python zcode_daily.py --no-notify   不推送

📄 依赖：requests
"""
import base64
import datetime
import hashlib
import hmac
import json
import os
import platform as host_platform
import subprocess
import sys
import time
import uuid

import requests

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

ORIGIN = "https://zcode.z.ai"
PREVIEW_PATH = "/api/v1/zcode-plan/billing/preview"
EVENT_REPORT_PATH = "/api/v1/event/report"
CLAIM_PATH = "/api/v1/zcode-plan/billing/claim"
BALANCE_PATH = "/api/v1/zcode-plan/billing/balance"
MARKETING_QUERY_PATH = "/api/v1/marketing/touch"
MARKETING_ACTION_PATH = "/api/v1/marketing/touch/action"
DEFAULT_APP_VERSION = "3.18.0"
MARKETING_MIN_APP_VERSION = "3.17.1"
MARKETING_MAX_DEPTH = 12
MARKETING_MAX_NODES = 4096
MARKETING_MAX_DELIVERIES = 32
MARKETING_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
CN_TZ = datetime.timezone(datetime.timedelta(hours=8))

ONLY = None
PREVIEW_ONLY = False
NO_NOTIFY = False

FAILURE_LABELS = {
    1001: "没有这个套餐",
    1002: "活动还没开始或已经结束",
    1003: "该账号已经领过这一期",
    1004: "当前账号或客户端版本不在活动范围内",
    1005: "今天领取次数已经用完",
    3001: "请求参数不对（重点检查 device_mid）",
    3007: "验证码没通过（需要补充抓到的验证码参数）",
    401: "登录状态失效，重新运行 zcode_login.py 登录并更新 ZCODE_TOKENS",
}


def log(msg):
    print("%s %s" % (datetime.datetime.now(CN_TZ).strftime("[%H:%M:%S]"), msg), flush=True)


def mask(text, keep=6):
    text = str(text or "")
    if len(text) <= keep + 4:
        return text
    return text[:keep] + "****" + text[-4:]


def split_accounts(raw):
    out = []
    for chunk in (raw or "").replace("&", "\n").splitlines():
        chunk = chunk.strip().strip('"\'')
        if chunk and not chunk.startswith("#"):
            out.append(chunk)
    return out


def looks_like_jwt(value):
    value = (value or "").strip()
    return value.startswith("eyJ") or value.count(".") >= 2


def first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def _env(name):
    return os.environ.get(name, "").strip()


def request(method, url, headers=None, body=None, timeout=15, retries=3):
    last = None
    for attempt in range(retries):
        try:
            session = requests.Session()
            session.trust_env = False
            return session.request(method, url, headers=headers or {},
                                   json=body if body is not None else None,
                                   timeout=timeout)
        except Exception as error:
            last = error
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("请求失败: %s" % last)


def json_of(response):
    try:
        return response.json()
    except Exception:
        return {}


def app_version():
    return _env("ZCODE_APP_VERSION") or DEFAULT_APP_VERSION


def client_platform():
    system = host_platform.system().lower()
    machine = host_platform.machine().lower()
    if system == "windows":
        return "win32-x64"
    if system == "darwin":
        return "darwin-arm64" if "arm" in machine else "darwin-x64"
    return "linux-arm64" if ("arm" in machine or "aarch64" in machine) else "linux-x64"


# ---------- 设备标识 ----------

def stable_device_mid(jwt, provided, user_id):
    """device_mid 用于风控关联同一设备：账号行给了就用，否则按用户标识派生一个固定值。"""
    provided = (provided or "").strip()
    if provided:
        return provided
    subject = "user:" + user_id if user_id else "jwt:" + hashlib.sha256(jwt.encode("utf-8")).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "zcode-checkin/device-mid/" + subject))


def jwt_user_id(jwt):
    """从 JWT 载荷里取用户标识（激活事件上报用）；取不到返回空串。"""
    try:
        payload = jwt.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return ""
    for key in ("user_id", "userId", "uid", "sub", "id"):
        value = claims.get(key) if isinstance(claims, dict) else None
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    data = claims.get("data") if isinstance(claims, dict) else None
    if isinstance(data, dict):
        for key in ("id", "user_id", "uid"):
            value = data.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
    return ""


# ---------- 激活事件上报 ----------
# 领取资格的前置动作：官方客户端启动 / 日活时会向事件接口报两条
# （app_launch、app_daily_active），运营系统据此发放资格，套餐探测才列得出来。
# 纯脚本走不到那条链，所以领取前主动补报一次（失败只记一行日志，不阻断领取）。


def local_timezone():
    if host_platform.system().lower() != "windows":
        return "unknown"
    try:
        out = subprocess.run(["tzutil", "/g"], capture_output=True, text=True, timeout=5)
        return {
            "China Standard Time": "Asia/Shanghai",
            "China Daylight Time": "Asia/Shanghai",
            "Singapore Standard Time": "Asia/Singapore",
            "Tokyo Standard Time": "Asia/Tokyo",
            "UTC": "UTC",
        }.get((out.stdout or "").strip(), "unknown")
    except Exception:
        return "unknown"


def local_os_version():
    if host_platform.system().lower() != "windows":
        return ""
    try:
        out = subprocess.run(
            ["reg", "query", r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion",
             "/v", "CurrentBuildNumber"],
            capture_output=True, text=True, timeout=5)
        for line in (out.stdout or "").splitlines():
            if "CurrentBuildNumber" in line:
                parts = line.split()
                if parts:
                    return "10.0." + parts[-1]
    except Exception:
        pass
    return ""


def os_category():
    system = host_platform.system().lower()
    if system == "windows":
        return "windows"
    if system == "darwin":
        return "macos"
    return "linux"


def activation_event_body(event, user_id, device_mid):
    return {
        "event_id": str(uuid.uuid4()),
        "client_timezone": local_timezone(),
        "client_language": "zh-CN",
        "element_name": event,
        "event_region": "app",
        "event_type": "view",
        "event_text": "",
        "event_extra_detail": {},
        "user_id": user_id,
        "screen_resolution": "2560x1440",
        "app_version": app_version(),
        "device_os_category": os_category(),
        "device_os_version": local_os_version(),
        "device_mid": device_mid,
        "source_page": "",
        "source_element": "{}",
    }


def report_activation(user_id, device_mid):
    """补报 app_launch / app_daily_active；返回 (是否成功, 说明)。"""
    if _env("ZCODE_ACTIVATION") == "0":
        return False, "已关闭激活事件上报"
    if not user_id:
        return False, "缺少用户标识，跳过激活事件上报"
    errors = []
    for event in ("app_launch", "app_daily_active"):
        try:
            response = request("POST", ORIGIN + EVENT_REPORT_PATH, headers={},
                               body=activation_event_body(event, user_id, device_mid), timeout=10)
            payload = json_of(response)
            if response.status_code != 200 or payload.get("code") != 0:
                errors.append("%s: HTTP %s code=%s" % (event, response.status_code, payload.get("code")))
        except Exception as error:
            errors.append("%s: %s" % (event, error))
    if errors:
        return False, "；".join(errors)
    return True, "ok"


# ---------- 上游协议 ----------

def preview(jwt, device_mid):
    url = "%s%s?app_version=%s&platform=%s" % (ORIGIN, PREVIEW_PATH, app_version(), client_platform())
    headers = {"X-Device-Mid": device_mid} if device_mid else {}
    if jwt:
        headers["Authorization"] = "Bearer %s" % jwt
    return request("GET", url, headers=headers)


def claim(jwt, plan_id, device_mid, captcha):
    headers = {
        "Authorization": "Bearer %s" % jwt,
        "Content-Type": "application/json",
        "X-ZCode-App-Version": app_version(),
        "X-Platform": client_platform(),
    }
    if captcha:
        headers["X-Aliyun-Captcha-Verify-Param"] = captcha
    if device_mid:
        headers["X-Device-Mid"] = device_mid
    return request("POST", ORIGIN + CLAIM_PATH, headers=headers, body={"plan_id": plan_id})


def plan_balance(jwt, device_mid):
    """当前已领套餐的剩余额度：各额度桶的 remaining_units 之和。
    读不出来返回 None；接口正常但没有额度桶时返回 (0, 单位)。"""
    try:
        response = request("GET", ORIGIN + BALANCE_PATH, headers=_marketing_headers(jwt, device_mid), timeout=15)
        payload = json_of(response)
    except Exception:
        return None
    if response.status_code != 200 or _payload_code(payload) not in (0, None):
        return None
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
    buckets = data.get("balances") or []
    if not isinstance(buckets, list):
        return None
    unit, total = "", 0
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        if not unit:
            unit = str(bucket.get("unit_type") or "")
        try:
            total += int(bucket.get("remaining_units") or 0)
        except (TypeError, ValueError):
            pass
    return total, unit


def balance_note(jwt, device_mid):
    """当前余额的说明文字：'当前余额 N 单位' 或 '余额读取失败'。
    返回 (剩余量或 None, 说明文字)。"""
    result = plan_balance(jwt, device_mid)
    if result is None:
        return None, "余额读取失败"
    total, unit = result
    text = "当前余额 %d" % total
    if unit:
        text += " %s" % unit
    return total, text


def _int_value(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _version_tuple(value):
    text = str(value or "").strip().lower().lstrip("v").split("-", 1)[0]
    if not text:
        return None
    numbers = []
    for part in text.split(".")[:3]:
        try:
            numbers.append(int(part))
        except (TypeError, ValueError):
            return None
    while len(numbers) < 3:
        numbers.append(0)
    return tuple(numbers)


def _version_at_least(value, minimum):
    current = _version_tuple(value)
    required = _version_tuple(minimum)
    if current is None or required is None:
        return False
    return current >= required


def _epoch_seconds(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


def _safe_identifier(value, limit=256):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or len(value) > limit or any(ord(char) < 32 for char in value):
        return ""
    return value


def _parse_entitlements(raw):
    entitlements = []
    if not isinstance(raw, list):
        return entitlements
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        show_name = first_text(entry.get("show_name"), entry.get("showName"), entry.get("name"))
        if not show_name:
            continue
        entitlements.append({
            "name": show_name,
            "unit": first_text(entry.get("unit_type"), entry.get("unitType"), entry.get("unit")),
            "grant": entry.get("grant_units", entry.get("grantUnits", entry.get("grant", 0))),
            "period": first_text(entry.get("period")),
        })
    return entitlements


def _normalize_plan(raw, source, default_priority=0, campaign_ids=None):
    if not isinstance(raw, dict):
        return None
    plan_id = _safe_identifier(first_text(raw.get("plan_id"), raw.get("planId")))
    if not plan_id:
        return None
    priority = _int_value(raw.get("priority"))
    if priority is None:
        priority = default_priority
    campaigns = []
    for campaign in campaign_ids or []:
        campaign = _safe_identifier(campaign)
        if campaign and campaign not in campaigns:
            campaigns.append(campaign)
    return {
        "plan_id": plan_id,
        "name": first_text(raw.get("name")) or plan_id,
        "description": first_text(raw.get("description")),
        "priority": priority,
        "starts_at": _epoch_seconds(raw.get("starts_at", raw.get("startsAt"))),
        "ends_at": _epoch_seconds(raw.get("ends_at", raw.get("endsAt"))),
        "entitlements": _parse_entitlements(raw.get("entitlements")),
        "sources": [source],
        "campaign_ids": campaigns,
    }


def parse_plans(payload):
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    raw = data.get("plans")
    plans = []
    if isinstance(raw, list):
        for item in raw:
            plan = _normalize_plan(item, "billing")
            if plan is not None:
                plans.append(plan)
    return plans


def _merge_plan_into(existing, incoming):
    if not existing.get("name") or existing.get("name") == existing.get("plan_id"):
        existing["name"] = incoming.get("name") or existing.get("name")
    if not existing.get("description"):
        existing["description"] = incoming.get("description", "")
    existing["priority"] = max(existing.get("priority", 0), incoming.get("priority", 0))
    if existing.get("starts_at") is None and incoming.get("starts_at") is not None:
        existing["starts_at"] = incoming["starts_at"]
    if existing.get("ends_at") is None and incoming.get("ends_at") is not None:
        existing["ends_at"] = incoming["ends_at"]
    if not existing.get("entitlements") and incoming.get("entitlements"):
        existing["entitlements"] = [dict(entry) for entry in incoming["entitlements"]]
    for source in incoming.get("sources", []):
        if source not in existing["sources"]:
            existing["sources"].append(source)
    for campaign in incoming.get("campaign_ids", []):
        if campaign not in existing["campaign_ids"]:
            existing["campaign_ids"].append(campaign)


def merge_plan_sources(*groups):
    plans = []
    by_id = {}
    for group in groups:
        for raw in group or []:
            if not isinstance(raw, dict):
                continue
            plan_id = _safe_identifier(raw.get("plan_id"))
            if not plan_id:
                continue
            incoming = {
                "plan_id": plan_id,
                "name": first_text(raw.get("name")) or plan_id,
                "description": first_text(raw.get("description")),
                "priority": _int_value(raw.get("priority")) or 0,
                "starts_at": _epoch_seconds(raw.get("starts_at")),
                "ends_at": _epoch_seconds(raw.get("ends_at")),
                "entitlements": _parse_entitlements(raw.get("entitlements")),
                "sources": list(raw.get("sources") or []),
                "campaign_ids": list(raw.get("campaign_ids") or []),
            }
            existing = by_id.get(plan_id)
            if existing is None:
                by_id[plan_id] = incoming
                plans.append(incoming)
            else:
                _merge_plan_into(existing, incoming)
    return plans


def _walk_marketing_delivery(delivery):
    """在一条运营活动位里找出「领套餐」动作对应的 plan 及其元数据。"""
    metadata = {}
    action_plan_ids = []
    seen = set()
    budget = [MARKETING_MAX_NODES]
    delivery_priority = _int_value(delivery.get("priority")) or 0

    def remember_plan(plan):
        if plan is None:
            return
        existing = metadata.get(plan["plan_id"])
        if existing is None:
            metadata[plan["plan_id"]] = plan
        else:
            _merge_plan_into(existing, plan)

    def walk(node, depth):
        if depth > MARKETING_MAX_DEPTH or budget[0] <= 0:
            return
        if isinstance(node, (dict, list)):
            if id(node) in seen:
                return
            seen.add(id(node))
        budget[0] -= 1
        if isinstance(node, dict):
            remember_plan(_normalize_plan(node, "marketing", delivery_priority))
            nested = node.get("zcode_plan")
            if isinstance(nested, dict):
                remember_plan(_normalize_plan(nested, "marketing", delivery_priority))
            action = node.get("action")
            if isinstance(action, dict) and action.get("type") == "claim_zcode_plan":
                args = action.get("args")
                plan_id = _safe_identifier(args.get("plan_id")) if isinstance(args, dict) else ""
                if plan_id and plan_id not in action_plan_ids:
                    action_plan_ids.append(plan_id)
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth + 1)

    walk(delivery, 0)
    campaign_id = _safe_identifier(delivery.get("campaign_id"))
    found = []
    for plan_id in action_plan_ids:
        plan = metadata.get(plan_id) or {
            "plan_id": plan_id,
            "name": plan_id,
            "description": "",
            "priority": delivery_priority,
            "starts_at": None,
            "ends_at": None,
            "entitlements": [],
            "sources": ["marketing"],
            "campaign_ids": [],
        }
        plan = dict(plan)
        plan["entitlements"] = [dict(entry) for entry in plan.get("entitlements", [])]
        plan["sources"] = list(plan.get("sources", []))
        plan["campaign_ids"] = list(plan.get("campaign_ids", []))
        if campaign_id and campaign_id not in plan["campaign_ids"]:
            plan["campaign_ids"].append(campaign_id)
        found.append(plan)
    return found


def parse_marketing_plans(payload):
    data = payload.get("data") if isinstance(payload, dict) else None
    deliveries = data.get("deliveries") if isinstance(data, dict) else None
    if not isinstance(deliveries, list):
        return [], "营销套餐查询失败：上游未返回有效活动列表"
    if len(deliveries) > MARKETING_MAX_DELIVERIES:
        return [], "营销套餐查询失败：活动列表超过上限 %d" % MARKETING_MAX_DELIVERIES
    plans = []
    for delivery in deliveries:
        if isinstance(delivery, dict):
            plans.extend(_walk_marketing_delivery(delivery))
    return merge_plan_sources(plans), ""


def _response_too_large(response):
    content = getattr(response, "content", None)
    return isinstance(content, (bytes, bytearray)) and len(content) > MARKETING_MAX_RESPONSE_BYTES


def _source_result(ok, plans=None, error="", deployed=True):
    return {"ok": bool(ok), "plans": plans or [], "error": error, "deployed": bool(deployed)}


def _payload_code(payload):
    return _int_value(payload.get("code")) if isinstance(payload, dict) else None


def _payload_error(payload, status_code):
    if isinstance(payload, dict):
        return first_text(payload.get("msg"), payload.get("message")) or ("HTTP %s" % status_code)
    return "HTTP %s" % status_code


def query_billing_plans(jwt, device_mid):
    """计费侧套餐预览；返回 {ok, plans, error}。"""
    try:
        response = preview(jwt, device_mid)
    except Exception as error:
        return _source_result(False, error="套餐预览请求失败: %s" % error)
    if response.status_code == 404:
        return _source_result(False, error="领取接口尚未部署（活动未上线）")
    if response.status_code == 401:
        return _source_result(False, error="登录状态失效，重新运行 zcode_login.py 登录并更新 ZCODE_TOKENS")
    if _response_too_large(response):
        return _source_result(False, error="套餐预览查询失败：响应超过大小上限")
    try:
        payload = response.json()
    except Exception:
        return _source_result(False, error="套餐预览查询失败：上游响应不是 JSON")
    if not isinstance(payload, dict):
        return _source_result(False, error="套餐预览查询失败：上游响应格式异常")
    code = _payload_code(payload)
    if response.status_code != 200 or code not in (0, None):
        return _source_result(False, error="套餐预览查询失败: %s" % _payload_error(payload, response.status_code))
    return _source_result(True, plans=parse_plans(payload))


def _marketing_headers(jwt, device_mid):
    headers = {"X-Client-Language": "zh-CN", "X-ZCode-App-Version": app_version()}
    if jwt:
        headers["Authorization"] = "Bearer %s" % jwt
    if device_mid:
        headers["X-Device-Mid"] = device_mid
    return headers


def query_marketing_plans(jwt, device_mid):
    """运营活动位里的套餐；返回 {ok, plans, error, deployed}。"""
    version = app_version()
    if not _version_at_least(version, MARKETING_MIN_APP_VERSION):
        return _source_result(False, error="ZCODE_APP_VERSION=%s 低于 marketing/touch 最低版本 %s，已跳过" % (
            version, MARKETING_MIN_APP_VERSION))
    try:
        response = request("GET", ORIGIN + MARKETING_QUERY_PATH + "?seq=0",
                           headers=_marketing_headers(jwt, device_mid), timeout=15)
    except Exception as error:
        return _source_result(False, error="营销套餐查询失败: %s" % error)
    if response.status_code == 404:
        return _source_result(True, plans=[], deployed=False)
    if _response_too_large(response):
        return _source_result(False, error="营销套餐查询失败：响应超过大小上限")
    try:
        payload = response.json()
    except Exception:
        return _source_result(False, error="营销套餐查询失败：上游响应不是 JSON")
    if response.status_code != 200 or _payload_code(payload) != 0 \
            or (isinstance(payload, dict) and payload.get("success") is False):
        return _source_result(False, error="营销套餐查询失败: %s" % _payload_error(payload, response.status_code))
    plans, parse_error = parse_marketing_plans(payload)
    if parse_error:
        return _source_result(False, error=parse_error)
    return _source_result(True, plans=plans)


def source_warning(*sources):
    """把查询失败的来源拼成一句提醒；全部正常返回空串。"""
    failures = ["%s: %s" % (label, result.get("error") or "未知错误")
                for label, result in sources if not result.get("ok")]
    return "；部分来源失败: %s" % "；".join(failures) if failures else ""


def confirm_marketing_claim(jwt, device_mid, plan):
    """领取成功后给运营活动位回执；返回一句说明（失败不影响已确认的领取）。"""
    campaign_ids = []
    for campaign_id in plan.get("campaign_ids") or []:
        campaign_id = _safe_identifier(campaign_id)
        if campaign_id and campaign_id not in campaign_ids:
            campaign_ids.append(campaign_id)
    errors, confirmed = [], 0
    for campaign_id in campaign_ids:
        try:
            response = request("POST", ORIGIN + MARKETING_ACTION_PATH,
                               headers=_marketing_headers(jwt, device_mid),
                               body={"campaign_id": campaign_id, "action_type": "confirm"},
                               timeout=15, retries=1)
            payload = response.json()
            ok = (200 <= response.status_code < 300 and _payload_code(payload) == 0
                  and not (isinstance(payload, dict) and payload.get("success") is False))
        except Exception as failure:
            ok, payload = False, {}
            errors.append("%s: %s" % (campaign_id, failure))
            continue
        if ok:
            confirmed += 1
        else:
            errors.append("%s: %s" % (campaign_id, _payload_error(payload, 0) if payload else "请求失败"))
    if not campaign_ids:
        return ""
    if errors:
        return "；营销回执未全部成功（%d/%d）" % (confirmed, len(campaign_ids))
    return "；营销回执已确认（%d 个）" % confirmed


def _best_plan(plans):
    best = None
    for plan in plans:
        if best is None or plan.get("priority", 0) > best.get("priority", 0):
            best = plan
    return best


def pick_plan(plans):
    wanted = _env("ZCODE_PLAN_ID")
    if wanted:
        for plan in plans:
            if plan["plan_id"] == wanted:
                return plan
        return None
    return _best_plan(plans)


def plan_window_state(plan, now):
    now_ts = int(now.timestamp())
    starts_at = _epoch_seconds(plan.get("starts_at"))
    ends_at = _epoch_seconds(plan.get("ends_at"))
    if starts_at is not None and now_ts < starts_at:
        return "future"
    if ends_at is not None and now_ts >= ends_at:
        return "expired"
    return "active"


def format_time(seconds):
    if not seconds:
        return "立即"
    try:
        return datetime.datetime.fromtimestamp(int(seconds), CN_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(seconds)


def describe_plan(plan):
    text = plan["name"]
    if plan.get("entitlements"):
        parts = []
        for entry in plan["entitlements"]:
            period = "每日" if entry.get("period") == "daily" else "一次性"
            parts.append("%s %s%s（%s）" % (entry["name"], entry.get("grant") or 0,
                                          entry.get("unit") or "", period))
        text += "：" + "，".join(parts)
    return text


def _plan_sources(plan):
    sources = plan.get("sources") or []
    return "/".join(sources) if sources else "unknown"


def do_claim(account):
    """返回 (是否本次新领取, 是否无异常, 说明文字)。"""
    activation_ok, activation_note = report_activation(account.get("user_id", ""), account["device_mid"])
    if activation_ok:
        log("   📣 已补报激活事件（app_launch / app_daily_active）")
    else:
        log("   ℹ️ 激活事件未上报: %s" % activation_note)

    billing = query_billing_plans(account["jwt"], account["device_mid"])
    marketing = query_marketing_plans(account["jwt"], account["device_mid"])
    plans = merge_plan_sources(billing.get("plans", []), marketing.get("plans", []))
    warning = source_warning(("billing", billing), ("marketing", marketing))
    if not plans:
        if warning:
            return False, False, "套餐来源查询未完成，且没有可领套餐%s" % warning
        return False, True, "当前没有可领取的套餐"

    wanted = _env("ZCODE_PLAN_ID")
    target = pick_plan(plans)
    if target is None:
        return False, False, "指定的 ZCODE_PLAN_ID 不在可领列表里%s" % warning

    future, active, expired = [], [], []
    for candidate in ([target] if wanted else plans):
        state = plan_window_state(candidate, datetime.datetime.now(CN_TZ))
        {"future": future, "active": active, "expired": expired}[state].append(candidate)
    if not active:
        if future:
            plan = min(future, key=lambda item: item.get("starts_at") or 0)
            return False, True, "活动窗口未开启：%s（北京时间 %s 开启）%s" % (
                plan["name"], format_time(plan.get("starts_at")), warning)
        plan = _best_plan(expired)
        return False, True, "活动已结束：%s（北京时间 %s 结束）%s" % (
            plan["name"], format_time(plan.get("ends_at")), warning)
    plan = _best_plan(active)

    log("   🎯 目标套餐: %s [来源: %s]" % (describe_plan(plan), _plan_sources(plan)))
    if PREVIEW_ONLY:
        return False, True, "仅预览（--preview），未发起领取%s" % warning

    response = claim(account["jwt"], plan["plan_id"], account["device_mid"], account["captcha"])
    body = json_of(response)
    code = _int_value(body.get("code")) if isinstance(body, dict) else None
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
    if response.status_code == 200 and code == 0 and isinstance(data.get("plan"), dict):
        result = data["plan"]
        return True, True, "领取成功：%s（北京时间 %s ~ %s）%s%s" % (
            plan["name"], format_time(result.get("starts_at", result.get("startsAt"))),
            format_time(result.get("ends_at", result.get("endsAt"))),
            confirm_marketing_claim(account["jwt"], account["device_mid"], plan), warning)

    label = FAILURE_LABELS.get(code)
    if code == 1003:
        return False, True, "该账号已领取过这一期：%s%s%s" % (
            plan["name"], confirm_marketing_claim(account["jwt"], account["device_mid"], plan), warning)
    if label is None:
        label = first_text(body.get("msg"), body.get("message")) if isinstance(body, dict) else ""
        label = label or ("HTTP %s" % response.status_code)
    if code == 1005 and data.get("ends_at", data.get("endsAt")):
        label += "（下轮重试不早于 %s）" % format_time(data.get("ends_at", data.get("endsAt")))
    if code == 3007 and not account["captcha"]:
        label += "；在浏览器里抓一次 claim 请求，把 X-Aliyun-Captcha-Verify-Param 填到账号行第 4 段或 ZCODE_CAPTCHA_PARAM"
    if code == 3001:
        label += "；检查 device_mid 与客户端版本；若带了验证码，确认参数未过期"
    return False, False, "领取失败：%s（code=%s）%s" % (label, code, warning)


# ---------- 推送 ----------

def post_json(url, payload, timeout=20):
    session = requests.Session()
    session.trust_env = False
    return session.post(url, json=payload, timeout=timeout)


def notify_feishu(title, content):
    webhook = _env("FEISHU_WEBHOOK")
    if not webhook:
        return False
    try:
        payload = json.dumps({"msg_type": "text", "content": {"text": "%s\n%s" % (title, content)}}).encode("utf-8")
        session = requests.Session()
        session.trust_env = False
        answer = session.post(webhook, data=payload, timeout=15,
                              headers={"Content-Type": "application/json"})
        return answer.status_code == 200 and json_of(answer).get("code") == 0
    except Exception:
        return False


def notify_pushplus(title, content):
    token = _env("PUSHPLUS_TOKEN")
    if not token:
        return False
    try:
        text = (content[:18000] + "\n...(已截断)") if len(content) > 18000 else content
        answer = post_json("https://www.pushplus.plus/send",
                           {"token": token, "title": title, "content": text, "template": "txt"})
        return str(json_of(answer).get("code")) == "200"
    except Exception:
        return False


def notify_bark(title, content):
    endpoint = _env("BARK_URL").rstrip("/")
    if not endpoint:
        return False
    try:
        answer = post_json(endpoint, {"title": title, "body": content, "group": "ZCode"})
        return json_of(answer).get("code") == 200
    except Exception:
        return False


def notify_wecom(title, content):
    hook = _env("WECOM_WEBHOOK")
    if not hook:
        return False
    if not hook.startswith("http"):
        hook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + hook
    try:
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": ("%s\n%s" % (title, content))[:2000]}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_dingtalk(title, content):
    hook = _env("DINGTALK_WEBHOOK")
    if not hook:
        return False
    try:
        secret = _env("DINGTALK_SECRET")
        if secret:
            stamp = str(int(time.time() * 1000))
            digest = hmac.new(secret.encode(), ("%s\n%s" % (stamp, secret)).encode(),
                              hashlib.sha256).digest()
            hook += ("&" if "?" in hook else "?") + "timestamp=%s&sign=%s" % (
                stamp, requests.utils.quote(base64.b64encode(digest)))
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": "%s\n%s" % (title, content)}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_all(title, content):
    """逐个渠道推送，并把结果写进日志：推送失败时让人看得见，而不是显示成「未配置」。"""
    handlers = (("飞书", notify_feishu), ("PushPlus", notify_pushplus), ("Bark", notify_bark),
                ("企业微信", notify_wecom), ("钉钉", notify_dingtalk))
    attempted, delivered = [], []
    for name, handler in handlers:
        try:
            if handler(title, content):
                delivered.append(name)
                continue
            # 没有配置该渠道时 handler 直接返回 False；配置了但发送失败也返回 False，
            # 用渠道自己的配置变量把两者区分开
            if _push_channel_configured(name):
                attempted.append(name)
        except Exception as error:
            log("⚠️ %s推送异常：%s" % (name, error))
            attempted.append(name)
    if delivered:
        log("📣 已推送：%s" % "、".join(delivered))
    if attempted:
        log("⚠️ 推送失败：%s（签到结果见上方日志）" % "、".join(attempted))
    if not delivered and not attempted:
        log("（未配置推送渠道，本次只记录日志）")


def _push_channel_configured(name):
    variable = {"飞书": "FEISHU_WEBHOOK", "PushPlus": "PUSHPLUS_TOKEN", "Bark": "BARK_URL",
                "企业微信": "WECOM_WEBHOOK", "钉钉": "DINGTALK_WEBHOOK"}.get(name, "")
    return bool(variable and _env(variable))


# ---------- 账号解析与主流程 ----------

def parse_accounts(raw):
    accounts = []
    default_captcha = _env("ZCODE_CAPTCHA_PARAM")
    for index, line in enumerate(split_accounts(raw), 1):
        parts = [part.strip() for part in line.split("|")]
        note, device_mid, captcha = "账号%d" % index, "", ""
        if len(parts) >= 4:
            note, jwt, device_mid, captcha = parts[0], parts[1], parts[2], parts[3]
        elif len(parts) == 3:
            if looks_like_jwt(parts[0]):
                jwt, device_mid, captcha = parts
            else:
                note, jwt, device_mid = parts
        elif len(parts) == 2:
            if looks_like_jwt(parts[0]) and not looks_like_jwt(parts[1]):
                jwt, device_mid = parts
            else:
                note, jwt = parts
        else:
            jwt = parts[0]
        jwt = jwt.strip()
        if jwt.lower().startswith("bearer "):
            jwt = jwt[7:].strip()
        if not jwt:
            continue
        if not captcha:
            captcha = default_captcha
        user_id = jwt_user_id(jwt)
        accounts.append({"note": note, "jwt": jwt, "user_id": user_id,
                         "device_mid": stable_device_mid(jwt, device_mid, user_id),
                         "captcha": captcha})
    return accounts


def main():
    global ONLY, PREVIEW_ONLY, NO_NOTIFY
    args = sys.argv[1:]
    if "--preview" in args:
        PREVIEW_ONLY = True
    if "--no-notify" in args:
        NO_NOTIFY = True
    if "--only" in args:
        try:
            ONLY = int(args[args.index("--only") + 1])
        except Exception:
            ONLY = None

    accounts = parse_accounts(os.environ.get("ZCODE_TOKENS", ""))
    if not accounts:
        log("❌ 未配置 ZCODE_TOKENS（多条用换行或 & 分隔；每条: 备注|jwt|device_mid|captcha，后三段可省略）")
        return 1

    log("╔════════════════════════════════════╗")
    log("║ 🎁 ZCode 领套餐                      ║")
    log("╚════════════════════════════════════╝")
    log("👥 账号数: %d  平台: %s  版本: %s" % (len(accounts), client_platform(), app_version()))

    force_push = _env("ZCODE_FORCE_PUSH").lower() in ("1", "true", "yes")
    lines, all_ok, any_new, any_account, balance_any = [], True, False, False, False
    for index, account in enumerate(accounts, 1):
        if ONLY and index != ONLY:
            continue
        any_account = True
        name = "账号%d %s" % (index, account["note"])
        log("👤 [%d] %s  jwt=%s  mid=%s" % (index, account["note"], mask(account["jwt"]), account["device_mid"]))
        try:
            new, ok, message = do_claim(account)
            balance, note = balance_note(account["jwt"], account["device_mid"])
            message = "%s；%s" % (message, note)
            if balance is not None:
                balance_any = True
            mark = "✅" if new else ("☑️" if ok else "❌")
            log("   %s %s" % (mark, message))
            lines.append("%s %s：%s" % (mark, name, message))
            all_ok = all_ok and ok
            any_new = any_new or new
        except Exception as error:
            log("   ❌ 异常: %s" % error)
            lines.append("❌ %s：领取异常：%s" % (name, error))
            all_ok = False
        time.sleep(2)

    summary_title = "🎁 ZCode 领套餐报告"
    summary = "\n".join(lines)
    log("%s\n%s" % (summary_title, summary))
    # 防重复：本次运行没有新领取、也没有异常（没有套餐 / 已领过都算正常）时，不推送
    if not NO_NOTIFY and not PREVIEW_ONLY and any_account:
        if any_new or not all_ok or force_push or balance_any:
            body = "%s\n🗓 %s\n——————————————\n%s" % (
                summary_title, datetime.datetime.now(CN_TZ).strftime("%Y-%m-%d %A"), summary)
            if not all_ok:
                body += "\n⚠️ 存在异常账号，请关注"
            log("---- 推送内容 ----\n%s\n------------------" % body)
            notify_all(summary_title, body)
        else:
            log("所有账号均无需领取（没有可领套餐或本期已领）且余额未能读取，跳过推送（避免重复）")
    if not all_ok:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
