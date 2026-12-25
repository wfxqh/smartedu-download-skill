#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
独立内嵌登录窗口（pywebview 内嵌官方通行证登录页；账号密码 + 扫码，双入口显性可见）

背景与动机
----------
原实现直接加载登录页，但平台把「扫码登录」藏在登录框右上角一个 30×30 的小图标里
（`.flx_v_codebox`），用户极易忽略；而密码登录提交后还会弹滑块验证码。
用户要求：两种方式都要**显性**，不能因为布局被藏起来。

实现
----
  - 窗口加载 `https://auth.smartedu.cn/uias/login`（官方通行证页）
  - 通过 `evaluate_js` 在页面顶部注入一条**固定横幅**：两个大按钮
    「账号密码登录」「扫码登录」，当前模式高亮；点击即切换官方页面内部状态
  - 横幅高 56px、固定定位、高对比度，不遮挡居中的登录卡片
  - 窗口尺寸按页面真实内容**自适应放大**（受屏幕限制），并对登录卡片做等比缩放兜底，
    解决「登录框显示不全 / 下半部分被裁掉」的问题
  - 登录成功后读取 localStorage 的 NdAuth access_token + mac_key

依赖：pip install pywebview（可选；Windows 自动用内置 WebView2。未安装时自动回退 Playwright 窗口，不会强制安装）
"""

import os
import sys
import time

AUTH_URL = "https://auth.smartedu.cn/uias/login"

# 注入显性切换条（幂等；页面重载后可重复注入）
SWITCHER_JS = r"""
(() => {
  try {
    if (document.getElementById('__sd_switcher')) {
      const pwdVisible = (() => {
        const el = document.querySelector('.flx_passw_log');
        if (!el) return true;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      })();
      const a = document.getElementById('__sd_pwd');
      const b = document.getElementById('__sd_qr');
      if (a && b) {
        a.style.background = pwdVisible ? '#ffffff' : 'rgba(255,255,255,.16)';
        a.style.color = pwdVisible ? '#0b57d0' : '#ffffff';
        b.style.background = pwdVisible ? 'rgba(255,255,255,.16)' : '#ffffff';
        b.style.color = pwdVisible ? '#ffffff' : '#0b57d0';
      }
      return 'exists';
    }
    const bar = document.createElement('div');
    bar.id = '__sd_switcher';
    bar.style.cssText = [
      'position:fixed','top:0','left:0','right:0','height:56px','z-index:2147483647',
      'display:flex','align-items:center','gap:10px','padding:0 14px',
      'background:#0b57d0','color:#fff','box-shadow:0 2px 10px rgba(0,0,0,.22)',
      'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif',
      'box-sizing:border-box','pointer-events:auto'
    ].join(';');

    const title = document.createElement('div');
    title.textContent = '智慧教育平台登录';
    title.style.cssText = 'font-size:15px;font-weight:600;margin-right:auto;white-space:nowrap';

    const mk = (id, text) => {
      const b = document.createElement('button');
      b.id = id; b.type = 'button'; b.textContent = text;
      b.style.cssText = [
        'border:0','border-radius:8px','padding:9px 16px','font-size:14px',
        'font-weight:600','cursor:pointer','white-space:nowrap',
        'transition:background .15s,color .15s'
      ].join(';');
      return b;
    };
    const pwd = mk('__sd_pwd', '账号密码登录');
    const qr  = mk('__sd_qr',  '扫码登录');

    const isPwd = () => {
      const el = document.querySelector('.flx_passw_log');
      if (!el) return true;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    };
    const toggle = () => {
      const box = document.querySelector('.flx_v_codebox')
               || document.querySelector('[class*=v_codebox]');
      if (box) box.click();
    };
    pwd.onclick = () => { if (!isPwd()) toggle(); };
    qr.onclick  = () => { if (isPwd()) toggle(); };

    bar.appendChild(title);
    bar.appendChild(pwd);
    bar.appendChild(qr);
    document.body.appendChild(bar);

    // 给页面顶部留出横幅高度：用 body padding 而不是插入占位 div
    // （原实现 insertBefore 一个 56px 的 div，遇到 body 为 flex/绝对定位布局时会把卡片整体顶出可视区）
    try {
      document.documentElement.style.scrollPaddingTop = '56px';
      document.body.style.paddingTop = '56px';
      document.body.style.boxSizing = 'border-box';
      // 平台登录页常给 html/body 设 height:100% + overflow:hidden，窗口小的时候直接裁掉下半部分
      document.documentElement.style.overflow = 'auto';
      document.body.style.overflow = 'auto';
      document.documentElement.style.height = 'auto';
      document.body.style.minHeight = '100%';
      const sp = document.getElementById('__sd_spacer');
      if (sp) sp.remove();
    } catch (e) {}
    return 'injected';
  } catch (e) { return 'err:' + e; }
})()
"""

# 自适应窗口：登录页按固定尺寸设计（常见 1200×800 画布 + 居中卡片），
# 窗口小于画布时卡片会被裁切。这里测量真实内容尺寸并回报给 Python 端调整窗口，
# 若已到屏幕上限则对卡片做等比缩放，保证「登录框完整可见」。
FIT_JS = r"""
(() => {
  try {
    const doc = document.documentElement, body = document.body;
    let w = Math.max(doc.scrollWidth || 0, body ? body.scrollWidth : 0, window.innerWidth);
    let h = Math.max(doc.scrollHeight || 0, body ? body.scrollHeight : 0, window.innerHeight);

    // 找到登录卡片，若仍超出可视区则等比缩小（不影响顶部横幅）
    const card = document.querySelector('.flx_login_box')
              || document.querySelector('.flx_passw_log')
              || document.querySelector('[class*=login_box]')
              || document.querySelector('[class*=login-box]');
    let scaled = 1;
    if (card) {
      const r = card.getBoundingClientRect();
      const availH = window.innerHeight - 56 - 24;
      const availW = window.innerWidth - 24;
      if (r.height > availH || r.width > availW) {
        scaled = Math.min(availH / r.height, availW / r.width);
        scaled = Math.max(0.6, Math.min(1, scaled));
        card.style.transformOrigin = 'top center';
        card.style.transform = 'scale(' + scaled.toFixed(3) + ')';
        h = Math.max(h, Math.ceil(r.height * scaled) + 80);
      }
    }
    return {w: Math.ceil(w), h: Math.ceil(h), scaled: scaled};
  } catch (e) { return {w: 0, h: 0, scaled: 1, err: String(e)}; }
})()
"""

# 与 token_manager.JS_DUMP_AUTH 同源：从「当前页面」LocalStorage 提取所有含 access_token 的内层对象。
JS_DUMP_AUTH = """
(() => {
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
})()
"""


def _extract_token(dump_list):
    """从 JS_DUMP_AUTH 返回的列表里挑第一个合法的 access_token + mac_key。"""
    if not isinstance(dump_list, list):
        return None, ""
    for item in dump_list:
        if isinstance(item, dict) and item.get("access_token"):
            at = item["access_token"]
            if len(at) > 10:
                return at, item.get("mac_key", "") or ""
    return None, ""


def _screen_size():
    """返回主屏可用尺寸（拿不到时退回 1366×768）。"""
    try:
        import webview
        for s in getattr(webview, "screens", []) or []:
            w, h = int(getattr(s, "width", 0)), int(getattr(s, "height", 0))
            if w > 0 and h > 0:
                return w, h
    except Exception:
        pass
    return 1366, 768


def embedded_acquire(token_file, timeout=300, width=820, height=920):
    """
    弹出工具自有的内嵌登录窗口，加载官方通行证登录页；
    顶部注入显性切换条：账号密码登录 / 扫码登录。
    窗口会按页面真实内容自动放大（受屏幕限制），并对登录卡片做等比缩放兜底，
    确保「登录框完整可见」——旧版固定 580×880 会裁掉卡片下半部分。

    返回 dict：
      {"ok": True,  "access_token": ..., "mac_key": ...}     成功
      {"ok": False, "reason": "cancelled"}                    用户关闭窗口未登录
      {"ok": False, "reason": "timeout"}                       超时

    若 pywebview 不可用，直接抛 ImportError（由调用方决定回退到 Playwright）。
    """
    import webview  # 延迟导入：未安装时由调用方捕获 ImportError

    token_file = os.path.abspath(token_file)
    result = {"ok": False, "access_token": None, "mac_key": "", "reason": ""}

    sw, sh = _screen_size()
    # 默认就给足空间：登录卡片实际高度常超过 800，580×880 必然裁切
    width = max(width, 760)
    height = min(max(height, 860), max(600, sh - 80))
    width = min(width, max(640, sw - 80))

    window = webview.create_window(
        "智慧教育平台 · 登录（顶部可切换 账号密码 / 扫码）",
        url=AUTH_URL,
        width=width,
        height=height,
        min_size=(560, 680),
    )

    def watcher(win):
        deadline = time.time() + timeout
        errors = 0
        injected_url = None
        fitted_url = None

        def fit_once(cur):
            """按当前页面真实内容尺寸调整窗口（每个 URL 只做一次）。"""
            nonlocal width, height
            try:
                info = win.evaluate_js(FIT_JS) or {}
                tw, th = int(info.get("w") or 0), int(info.get("h") or 0)
                if not tw or not th:
                    return
                sw2, sh2 = _screen_size()
                nw = min(max(width, tw + 24), max(640, sw2 - 60))
                nh = min(max(height, th + 24), max(600, sh2 - 80))
                if nw > width + 8 or nh > height + 8:
                    win.resize(nw, nh)
                    width, height = nw, nh
            except Exception:
                pass

        while time.time() < deadline:
            try:
                # 页面每次导航后横幅会丢失，按 URL 变化重新注入（幂等）
                try:
                    cur = win.get_current_url() or ""
                except Exception:
                    cur = ""
                if cur != injected_url:
                    try:
                        win.evaluate_js(SWITCHER_JS)
                        injected_url = cur
                        fitted_url = None
                        # 给布局一点时间再量尺寸
                        time.sleep(0.5)
                    except Exception:
                        pass
                if fitted_url != cur:
                    fit_once(cur)
                    fitted_url = cur

                dump = win.evaluate_js(JS_DUMP_AUTH)
                errors = 0
            except Exception:
                # 窗口被用户关闭时 evaluate_js 会持续抛异常，连续多次即判定为取消
                errors += 1
                if errors >= 3:
                    result["reason"] = "cancelled"
                    return
                time.sleep(2)
                continue

            at, mk = _extract_token(dump)
            if at:
                result["ok"] = True
                result["access_token"] = at
                result["mac_key"] = mk
                try:
                    win.destroy()
                except Exception:
                    pass
                return
            time.sleep(1.5)
        # 自然超时
        result["reason"] = "timeout"
        try:
            win.destroy()
        except Exception:
            pass

    webview.start(watcher, window)
    return result


def main():
    import argparse
    ap = argparse.ArgumentParser(description="智慧教育平台 内嵌登录窗口（扫码/密码合一）")
    ap.add_argument("--token-file", default="./smartedu_token.txt", help="token 保存路径")
    ap.add_argument("--timeout", type=int, default=300, help="等待登录的秒数，默认 300")
    args = ap.parse_args()

    try:
        res = embedded_acquire(args.token_file, timeout=args.timeout)
    except ImportError:
        print("[login_window] 未安装 pywebview。请先执行：")
        print("  pip install pywebview")
        print("（Windows 上会自动使用内置 Edge WebView2，无需额外安装浏览器）")
        return 2

    if res.get("ok"):
        # 写入 token 文件（与 token_manager 格式一致：access_token + mac_key + 时间戳）
        from token_manager import save_token
        save_token(args.token_file, res["access_token"], res.get("mac_key", ""))
        print(f"[login_window] ✅ 已获取并保存 token -> {os.path.abspath(args.token_file)}")
        print(f"[login_window] access_token: {res['access_token'][:16]}...（长度 {len(res['access_token'])}）")
        print(f"[login_window] mac_key: {'有' if res['mac_key'] else '无'}（视频下载需要）")
        return 0
    else:
        reason = res.get("reason")
        if reason == "cancelled":
            print("[login_window] 登录窗口已关闭，未获取到 token。")
        else:
            print(f"[login_window] 超时未登录（{timeout_s(args.timeout)}），未获取到 token。")
        return 1


def timeout_s(t):
    return f"{t} 秒"


if __name__ == "__main__":
    sys.exit(main())
