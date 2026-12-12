#!/usr/bin/env python3
"""
Huya Lunbo IPTV (虎牙一起看 · 明星/电影/剧集 24 小时高清轮播本地源)

特性:
- 零第三方依赖 (仅需 Python 3.8+ 标准库)，适用于 OpenWrt / NAS / Linux / Docker / Windows
- 实时拉取虎牙「一起看」(gameId=2135) 在线高清轮播间，自动按中文分 5 组并附带高清封面
- 通过虎牙官方 WUP 协议 (wup.huya.com getCdnTokenInfoEx) 获取 PC 客户端持久防盗链令牌，
  彻底解决匿名 HLS 20 秒限流 403、冷启动单切片 (segs=1) 与播一会断流问题
- 内置纯 Python 零依赖 FLV (H.264 + AAC) -> ISO 13818-1 标准 MPEG-TS (video/mp2t) 实时无损重封装引擎，
  自动剔除脏 ScriptData/弹幕轨，支持上游断链自动无感重连切 CDN (AL -> TX -> HS)
- 完美兼容 Apple TV (APTV 默认播放器)、TiviMate、Kodi、VLC、PotPlayer、TVBox
"""

import argparse
import base64
import hashlib
import json
import os
import random
import re
import socket
import struct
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
HYSDK_UA = "HYSDK(Windows, 30000002)_APP(pc_exe&7060000&official)_SDK(trans&2.32.3.5646)"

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
_room_meta_cache = {}  # rid -> (ts, puid, stream_list)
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


def build_m3u(base_url, force_refresh=False, pages=None, fmt="ts"):
    now = time.time()
    ext = "flv" if fmt == "flv" else "ts"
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
        lines.append(f"{base_url}/iptv/huya/{rid}.{ext}")

    return "\n".join(lines) + "\n", len(entries)


# ---------------------------------------------------------------------------
# Pure-Python Huya WUP/TARS v3 Client (getCdnTokenInfoEx) & AntiCode Signer
# ---------------------------------------------------------------------------
def _tars_head(tag, typ):
    return bytes([(tag << 4) | typ]) if tag < 15 else bytes([0xF0 | typ, tag])


def _tars_int(tag, val):
    if val == 0:
        return _tars_head(tag, 12)
    if -128 <= val <= 127:
        return _tars_head(tag, 0) + struct.pack(">b", val)
    if -32768 <= val <= 32767:
        return _tars_head(tag, 1) + struct.pack(">h", val)
    if -2147483648 <= val <= 2147483647:
        return _tars_head(tag, 2) + struct.pack(">i", val)
    return _tars_head(tag, 3) + struct.pack(">q", val)


def _tars_str(tag, s):
    b = s.encode("utf-8")
    if len(b) <= 255:
        return _tars_head(tag, 6) + bytes([len(b)]) + b
    return _tars_head(tag, 7) + struct.pack(">I", len(b)) + b


def _tars_bytes(tag, b):
    return _tars_head(tag, 13) + bytes([0]) + _tars_int(0, len(b)) + b


def _tars_struct(tag, inner):
    return _tars_head(tag, 10) + inner + bytes([0x0B])


def _tars_map(tag, items):
    return _tars_head(tag, 8) + _tars_int(0, len(items)) + b"".join(k + v for k, v in items)


def get_wup_cdn_token(stream_name, timeout=5):
    """Call http://wup.huya.com liveui.getCdnTokenInfoEx to obtain an official PC client antiCode."""
    t_id = (
        _tars_int(0, 0)
        + _tars_str(1, "")
        + _tars_str(2, "")
        + _tars_str(3, "pc_exe&7060000&official")
        + _tars_str(4, "")
        + _tars_int(5, 0)
        + _tars_str(6, "")
        + _tars_str(7, "")
    )
    req_inner = (
        _tars_str(0, "")
        + _tars_str(1, stream_name)
        + _tars_int(2, 0)
        + _tars_struct(3, t_id)
        + _tars_int(4, 66)
    )
    s_buf = _tars_map(0, [(_tars_str(0, "tReq"), _tars_bytes(1, _tars_struct(0, req_inner)))])
    pkt = (
        _tars_int(1, 3)
        + _tars_int(2, 0)
        + _tars_int(3, 0)
        + _tars_int(4, 1)
        + _tars_str(5, "liveui")
        + _tars_str(6, "getCdnTokenInfoEx")
        + _tars_bytes(7, s_buf)
        + _tars_int(8, 0)
        + _tars_map(9, [])
        + _tars_map(10, [])
    )
    payload = struct.pack(">I", len(pkt) + 4) + pkt
    req = urllib.request.Request(
        "http://wup.huya.com",
        data=payload,
        headers={
            "User-Agent": HYSDK_UA,
            "Origin": "https://m.huya.com/",
            "Referer": "https://m.huya.com/",
            "Content-Type": "application/octet-stream",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    m = re.search(rb"wsSecret=[0-9a-fA-F]{32}[^\x00-\x1f]{5,400}", raw)
    return m.group(0).decode("utf-8", errors="ignore") if m else None


def _rotl64(t):
    low = t & 0xFFFFFFFF
    return (t & ~0xFFFFFFFF) | (((low << 8) | (low >> 24)) & 0xFFFFFFFF)


def _build_anti_code(stream, presenter_uid, anti_code):
    q = dict(urllib.parse.parse_qsl(anti_code))
    if "fm" not in q or "wsTime" not in q:
        return anti_code
    ctype = q.get("ctype", "huya_pc_exe")
    platform_id = int(q.get("t") or 0)
    is_wap = (platform_id == 103)
    seq_id = presenter_uid + int(time.time() * 1000)
    secret_hash = hashlib.md5(f"{seq_id}|{ctype}|{platform_id}".encode()).hexdigest()
    convert_uid = _rotl64(presenter_uid)
    calc_uid = presenter_uid if is_wap else convert_uid
    fm_dec = urllib.parse.unquote(q["fm"])
    try:
        secret_prefix = base64.b64decode(fm_dec).decode("utf-8", errors="ignore").split("_")[0]
    except Exception:
        secret_prefix = ""
    ws_time = q["wsTime"]
    ws_secret = hashlib.md5(f"{secret_prefix}_{calc_uid}_{stream}_{secret_hash}_{ws_time}".encode()).hexdigest()
    res = {
        "wsSecret": ws_secret,
        "wsTime": ws_time,
        "seqid": str(seq_id),
        "ctype": ctype,
        "ver": "1",
        "fs": q.get("fs", ""),
        "fm": q["fm"],
        "t": str(platform_id),
    }
    if "txyp" in q:
        res["txyp"] = q["txyp"]
    if is_wap:
        ct = int((int(ws_time, 16) + random.random()) * 1000)
        uuid = str(int(((ct % 10000000000) + random.random()) * 1000 % 0xFFFFFFFF))
        res["uid"] = str(presenter_uid)
        res["uuid"] = uuid
    else:
        res["u"] = str(convert_uid)
    return urllib.parse.urlencode(res)


def _fetch_room_meta(rid, force=False):
    now = time.time()
    cached = _room_meta_cache.get(rid)
    if not force and cached and (now - cached[0] < 300):
        return cached[1], cached[2]

    try:
        d = json.loads(_http_get(f"https://mp.huya.com/cache.php?m=Live&do=profileRoom&roomid={rid}", UA_PC, timeout=6))
        data = d.get("data") or {}
        if data.get("liveStatus") == "ON":
            puid = int((data.get("liveData") or {}).get("uid") or (data.get("profileInfo") or {}).get("uid") or 0)
            streams = (data.get("stream") or {}).get("baseSteamInfoList") or []
            if streams:
                cdn_order = {"AL": 0, "TX": 1, "HS": 2, "WS": 3, "HW": 4}
                streams = sorted(streams, key=lambda x: cdn_order.get(x.get("sCdnType", ""), 9))
                _room_meta_cache[rid] = (now, puid, streams)
                return puid, streams
    except Exception:
        pass

    try:
        html = _http_get(f"https://m.huya.com/{rid}", UA_MOB, timeout=7)
        m = re.search(r"window\.HNF_GLOBAL_INIT\s*=\s*(\{.*?\})\s*</script>", html, re.S)
        if m:
            data = json.loads(m.group(1))
            t_live = data.get("roomInfo", {}).get("tLiveInfo", {})
            puid = int(t_live.get("lPresenterUid") or t_live.get("lYyid") or 0)
            streams = t_live.get("tLiveStreamInfo", {}).get("vStreamInfo", {}).get("value", [])
            if streams:
                cdn_order = {"AL": 0, "TX": 1, "HS": 2, "WS": 3, "HW": 4}
                streams = sorted(streams, key=lambda x: cdn_order.get(x.get("sCdnType", ""), 9))
                _room_meta_cache[rid] = (now, puid, streams)
                return puid, streams
    except Exception:
        pass

    return 0, []


def get_wup_flv_candidates(room_id, force_meta=False):
    rid = re.sub(r"[^0-9A-Za-z_-]", "", str(room_id or ""))
    if not rid:
        return []
    puid, streams = _fetch_room_meta(rid, force=force_meta)
    if not streams:
        return []
    stream_name = streams[0].get("sStreamName") or ""
    if not stream_name:
        return []
    token = None
    try:
        token = get_wup_cdn_token(stream_name, timeout=5)
    except Exception:
        token = None

    cands = []
    for s in streams:
        sn = s.get("sStreamName") or stream_name
        flv_u = s.get("sFlvUrl") or ""
        flv_s = s.get("sFlvUrlSuffix") or "flv"
        if not flv_u:
            continue
        raw_ac = token or (s.get("sFlvAntiCode") or "")
        if not raw_ac:
            continue
        signed_ac = _build_anti_code(sn, puid or 1460000000001, raw_ac)
        cands.append((s.get("sCdnType", "?"), f"{flv_u}/{sn}.{flv_s}?{signed_ac}&codec=264"))
    return cands


def resolve_huya_flv(room_id):
    cands = get_wup_flv_candidates(room_id)
    for _, url in cands:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": HYSDK_UA})
            with urllib.request.urlopen(req, timeout=4) as r:
                if r.status == 200 and r.read(16).startswith(b"FLV"):
                    return url
        except Exception:
            continue
    return cands[0][1] if cands else None


def _read_exact(fp, n):
    buf = bytearray()
    while len(buf) < n:
        c = fp.read(n - len(buf))
        if not c:
            return None
        buf.extend(c)
    return bytes(buf)


def open_wup_flv_stream(room_id, force_meta=False):
    cands = get_wup_flv_candidates(room_id, force_meta=force_meta)
    for cdn, url in cands:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": HYSDK_UA})
            resp = urllib.request.urlopen(req, timeout=6)
            hdr = _read_exact(resp, 13)
            if hdr and hdr.startswith(b"FLV"):
                return cdn, resp, hdr
            try:
                resp.close()
            except Exception:
                pass
        except Exception:
            continue
    return None, None, None


# ---------------------------------------------------------------------------
# Zero-Dependency Streaming FLV (H.264 + AAC) -> Standard MPEG-TS Remuxer
# ---------------------------------------------------------------------------
def _make_crc32_table():
    tbl = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (c & 0x80000000) else ((c << 1) & 0xFFFFFFFF)
        tbl.append(c)
    return tbl


_CRC32_TBL = _make_crc32_table()


def _mpeg_crc32(data):
    c = 0xFFFFFFFF
    for b in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ _CRC32_TBL[((c >> 24) ^ b) & 0xFF]
    return c


class FlvToTsRemuxer:
    """Streaming FLV (H.264 + AAC) -> ISO 13818-1 MPEG-TS (video/mp2t) remuxer."""
    PID_PAT = 0x0000
    PID_PMT = 0x1000
    PID_VID = 0x0100
    PID_AUD = 0x0101

    def __init__(self):
        self.cc = {self.PID_PAT: 0, self.PID_PMT: 0, self.PID_VID: 0, self.PID_AUD: 0}
        self.nalu_len_size = 4
        self.sps_pps = b""
        self.aac_profile = 1
        self.aac_freq_idx = 4
        self.aac_chan_cfg = 2
        self.aac_ready = False
        self.t0_ms = None
        self.base_offset_ms = 1000
        self.last_out_ms = 1000
        self.sent_pat_pmt = False
        self.last_pcr_ms = -1000
        self._pat_sec = self._build_pat()
        self._pmt_sec = self._build_pmt()

    def rebase_for_reconnect(self):
        self.base_offset_ms = self.last_out_ms + 60
        self.t0_ms = None
        self.last_pcr_ms = -1000

    def _build_pat(self):
        sec = bytes([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01,
                     0xE0 | (self.PID_PMT >> 8), self.PID_PMT & 0xFF])
        return sec + struct.pack(">I", _mpeg_crc32(sec))

    def _build_pmt(self):
        body = bytes([
            0x00, 0x01, 0xC1, 0x00, 0x00,
            0xE0 | (self.PID_VID >> 8), self.PID_VID & 0xFF,
            0xF0, 0x00,
            0x1B, 0xE0 | (self.PID_VID >> 8), self.PID_VID & 0xFF, 0xF0, 0x00,
            0x0F, 0xE0 | (self.PID_AUD >> 8), self.PID_AUD & 0xFF, 0xF0, 0x00,
        ])
        sec_len = len(body) + 4
        sec = bytes([0x02, 0xB0 | ((sec_len >> 8) & 0x0F), sec_len & 0xFF]) + body
        return sec + struct.pack(">I", _mpeg_crc32(sec))

    def _next_cc(self, pid):
        v = self.cc[pid]
        self.cc[pid] = (v + 1) & 0x0F
        return v

    def _pack_psi(self, pid, section):
        pkt = bytearray(188)
        pkt[0] = 0x47
        pkt[1] = 0x40 | ((pid >> 8) & 0x1F)
        pkt[2] = pid & 0xFF
        pkt[3] = 0x10 | self._next_cc(pid)
        pkt[4] = 0x00
        n = len(section)
        pkt[5:5 + n] = section
        for i in range(5 + n, 188):
            pkt[i] = 0xFF
        return bytes(pkt)

    def emit_pat_pmt(self):
        return self._pack_psi(self.PID_PAT, self._pat_sec) + self._pack_psi(self.PID_PMT, self._pmt_sec)

    @staticmethod
    def _encode_pts_dts(marker_bits, ts90):
        ts = ts90 & 0x1FFFFFFFF
        return bytes([
            (marker_bits << 4) | (((ts >> 30) & 0x07) << 1) | 1,
            (ts >> 22) & 0xFF,
            (((ts >> 15) & 0x7F) << 1) | 1,
            (ts >> 7) & 0xFF,
            ((ts & 0x7F) << 1) | 1,
        ])

    @staticmethod
    def _encode_pcr(pcr90):
        base = pcr90 & 0x1FFFFFFFF
        return bytes([
            (base >> 25) & 0xFF,
            (base >> 17) & 0xFF,
            (base >> 9) & 0xFF,
            (base >> 1) & 0xFF,
            ((base & 1) << 7) | 0x7E,
            0x00,
        ])

    def _packetize_pes(self, pid, pes, pcr90=None, random_access=False):
        out = bytearray()
        mv = memoryview(pes)
        pos = 0
        total = len(pes)
        first = True
        while pos < total:
            rem = total - pos
            adapt = None
            if first and (pcr90 is not None or random_access):
                flags = (0x40 if random_access else 0x00) | (0x10 if pcr90 is not None else 0x00)
                adapt = bytearray([flags])
                if pcr90 is not None:
                    adapt.extend(self._encode_pcr(pcr90))
            max_payload = 184 if adapt is None else (184 - 1 - len(adapt))
            if rem < max_payload:
                stuff = max_payload - rem
                if adapt is None:
                    if stuff == 1:
                        adapt = b""
                    else:
                        adapt = bytearray(stuff - 1)
                        adapt[0] = 0x00
                        for i in range(1, stuff - 1):
                            adapt[i] = 0xFF
                else:
                    adapt.extend(b"\xFF" * stuff)
                take = rem
            else:
                take = max_payload

            cc = self._next_cc(pid)
            b1 = (0x40 if first else 0x00) | ((pid >> 8) & 0x1F)
            b2 = pid & 0xFF
            if adapt is None:
                out.extend((0x47, b1, b2, 0x10 | cc))
            else:
                out.extend((0x47, b1, b2, 0x30 | cc, len(adapt)))
                out.extend(adapt)
            out.extend(mv[pos:pos + take])
            pos += take
            first = False
        return bytes(out)

    def _ts90(self, ts_ms):
        if self.t0_ms is None:
            self.t0_ms = ts_ms
        delta = (ts_ms - self.t0_ms) & 0xFFFFFFFF
        if delta > 0x80000000:
            delta = 0
        out_ms = self.base_offset_ms + delta
        if out_ms > self.last_out_ms:
            self.last_out_ms = out_ms
        return (out_ms * 90) & 0x1FFFFFFFF

    def feed_tag(self, tag_type, ts_ms, payload):
        if not payload:
            return b""
        if tag_type == 9:
            return self._handle_video(ts_ms, payload)
        if tag_type == 8:
            return self._handle_audio(ts_ms, payload)
        return b""

    def _handle_video(self, ts_ms, payload):
        if len(payload) < 5:
            return b""
        frame_type = (payload[0] >> 4) & 0x0F
        codec_id = payload[0] & 0x0F
        if codec_id != 7:
            return b""
        pkt_type = payload[1]
        if pkt_type == 0:
            cfg = payload[5:]
            if len(cfg) < 7:
                return b""
            self.nalu_len_size = (cfg[4] & 0x03) + 1
            num_sps = cfg[5] & 0x1F
            off = 6
            buf = bytearray()
            for _ in range(num_sps):
                if off + 2 > len(cfg):
                    break
                slen = (cfg[off] << 8) | cfg[off + 1]
                off += 2
                if off + slen > len(cfg):
                    break
                buf.extend(b"\x00\x00\x00\x01")
                buf.extend(cfg[off:off + slen])
                off += slen
            if off < len(cfg):
                num_pps = cfg[off]
                off += 1
                for _ in range(num_pps):
                    if off + 2 > len(cfg):
                        break
                    plen = (cfg[off] << 8) | cfg[off + 1]
                    off += 2
                    if off + plen > len(cfg):
                        break
                    buf.extend(b"\x00\x00\x00\x01")
                    buf.extend(cfg[off:off + plen])
                    off += plen
            if buf:
                self.sps_pps = bytes(buf)
            return b""

        if pkt_type != 1 or not self.sps_pps:
            return b""

        cts = (payload[2] << 16) | (payload[3] << 8) | payload[4]
        if cts & 0x800000:
            cts -= 0x1000000
        if cts < 0:
            cts = 0

        is_key = (frame_type == 1)
        data = payload[5:]
        nlen = len(data)
        lsz = self.nalu_len_size
        off = 0
        has_aud = False
        has_sps = False
        nalus = bytearray()
        while off + lsz <= nlen:
            sz = int.from_bytes(data[off:off + lsz], "big")
            off += lsz
            if sz <= 0 or off + sz > nlen:
                break
            nt = data[off] & 0x1F
            if nt == 9:
                has_aud = True
            elif nt == 7:
                has_sps = True
            nalus.extend(b"\x00\x00\x00\x01")
            nalus.extend(data[off:off + sz])
            off += sz
        if not nalus:
            return b""

        au = bytearray()
        if not has_aud:
            au.extend(b"\x00\x00\x00\x01\x09\xf0")
        if is_key and not has_sps:
            au.extend(self.sps_pps)
        au.extend(nalus)

        dts90 = self._ts90(ts_ms)
        pts90 = (dts90 + cts * 90) & 0x1FFFFFFFF
        if cts != 0:
            pes_hdr = (
                b"\x00\x00\x01\xE0\x00\x00\x80\xC0\x0A"
                + self._encode_pts_dts(3, pts90)
                + self._encode_pts_dts(1, dts90)
            )
        else:
            pes_hdr = b"\x00\x00\x01\xE0\x00\x00\x80\x80\x05" + self._encode_pts_dts(2, pts90)

        out = bytearray()
        if is_key or not self.sent_pat_pmt:
            out.extend(self.emit_pat_pmt())
            self.sent_pat_pmt = True
        need_pcr = is_key or (ts_ms - self.last_pcr_ms >= 40) or (ts_ms < self.last_pcr_ms)
        if need_pcr:
            self.last_pcr_ms = ts_ms
        out.extend(self._packetize_pes(self.PID_VID, pes_hdr + au, pcr90=(dts90 if need_pcr else None), random_access=is_key))
        return bytes(out)

    def _handle_audio(self, ts_ms, payload):
        if len(payload) < 3:
            return b""
        fmt = (payload[0] >> 4) & 0x0F
        if fmt != 10:
            return b""
        pkt_type = payload[1]
        if pkt_type == 0:
            cfg = payload[2:]
            if len(cfg) >= 2:
                aot = (cfg[0] >> 3) & 0x1F
                self.aac_profile = max(0, aot - 1) & 0x03
                self.aac_freq_idx = ((cfg[0] & 0x07) << 1) | ((cfg[1] >> 7) & 0x01)
                self.aac_chan_cfg = (cfg[1] >> 3) & 0x0F
                self.aac_ready = True
            return b""
        if pkt_type != 1 or not self.aac_ready or not self.sent_pat_pmt:
            return b""
        raw = payload[2:]
        flen = len(raw) + 7
        adts = bytes([
            0xFF, 0xF1,
            ((self.aac_profile & 0x03) << 6) | ((self.aac_freq_idx & 0x0F) << 2) | ((self.aac_chan_cfg >> 2) & 0x01),
            ((self.aac_chan_cfg & 0x03) << 6) | ((flen >> 11) & 0x03),
            (flen >> 3) & 0xFF,
            ((flen & 0x07) << 5) | 0x1F,
            0xFC,
        ]) + raw
        pts90 = self._ts90(ts_ms)
        plen = len(adts) + 8
        pes_hdr = b"\x00\x00\x01\xC0" + struct.pack(">H", plen if plen <= 65535 else 0) + b"\x80\x80\x05" + self._encode_pts_dts(2, pts90)
        return self._packetize_pes(self.PID_AUD, pes_hdr + adts)


def pipe_flv_to_ts(resp, remux, write_fn):
    sent = 0
    batch = bytearray()
    last_flush = time.monotonic()
    try:
        while True:
            th = _read_exact(resp, 11)
            if not th:
                return sent, False, "upstream_eof"
            tt = th[0] & 0x1F
            dsz = (th[1] << 16) | (th[2] << 8) | th[3]
            ts_ms = (th[7] << 24) | (th[4] << 16) | (th[5] << 8) | th[6]
            if dsz > 4 * 1024 * 1024:
                return sent, False, "bad_tag_size"
            body = _read_exact(resp, dsz + 4)
            if not body:
                return sent, False, "upstream_eof_body"
            pkt = remux.feed_tag(tt, ts_ms, body[:-4])
            if pkt:
                batch.extend(pkt)
                now = time.monotonic()
                if len(batch) >= 16384 or (now - last_flush) >= 0.04:
                    try:
                        write_fn(bytes(batch))
                    except (BrokenPipeError, ConnectionResetError, OSError) as ce:
                        batch.clear()
                        return sent, True, f"client_closed:{type(ce).__name__}"
                    sent += len(batch)
                    batch.clear()
                    last_flush = now
    except Exception as e:
        return sent, False, f"upstream_err:{type(e).__name__}:{e}"
    finally:
        if batch:
            try:
                write_fn(bytes(batch))
                sent += len(batch)
            except Exception:
                pass
        try:
            resp.close()
        except Exception:
            pass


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
      <li>采用虎牙官方 WUP 持久令牌 + 纯 Python 无损封装标准 HTTP-TS（video/mp2t），彻底告别 403 断流与无声</li>
      <li>强制刷新频道列表：<code>{m3u_url}?refresh=1</code>（可选 FLV 直链：<code>?fmt=flv</code>）</li>
    </ul>
  </div>
</body>
</html>"""


class FastHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True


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
            fmt = (qs.get("fmt") or ["ts"])[0]
            m3u_txt, _ = build_m3u(base_url, force_refresh=force, fmt=fmt)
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

        m = re.match(r"^/iptv/huya/([0-9A-Za-z_-]+)(?:\.(ts|flv|m3u8))?$", parsed.path)
        if m:
            rid = m.group(1)
            ext = m.group(2) or "ts"
            if ext == "flv":
                try:
                    target = resolve_huya_flv(rid)
                except Exception:
                    target = None
                if not target:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if ext == "m3u8":
                self.send_response(302)
                self.send_header("Location", f"{base_url}/iptv/huya/{rid}.ts")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if is_head:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                return

            _, resp, _ = open_wup_flv_stream(rid)
            if resp is None:
                _, resp, _ = open_wup_flv_stream(rid, force_meta=True)
            if resp is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()

            remux = FlvToTsRemuxer()
            reconnects = 0
            while True:
                _, client_closed, _ = pipe_flv_to_ts(resp, remux, self.wfile.write)
                if client_closed or reconnects >= 5:
                    break
                reconnects += 1
                remux.rebase_for_reconnect()
                time.sleep(0.3)
                _, resp, _ = open_wup_flv_stream(rid, force_meta=(reconnects >= 2))
                if resp is None:
                    break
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
    srv = FastHTTPServer((args.host, args.port), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
