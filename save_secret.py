#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🔒 把登录工具拿到的凭据直接写进 GitHub 仓库的 Actions Secret（不在终端显示凭据）。

登录工具加 --save-secret 就会调用这里：
  python autoclaw_login.py --browser --save-secret             # 写进本仓库（按 origin 远程地址）
  python autoclaw_login.py --browser --save-secret 用户名/仓库名

写不进去时，登录工具会把账号行打印出来，留给手动填写。

认证：使用这台电脑的 Git 凭据管理器里保存的 GitHub 登录（git credential fill），
      它对目标仓库需要有 Actions Secrets 的读写权限。
多账号：GitHub 不允许读回 Secret 的内容，所以追加新账号时要和之前写入的内容合并。
      之前写入的内容在本机留一份副本（~/.checkin-secrets 目录）：Windows 上用 DPAPI
      （只有当前 Windows 用户能解开）加密，其他系统是不设防的普通文件（仅本人可读）。
      本机没有这份副本时不会覆盖已有的 Secret。
依赖：PyNaCl（pip install pynacl）。只用登录和签到功能时不需要它。
"""
import base64
import ctypes
import json
import os
import re
import subprocess
import sys

API = "https://api.github.com"


# ---------- 账号行合并 ----------

def merge_lines(previous, value, default_note=None):
    """把一条新账号行并进已有内容（多账号每行一条）。
    同一个账号重新登录（凭据相同，或备注相同且备注不是默认名）→ 替换旧的那一行；
    其他情况 → 追加为新的一行；备注和已有账号重名、且这个备注是默认名时自动改名（如 ZCode-2）。
    返回 (合并后的内容, 被替换掉的行数)。"""
    parts = (value or "").strip().split("|")
    note = parts[0].strip()
    credential = parts[1].strip() if len(parts) > 1 else ""
    lines = [line.strip() for line in (previous or "").splitlines() if line.strip()]

    def fields(line):
        pieces = line.split("|")
        return pieces[0].strip(), (pieces[1].strip() if len(pieces) > 1 else "")

    kept, replaced = [], 0
    for line in lines:
        line_note, line_credential = fields(line)
        if credential:
            same = line_credential == credential or (note != default_note and line_note == note)
        else:
            same = note != default_note and line_note == note
        if same:
            replaced += 1
        else:
            kept.append(line)
    if any(fields(line)[0] == note for line in kept):
        # 重名：默认名（用户没有指定备注）时自动编号；用户指定的备注保持原样
        if note == default_note:
            index = 2
            while any(fields(line)[0] == "%s-%d" % (default_note, index) for line in kept):
                index += 1
            note = "%s-%d" % (default_note, index)
            value = "|".join([note] + parts[1:])
    kept.append((value or "").strip())
    return "\n".join(kept), replaced


# ---------- 本机副本 ----------

def _copy_path(target, name):
    return os.path.join(os.path.expanduser("~"), ".checkin-secrets",
                        "%s__%s.bin" % (target.replace("/", "__"), name))


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data, protect):
    """Windows DPAPI 加密 / 解密；不可用或失败时返回 None。"""
    if not sys.platform.startswith("win") or not data:
        return None
    try:
        buffer_in = ctypes.create_string_buffer(data, len(data))
        blob_in = _Blob(len(data), ctypes.cast(buffer_in, ctypes.POINTER(ctypes.c_ubyte)))
        blob_out = _Blob()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
        function.argtypes = [ctypes.POINTER(_Blob)] + [ctypes.c_void_p] * 4 + [
            ctypes.c_uint32, ctypes.POINTER(_Blob)]
        function.restype = ctypes.c_int
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        if not function(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
            return None
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))
    except Exception:
        return None


def _remember(target, name, value):
    """在本机留一份副本（能加密就加密）；失败不影响已写入的 Secret。"""
    protected = _dpapi(value.encode("utf-8"), True)
    blob = b"dpapi:" + protected if protected is not None else b"plain:" + value.encode("utf-8")
    try:
        path = _copy_path(target, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = path + ".tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(blob)
        os.replace(temporary, path)
    except OSError:
        pass


def _previous(target, name):
    """读回本机副本里之前写入的内容；没有或解不开时返回空串。"""
    try:
        with open(_copy_path(target, name), "rb") as handle:
            blob = handle.read()
    except OSError:
        return ""
    kind, _, body = blob.partition(b":")
    if kind == b"dpapi":
        plain = _dpapi(body, False)
        return plain.decode("utf-8") if plain else ""
    if kind == b"plain":
        return body.decode("utf-8")
    return ""


# ---------- GitHub ----------

def resolve_target(target=""):
    """目标仓库 owner/repo：接受 owner/repo 或 GitHub 仓库地址；
    没给时取本仓库 origin 远程地址。"""
    text = (target or "").strip().strip("/")
    match = re.search(r"github\.com[/:]([^/:]+?)/([^/]+?)(?:\.git)?/?$", text)
    if match:
        owner, repo = match.group(1), match.group(2)
    elif "/" in text:
        owner, _, repo = text.partition("/")
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        try:
            result = subprocess.run(["git", "-C", here, "remote", "get-url", "origin"],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
        except Exception:
            result = None
        url = (result.stdout or b"").decode("utf-8", "replace").strip() if result else ""
        match = re.search(r"github\.com[/:]([^/:]+?)/([^/]+?)(?:\.git)?/?$", url)
        owner, repo = (match.group(1), match.group(2)) if match else ("", "")
    owner, repo = owner.strip(), repo.strip()
    return "%s/%s" % (owner, repo) if owner and repo else ""


def _token():
    """向 Git 凭据管理器要这台电脑上保存的 GitHub 登录；拿不到返回空串。"""
    try:
        result = subprocess.run(
            ["git", "credential", "fill"], input=b"protocol=https\nhost=github.com\n\n",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never"))
    except Exception:
        return ""
    for line in (result.stdout or b"").decode("utf-8", "replace").splitlines():
        if line.startswith("password="):
            return line[len("password="):].strip()
    return ""


def _call(token, method, path, body=None):
    import urllib.error
    import urllib.request
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(API + path, data=data, method=method, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
        "Content-Type": "application/json; charset=utf-8", "User-Agent": "checkin-login"})
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            return response.status, (json.load(response) if response.length != 0 else {})
    except urllib.error.HTTPError as error:
        try:
            payload = json.load(error)
        except Exception:
            payload = {}
        return error.code, payload
    except Exception as error:
        return 0, {"message": str(error)}


def _http_detail(status, payload):
    message = (payload.get("message") or "")[:120] if isinstance(payload, dict) else ""
    if status == 403:
        return "GitHub 拒绝了写入（HTTP 403）：这个 GitHub 登录对目标仓库没有 Secrets 的读写权限"
    if status == 404:
        return "找不到目标仓库，或这个 GitHub 登录没有目标仓库的 Actions 权限（HTTP 404）"
    if status == 0:
        return "连不上 GitHub API：%s" % (message or "网络错误")
    return "HTTP %s %s" % (status, message)


def _encrypt(public_key_b64, value):
    try:
        import nacl.public
    except ImportError:
        raise RuntimeError("缺少 PyNaCl，请先执行 pip install pynacl")
    public_key = nacl.public.PublicKey(base64.b64decode(public_key_b64))
    return base64.b64encode(nacl.public.SealedBox(public_key).encrypt(value.encode("utf-8"))).decode("ascii")


def store(name, value, target="", append=True, default_note=None):
    """把 value 写进目标仓库的 Secret name。
    返回 (结果, 说明)，结果为 saved（新建或整体覆盖）/ appended（追加了新账号）/ unmerged / error。
    不打印 value。"""
    value = (value or "").strip()
    target = resolve_target(target)
    if not value or "|" not in value or not target:
        return "error", "账号行为空，或找不到目标仓库（请用 --save-secret 用户名/仓库名 指定）"
    token = _token()
    if not token:
        return "error", "这台电脑的 Git 凭据管理器里没有 GitHub 登录，无法自动写入"
    base = "/repos/%s/actions/secrets" % target
    status, existing = _call(token, "GET", base)
    if status != 200:
        return "error", _http_detail(status, existing)
    known = {item.get("name") for item in existing.get("secrets", []) or []}
    outcome = "saved"
    if append and name in known:
        previous = _previous(target, name)
        if not previous.strip():
            return "unmerged", "仓库里已经有 Secret「%s」，但本机没有它的副本，不知道原来有哪些账号，没有覆盖" % name
        value, replaced = merge_lines(previous, value, default_note)
        if not replaced:
            outcome = "appended"
    status, key = _call(token, "GET", base + "/public-key")
    if status != 200 or not key.get("key") or not key.get("key_id"):
        return "error", _http_detail(status, key) if status != 200 else "GitHub 没有返回仓库公钥"
    try:
        encrypted = _encrypt(key["key"], value)
    except Exception as error:
        return "error", "加密失败：%s" % error
    status, payload = _call(token, "PUT", base + "/" + name,
                            {"encrypted_value": encrypted, "key_id": key["key_id"]})
    if status not in (201, 204):
        return "error", _http_detail(status, payload)
    _remember(target, name, value)
    return outcome, target


def save_or_print(name, value, target="", append=True, default_note=None):
    """写入 Secret 并打印结果；写不进去时把内容打印出来，留给手动填写。
    返回是否已写入 GitHub。"""
    outcome, detail = store(name, value, target, append, default_note)
    if outcome in ("saved", "appended"):
        print("🔒 已写入 %s 的 Secret「%s」%s" % (
            detail, name, "（多账号每个一行，已追加）" if outcome == "appended" else ""))
        return True
    print("❌ 没能写入 Secret「%s」：%s" % (name, detail))
    print("请把下面的内容手动填进该仓库的 Secret「%s」：" % name)
    print("-" * 50)
    print((value or "").strip())
    print("-" * 50)
    return False


if __name__ == "__main__":
    # 手动用法：python save_secret.py SECRET_NAME [owner/repo]   （内容从 stdin 读入）
    arguments = sys.argv[1:]
    if not arguments:
        sys.exit(__doc__)
    outcome, detail = store(arguments[0], sys.stdin.read(), arguments[1] if len(arguments) > 1 else "")
    print(outcome, detail)
    sys.exit(0 if outcome in ("saved", "appended") else 1)
