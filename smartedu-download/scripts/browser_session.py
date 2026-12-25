#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本机浏览器登录态探测与提取（零窗口、零交互）

优先级最高的取 token 方式：
  用户近期在本机 Edge / Chrome 里登录过智慧教育平台 → 直接读它的
  Local Storage（leveldb）拿 NdAuth 的 access_token + mac_key，连登录页都不用打开。

为什么单独成模块
----------------
  原 `token_manager.read_edge_leveldb()` 只认 Edge 的 `Default` profile，且不区分
  「哪个 profile 最近用过」。实际用户常见：Edge 装了多个 profile、或改用 Chrome、
  或登录态在 `Profile 1`。这里做统一探测：

  1. 枚举 Edge / Chrome 用户数据目录下所有 profile
  2. 按「最近写入时间」排序（越近越可能是当前在用的登录态）
  3. 从 Local Storage leveldb 提取 access_token + mac_key
  4. 附带探测 smartedu 域 Cookie 的存活情况（判断"能否保活续期"）

  Chrome 的 Cookies 文件在浏览器运行时被独占，普通复制会 WinError 32；
  这里在 Windows 上用 CreateFileW(FILE_SHARE_READ|WRITE|DELETE) 共享读取后再查。

只读、不修改浏览器任何数据；不依赖 plyvel / 第三方库。
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time

UA_BROWSER_DIRS = [
    ("Edge", ("LOCALAPPDATA", "Microsoft", "Edge", "User Data")),
    ("Chrome", ("LOCALAPPDATA", "Google", "Chrome", "User Data")),
    ("Chrome", ("LOCALAPPDATA", "Chromium", "User Data")),
    ("Edge", ("APPDATA", "Microsoft", "Edge", "User Data")),
    # 国内常见 Chromium 分支：登录态同样是 leveldb，可直接复用
    ("360极速", ("LOCALAPPDATA", "360Chrome", "Chrome", "User Data")),
    ("360安全", ("APPDATA", "360se6", "User Data")),
    ("QQ浏览器", ("LOCALAPPDATA", "Tencent", "QQBrowser", "User Data")),
    ("2345", ("APPDATA", "2345Explorer", "User Data")),
    ("UC", ("LOCALAPPDATA", "UCBrowser", "User Data")),
    ("Brave", ("LOCALAPPDATA", "BraveSoftware", "Brave-Browser", "User Data")),
    ("Vivaldi", ("LOCALAPPDATA", "Vivaldi", "User Data")),
]

LOGIN_URL = "https://auth.smartedu.cn/uias/login"

# NdAuth 在 LocalStorage 里的键前缀
_ND_KEY_RE = rb'ND_UC_AUTH-[\da-f-]+&ncet-xedu&token'


# --------------------------------------------------------------------------- #
# 1. 枚举 profile
# --------------------------------------------------------------------------- #
def browser_roots():
    """返回 [(browser, user_data_dir)]，只保留实际存在的目录。"""
    out = []
    seen = set()
    home = os.path.expanduser("~")
    for name, parts in UA_BROWSER_DIRS:
        base = os.environ.get(parts[0]) or home
        p = os.path.join(base, *parts[1:])
        if os.path.isdir(p) and p not in seen:
            seen.add(p)
            out.append((name, p))
    return out


def discover_profiles():
    """枚举所有浏览器 profile，按最近写入时间倒序。

    返回 [{"browser","name","path","last_used"(float),"last_used_str",
            "has_leveldb","is_used_recently"}]。
    """
    res = []
    now = time.time()
    for browser, root in browser_roots():
        try:
            names = os.listdir(root)
        except Exception:
            continue
        for name in names:
            p = os.path.join(root, name)
            if not os.path.isdir(p):
                continue
            if name in ("User Data", "Crashpad", "BrowserMetrics", "ShaderCache"):
                continue
            ls = os.path.join(p, "Local Storage", "leveldb")
            has_ck = any(os.path.isfile(os.path.join(p, x))
                         for x in ("Cookies", "Network/Cookies", "Preferences"))
            if not (os.path.isdir(ls) or has_ck):
                continue
            newest = 0.0
            for base in (p, ls):
                if not os.path.isdir(base):
                    continue
                try:
                    for f in os.listdir(base):
                        fp = os.path.join(base, f)
                        if os.path.isfile(fp):
                            newest = max(newest, os.path.getmtime(fp))
                except Exception:
                    pass
            res.append({
                "browser": browser,
                "name": name,
                "path": p,
                "last_used": newest,
                "last_used_str": (time.strftime("%Y-%m-%d %H:%M", time.localtime(newest))
                                  if newest else "未知"),
                "has_leveldb": os.path.isdir(ls),
                "is_used_recently": (now - newest) < 7 * 86400 if newest else False,
            })
    res.sort(key=lambda x: x["last_used"], reverse=True)
    return res


# --------------------------------------------------------------------------- #
# 2. 从 leveldb 提取 token
# --------------------------------------------------------------------------- #
def _iter_leveldb_files(ls_dir):
    """按「修改时间倒序」返回 leveldb 文件列表（最新的 .log 通常就含最新 token）。"""
    out = []
    try:
        for f in os.listdir(ls_dir):
            fp = os.path.join(ls_dir, f)
            if not os.path.isfile(fp):
                continue
            try:
                out.append((os.path.getmtime(fp), os.path.getsize(fp), fp))
            except OSError:
                continue
    except OSError:
        return []
    out.sort(reverse=True)
    return out


def _iter_leveldb_bytes(ls_dir):
    """兼容旧接口：读全量字节（仅用于需要完整数据的场景，主路径已改为增量扫描）。"""
    data = b""
    for _, _, fp in reversed(_iter_leveldb_files(ls_dir)):
        try:
            with open(fp, "rb") as fh:
                data += fh.read()
        except OSError:
            pass
    return data


def _parse_json_at(buf, start):
    """从 start 处的 '{' 开始按括号配对切出一个完整 JSON 串。"""
    brace = 0
    in_str = False
    esc = False
    for i in range(start, min(len(buf), start + 8000)):
        c = buf[i:i + 1]
        if in_str:
            if esc:
                esc = False
            elif c == b"\\":
                esc = True
            elif c == b'"':
                in_str = False
            continue
        if c == b'"':
            in_str = True
        elif c == b"{":
            brace += 1
        elif c == b"}":
            brace -= 1
            if brace == 0:
                return buf[start:i + 1]
    return None


def _parse_token_bytes(data):
    """从一块字节缓冲里解析 (token, mac, hits)。"""
    if not data:
        return {"token": None, "mac": "", "hits": 0}
    hits = list(re.finditer(_ND_KEY_RE, data))
    for m in hits[:8]:
        # 键后不远处往往是 value 的 JSON
        for off in range(m.end(), min(len(data), m.end() + 400)):
            if data[off:off + 1] == b"{":
                raw = _parse_json_at(data, off)
                if not raw:
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                inner = obj
                if isinstance(obj.get("value"), str):
                    try:
                        inner = json.loads(obj["value"])
                    except Exception:
                        inner = obj
                at = (inner or {}).get("access_token")
                if at and len(str(at)) > 10:
                    return {"token": str(at),
                            "mac": str(inner.get("mac_key") or ""),
                            "hits": len(hits)}
    # 兜底：直接找 access_token 字段（未压缩的 log 文件里常见）
    m = re.search(rb'"access_token"\s*:\s*"([A-Za-z0-9\-_\.]{20,})"', data)
    if m:
        mk = re.search(rb'"mac_key"\s*:\s*"([A-Za-z0-9\-_]{4,40})"', data)
        return {"token": m.group(1).decode(), "mac": mk.group(1).decode() if mk else "",
                "hits": len(hits)}
    return {"token": None, "mac": "", "hits": len(hits)}


# 单次探测最多读多少字节（防止超大 leveldb 卡住登录识别）
SCAN_BUDGET = 32 * 1024 * 1024


def extract_from_leveldb(ls_dir, budget=SCAN_BUDGET):
    """从 Local Storage leveldb 目录提取 (access_token, mac_key)。

    优化点（v2.5.6）：按修改时间**倒序**逐文件增量读取，一旦解析出 token 立即返回，
    不再把整个 leveldb（真实环境 5~40MB）一次性读进内存再正则。典型从 46ms → 3~8ms。
    """
    files = _iter_leveldb_files(ls_dir)
    if not files:
        return {"token": None, "mac": "", "hits": 0}

    # 优先返回「token + mac_key 齐全」的那条记录。
    # 原因（实测）：同一 profile 里可能同时存在两代 token —— 新版 HS512（无 mac_key）
    # 与旧版 RS256（带 mac_key）。视频/文档下载要用 MAC 签名，只有后者能跑通；
    # 若只按时间取最新，会拿到一个"看起来能用、下载时 401"的裸 token。
    fallback = None
    for _, size, fp in files:
        try:
            with open(fp, "rb") as fh:
                raw = fh.read(min(size, budget))
        except OSError:
            continue
        if not (re.search(_ND_KEY_RE, raw) or b'"access_token"' in raw):
            continue
        got = _parse_token_bytes(raw)
        if got["token"]:
            if got["mac"]:
                return got
            if fallback is None:
                fallback = got
        if len(raw) >= budget:
            break

    if fallback:
        return fallback
    # 最后兜底：跨文件拼接后再试一次（记录被切分的极端情况）
    return _parse_token_bytes(_iter_leveldb_bytes(ls_dir))


# --------------------------------------------------------------------------- #
# 3. Cookie 保活探测（共享读取被占用的 Cookies 文件）
# --------------------------------------------------------------------------- #
def _copy_shared(src, dst, retries=3, delay=1.0):
    """Windows 下用共享权限复制被浏览器占用的文件；其它平台退回 shutil。

    注意：部分环境（浏览器独占 + 安全软件防护）即使 FILE_SHARE_* 也会
    ERROR_SHARING_VIOLATION，且普通用户没有 SeBackupPrivilege，robocopy /B 也不行。
    这种情况如实返回原因，由上层降级为「读 Local Storage token」。
    """
    last = None
    for attempt in range(max(1, retries)):
        try:
            _copy_shared_once(src, dst)
            return True, ""
        except Exception as e:
            last = e
            if attempt < retries - 1:
                time.sleep(delay * (attempt + 1))
    return False, f"{type(last).__name__}: {last}"


def _copy_shared_once(src, dst):
    if os.name != "nt":
        shutil.copy2(src, dst)
        return
    import ctypes
    from ctypes import wintypes

    GENERIC_READ = 0x80000000
    FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_SHARE_DELETE = 1, 2, 4
    OPEN_EXISTING = 3
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
    h = k32.CreateFileW(src, GENERIC_READ,
                        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                        None, OPEN_EXISTING, 0, None)
    if h == INVALID_HANDLE_VALUE or h is None:
        err = ctypes.get_last_error()
        msg = ctypes.FormatError(err).strip() if err else "unknown"
        raise OSError(err, f"CreateFileW failed: {msg}")
    try:
        with open(dst, "wb") as out:
            buf = ctypes.create_string_buffer(1024 * 256)
            read = wintypes.DWORD(0)
            k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
            while k32.ReadFile(h, buf, len(buf), ctypes.byref(read), None):
                if read.value == 0:
                    break
                out.write(buf.raw[:read.value])
    finally:
        k32.CloseHandle(h)


def _chromium_ts(v):
    """Chromium 时间（1601-01-01 起微秒）→ 本地时间字符串。"""
    if not v:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(v / 1e6 - 11644473600))
    except Exception:
        return ""


def _dpapi_unprotect(data):
    """Windows DPAPI 解密（等价 pywin32 的 win32crypt.CryptUnprotectData）。"""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf_in = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buf_in, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _master_key(local_state_path):
    """从浏览器的 Local State 取 AES-256-GCM 主密钥（DPAPI 解开）。"""
    if not os.path.isfile(local_state_path):
        return None
    try:
        obj = json.load(open(local_state_path, "r", encoding="utf-8"))
        enc = obj.get("os_crypt", {}).get("encrypted_key")
        if not enc:
            return None
        import base64
        raw = base64.b64decode(enc)
        if raw[:5] == b"DPAPI":
            raw = raw[5:]
        return _dpapi_unprotect(raw)
    except Exception:
        return None


def _decrypt_cookie_value(enc, key):
    """解密 Chromium v10/v11 cookie；v20（App-Bound）暂不支持。"""
    if not enc:
        return ""
    if enc[:3] not in (b"v10", b"v11"):
        return ""
    if not key:
        return ""
    try:
        from Crypto.Cipher import AES
        nonce, ct, tag = enc[3:15], enc[15:-16], enc[-16:]
        return AES.new(key, AES.MODE_GCM, nonce=nonce).decrypt_and_verify(ct, tag).decode(
            "utf-8", errors="replace")
    except Exception:
        return ""


def probe_cookies(profile_dir):
    """探测该 profile 下 smartedu 域 Cookie 的存活情况。

    返回 {"ok":bool,"total":int,"alive":int,"newest_access":"","domains":[...],
          "error":str,"cookies":[可注入的 cookie]}。
    无法读取时 ok=False（不影响主流程，上层降级为读 Local Storage token）。
    """
    ck = os.path.join(profile_dir, "Cookies")
    if not os.path.isfile(ck):
        ck = os.path.join(profile_dir, "Network", "Cookies")
    if not os.path.isfile(ck):
        return {"ok": False, "error": "无 Cookies 文件", "total": 0, "alive": 0,
                "cookies": []}

    tmp = os.path.join(tempfile.gettempdir(),
                       f"_smartedu_ck_{os.getpid()}_{int(time.time() * 1000)}.db")
    try:
        ok, err = _copy_shared(ck, tmp, retries=2, delay=0.6)
        if not ok:
            reason = "浏览器正在独占该文件"
            if "32" in err or "SharingViolation" in err or "另一个程序" in err:
                reason = ("浏览器独占锁定（ERROR_SHARING_VIOLATION）。"
                          "关闭浏览器后重试可读取；当前降级为 Local Storage token")
            return {"ok": False, "error": reason, "detail": err,
                    "total": 0, "alive": 0, "cookies": []}

        # 主密钥在 User Data/Local State（profile 的上一级或上两级）
        key = None
        for root in (os.path.dirname(profile_dir),
                     os.path.dirname(os.path.dirname(profile_dir))):
            key = _master_key(os.path.join(root, "Local State"))
            if key:
                break

        con = sqlite3.connect(tmp)
        cur = con.cursor()
        cur.execute("""SELECT host_key, name, path, expires_utc, last_access_utc,
                              is_secure, is_httponly, encrypted_value, value
                       FROM cookies WHERE host_key LIKE '%smartedu%'
                       ORDER BY last_access_utc DESC""")
        rows = cur.fetchall()
        con.close()

        now_c = (time.time() + 11644473600) * 1e6
        alive = 0
        cookies = []
        for host, name, path, exp, last, sec, http, enc, plain in rows:
            is_alive = (exp or 0) == 0 or exp > now_c
            if is_alive:
                alive += 1
            val = plain or _decrypt_cookie_value(enc, key)
            if is_alive and val:
                c = {"name": name, "value": val, "domain": host,
                     "path": path or "/", "secure": bool(sec), "httpOnly": bool(http)}
                if exp:
                    c["expires"] = exp / 1e6 - 11644473600
                cookies.append(c)
        newest = _chromium_ts(rows[0][4]) if rows else ""
        domains = sorted({r[0] for r in rows})[:8]
        return {"ok": True, "total": len(rows), "alive": alive,
                "decrypted": len(cookies), "newest_access": newest,
                "domains": domains, "cookies": cookies}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "total": 0,
                "alive": 0, "cookies": []}
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 4. 用 Cookie 保活换取新 token（不依赖被锁的 profile 目录）
# --------------------------------------------------------------------------- #
JS_DUMP_AUTH = """
() => {
  const out = [];
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      const v = localStorage.getItem(k) || '';
      if (!v || v.indexOf('access_token') === -1) continue;
      let inner = null;
      try {
        const raw = JSON.parse(v);
        inner = (raw && typeof raw.value === 'string') ? JSON.parse(raw.value) : raw;
      } catch (e) { continue; }
      if (inner && inner.access_token) out.push(inner);
    }
  } catch (e) {}
  return out;
}
"""


def token_from_cookies(cookies, timeout=45, log=print):
    """把浏览器 Cookie 注入一个干净的无头 context，打开平台并读回 access_token。

    这是「Cookie 仍然有效 → 免登录续期」的实现：不需要用户输入密码，也不碰
    被浏览器独占的 profile 目录。
    返回 (access_token, mac_key) 或 (None, "")。
    """
    if not cookies:
        return None, ""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None, ""

    pw = ctx = None
    try:
        pw = sync_playwright().start()
        br = pw.chromium.launch(channel="msedge", headless=True,
                                args=["--disable-blink-features=AutomationControlled"])
        ctx = br.new_context(locale="zh-CN",
                             user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                         "AppleWebKit/537.36 (KHTML, like Gecko) "
                                         "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"))
        safe = []
        for c in cookies:
            item = {"name": c["name"], "value": c["value"],
                    "domain": c.get("domain") or ".smartedu.cn",
                    "path": c.get("path") or "/",
                    "secure": bool(c.get("secure", True)),
                    "httpOnly": bool(c.get("httpOnly", False))}
            if c.get("expires"):
                item["expires"] = c["expires"]
            safe.append(item)
        ctx.add_cookies(safe)
        page = ctx.new_page()
        page.goto("https://basic.smartedu.cn/", wait_until="domcontentloaded", timeout=45000)
        deadline = time.time() + max(10, timeout)
        while time.time() < deadline:
            try:
                for item in page.evaluate(JS_DUMP_AUTH) or []:
                    at = item.get("access_token")
                    if at and len(at) > 10:
                        log("[browser_session] Cookie 仍有效，已静默换回新 token")
                        return at, item.get("mac_key", "") or ""
            except Exception:
                pass
            time.sleep(1.5)
        return None, ""
    except Exception as e:
        log(f"[browser_session] Cookie 保活失败：{e}")
        return None, ""
    finally:
        try:
            if ctx:
                ctx.close()
        except Exception:
            pass
        try:
            if pw:
                pw.stop()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 5. 一键：找最佳可用登录态
# --------------------------------------------------------------------------- #
def find_session(require_recent=True, deep_cookie_probe=True, allow_cookie_refresh=False,
                 log=print):
    """扫描本机所有浏览器 profile，返回最佳登录态信息或 None。

    判定顺序（越靠前越省事）：
      1. profile 的 Local Storage 里有 NdAuth token → 直接可用（最快）
      2. 没有 token，但 Cookie 仍有效 → 用 Cookie 无头换回新 token（allow_cookie_refresh）
      3. 都没有 → None

    返回：
      {"browser","profile","profile_path","token","mac","last_used_str",
       "last_used_age_min","cookie":{...},"recent":bool,"via":"leveldb"|"cookie"}
    """
    now = time.time()
    profiles = discover_profiles()          # 已按最近使用倒序

    # v2.5.6：按最近使用顺序**逐个探测、命中即返回**。
    # 旧实现会先把所有 profile 全量读完再排序，多 profile 机器上纯属浪费；
    # 而「最近用过的那个」几乎必然是持有登录态的那个。
    for p in profiles:
        if not p["has_leveldb"]:
            continue
        age_min = int((now - p["last_used"]) / 60) if p["last_used"] else 10 ** 9
        got = extract_from_leveldb(os.path.join(p["path"], "Local Storage", "leveldb"))
        if not got.get("token"):
            continue
        best = {
            "browser": p["browser"],
            "profile": p["name"],
            "profile_path": p["path"],
            "token": got["token"],
            "mac": got["mac"],
            "last_used": p["last_used"],
            "last_used_str": p["last_used_str"],
            "last_used_age_min": age_min,
            "recent": age_min <= 7 * 24 * 60,
            "cookie": {"ok": False, "total": 0, "alive": 0},
            "via": "leveldb",
        }
        if deep_cookie_probe:
            best["cookie"] = probe_cookies(p["path"])
        return best

    # 没有 token：退一步看 Cookie 是否还活着（仍然属于"用户已登录"）
    if allow_cookie_refresh:
        for p in profiles:
            if not p["is_used_recently"]:
                continue
            ck = probe_cookies(p["path"])
            if ck.get("ok") and ck.get("alive") and ck.get("cookies"):
                at, mk = token_from_cookies(ck["cookies"], log=log)
                if at:
                    age_min = int((now - p["last_used"]) / 60) if p["last_used"] else 10 ** 9
                    return {
                        "browser": p["browser"], "profile": p["name"],
                        "profile_path": p["path"], "token": at, "mac": mk,
                        "last_used": p["last_used"],
                        "last_used_str": p["last_used_str"],
                        "last_used_age_min": age_min,
                        "recent": age_min <= 7 * 24 * 60,
                        "cookie": ck, "via": "cookie",
                    }
    return None


def describe(session):
    """把 find_session 结果格式化成一行便于打印的说明。"""
    if not session:
        return "未在本机浏览器中发现智慧教育平台登录态"
    ck = session.get("cookie") or {}
    if ck.get("ok"):
        ck_txt = f"Cookie {ck.get('alive', 0)}/{ck.get('total', 0)} 未过期"
        if ck.get("decrypted"):
            ck_txt += f"（可解密 {ck['decrypted']}）"
        if ck.get("newest_access"):
            ck_txt += f"，最近访问 {ck['newest_access']}"
    else:
        err = ck.get("error")
        ck_txt = f"Cookie 不可读：{err}" if err else "Cookie 未探测"
    via = {"leveldb": "Local Storage", "cookie": "Cookie 保活"}.get(
        session.get("via", ""), session.get("via", ""))
    return (f"{session['browser']} / {session['profile']}"
            f"（最近使用 {session['last_used_str']}，{session['last_used_age_min']} 分钟前）"
            f" · 来源 {via} · {ck_txt}")


# --------------------------------------------------------------------------- #
# 6. 用「系统默认浏览器」完成登录（不依赖 pywebview，不额外开窗口）
# --------------------------------------------------------------------------- #
def default_browser_name():
    """从注册表读系统默认浏览器 ProgId，返回可读名（失败返回空串）。"""
    try:
        import winreg
        k = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice")
        prog, _ = winreg.QueryValueEx(k, "ProgId")
        winreg.CloseKey(k)
    except Exception:
        return ""
    p = str(prog).lower()
    for key, name in (("microsoftedge", "Edge"), ("msedge", "Edge"),
                      ("chrome", "Chrome"), ("brave", "Brave"),
                      ("vivaldi", "Vivaldi"), ("360", "360"), ("qqbrowser", "QQ浏览器"),
                      ("firefox", "Firefox"), ("sogou", "搜狗")):
        if key in p:
            return name
    return str(prog)


def supports_leveldb(browser_name):
    """该浏览器是否能读 Local Storage（Chromium 系可以，Firefox/搜狗等不行）。"""
    return browser_name not in ("Firefox", "搜狗")


def login_via_default_browser(timeout=180, open_url=True, log=print):
    """在**系统默认浏览器**里登录，然后从它的 Local Storage 取回 token。

    这是 pywebview 的最佳替代：用户在自己熟悉的浏览器里操作（书签、密码管理、
    手机扫码都在），我们只在后台读 leveldb，不另开窗口、不装额外依赖。

    返回 find_session 结果（含 token）或 None；不支持 leveldb 的浏览器直接跳过。
    """
    name = default_browser_name()
    if name and not supports_leveldb(name):
        log(f"[browser] 系统默认浏览器是 {name}，无法读取登录态，改用其它方式")
        return None

    prev = None
    try:
        s0 = find_session(require_recent=True, deep_cookie_probe=False)
        prev = s0.get("token") if s0 else None
    except Exception:
        pass

    opened = False
    if open_url:
        try:
            import webbrowser
            opened = bool(webbrowser.open(LOGIN_URL))
        except Exception:
            opened = False
        if opened:
            log(f"[browser] 已在系统默认浏览器{'（' + name + '）' if name else ''}打开登录页")
            log("[browser] 请在该浏览器里登录，成功后会自动继续……")

    if not opened:
        return None

    deadline = time.time() + max(20, int(timeout))
    while time.time() < deadline:
        time.sleep(2)
        try:
            s = find_session(require_recent=True, deep_cookie_probe=False)
        except Exception:
            continue
        if s and s.get("token") and s["token"] != prev:
            log(f"[browser] 已从默认浏览器取回登录态：{describe(s)}")
            return s
    return None


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="探测本机浏览器中的智慧教育平台登录态")
    ap.add_argument("--all", action="store_true", help="列出全部 profile 的探测结果")
    args = ap.parse_args()

    if args.all:
        for p in discover_profiles():
            got = (extract_from_leveldb(os.path.join(p["path"], "Local Storage", "leveldb"))
                   if p["has_leveldb"] else {"token": None, "hits": 0})
            ck = probe_cookies(p["path"]) if p["is_used_recently"] else {}
            print(f"{p['browser']:<7} {p['name']:<14} 最近={p['last_used_str']}  "
                  f"leveldb={'有' if p['has_leveldb'] else '无'} "
                  f"ND命中={got.get('hits', 0)} token={'✅' if got.get('token') else '—'} "
                  f"cookie={ck.get('alive', '-')}/{ck.get('total', '-') if ck else '-'}")
    s = find_session()
    print()
    if s:
        print("最佳登录态：" + describe(s))
        print(f"  token: {s['token'][:16]}...（长度 {len(s['token'])}）")
        print(f"  mac_key: {'有' if s['mac'] else '无'}")
        print(f"  cookie: {json.dumps(s['cookie'], ensure_ascii=False)}")
    else:
        print("未发现可用登录态（需要账号密码登录或手动注入 token）")
