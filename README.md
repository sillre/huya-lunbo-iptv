# Huya Lunbo IPTV · 明星与影视 24 小时高清轮播本地源

一个**单文件、零第三方依赖**的 Python 本地 IPTV 订阅服务，专为 **Apple TV (APTV)**、TiviMate、Kodi、PotPlayer、VLC 等播放器打造。

实时聚合虎牙「一起看」24 小时高清轮播间，自动按中文分为 **⭐ 明星专场**（周星驰、成龙、林正英、洪金宝、李连杰、周润发、刘德华、沈腾等）、**🎬 电影港片**、**📺 经典剧集**、**🎌 动漫轮播**、**🔥 热门一起看** 5 大分组，带高清封面图。

## 为什么做这个项目？

网上常见的静态轮播 M3U 链接通常存在 3 个痛点：
1. **几小时就过期**：直播流签名时效短，静态文件很快大面积失效。
2. **公网反代晚高峰卡顿**：免费公网中转节点挤爆或绕路海外，反复缓冲。
3. **Apple TV (APTV / KSPlayer) 没声音或 403**：
   - 虎牙 CDN 会直接把 FFmpeg / KSPlayer 默认的 `Lavf` 标识拦截为 `403 Forbidden`；
   - 部分 CDN 返回的 HLS 开头带 `#EXT-X-DISCONTINUITY` 断层标记，会导致 Apple TV 播放时有画面无声音；
   - 部分腾讯 CDN 返回二级 Master M3U8 + 纯 IP 调度节点，普通播放器兼容性差。

本项目全部在本地轻量化解决：
- **零外部依赖**：仅使用 Python 3.8+ 标准库，内存占用极低（~15MB），软路由 / OpenWrt / NAS / 树莓派 / 电脑都能直接跑。
- **动态签名 + 多 CDN 容错**：自动轮询火山 / 腾讯 / 阿里 / 网宿等国内高速 CDN，自动展开二级 M3U8，永不失效、国内直连秒开。
- **专治 APTV 无声与 403**：自动清洗 `#EXT-X-DISCONTINUITY` 标记，并对 `.ts` 分片做本地防 403 透传（内置严格 SSRF 防护，屏蔽所有内网/私有 IP）。

---

## 快速开始

### 方式 1：Python 直接运行（推荐，零依赖）
```bash
python3 huya_lunbo_server.py --port 8799
```
启动后，浏览器打开 `http://<你的设备IP>:8799/` 即可看到订阅地址，或直接把下方地址导入 APTV：
```text
http://<你的设备IP>:8799/iptv/lunbo.m3u
```

### 方式 2：Docker / Docker Compose 运行
```bash
docker compose up -d
```

### 方式 3：OpenWrt 软路由开机自启
```bash
chmod +x install_openwrt.sh
./install_openwrt.sh
```

---

## APTV 导入方法（Apple TV / iPhone / iPad）
1. 在 iPhone / iPad 打开 **APTV**（开启 iCloud 同步会自动同步到 Apple TV）。
2. 添加「远程 M3U 订阅」，地址填入：
   ```text
   http://<你的设备IP>:8799/iptv/lunbo.m3u
   ```
3. 播放器设置保持默认「自动（KSPlayer 优先）」即可，音画同步秒开。
4. 如需立即拉取最新开播的轮播间，在 APTV 里下拉刷新订阅，或访问 `?refresh=1`。

## 环境变量与参数

| 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `--host` | `HOST` | `0.0.0.0` | 监听地址 |
| `--port` | `PORT` | `8799` | 监听端口 |
| `--pages` | `HUYA_PAGES` | `2` | 抓取页数（1~5，每页约 120 个轮播间） |

## 免责声明

本项目仅用于家庭内网流媒体协议学习与格式兼容研究，不存储、不分发任何视频内容，所有流媒体均来自公开直播平台页面。请遵守当地法律法规，仅限个人学习与家庭局域网内使用，请勿用于商业用途或公网分发。

## License

[MIT](./LICENSE)
