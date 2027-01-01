#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音私信 —— 浏览器通道（兜底）
常驻一个 Chromium，登录态用 dy_home_prof，出口走家宽 SOCKS5。
对外只暴露 127.0.0.1:8099，供上层通道选择器调用。

GET  /health         -> {ready, uptime, conv_count}
GET  /conversations  -> [{name, sec_uid, last_text, raw}]
GET  /messages?sec_uid=xxx&limit=20 -> [{side, text, ...}]
"""
import asyncio
import json
import os
import time
from aiohttp import web
from playwright.async_api import async_playwright

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

STEALTH = """
Object.defineProperty(navigator,'webdriver',{get:()=>undefined});
Object.defineProperty(navigator,'languages',{get:()=>['zh-CN','zh']});
window.chrome={runtime:{}};
"""

PROFILE = "/root/dy_home_prof"
PROXY = "socks5://127.0.0.1:1055"
CHROMIUM = "/usr/bin/chromium"
PORT = 8099

# 抓会话列表：昵称 + sec_uid + 最后一条消息
JS_CONV = """() => {
  const rows = [];
  const els = [...document.querySelectorAll('[class*="ConversationItemrowArea"],[class*="conversationItemrowArea"]')];
  els.forEach(el => {
    const lines = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
    let name = lines[0] || '';
    let sec = '';
    // 从 React props 里挖 toParticipantSecUserId
    const tryKeys = (obj) => {
      try {
        const s = JSON.stringify(obj);
        const m = s && s.match(/MS4wLjABAAAA[A-Za-z0-9_\\-]{20,80}/);
        return m ? m[0] : '';
      } catch (e) { return ''; }
    };
    const seen = new Set();
    let node = el;
    for (let d = 0; d < 4 && node && !sec; d++) {
      const keys = Object.keys(node).filter(k => k.startsWith('__reactProps'));
      for (const k of keys) {
        const got = tryKeys(node[k]);
        if (got && !seen.has(got)) { sec = got; break; }
      }
      node = node.parentElement;
    }
    if (!sec) {
      // 兜底：整棵子树的 props
      for (const c of el.querySelectorAll('*')) {
        const keys = Object.keys(c).filter(k => k.startsWith('__reactProps'));
        for (const k of keys) {
          const got = tryKeys(c[k]);
          if (got) { sec = got; break; }
        }
        if (sec) break;
      }
    }
    rows.push({ name, sec_uid: sec, lines });
  });
  return rows;
}"""

# 抓当前打开会话的消息（按气泡水平位置区分发送方，视口宽 1440，中线 720）
JS_MSG = """() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('[class*="MessageItemTextcontainer"]').forEach(el => {
    const r = el.getBoundingClientRect();
    if (r.width < 20 || r.height < 10) return;
    let t = '';
    const p = el.querySelector('[class*="pureText"],[class*="textInnerContent"]');
    if (p) t = (p.innerText || '').trim();
    if (!t) t = (el.innerText || '').trim();
    if (!t) return;
    const mid = Math.round(r.x + r.width / 2);
    const k = t + '|' + mid;
    if (seen.has(k)) return;
    seen.add(k);
    out.push({ text: t, mid, y: Math.round(r.y) });
  });
  return out;
}"""


class DouyinBrowser:
    def __init__(self):
        self.pw = None
        self.ctx = None
        self.page = None
        self.ready = False
        self.started_at = 0
        self.lock = asyncio.Lock()

    async def boot(self):
        self.started_at = time.time()
        self.pw = await async_playwright().start()
        self.ctx = await self.pw.chromium.launch_persistent_context(
            PROFILE,
            executable_path=CHROMIUM,
            headless=False,
            proxy={"server": PROXY},
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1440,900",
                "--lang=zh-CN",
            ],
            viewport={"width": 1440, "height": 900},
            user_agent=UA,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
        )
        await self.ctx.add_init_script(STEALTH)
        self.page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        await self.open_chat()

    async def open_chat(self):
        for attempt in range(3):
            try:
                await self.page.goto("https://www.douyin.com/chat",
                                     wait_until="domcontentloaded", timeout=90000)
                break
            except Exception as e:
                print(f"[boot] goto fail {e}", flush=True)
                await asyncio.sleep(5)
        for i in range(40):
            await asyncio.sleep(2)
            try:
                n = await self.page.evaluate(
                    "()=>document.body.innerText.split('\\n').filter(s=>s.trim()).length")
            except Exception:
                n = 0
            if n > 8:
                self.ready = True
                print(f"[boot] ready in {time.time()-self.started_at:.1f}s", flush=True)
                return True
        print("[boot] list not loaded", flush=True)
        return False

    async def conversations(self):
        async with self.lock:
            if not self.ready:
                ok = await self.open_chat()
                if not ok:
                    raise RuntimeError("list_not_loaded")
            raw = await self.page.evaluate(JS_CONV)
        # 外层容器也被匹配到，按 sec_uid 去重、优先保留有昵称和正文的
        best = {}
        for r in raw:
            sec = r.get("sec_uid") or ""
            if not sec:
                continue
            score = (1 if r.get("name") else 0) + len(r.get("lines") or [])
            if sec not in best or score > best[sec][0]:
                best[sec] = (score, r)
        out = [v[1] for v in best.values()]
        out.sort(key=lambda r: -(len(r.get("lines") or [])))
        return out

    async def open_conversation(self, sec_uid: str):
        async with self.lock:
            rows = await self.page.evaluate(JS_CONV)
            idx = None
            for i, r in enumerate(rows):
                if r.get("sec_uid") == sec_uid:
                    idx = i
                    break
            if idx is None:
                return False
            # 用坐标点开（DOM 点击容易被遮罩吞掉）
            box = await self.page.evaluate("""(i) => {
              const els=[...document.querySelectorAll('[class*="ConversationItemrowArea"],[class*="conversationItemrowArea"]')];
              const el=els[i]; if(!el) return null;
              const r=el.getBoundingClientRect();
              return {x:r.x+r.width/2, y:r.y+r.height/2};
            }""", idx)
            if not box:
                return False
            await self.page.mouse.click(box["x"], box["y"])
            await asyncio.sleep(4)
            return True

    async def messages(self, sec_uid: str, limit: int = 20):
        ok = await self.open_conversation(sec_uid)
        if not ok:
            raise RuntimeError("conversation_not_found")
        raw = await self.page.evaluate(JS_MSG)
        if not raw:
            return []
        raw.sort(key=lambda r: r["y"])
        out = []
        for r in raw:
            side = "them" if r["mid"] < 720 else "me"
            out.append({"side": side, "text": r["text"]})
        return out[-limit:]

    async def debug_dom(self, sec_uid):
        ok = await self.open_conversation(sec_uid)
        if not ok:
            return {"ok": False, "error": "conversation_not_found"}
        items = await self.page.evaluate("""() => {
          const out = [];
          const seen = new Set();
          document.querySelectorAll('*').forEach(el => {
            const r = el.getBoundingClientRect();
            if (r.x < 420 || r.width < 40 || r.height < 12 || r.height > 300) return;
            const t = (el.innerText || '').trim().replace(/\\n/g, '/').slice(0, 60);
            if (!t) return;
            const cls = String(el.className || '').slice(0, 60);
            const k = el.tagName + '#' + cls + '#' + t;
            if (seen.has(k)) return;
            seen.add(k);
            out.push({ tag: el.tagName, cls, text: t,
                       x: Math.round(r.x), y: Math.round(r.y),
                       w: Math.round(r.width), h: Math.round(r.height) });
          });
          return out.slice(0, 80);
        }""")
        return {"ok": True, "items": items}

    async def close(self):
        try:
            if self.ctx:
                await self.ctx.close()
            if self.pw:
                await self.pw.stop()
        except Exception:
            pass


DY = DouyinBrowser()


async def h_health(request):
    return web.json_response({
        "ready": DY.ready,
        "uptime": round(time.time() - DY.started_at, 1),
        "channel": "browser",
    })


async def h_conv(request):
    try:
        rows = await DY.conversations()
        return web.json_response({"ok": True, "count": len(rows), "data": rows})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=503)


async def h_msg(request):
    sec = request.query.get("sec_uid", "").strip()
    limit = int(request.query.get("limit", "20"))
    if not sec:
        return web.json_response({"ok": False, "error": "sec_uid required"}, status=400)
    try:
        msgs = await DY.messages(sec, limit)
        return web.json_response({"ok": True, "data": msgs})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=503)


async def h_debug(request):
    sec = request.query.get("sec_uid", "").strip()
    if not sec:
        return web.json_response({"ok": False, "error": "sec_uid required"}, status=400)
    try:
        r = await DY.debug_dom(sec)
        return web.json_response(r)
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=503)


async def main():
    app = web.Application()
    app.router.add_get("/health", h_health)
    app.router.add_get("/conversations", h_conv)
    app.router.add_get("/messages", h_msg)
    app.router.add_get("/debug", h_debug)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", PORT)
    await site.start()
    print(f"[http] listening 127.0.0.1:{PORT}", flush=True)
    asyncio.create_task(DY.boot())
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
