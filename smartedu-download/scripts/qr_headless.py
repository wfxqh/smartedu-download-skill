#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
智慧教育平台 —— 无窗口扫码登录（终端二维码）

为什么用它
----------
实测平台登录页（auth.smartedu.cn/uias/login）的密码登录在提交后会弹**滑块验证码**
（#captcha-container），无头环境无法可靠通过；而**扫码登录没有任何验证码**，
确认一次即可拿到登录态。因此对无图形界面的环境，扫码是最稳的自动化路径：

  1. 无头打开登录页，点右上角「二维码」切换到扫码模式
  2. 提取 160×160 的二维码 canvas → 保存 PNG + 在终端用半块字符渲染
  3. 手机「智慧教育 / 智慧中小学」APP 扫码确认
  4. 轮询登录态，拿到 access_token + mac_key 写入 token 文件
  5. 登录 Cookie 留在 profile，后续 `refresh` 可无感续期

终端直接扫字符二维码对字体/行高敏感；若扫不出，用同一命令保存的 PNG 扫（路径会打印）。

用法：
  python qr_headless.py --token-file ./smartedu_token.txt
  python qr_headless.py --token-file ./smartedu_token.txt --qr-width 64 --timeout 180
  python qr_headless.py --qr-png ./qr.png --no-terminal   # 只存图，不打印字符
"""

import argparse
import base64
import io
import os
import sys
import time

AUTH_URL = "https://auth.smartedu.cn/uias/login"
HOME_URL = "https://basic.smartedu.cn/"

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

JS_QR_CANVAS = """
() => {
  const c = document.querySelector('.flx_pas_vcode canvas')
         || document.querySelector('canvas');
  if (!c) return null;
  try { return c.toDataURL('image/png'); } catch (e) { return null; }
}
"""


def _extract(dump_list):
    if not isinstance(dump_list, list):
        return None, ""
    for item in dump_list:
        if isinstance(item, dict) and item.get("access_token"):
            at = item["access_token"]
            if len(at) > 10:
                return at, item.get("mac_key", "") or ""
    return None, ""


def render_terminal(png_bytes, cols=64):
    """把二维码 PNG 渲染成 Unicode 半块字符（每字符=1×2 像素）。"""
    try:
        from PIL import Image
    except ImportError:
        return ""
    try:
        img = Image.open(io.BytesIO(png_bytes)).convert("L")
    except Exception:
        return ""

    # 裁掉白边（二维码自带 quiet zone，这里保留 1 模块宽度的边以免扫不出）
    w, h = img.size
    px = img.load()
    minx, miny, maxx, maxy = w, h, 0, 0
    for y in range(h):
        for x in range(w):
            if px[x, y] < 200:
                minx, miny = min(minx, x), min(miny, y)
                maxx, maxy = max(maxx, x), max(maxy, y)
    if maxx > minx and maxy > miny:
        pad = max(2, (maxx - minx) // 40)
        img = img.crop((max(0, minx - pad), max(0, miny - pad),
                        min(w, maxx + 1 + pad), min(h, maxy + 1 + pad)))

    # 每字符 1×2 像素 → 高度取偶数
    width = max(24, min(int(cols), 100))
    height = max(2, int(round(img.size[1] * width / img.size[0] / 2)) * 2)
    img = img.resize((width, height), Image.LANCZOS)
    px = img.load()
    lines = []
    for y in range(0, height, 2):
        row = []
        for x in range(width):
            top = px[x, y] < 140
            bot = px[x, y + 1] < 140
            row.append("█" if top and bot else ("▀" if top else ("▄" if bot else " ")))
        lines.append("".join(row))
    return "\n".join(lines)


def acquire_by_qr(token_file, profile_dir, timeout=180, qr_png=None,
                  qr_width=64, print_terminal=True, log=print,
                  skip_reuse_check=False, fast=True):
    """无头扫码登录。返回 {"ok":bool, "access_token","mac_key","reason","message",
    "qr_png","qr_text"}。

    skip_reuse_check=True：调用方（token_manager）已确认本机无登录态时跳过
    「先访问首页看看有没有登录态」这一步，省掉一次导航 + 1.5s 等待。
    fast=True：拦截图片/字体/媒体类请求，只保留页面骨架与 XHR（二维码是 canvas 绘制，
    不依赖任何图片资源），首屏时间约减半。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"ok": False, "reason": "no_playwright",
                "message": "未安装 playwright，请执行：pip install playwright"}

    profile = os.path.abspath(os.path.expanduser(profile_dir))
    os.makedirs(profile, exist_ok=True)

    pw = ctx = None
    try:
        pw = sync_playwright().start()
        try:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=profile, channel="msedge", headless=True,
                args=["--disable-blink-features=AutomationControlled",
                      "--no-first-run", "--no-default-browser-check",
                      "--disable-background-networking", "--disable-component-update",
                      "--disable-default-apps", "--disable-sync", "--no-pings"],
                no_viewport=True)
        except Exception as e:
            return {"ok": False, "reason": "launch_failed", "message": str(e)}

        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # 登录页只需要 HTML + CSS + JS + XHR；图片/字体/媒体一律不发请求，首屏明显更快
        if fast:
            try:
                page.route("**/*", lambda route: (
                    route.abort() if route.request.resource_type in ("image", "media", "font")
                    else route.continue_()))
            except Exception:
                pass

        # 已有登录态直接复用（调用方已探测过时可跳过）
        if not skip_reuse_check:
            try:
                page.goto(HOME_URL, wait_until="domcontentloaded", timeout=15000)
                # 用轮询代替固定 1.5s：token 存在时通常 200~400ms 就能读到
                d = time.time() + 2.5
                while time.time() < d:
                    at, mk = _extract(page.evaluate(JS_DUMP_AUTH))
                    if at:
                        log("[qr] 持久化 profile 已有登录态，直接复用")
                        return {"ok": True, "access_token": at, "mac_key": mk, "reused": True}
                    page.wait_for_timeout(150)
            except Exception:
                pass

        try:
            page.goto(AUTH_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            return {"ok": False, "reason": "error", "message": f"打开登录页失败：{e}"}

        # 切到扫码模式：等控件 attached 即点（不再固定 sleep 3 秒等"全部渲染"）
        try:
            page.wait_for_selector(".flx_v_codebox, [class*=v_codebox]",
                                   state="attached", timeout=20000)
        except Exception:
            return {"ok": False, "reason": "error",
                    "message": "扫码切换入口未出现（登录页结构可能已变更）"}

        switched = page.evaluate("""() => {
            const el = document.querySelector('.flx_v_codebox')
                    || document.querySelector('[class*=v_codebox]');
            if (!el) return false;
            el.click();
            return true;
        }""")
        if not switched:
            return {"ok": False, "reason": "error", "message": "扫码切换点击失败"}

        # 等二维码 canvas 出图（150ms 轮询；旧实现 1s 轮询平均多等 500ms）
        data_url = None
        deadline = time.time() + 20
        while time.time() < deadline:
            data_url = page.evaluate(JS_QR_CANVAS)
            if data_url and len(data_url) > 2000:   # 过短说明还是空白 canvas
                break
            data_url = None
            page.wait_for_timeout(150)
        if not data_url:
            return {"ok": False, "reason": "error",
                    "message": "已切换扫码模式，但未取到二维码 canvas"}
        png = base64.b64decode(data_url.split(",", 1)[1])

        out_png = os.path.abspath(qr_png) if qr_png else os.path.join(
            os.path.expanduser("~"), ".workbuddy", "smartedu_qr.png")
        try:
            os.makedirs(os.path.dirname(out_png), exist_ok=True)
            with open(out_png, "wb") as f:
                f.write(png)
        except Exception:
            out_png = ""

        qr_text = render_terminal(png, cols=qr_width) if print_terminal else ""

        log("")
        log("=" * 62)
        log("请用「智慧教育」或「智慧中小学」APP 扫描下面的二维码登录")
        log(f"有效时间约 3 分钟；二维码图片：{out_png or '（保存失败）'}")
        log("=" * 62)
        if qr_text:
            print(qr_text, flush=True)
        log("=" * 62)
        log("等待扫码确认…（扫码后在手机上点确认）")

        # 轮询登录态
        deadline = time.time() + max(30, int(timeout))
        while time.time() < deadline:
            at, mk = _extract(page.evaluate(JS_DUMP_AUTH))
            if at:
                log("[qr] 扫码登录成功")
                return {"ok": True, "access_token": at, "mac_key": mk,
                        "qr_png": out_png, "qr_text": qr_text}

            # 可能已跳到 basic 域，或还没跳：两种都轮询
            txt = ""
            try:
                txt = page.evaluate("() => (document.body.innerText||'')")
            except Exception:
                pass
            if txt and ("已失效" in txt or "已过期" in txt or "刷新" in txt):
                # 二维码过期 → 重新点一次刷新
                try:
                    page.click("[class*=refresh],[class*=v_codebox]", timeout=2500)
                    time.sleep(2)
                except Exception:
                    pass
            time.sleep(2)

        return {"ok": False, "reason": "timeout",
                "message": f"等待 {int(timeout)} 秒未检测到扫码确认",
                "qr_png": out_png, "qr_text": qr_text}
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


def main():
    ap = argparse.ArgumentParser(description="智慧教育平台 无窗口扫码登录（终端二维码）")
    ap.add_argument("--token-file", default="./smartedu_token.txt")
    ap.add_argument("--profile", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", ".edge_profile"))
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--qr-width", type=int, default=64, help="终端二维码宽度（字符数）")
    ap.add_argument("--qr-png", default=None, help="二维码 PNG 保存路径")
    ap.add_argument("--no-terminal", action="store_true", help="不在终端打印字符二维码")
    args = ap.parse_args()

    res = acquire_by_qr(args.token_file, args.profile, timeout=args.timeout,
                        qr_png=args.qr_png, qr_width=args.qr_width,
                        print_terminal=not args.no_terminal)
    if res.get("ok"):
        from token_manager import save_token
        save_token(args.token_file, res["access_token"], res.get("mac_key", ""))
        at = res["access_token"]
        print(f"[qr] ✅ token 已保存 -> {os.path.abspath(args.token_file)}")
        print(f"[qr] access_token: {at[:16]}...（长度 {len(at)}）")
        print(f"[qr] mac_key: {'有' if res.get('mac_key') else '无'}")
        return 0
    print(f"[qr] ❌ 登录未完成（{res.get('reason')}）：{res.get('message')}")
    if res.get("qr_png"):
        print(f"[qr] 二维码图片：{res['qr_png']}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
