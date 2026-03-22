# QbitAutoScrape

qBittorrent 下载完成后自动硬链接、整理、刮削元数据（NFO + 海报），并触发 Jellyfin 刷新的全自动媒体管理管线。

## 架构

```
┌─────────────────────────────────────────────────────┐
│  NAS (e.g. Phicomm N1 / Armbian)                    │
│                                                     │
│  qBittorrent ──完成──► hook.sh (cron */10)           │
│       │                  │                          │
│       │             硬链接到分类目录                   │
│       │             (movie/anime/tvshow)             │
│       │                  │                          │
│       │            调用 Scraper API ─────────┐       │
│       ▼                                     │       │
│  .hdlink/  ← QB 下载保存路径                  │       │
│  movie/    ← 整理后的电影                     │       │
│  anime/    ← 整理后的动画/剧集                │       │
│  tvshow/   ← 整理后的电视剧                   │       │
└─────────────────────────────────┬───────────┘       │
                                  │ SSHFS              │
┌─────────────────────────────────┴───────────┐       │
│  VM (e.g. Azure / VPS)                      │◄──────┘
│                                             │
│  scraper-api (Docker, port 7879)            │
│    ├── TMDB 多策略搜索 + 智能打分             │
│    ├── 繁体→简体 fallback (opencc)           │
│    ├── 跨类型 fallback (movie↔tv)            │
│    ├── 生成 Kodi NFO + 下载海报/fanart       │
│    └── 触发 Jellyfin 刷新                    │
└─────────────────────────────────────────────┘
```

## 组件

### 1. `n1/hook.sh` — NAS 端脚本

QB 下载完成处理 + 手动刮削工具。

**自动模式**（cron 每 10 分钟）：

```bash
# crontab -e
*/10 * * * * /etc/hook/hook.sh
```

也可以配置为 qBittorrent "下载完成时运行外部程序"：

```
/etc/hook/hook.sh "%I" "%L"
```

> 注：脚本通过 QB API 轮询已完成的种子，传入的参数不影响自动模式。

**手动模式** — 从 `.hdlink` 硬链接 + 整理 + 刮削：

```bash
hook.sh -m movie "Free.Guy.2021.1080p.BluRay.x264.DTS-WiKi"
hook.sh -m tv "Anna.S01.1080p.AMZN.WEB-DL.DDP.2.0.H.264-CMCTV"
hook.sh -m tv -d tvshow "Some.Show.S01"   # 指定目标目录为 tvshow/
```

**仅刮削模式** — 对已有文件夹调用 Scraper API：

```bash
hook.sh -s movie "Fight.Club.1999"
hook.sh -s tv "Playing.Go.2025"
```

**选项：**

| 选项 | 说明 |
|------|------|
| `-m <type>` | 手动模式：从 `.hdlink` 硬链接+整理+刮削 |
| `-s <type>` | 仅刮削：对已有文件夹调用刮削 API |
| `-d <dir>` | 指定目标分类目录（默认 movie→`movie/`，tv→`anime/`）|
| `-h` | 显示帮助 |

### 2. `scraper-api/` — TMDB 刮削 API

FastAPI 服务，接收文件夹名，自动搜索 TMDB、生成 Kodi 格式 NFO、下载海报、触发 Jellyfin 刷新。

**搜索策略（按顺序）：**

1. 英文标题 + 年份
2. 英文标题（不限年份）
3. 中文搜索（zh-CN）
4. 繁体→简体转换后搜索（via opencc，如 東瀛→东瀛）
5. 拆分中英文部分分别搜索（如 `东瀛大宝荐 Spreading in Japan`）

如果最佳匹配分数 < 15.0，自动尝试另一种类型（movie↔tv fallback）。

**API 接口：**

```
POST /scrape         # 刮削单个
POST /scrape/batch   # 批量刮削
GET  /health         # 健康检查
```

### 3. `systemd/mnt-nas.service` — SSHFS 挂载

VM 通过 SSHFS 挂载 NAS 存储，使 scraper-api 可以直接写入 NFO 和海报到 NAS。

## 部署

### 前置条件

- NAS：qBittorrent、cron、curl、jq
- VM：Docker、SSHFS 到 NAS 的连通性
- [TMDB API Key](https://www.themoviedb.org/settings/api)
- （可选）Jellyfin API Key

### 1. 部署 Scraper API（VM）

```bash
# 挂载 NAS
cp systemd/mnt-nas.service /etc/systemd/system/
# 编辑 service 文件，填入实际 NAS IP、SSH key 路径等
systemctl daemon-reload
systemctl enable --now mnt-nas.service

# 构建并运行
cd scraper-api
docker build -t scraper-api .
docker run -d --name scraper-api \
  -p 7879:7879 \
  -e TMDB_API_KEY=your_key \
  -e JELLYFIN_API_KEY=your_key \
  -e JELLYFIN_URL=http://YOUR_NAS_IP:8096 \
  -v /mnt/n1-nas:/media \
  --restart unless-stopped \
  scraper-api
```

### 2. 部署 hook.sh（NAS）

```bash
mkdir -p /etc/hook
cp n1/hook.sh /etc/hook/hook.sh
chmod +x /etc/hook/hook.sh

# 编辑配置（修改 SCRAPER_API 地址等）
vi /etc/hook/hook.sh

# 添加 cron
crontab -e
# */10 * * * * /etc/hook/hook.sh
```

### 3. 配置 qBittorrent（可选）

设置 → 下载 → 下载完成时运行外部程序：

```
/etc/hook/hook.sh "%I" "%L"
```

## 自动处理流程

1. qBittorrent 下载完成，种子保存在 `.hdlink/`
2. `hook.sh`（cron 或 QB 触发）检测到新完成的种子
3. 根据 QB 分类决定处理方式：
   - `movie` → 标准化为 `Title.Year/Title.Year.mkv`
   - `anime`/`tvshow` → 标准化为 `ShowName.Year/S01/S01E01.mkv`
   - 其他 → 直接硬链接
4. 调用 Scraper API 搜索 TMDB → 生成 NFO + 下载海报
5. 触发 Jellyfin 媒体库刷新

## 目录结构示例

```
/mnt/nas/
├── .hdlink/                    # QB 下载原始文件
│   ├── Movie.2024.2160p.WEB-DL.../
│   └── Show.S01.1080p.../
├── movie/                      # 整理后的电影
│   └── Movie.2024/
│       ├── Movie.2024.mkv
│       ├── Movie.2024.nfo      # ← scraper-api 生成
│       ├── poster.jpg           # ← scraper-api 下载
│       └── fanart.jpg
├── anime/                      # 整理后的动画/剧集
│   └── Show.2024/
│       └── S01/
│           ├── S01E01.mkv
│           ├── S01E02.mkv
│           └── tvshow.nfo
└── tvshow/
```

## License

MIT
