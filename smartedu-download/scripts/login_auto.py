#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
智慧教育平台 —— 无窗口（headless）登录模块

解决的问题
----------
原 `token_manager.acquire` 在登录态失效时，默认弹 pywebview 内嵌窗口或真实 Edge 窗口
让用户扫码/输密码。在**无图形界面的环境**（远程终端、CI、Agent 沙箱、无桌面会话）里，
这个窗口用户根本看不到，流程必然卡住直到超时。

本模块提供三条不依赖窗口的路径（按推荐顺序）：

  1) 终端交互登录（最友好）
     在终端里提示输入手机号 + 密码（密码不回显），全程 headless，不弹任何窗口。
       python login_auto.py --token-file ./smartedu_token.txt

  2) 凭据直传 / 凭据文件（全自动、可脚本化）
       python login_auto.py --user 138xxxx --password '***'
       SMARTEDU_USER=138xxxx SMARTEDU_PASSWORD='***' python login_auto.py
     也可把凭据存到 ~/.workbuddy/smartedu_credential.json（--save-credential），
     之后一条 `token_manager.py acquire --headless` 就能免交互续期。

  3) 手动注入已有 token（终极兜底，零网络交互）
       python token_manager.py set --token <access_token> --mac <mac_key>
     适用于：你已在任意一台有界面的机器/手机浏览器登录过，只需把 LocalStorage 里
     NdAuth 的 access_token + mac_key 复制过来。

实现要点
--------
  - 全程 headless，使用独立的持久化 profile（默认 skill/.edge_profile）。
    登录成功后 Cookie 留在 profile 里，后续 token 过期可 `refresh` 无感续期，无需再输密码。
  - 登录表单已知结构：#loginName / #password / button「登 录」。
  - 平台当前**没有**图形验证码与短信验证入口；如将来出现，本模块会把验证码图片落盘
    并明确报错（reason="need_captcha"），不会静默卡死。
  - 不把密码写进日志；凭据文件默认不创建，需显式 --save-credential。
"""

import json
import os
import sys
import time

UC_LOGIN_URL = (
    "https://uc.basic.smartedu.cn/"
    "?sdp-app-id=95dda6f5-3b56-45da-af90-d204993b7538"
    "#/login?re_login=true&redirect_uri=https://basic.smartedu.cn/&send_uckey=true"
)
# 实测真正的通行证登录页（表单 id：username / tmpPassword / loginBtn / agreementCheckbox）
AUTH_URL = "https://auth.smartedu.cn/uias/login"
HOME_URL = "https://basic.smartedu.cn/"

# 凭据文件放在用户主目录（不进技能包、不会被发布/打包）
DEFAULT_CRED_FILE = os.path.join(
    os.path.expanduser("~"), ".workbuddy", "smartedu_credential.json"
)

# 从页面 LocalStorage 提取 NdAuth token（与 token_manager.JS_DUMP_AUTH 同源）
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

# 登录过程中的失败文案（出现即判定密码/账号问题，避免干等到超时）
ERROR_HINTS = (
    "帐号或密码错误", "账号或密码错误", "密码错误", "用户名或密码错误",
    "帐号不存在", "账号不存在", "用户不存在", "帐号不能为空", "密码不能为空",
    "账号已被锁定", "帐号已被锁定", "登录失败", "验证码",
)


def load_credential(cred_file=DEFAULT_CRED_FILE):
    """按 环境变量 > 凭据文件 的顺序读取账号密码。

    返回 (user, password, source)；缺失时返回 (None, None, "")。
    """
    u = (os.environ.get("SMARTEDU_USER") or "").strip()
    p = os.environ.get("SMARTEDU_PASSWORD") or ""
    if u and p:
        return u, p, "env"

    path = os.path.abspath(os.path.expanduser(cred_file or DEFAULT_CRED_FILE))
    if os.path.isfile(path):
        try:
            obj = json.load(open(path, "r", encoding="utf-8"))
            u = str(obj.get("user") or obj.get("username") or "").strip()
            p = str(obj.get("password") or "")
            if u and p:
                return u, p, path
        except Exception:
            pass
    return None, None, ""


def save_credential(user, password, cred_file=DEFAULT_CRED_FILE):
    """把凭据写入用户主目录（权限尽量收紧），返回路径。

    注意：这是明文存储，仅在你信任本机时使用。
    """
    path = os.path.abspath(os.path.expanduser(cred_file or DEFAULT_CRED_FILE))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"user": user, "password": password}, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return path


def _extract(dump_list):
    if not isinstance(dump_list, list):
        return None, ""
    for item in dump_list:
        if isinstance(item, dict) and item.get("access_token"):
            at = item["access_token"]
            if len(at) > 10:
                return at, item.get("mac_key", "") or ""
    return None, ""


def _grab(page):
    try:
        return _extract(page.evaluate(JS_DUMP_AUTH))
    except Exception:
        return None, ""


def _page_text(page):
    try:
        return (page.evaluate("() => document.body ? document.body.innerText : ''") or "")
    except Exception:
        return ""


def _login_form_state(page):
    """返回当前登录表单状态：输入框列表 + 是否出现验证码/滑块等额外控件。"""
    js = r"""
    () => {
      const inputs = [];
      document.querySelectorAll('input').forEach(el => {
        const vis = !!(el.offsetWidth || el.offsetHeight);
        if (!vis) return;
        inputs.push({id: el.id, type: el.type, ph: el.placeholder || '', name: el.name || ''});
      });
      const extra = [];
      document.querySelectorAll('img,canvas').forEach(el => {
        const vis = !!(el.offsetWidth || el.offsetHeight);
        const cls = (el.className || '').toString();
        const src = (el.getAttribute('src') || '').toLowerCase();
        if (vis && (cls.match(/captcha|verify|code/i) || src.indexOf('captcha') >= 0
                    || src.indexOf('verify') >= 0)) {
          extra.push({tag: el.tagName, cls: cls.slice(0, 80), src: src.slice(0, 100),
                      x: el.getBoundingClientRect().x, y: el.getBoundingClientRect().y,
                      w: el.offsetWidth, h: el.offsetHeight});
        }
      });
      document.querySelectorAll('[class*=captcha],[class*=verify],[class*=slider],[class*=slide-]')
        .forEach(el => {
          if (el.offsetWidth || el.offsetHeight) {
            extra.push({tag: el.tagName, cls: (el.className||'').toString().slice(0, 80),
                        x: el.getBoundingClientRect().x, y: el.getBoundingClientRect().y,
                        w: el.offsetWidth, h: el.offsetHeight});
          }
        });
      return {inputs, extra, url: location.href};
    }
    """
    try:
        return page.evaluate(js) or {}
    except Exception:
        return {}


def headless_password_login(user, password, token_file, profile_dir,
                            timeout=180, captcha_dir=None, log=print):
    """无头账号密码登录，成功后返回 dict：
         {"ok": True,  "access_token":..., "mac_key":...}
         {"ok": False, "reason": "...", "message": "..."}
    reason 取值：bad_credential / need_captcha / timeout / launch_failed / error
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"ok": False, "reason": "no_playwright",
                "message": "未安装 playwright，请执行：pip install playwright"}

    profile = os.path.abspath(os.path.expanduser(profile_dir))
    os.makedirs(profile, exist_ok=True)

    pw = None
    ctx = None
    try:
        pw = sync_playwright().start()
        try:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=profile,
                channel="msedge",
                headless=True,
                args=["--disable-blink-features=AutomationControlled",
                      "--no-first-run", "--no-default-browser-check"],
                no_viewport=True,
            )
        except Exception as e:
            msg = str(e)
            hint = ""
            if "ProcessSingleton" in msg or "WinError 32" in msg or "being used" in msg:
                hint = ("\n提示：profile 目录被另一个 Edge/脚本占用。"
                        "请先关闭占用进程，或加 --profile 指定别的目录。")
            return {"ok": False, "reason": "launch_failed", "message": msg + hint}

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass
        time.sleep(1.5)

        at, mk = _grab(page)
        if at:
            log("[login] 持久化 profile 中已有登录态，直接取回 token")
            return {"ok": True, "access_token": at, "mac_key": mk, "reused": True}

        # 打开通行证登录页
        try:
            page.goto(AUTH_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            return {"ok": False, "reason": "error", "message": f"打开登录页失败：{e}"}

        # 等表单出现（SPA 渲染）。新版是 #username，旧版是 #loginName
        deadline = time.time() + 30
        while time.time() < deadline:
            st = _login_form_state(page)
            ids = {i.get("id") for i in st.get("inputs") or []}
            if ids & {"username", "loginName"}:
                break
            time.sleep(0.8)
        else:
            return {"ok": False, "reason": "error",
                    "message": "登录表单未出现（页面结构可能已变更）"}

        log(f"[login] 正在以账号 {user[:3]}***{user[-2:] if len(user) > 5 else ''} 无头登录…")
        try:
            if page.query_selector("#username"):
                # 新版通行证登录页：密码字段实际是 #tmpPassword，提交时由前端加密
                page.fill("#username", user)
                page.fill("#tmpPassword", password)
                try:
                    cb = page.query_selector("#agreementCheckbox")
                    if cb and not cb.is_checked():
                        page.check("#agreementCheckbox", timeout=3000)
                except Exception:
                    pass
            else:
                page.fill("#loginName", user)
                page.fill("#password", password)
        except Exception as e:
            return {"ok": False, "reason": "error", "message": f"填写登录表单失败：{e}"}

        clicked = False
        for sel in ("#loginBtn", "button:has-text('登 录')", "button:has-text('登录')",
                    "button.fish-btn-primary:has-text('登')"):
            try:
                page.click(sel, timeout=5000)
                clicked = True
                break
            except Exception:
                continue
        if not clicked:
            try:
                page.press("#tmpPassword, #password", "Enter")
                clicked = True
            except Exception:
                pass
        if not clicked:
            return {"ok": False, "reason": "error", "message": "未找到登录按钮"}

        # 轮询结果
        start = time.time()
        deadline = start + max(20, int(timeout))
        last_text = ""
        while time.time() < deadline:
            at, mk = _grab(page)
            if at:
                log("[login] 登录成功，已取得 access_token")
                return {"ok": True, "access_token": at, "mac_key": mk}

            # 滑块验证码：无头无法可靠通过，明确提示改用扫码（平台实测会触发）
            try:
                cap = page.query_selector("#captcha-container")
                if cap and cap.is_visible():
                    img = None
                    try:
                        os.makedirs(captcha_dir or ".", exist_ok=True)
                        img = os.path.abspath(os.path.join(
                            captcha_dir or ".", f"login_captcha_{int(time.time())}.png"))
                        page.screenshot(path=img, full_page=True)
                    except Exception:
                        pass
                    return {"ok": False, "reason": "need_captcha",
                            "message": ("平台要求滑块验证码，无窗口环境无法自动通过；"
                                        "请改用扫码登录：python qr_headless.py"),
                            "captcha_image": img}
            except Exception:
                pass

            st = _login_form_state(page)
            extra = st.get("extra") or []
            ids = {i.get("id") for i in (st.get("inputs") or [])}
            # 出现验证码/滑块，或登录框里多出额外输入框 → 需要人工介入
            if extra or (ids - {"loginName", "password"}):
                img = None
                try:
                    os.makedirs(captcha_dir or ".", exist_ok=True)
                    img = os.path.abspath(os.path.join(
                        captcha_dir or ".", f"login_captcha_{int(time.time())}.png"))
                    page.screenshot(path=img, full_page=True)
                except Exception:
                    pass
                return {"ok": False, "reason": "need_captcha",
                        "message": "登录过程需要验证码/二次验证，已保存页面截图。",
                        "captcha_image": img}

            txt = _page_text(page)
            if txt and txt != last_text:
                last_text = txt
            for hint in ERROR_HINTS:
                if hint in (txt or "") and ("错误" in hint or "不存在" in hint
                                            or "锁定" in hint or "不能为空" in hint):
                    return {"ok": False, "reason": "bad_credential",
                            "message": f"平台返回：{hint}",
                            "page_text": (txt or "")[:300]}
            time.sleep(1.2)

        return {"ok": False, "reason": "timeout",
                "message": f"等待 {int(timeout)} 秒仍未完成登录",
                "page_text": (_page_text(page) or "")[:300]}
    except Exception as e:
        return {"ok": False, "reason": "error", "message": f"{type(e).__name__}: {e}"}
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


def prompt_credential():
    """终端交互读取账号密码（密码不回显）。非 TTY 时返回 (None, None)。"""
    if not sys.stdin or not sys.stdin.isatty():
        return None, None
    print()
    print("=" * 56)
    print("无窗口登录：请在本终端输入平台账号与密码（不弹任何窗口）")
    print("=" * 56)
    try:
        user = input("手机号/邮箱/工号@组织代码：").strip()
    except (EOFError, KeyboardInterrupt):
        return None, None
    if not user:
        return None, None
    try:
        import getpass
        password = getpass.getpass("密码（输入时不显示）：")
    except (EOFError, KeyboardInterrupt):
        return None, None
    return user, password


def acquire_headless(token_file, profile_dir, user=None, password=None,
                     cred_file=DEFAULT_CRED_FILE, timeout=180,
                     interactive=None, save_cred=False, captcha_dir=None,
                     log=print):
    """无窗口登录总入口：返回 (ok: bool, info: dict)。

    取凭据顺序：显式参数 → 环境变量 → 凭据文件 → 终端交互（仅 TTY）。
    """
    if not (user and password):
        u2, p2, src = load_credential(cred_file)
        if u2 and p2:
            user, password = u2, p2
            log(f"[login] 已从{('环境变量' if src == 'env' else '凭据文件 ' + src)}读取账号")

    if not (user and password):
        if interactive is None:
            interactive = bool(sys.stdin and sys.stdin.isatty())
        if interactive:
            user, password = prompt_credential()
        if not (user and password):
            return False, {
                "reason": "no_credential",
                "message": (
                    "缺少登录凭据，无法在无窗口环境登录。三种方式任选其一：\n"
                    "  1) 终端交互（推荐）：直接运行 `python login_auto.py`，按提示输入账号密码\n"
                    "  2) 一条命令搞定：`python login_auto.py --user 手机号 --password '密码'`\n"
                    "  3) 已有 token：`python token_manager.py set --token <access_token> --mac <mac_key>`"
                ),
            }

    res = headless_password_login(user, password, token_file, profile_dir,
                                  timeout=timeout, captcha_dir=captcha_dir, log=log)
    if res.get("ok"):
        from token_manager import save_token
        save_token(token_file, res["access_token"], res.get("mac_key", ""))
        if save_cred:
            p = save_credential(user, password, cred_file)
            log(f"[login] 凭据已保存（明文）：{p}")
        return True, res

    # 密码错误：不要保存凭据
    return False, res


def main():
    import argparse
    ap = argparse.ArgumentParser(
        description="智慧教育平台 无窗口登录（headless 账号密码 / 凭据文件 / 终端输入）")
    ap.add_argument("--token-file", default="./smartedu_token.txt")
    ap.add_argument("--profile", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", ".edge_profile"))
    ap.add_argument("--user", help="手机号/邮箱/工号@组织代码")
    ap.add_argument("--password", help="密码（建议用环境变量或终端交互，避免留在命令历史）")
    ap.add_argument("--cred-file", default=DEFAULT_CRED_FILE,
                    help=f"凭据文件路径，默认 {DEFAULT_CRED_FILE}")
    ap.add_argument("--save-credential", action="store_true",
                    help="登录成功后把账号密码保存到凭据文件（明文，慎用）")
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--captcha-dir", default=None, help="需要验证码时截图的保存目录")
    args = ap.parse_args()

    ok, info = acquire_headless(
        args.token_file, args.profile, args.user, args.password,
        cred_file=args.cred_file, timeout=args.timeout,
        save_cred=args.save_credential, captcha_dir=args.captcha_dir,
    )
    if ok:
        at = info.get("access_token", "")
        print(f"[login] ✅ token 已保存 -> {os.path.abspath(args.token_file)}")
        print(f"[login] access_token: {at[:16]}...（长度 {len(at)}）")
        print(f"[login] mac_key: {'有' if info.get('mac_key') else '无（视频下载需要）'}")
        print("[login] 登录态已留在 profile，后续过期可无感续期。")
        return 0

    reason = info.get("reason")
    print(f"[login] ❌ 登录未完成（{reason}）")
    msg = info.get("message")
    if msg:
        print(f"[login] {msg}")
    if info.get("captcha_image"):
        print(f"[login] 页面截图：{info['captcha_image']}")
    if info.get("page_text"):
        print(f"[login] 页面提示：{info['page_text']}")
    return 1 if reason != "no_credential" else 3


if __name__ == "__main__":
    sys.exit(main())
