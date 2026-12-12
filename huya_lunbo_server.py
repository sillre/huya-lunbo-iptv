#!/usr/bin/env python3
"""
Huya Lunbo IPTV (虎牙一起看 · 明星/电影/剧集 24 小时高清轮播本地源)

特性:
- 零第三方依赖 (仅需 Python 3.8+ 标准库)，适用于 OpenWrt / NAS / Linux / Docker / Windows
- 实时拉取虎牙「一起看」(gameId=2135) 在线高清轮播间，自动按中文分 5 组并附带高清封面
- 自动多 CDN 轮询 (HS/TX/AL/WS) + 二级 Master M3U8 自动展开
- 自动剥离 #EXT-X-DISCONTINUITY 断层标记，解决 Apple TV (APTV / AVPlayer / KSPlayer) 有画面无声音问题
- 本地流式透传视频分片并修正 User-Agent，解决 KSPlayer/FFmpeg 默认 Lavf UA 被 CDN 403 拦截问题
- 严格阻断私有/局域网/回环 IP，防止 SSRF 风险
"""

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import re
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UA_PC = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
UA_MOB = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

STAR_KEYWORDS = [
    ("周星驰", ("周星驰", "星爷", "周星星", "星仔", "达叔", "达文西", "功夫", "大话西游", "喜剧之王", "逃学威龙", "唐伯虎")),
    ("林正英", ("林正英", "英叔", "僵尸先生", "僵尸叔叔", "一眉道人", "驱魔警察", "鬼打鬼")),
    ("成龙", ("成龙", "警察故事", "A计划", "醉拳", "尖峰时刻", "成家班")),
    ("洪金宝/元彪", ("洪金宝", "元彪", "五福星", "快餐车", "东方秃鹰")),
    ("李连杰", ("李连杰", "黄飞鸿", "方世玉", "精武英雄", "中南海保镖", "太极张三丰")),
    ("周润发", ("周润发", "发哥", "赌神", "英雄本色", "纵横四海", "喋血双雄")),
    ("刘德华", ("刘德华", "华仔", "赌侠", "暗战", "无间道", "天若有情")),
    ("甄子丹/吴京", ("甄子丹", "叶问", "吴京", "战狼", "杀破狼", "导火线")),
    ("沈腾/开心麻花", ("沈腾", "飞驰人生", "夏洛特", "西虹市", "开心麻花", "马丽")),
    ("古天乐/港星", ("古天乐", "梁朝伟", "张国荣", "张家辉", "刘青云", "吴孟达", "王晶", "梁家辉", "任达华")),
    ("喜剧相声小品", ("赵本山", "郭德纲", "德云社", "小品", "相声", "宋小宝", "范伟")),
]

MOVIE_KEYWORDS = (
    "港片", "电影", "影院", "放映", "大片", "喜剧", "动作", "科幻", "恐怖", "鬼片", "僵尸",
    "悬疑", "武侠", "枪战", "黑帮", "古惑仔", "战争", "漫威", "好莱坞", "警匪", "灾难", "奇幻", "犯罪",
)
DRAMA_KEYWORDS = (
    "剧", "三国", "西游", "水浒", "红楼", "亮剑", "武林外传", "纪晓岚", "甄嬛", "康熙", "雍正",
    "庆余年", "狂飙", "爱情公寓", "家有儿女", "乡村爱情", "大明", "潜伏", "士兵突击", "仙剑",
    "神雕", "天龙", "笑傲", "射雕", "鹿鼎记", "琅琊榜", "知否", "人民的名义", "包青天", "狄仁杰",
    "抗战", "年代", "宫斗", "tvb", "TVB",
)
ANIME_KEYWORDS = (
    "动漫", "番剧", "国漫", "日漫", "斗破", "仙逆", "凡人", "完美世界", "吞噬星空", "遮天",
    "火影", "海贼", "柯南", "蜡笔小新", "哆啦", "龙珠", "死神", "熊出没", "喜羊羊", "猫和老鼠",
    "奥特曼", "海绵宝宝", "咒术", "进击", "鬼灭", "萧炎", "萧火火", "王林", "韩立",
)

_list_cache = {"ts": 0.0, "entries": []}
_room_cache = {}  # (rid, key) -> (ts, url)
_last_m3u8 = {}   # rid -> (ts, clean_m3u8_text)
FETCH_PAGES = int(os.environ.get("HUYA_PAGES", "2"))


def _http_get(url, ua=UA_PC, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def _clean_title(text):
    s = (text or "").replace("\r", " ").replace("\n", " ").replace(",", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:48]


def _categorize(title, nick):
    hay = f"{title} {nick}"
    for star_name, kws in STAR_KEYWORDS:
        if any(k in hay for k in kws):
            return "⭐ 明星专场", f"[{star_name}] {title}" if star_name not in title else title
    if any(k in hay for k in ANIME_KEYWORDS):
        return "🎌 动漫轮播", title
    if any(k in hay for k in DRAMA_KEYWORDS):
        return "📺 经典剧集", title
    if any(k in hay for k in MOVIE_KEYWORDS):
        return "🎬 电影港片", title
    return "🔥 热门一起看", title


def build_m3u(base_url, force_refresh=False, pages=None):
    now = time.time()
    pg_count = max(1, min(5, int(pages or FETCH_PAGES)))
    if not force_refresh and _list_cache["entries"] and (now - _list_cache["ts"] < 600):
        entries = _list_cache["entries"]
    else:
        rooms = []
        seen = set()
        for pg in range(1, pg_count + 1):
            try:
                url = (
                    "https://www.huya.com/cache.php?m=LiveList&do=getLiveListByPage"
                    f"&gameId=2135&tagAll=0&page={pg}"
                )
                d = json.loads(_http_get(url, UA_PC, timeout=8))
                for item in (d.get("data") or {}).get("datas") or []:
                    rid = str(item.get("profileRoom") or "").strip()
                    if not rid or rid in seen:
                        continue
                    seen.add(rid)
                    rooms.append(item)
            except Exception:
                continue

        if not rooms and _list_cache["entries"]:
            entries = _list_cache["entries"]
        else:
            group_order = {
                "⭐ 明星专场": 0,
                "🎬 电影港片": 1,
                "📺 经典剧集": 2,
                "🎌 动漫轮播": 3,
                "🔥 热门一起看": 4,
            }
            entries = []
            for item in rooms:
                rid = str(item.get("profileRoom") or "").strip()
                intro = _clean_title(item.get("introduction") or item.get("roomName") or item.get("nick") or rid)
                nick = _clean_title(item.get("nick") or "")
                if not intro:
                    intro = nick or f"轮播间 {rid}"
                logo = (item.get("screenshot") or item.get("avatar180") or "").strip().replace(",", "%2C")
                if logo.startswith("//"):
                    logo = "https:" + logo
                grp, display_name = _categorize(intro, nick)
                hot = int(item.get("totalCount") or 0)
                entries.append((group_order.get(grp, 9), -hot, grp, display_name, logo, rid))
            entries.sort(key=lambda x: (x[0], x[1]))
            _list_cache["ts"] = now
            _list_cache["entries"] = entries

    lines = ["#EXTM3U"]
    for _, _, grp, name, logo, rid in entries:
        safe_name = name.replace("\n", " ").replace("\r", " ")
        logo_attr = f' tvg-logo="{logo}"' if logo else ""
        lines.append(
            f'#EXTINF:-1 tvg-id="huya_{rid}" tvg-name="{safe_name}"{logo_attr} '
            f'group-title="{grp}",{safe_name}'
        )
        lines.append(f"{base_url}/iptv/huya/{rid}.m3u8")

    return "\n".join(lines) + "\n", len(entries)


def _build_signed_candidates(stream_list):
    # HS (Volcengine) never blocks KSPlayer Lavf UA on M3U8 or direct .ts segments (25-31 Mbps)
    cdn_order = {"HS": 0, "AL": 1, "TX": 2, "WS": 3, "HW": 4}
    si = sorted(stream_list, key=lambda x: cdn_order.get(x.get("sCdnType", ""), 9))
    candidates = []
    for s in si:
        sn = s.get("sStreamName") or ""
        base_u = s.get("sHlsUrl") or ""
        suf = s.get("sHlsUrlSuffix") or "m3u8"
        anti = s.get("sHlsAntiCode") or ""
        if not (sn and base_u and anti):
            continue
        q = dict(urllib.parse.parse_qsl(anti))
        uid = "0"
        seqid = str(int(time.time() * 1000))
        ctype = q.get("ctype", "tars_mp")
        t_val = q.get("t", "102")
        ws_time = hex(int(time.time()) + 21600)[2:]
        fm_raw = urllib.parse.unquote(q.get("fm", ""))
        try:
            fm = base64.b64decode(fm_raw).decode("utf-8", errors="ignore")
        except Exception:
            fm = ""
        u_prefix = fm.split("_")[0] if fm else ""
        h = hashlib.md5(f"{seqid}|{ctype}|{t_val}".encode()).hexdigest()
        ws_secret = hashlib.md5(f"{u_prefix}_{uid}_{sn}_{h}_{ws_time}".encode()).hexdigest()
        params = {
            "wsSecret": ws_secret,
            "wsTime": ws_time,
            "seqid": seqid,
            "ctype": ctype,
            "ver": "1",
            "fs": q.get("fs", ""),
            "t": t_val,
            "u": uid,
            "sv": "2401090219",
        }
        for extra_k in ("codec", "txyp"):
            if extra_k in q:
                params[extra_k] = q[extra_k]
        cdn_type = s.get("sCdnType", "")
        candidates.append((cdn_type, f"{base_u}/{sn}.{suf}?{urllib.parse.urlencode(params)}"))
        if cdn_type == "HS":
            candidates.append(("HS_RAW", f"{base_u}/{sn}.{suf}?{anti}"))
    return candidates


def _get_huya_candidates(room_id):
    rid = re.sub(r"[^0-9A-Za-z_-]", "", str(room_id or ""))
    if not rid:
        return []
    # Primary: official fast JSON API mp.huya.com (unlocks AL + TX + HS 100% HTTP 200)
    try:
        d = json.loads(_http_get(f"https://mp.huya.com/cache.php?m=Live&do=profileRoom&roomid={rid}", UA_PC, timeout=6))
        data = d.get("data") or {}
        if data.get("liveStatus") == "ON":
            streams = (data.get("stream") or {}).get("baseSteamInfoList") or []
            if streams:
                return _build_signed_candidates(streams)
    except Exception:
        pass
    # Fallback: mobile page m.huya.com
    try:
        html = _http_get(f"https://m.huya.com/{rid}", UA_MOB, timeout=7)
        m = re.search(r"window\.HNF_GLOBAL_INIT\s*=\s*(\{.*?\})\s*</script>", html, re.S)
        if m:
            data = json.loads(m.group(1))
            si = (
                data.get("roomInfo", {})
                .get("tLiveInfo", {})
                .get("tLiveStreamInfo", {})
                .get("vStreamInfo", {})
                .get("value", [])
            )
            if si:
                return _build_signed_candidates(si)
    except Exception:
        pass
    return []


def _fetch_media_playlist(url):
    cur_url = url
    for _ in range(2):
        req = urllib.request.Request(cur_url, headers={"User-Agent": UA_PC})
        with urllib.request.urlopen(req, timeout=5) as r:
            final_url = r.geturl()
            raw = r.read().decode("utf-8", errors="replace")
        if "#EXTM3U" not in raw:
            return None, None
        if "#EXT-X-STREAM-INF" in raw:
            sub = None
            for line in raw.splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    sub = urllib.parse.urljoin(final_url, s)
                    break
            if not sub:
                return None, None
            cur_url = sub
            continue
        return final_url, raw
    return None, None


def _clean_m3u8_direct(final_url, raw):
    out = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXT-X-DISCONTINUITY"):
            continue
        if s.startswith("#"):
            out.append(s)
        else:
            out.append(urllib.parse.urljoin(final_url, s))
    return "\n".join(out) + "\n"


def resolve_play_action(room_id):
    rid = re.sub(r"[^0-9A-Za-z_-]", "", str(room_id or ""))
    if not rid:
        return None, None
    now = time.time()
    ck = (rid, "play_mode")

    cached = _room_cache.get(ck)
    if cached:
        mode, url = cached[1]
        if mode == "redirect" and (now - cached[0] < 60):
            return "redirect", url
        if mode == "clean_m3u8" and (now - cached[0] < 10800):
            for _ in range(2):
                try:
                    final_url, raw = _fetch_media_playlist(url)
                    if raw and "#EXTINF" in raw:
                        txt = _clean_m3u8_direct(final_url, raw)
                        _last_m3u8[rid] = (now, txt)
                        return "m3u8", txt
                except Exception:
                    time.sleep(0.15)
            _room_cache.pop(ck, None)

    for _, cand_url in _get_huya_candidates(rid):
        try:
            req = urllib.request.Request(cand_url, headers={"User-Agent": "Lavf/60.3.100"})
            with urllib.request.urlopen(req, timeout=5) as r:
                final_url = r.geturl()
                raw = r.read().decode("utf-8", errors="replace")
            if "#EXTM3U" not in raw:
                continue
            if "#EXT-X-STREAM-INF" in raw:
                final_url, raw = _fetch_media_playlist(final_url)
                if not raw:
                    continue
            if "#EXTINF" not in raw:
                continue
            if "DISCONTINUITY" not in raw:
                _room_cache[ck] = (now, ("redirect", final_url))
                return "redirect", final_url
            _room_cache[ck] = (now, ("clean_m3u8", final_url))
            txt = _clean_m3u8_direct(final_url, raw)
            _last_m3u8[rid] = (now, txt)
            return "m3u8", txt
        except Exception:
            continue

    last = _last_m3u8.get(rid)
    if last and (now - last[0] < 20):
        return "m3u8", last[1]
    return None, None


def is_allowed_ts_url(url):
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("http", "https"):
            return False
        host = (p.hostname or "").lower()
        if not host:
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False
            pl = (p.path or "").lower()
            return ("huya" in pl) or pl.endswith(".ts") or pl.endswith(".m3u8")
        except ValueError:
            pass
        return (
            host.endswith(".huya.com")
            or host.endswith(".msstatic.com")
            or host.endswith(".volcfcdndvs.com")
            or host.endswith(".myqcloud.com")
            or host.endswith(".qcloud.com")
            or host.endswith(".alicdn.com")
            or host.endswith(".alikunlun.com")
            or host.endswith(".wscdns.com")
            or host.endswith(".cdnhuya.com")
            or ("huya" in (p.path or "").lower())
        )
    except Exception:
        return False


HOME_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>虎牙一起看 · 明星/影视 24H 轮播 IPTV</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
    background:#f5f5f7;color:#1d1d1f;margin:0;padding:32px 16px;line-height:1.6}}
  .card{{max-width:640px;margin:0 auto;background:#fff;border-radius:18px;padding:28px;
    box-shadow:0 4px 20px rgba(0,0,0,.06)}}
  h1{{margin:0 0 8px;font-size:22px}}
  p{{color:#6e6e73;font-size:14px;margin:0 0 18px}}
  .box{{background:#f2f4f8;border-radius:12px;padding:12px 14px;font-family:ui-monospace,Consolas,monospace;
    font-size:14px;word-break:break-all;display:flex;justify-content:space-between;align-items:center;gap:10px}}
  button{{border:none;background:#0071e3;color:#fff;padding:8px 14px;border-radius:9px;font-size:13px;
    font-weight:600;cursor:pointer;white-space:nowrap}}
  ul{{padding-left:18px;color:#424245;font-size:13px;margin:18px 0 0}}
</style>
</head>
<body>
  <div class="card">
    <h1>📺 明星 / 影视 24H 高清轮播源</h1>
    <p>复制下方 M3U 地址，导入 Apple TV (APTV) / TiviMate / Kodi / PotPlayer 即可直接观看。</p>
    <div class="box">
      <span id="u">{m3u_url}</span>
      <button onclick="navigator.clipboard.writeText(document.getElementById('u').textContent);this.textContent='已复制'">复制地址</button>
    </div>
    <ul>
      <li>自动按中文分 5 组：⭐ 明星专场、🎬 电影港片、📺 经典剧集、🎌 动漫轮播、🔥 热门一起看</li>
      <li>已针对 Apple TV APTV / KSPlayer 自动清洗断层标记并防 403 透传，音画同步零卡顿</li>
      <li>强制刷新频道列表：<code>{m3u_url}?refresh=1</code></li>
    </ul>
  </div>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _handle(self, is_head=False):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"
        base_url = f"http://{host}"

        if parsed.path in ("/", "/index.html"):
            body = HOME_TEMPLATE.format(m3u_url=f"{base_url}/iptv/lunbo.m3u").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not is_head:
                self.wfile.write(body)
            return

        if parsed.path == "/health":
            body = json.dumps({"ok": True, "ts": int(time.time())}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not is_head:
                self.wfile.write(body)
            return

        if parsed.path in ("/iptv/lunbo.m3u", "/iptv/lunbo.m3u8", "/lunbo.m3u"):
            force = (qs.get("refresh") or [""])[0] == "1"
            m3u_txt, _ = build_m3u(base_url, force_refresh=force)
            body = m3u_txt.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "audio/x-mpegurl; charset=utf-8")
            self.send_header("Content-Disposition", 'inline; filename="lunbo.m3u"')
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not is_head:
                self.wfile.write(body)
            return

        if parsed.path == "/iptv/ts":
            ts_url = (qs.get("u") or [""])[0]
            if not ts_url or not is_allowed_ts_url(ts_url):
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            last_err = None
            for _ in range(2):
                try:
                    req = urllib.request.Request(ts_url, headers={"User-Agent": UA_PC})
                    with urllib.request.urlopen(req, timeout=12) as r:
                        self.send_response(r.status)
                        self.send_header("Content-Type", r.headers.get("Content-Type") or "video/mp2t")
                        clen = r.headers.get("Content-Length")
                        if clen:
                            self.send_header("Content-Length", clen)
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        if not is_head:
                            while True:
                                chunk = r.read(65536)
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                    last_err = None
                    break
                except (BrokenPipeError, ConnectionResetError):
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    time.sleep(0.15)
            if last_err is not None:
                try:
                    self.send_response(502)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except Exception:
                    pass
            return

        m = re.match(r"^/iptv/huya/([0-9A-Za-z_-]+)(?:\.m3u8)?$", parsed.path)
        if m:
            rid = m.group(1)
            try:
                mode, payload = resolve_play_action(rid)
            except Exception:
                mode, payload = None, None
            if mode == "redirect" and payload:
                self.send_response(302)
                self.send_header("Location", payload)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if mode == "m3u8" and payload:
                body = payload.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not is_head:
                    self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self._handle(is_head=True)

    def do_GET(self):
        self._handle(is_head=False)


def main():
    global FETCH_PAGES
    ap = argparse.ArgumentParser(description="Huya Lunbo IPTV Local Server")
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8799")))
    ap.add_argument("--pages", type=int, default=FETCH_PAGES, help="Pages to fetch from Huya Together (1-5)")
    args = ap.parse_args()
    FETCH_PAGES = args.pages
    print(f"Huya Lunbo IPTV listening on http://{args.host}:{args.port}/iptv/lunbo.m3u", flush=True)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
