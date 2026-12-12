#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🎁 ZCode 登录工具（网页授权）
------------------------------------------------------------
发起一轮官方 CLI 授权 → 浏览器打开登录页 → 登录并确认 → 脚本轮询拿到凭据。

说明：ZCode 没有可供脚本调用的短信登录接口，登录动作在官方页面里完成
      （国内版跳转到 bigmodel.cn 登录页）；本工具负责发起授权、轮询结果。

用法:
  python zcode_login.py                   # 国内版（bigmodel / 智谱账号）
  python zcode_login.py --region intl     # 国际版（z.ai 账号）
  python zcode_login.py --note 主号       # 指定备注名（写进账号行）
  python zcode_login.py --no-verify       # 跳过登录后校验
  python zcode_login.py --save-secret     # 登录成功后直接写进本仓库的 Secret ZCODE_TOKENS
  python zcode_login.py --save-secret 用户名/仓库名

输出（直接作为 ZCODE_TOKENS 的一行）:
  备注|jwt

仅依赖 requests。
"""
import os
import sys
import time
import webbrowser

import requests

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

ORIGIN = "https://zcode.z.ai"
INIT_PATH = "/api/v1/oauth/cli/init"
POLL_PATH = "/api/v1/oauth/cli/poll"
PREVIEW_PATH = "/api/v1/zcode-plan/billing/preview"
APP_VERSION = "3.16.2"
POLL_TIMEOUT = 300
POLL_FALLBACK = 2

REGIONS = {
    "cn": {"provider": "bigmodel", "label": "国内版"},
    "intl": {"provider": "zai", "label": "国际版"},
}


def log(msg):
    print("%s %s" % (time.strftime("[%H:%M:%S]"), msg), flush=True)


def encode_component(value):
    safe = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    out = []
    for byte in value.encode("utf-8"):
        out.append(chr(byte) if byte in safe else "%%%02X" % byte)
    return "".join(out)


def request(method, url, headers=None, body=None, timeout=20, retries=2):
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


def first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def apply_interstitial(authorize_url):
    """把登录成功后的回跳地址换成 ZCode 的授权中转页（官方 CLI 授权流程同款）。"""
    target = encode_component(
        "%s/app/oauth/login?redirect=zcode%%3A%%2F%%2Foauth%%2Fcallback&app_version=%s" % (ORIGIN, APP_VERSION))
    head, _, fragment = authorize_url.partition("#")
    path, question, query = head.partition("?")
    if not question:
        return authorize_url
    segments, replaced = [], False
    for segment in [item for item in query.split("&") if item]:
        # 国内版回跳参数叫 redirect，国际版叫 redirect_uri；只换值，不改参数名
        name, separator, _value = segment.partition("=")
        if separator and name in ("redirect", "redirect_uri"):
            if not replaced:
                segments.append(name + "=" + target)
                replaced = True
            continue
        segments.append(segment)
    rebuilt = path + "?" + "&".join(segments)
    return rebuilt + ("#" + fragment if fragment else "")


def platform_tag():
    if sys.platform.startswith("win"):
        return "win32-x64"
    if sys.platform == "darwin":
        return "darwin-x64"
    return "linux-x64"


def start_login(provider):
    poll_token = os.urandom(32).hex()
    response = request("POST", ORIGIN + INIT_PATH,
                       headers={"authorization": "Bearer %s" % poll_token,
                                "content-type": "application/json"},
                       body={"provider": provider})
    payload = json_of(response)
    if payload.get("code") not in (0, None):
        raise RuntimeError("发起登录失败：%s" % (
            first_text(payload.get("msg"), payload.get("message")) or payload.get("code") or response.status_code))
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    flow_id = first_text(data.get("flow_id"))
    authorize_url = first_text(data.get("authorize_url"))
    if not flow_id or not authorize_url:
        raise RuntimeError("发起登录响应缺少 flow_id / authorize_url（HTTP %s）" % response.status_code)
    try:
        interval = max(1, int(data.get("poll_interval_sec")))
    except (TypeError, ValueError):
        interval = POLL_FALLBACK
    return {"poll_token": poll_token, "flow_id": flow_id,
            "auth_url": apply_interstitial(authorize_url), "interval": interval}


def poll_once(login_state):
    url = "%s%s/%s" % (ORIGIN, POLL_PATH, login_state["flow_id"])
    try:
        response = request("GET", url, headers={"authorization": "Bearer %s" % login_state["poll_token"]},
                           retries=1)
    except Exception:
        return None
    if response.status_code >= 500 or response.status_code in (408, 429):
        return None
    payload = json_of(response)
    if payload.get("code") not in (0, None):
        raise RuntimeError("轮询被拒：%s" % (
            first_text(payload.get("msg"), payload.get("message")) or payload.get("code")))
    if response.status_code >= 400:
        raise RuntimeError("轮询被拒（HTTP %s）" % response.status_code)
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    status = data.get("status") or ""
    if status == "failed":
        raise RuntimeError("授权被拒绝或已失效，请重新运行")
    return data if status == "ready" else None


def parse_ready(data):
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    jwt = first_text(data.get("token"))
    if not jwt:
        raise RuntimeError("授权响应缺少凭据（token）")
    return {"jwt": jwt, "user_id": first_text(user.get("user_id"))}


def verify(jwt):
    log("🔎 校验凭据 ...")
    url = "%s%s?app_version=%s&platform=%s" % (ORIGIN, PREVIEW_PATH, APP_VERSION, platform_tag())
    try:
        response = request("GET", url, headers={"Authorization": "Bearer %s" % jwt})
        payload = json_of(response)
        if response.status_code == 200 and payload.get("code") == 0:
            log("✅ 凭据可用（已读到套餐列表）")
            return True
        log("⚠️ 校验返回 HTTP %s / code=%s" % (response.status_code, payload.get("code")))
    except Exception as error:
        log("⚠️ 校验异常：%s" % error)
    return False


def main():
    args = sys.argv[1:]
    region_key = "cn"
    if "--region" in args:
        try:
            region_key = args[args.index("--region") + 1].strip().lower()
        except Exception:
            region_key = "cn"
    if region_key not in REGIONS:
        print("❌ --region 只支持 cn / intl")
        return 1
    do_verify = "--no-verify" not in args
    note = ""
    if "--note" in args:
        try:
            note = args[args.index("--note") + 1]
        except Exception:
            note = ""
    region = REGIONS[region_key]

    print("╔══════════════════════════════════════════╗")
    print("║ 🎁 ZCode 登录（网页授权 · %s）             ║" % region["label"])
    print("╚══════════════════════════════════════════╝")

    login_state = start_login(region["provider"])
    print("👉 请在浏览器打开下面的地址，登录 ZCode %s账号并确认授权：" % region["label"])
    print(login_state["auth_url"])
    try:
        webbrowser.open(login_state["auth_url"])
    except Exception:
        pass
    print("⏳ 等待授权（最长 %d 秒）..." % POLL_TIMEOUT)

    deadline = time.time() + POLL_TIMEOUT
    ready = None
    while time.time() < deadline:
        time.sleep(login_state["interval"])
        ready = poll_once(login_state)
        if ready:
            break
    if not ready:
        print("❌ 授权超时或未完成，请重新运行")
        return 1

    credentials = parse_ready(ready)
    log("✅ 授权成功  user_id=%s" % (credentials["user_id"] or "?"))
    if do_verify:
        verify(credentials["jwt"])

    env_line = "|".join([note or "ZCode", credentials["jwt"]])
    if "--save-secret" in args:
        # 直接写进仓库 Secret ZCODE_TOKENS，不在终端显示凭据；写不进去时会打印账号行
        import save_secret
        save_secret.save_or_print("ZCODE_TOKENS", env_line, "", default_note="ZCode")
        print("ℹ️ 凭据过期后（签到脚本报「登录状态失效」），重新运行本工具更新 Secret")
        return 0
    print("\n" + "-" * 50)
    print("✅ 将下面这行作为 GitHub Secret「ZCODE_TOKENS」的值（多账号每行一条）")
    print("-" * 50)
    print(env_line)
    print("-" * 50)
    print("ℹ️ 凭据过期后（签到脚本报「登录状态失效」），重新运行本工具并更新 Secret")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(130)
    except Exception as error:
        print("❌ %s" % error)
        sys.exit(1)
