"""
媒体刮削 API - 传入文件夹名，自动从 TMDB/TVDB 获取元数据，生成 Kodi NFO + 海报
部署在远程 VM 上，通过 SSHFS 写入 NAS，触发 Jellyfin 刷新
"""
import os, re, json, logging, requests, xml.etree.ElementTree as ET
from xml.dom import minidom
from pathlib import Path
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Optional, List
from opencc import OpenCC

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("scraper")

# 繁简转换器 (繁体→简体)
_t2s = OpenCC('t2s')

# ========== 配置 ==========
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")
TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p"
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://YOUR_NAS_IP:8096")
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "")

MOVIE_DIR = Path(os.environ.get("MOVIE_DIR", "/media/movie"))
ANIME_DIR = Path(os.environ.get("ANIME_DIR", "/media/anime"))
TVSHOW_DIR = Path(os.environ.get("TVSHOW_DIR", "/media/tvshow"))

app = FastAPI(title="Media Scraper API", version="1.0")


class ScrapeRequest(BaseModel):
    name: str                          # 文件夹名，如 "Inception.2010.1080p.BluRay"
    media_type: str = "movie"          # "movie" 或 "tv"
    tmdb_id: Optional[int] = None      # 可选，直接指定 TMDB ID 跳过搜索
    language: str = "zh-CN"


class ScrapeResult(BaseModel):
    success: bool
    title: str = ""
    year: str = ""
    tmdb_id: int = 0
    nfo_path: str = ""
    poster_path: str = ""
    message: str = ""


def _has_cjk(text: str) -> bool:
    """检测文本是否包含CJK字符"""
    return bool(re.search(r'[\u4e00-\u9fff\u3400-\u4dbf]', text))


def _to_simplified(text: str) -> str:
    """繁体转简体，如果没有变化返回空字符串"""
    simplified = _t2s.convert(text)
    return simplified if simplified != text else ""


def _clean_title(folder_name: str) -> tuple:
    """从文件夹名提取干净的标题和年份"""
    name = folder_name
    # 提取年份（先于去标识，避免丢失上下文）
    year_match = re.search(r'[\.\(\s\-]((?:19|20)\d{2})[\.\)\s\-]', name)
    if not year_match:
        year_match = re.search(r'[\.\(\s\-]((?:19|20)\d{2})$', name)
    year = year_match.group(1) if year_match else ""
    # 去掉季/集号（S01, S01E01, Season 1 等）
    name = re.sub(r'[\.\s\-]?S\d{1,2}(E\d{1,2})?', '', name, flags=re.IGNORECASE)
    name = re.sub(r'[\.\s\-]?Season[\.\s\-]?\d{1,2}', '', name, flags=re.IGNORECASE)
    # 去掉方括号内容（如 [2006][Death Note]... → Death Note）
    bracket_match = re.findall(r'\[([^\[\]]+)\]', name)
    if bracket_match:
        # 取最长的方括号内容作为可能的标题（跳过年份和分辨率）
        candidates = [b for b in bracket_match if not re.match(r'^(19|20)\d{2}$', b) and not re.match(r'^\d+p$', b, re.I)]
        if candidates:
            name = max(candidates, key=len)
            year_match2 = re.search(r'\[((?:19|20)\d{2})\]', folder_name)
            if year_match2 and not year:
                year = year_match2.group(1)
    # 去掉常见的发布组标识
    name = re.sub(r'[\.\-]?(1080p|2160p|720p|4K|UHD|BluRay|Blu-ray|WEB-DL|REMUX|BDRip|HDRip|WEBRip|NF|AMZN|DTS|x264|x265|10bit|AAC|DD5|DDP|H\.?264|H\.?265|HEVC|AVC|FLAC|TrueHD|MA5|MA7|WiKi|MNHD|FRDS|MTeam|BeiTai|PTer|CMCT|OurTV|SMURF|NTb|VARYG|NOMA|HONE|WADU|HHWEB|CHDWEB|HDChina|HDSWEB|SubDIY|DUAL).*', '', name, flags=re.IGNORECASE)
    # 去掉年份及之后的内容作为标题
    if year:
        idx = name.find(year)
        if idx > 0:
            name = name[:idx]
    # 点/下划线转空格
    name = re.sub(r'[\._\-]', ' ', name).strip()
    return name, year


def _title_similarity(a: str, b: str) -> float:
    """标题相似度：英文用 Jaccard，中文用字符级包含度"""
    a_lower, b_lower = a.lower().strip(), b.lower().strip()
    # 简体繁体归一化后比较
    a_norm = _t2s.convert(a_lower)
    b_norm = _t2s.convert(b_lower)
    if a_norm == b_norm:
        return 1.0
    # CJK: 字符级别的包含度（短串在长串中的覆盖率）
    if _has_cjk(a) or _has_cjk(b):
        a_chars = set(a_norm)
        b_chars = set(b_norm)
        if not a_chars or not b_chars:
            return 0.0
        overlap = len(a_chars & b_chars)
        return overlap / max(len(a_chars), len(b_chars))
    # 英文: 词级别 Jaccard
    sa = set(a_lower.split())
    sb = set(b_lower.split())
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _score_result(result: dict, query_title: str, query_year: str, media_type: str) -> float:
    """给搜索结果打分，分越高越匹配"""
    score = 0.0

    # 标题相似度（比较 title 和 original_title）
    if media_type == "movie":
        titles = [result.get("title", ""), result.get("original_title", "")]
        date_str = result.get("release_date", "")
    else:
        titles = [result.get("name", ""), result.get("original_name", "")]
        date_str = result.get("first_air_date", "")

    best_sim = max(_title_similarity(query_title, t) for t in titles if t) if any(t for t in titles) else 0.0
    score += best_sim * 50  # 标题匹配最高 50 分

    # 精确标题匹配加大分（包括繁简归一化后的精确匹配）
    query_norm = _t2s.convert(query_title.lower().strip())
    for t in titles:
        if t:
            t_norm = _t2s.convert(t.lower().strip())
            if t_norm == query_norm:
                score += 30  # 精确匹配额外 30 分
                break

    # 年份匹配
    result_year = date_str[:4] if date_str else ""
    if query_year and result_year:
        if result_year == query_year:
            score += 25  # 年份精确匹配 25 分
        elif abs(int(result_year) - int(query_year)) == 1:
            score += 10  # 差一年也给点分（发行年有时有偏差）

    # 热度加一点分（避免冷门同名片排前面）
    popularity = result.get("popularity", 0)
    score += min(popularity / 10, 5)  # 最多加 5 分

    return score


def _tmdb_search_single_type(title: str, year: str, media_type: str, language: str) -> list:
    """搜索 TMDB 单一类型 - 返回 (result, score) 列表"""
    endpoint = "search/movie" if media_type == "movie" else "search/tv"
    all_results = []

    # 策略1：英文搜索 + 年份
    params = {"api_key": TMDB_API_KEY, "query": title, "language": "en-US"}
    if year and media_type == "movie":
        params["year"] = year
    elif year and media_type == "tv":
        params["first_air_date_year"] = year
    resp = requests.get(f"{TMDB_BASE}/{endpoint}", params=params, timeout=15)
    resp.raise_for_status()
    all_results.extend(resp.json().get("results", []))

    # 策略2：英文搜索不限年份（避免年份偏差导致漏掉）
    if year:
        params2 = {"api_key": TMDB_API_KEY, "query": title, "language": "en-US"}
        resp2 = requests.get(f"{TMDB_BASE}/{endpoint}", params=params2, timeout=15)
        resp2.raise_for_status()
        for r in resp2.json().get("results", []):
            if r["id"] not in {x["id"] for x in all_results}:
                all_results.append(r)

    # 策略3：中文搜索（处理中文文件夹名）
    params3 = {"api_key": TMDB_API_KEY, "query": title, "language": language}
    if year and media_type == "movie":
        params3["year"] = year
    resp3 = requests.get(f"{TMDB_BASE}/{endpoint}", params=params3, timeout=15)
    resp3.raise_for_status()
    for r in resp3.json().get("results", []):
        if r["id"] not in {x["id"] for x in all_results}:
            all_results.append(r)

    # 策略4：繁体转简体搜索（处理繁体文件夹名如 東瀛→东瀛）
    if _has_cjk(title):
        simplified = _to_simplified(title)
        if simplified:
            log.info(f"Strategy 4: trying simplified '{simplified}' (from '{title}')")
            params4 = {"api_key": TMDB_API_KEY, "query": simplified, "language": language}
            if year and media_type == "movie":
                params4["year"] = year
            resp4 = requests.get(f"{TMDB_BASE}/{endpoint}", params=params4, timeout=15)
            resp4.raise_for_status()
            for r in resp4.json().get("results", []):
                if r["id"] not in {x["id"] for x in all_results}:
                    all_results.append(r)

    # 策略5：拆分中英文分别搜索（如 "东瀛大宝荐 Spreading in Japan" → 分别搜 "东瀛大宝荐" 和 "Spreading in Japan"）
    cjk_part = re.sub(r'[^\u4e00-\u9fff\u3400-\u4dbf]+', ' ', title).strip()
    latin_part = re.sub(r'[\u4e00-\u9fff\u3400-\u4dbf]+', ' ', title).strip()
    sub_queries = set()
    if cjk_part and cjk_part != title:
        sub_queries.add(cjk_part)
        simplified_cjk = _to_simplified(cjk_part)
        if simplified_cjk:
            sub_queries.add(simplified_cjk)
    if latin_part and latin_part != title and len(latin_part) > 2:
        sub_queries.add(latin_part)
    for sq in sub_queries:
        log.info(f"Strategy 5: split search '{sq}'")
        for lang in ["zh-CN", "en-US"]:
            params5 = {"api_key": TMDB_API_KEY, "query": sq, "language": lang}
            if year and media_type == "movie":
                params5["year"] = year
            elif year and media_type == "tv":
                params5["first_air_date_year"] = year
            resp5 = requests.get(f"{TMDB_BASE}/{endpoint}", params=params5, timeout=15)
            resp5.raise_for_status()
            for r in resp5.json().get("results", []):
                if r["id"] not in {x["id"] for x in all_results}:
                    all_results.append(r)

    if not all_results:
        return []

    scored = [(r, _score_result(r, title, year, media_type)) for r in all_results]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored


# 最低可信分数阈值 - 低于此分数视为不可信匹配
MIN_CONFIDENCE_SCORE = 15.0


def _tmdb_search(title: str, year: str, media_type: str, language: str) -> tuple:
    """搜索 TMDB - 多策略搜索 + 智能打分 + 跨类型 fallback
    返回 (result_dict, actual_media_type) 或 (None, media_type)
    """
    # 先搜指定类型
    scored = _tmdb_search_single_type(title, year, media_type, language)

    best = scored[0] if scored else None
    best_score = best[1] if best else 0
    actual_type = media_type

    # Fallback: 如果没结果或分数太低，尝试另一种类型
    alt_type = "tv" if media_type == "movie" else "movie"
    if best_score < MIN_CONFIDENCE_SCORE:
        log.info(f"Primary search ({media_type}) score={best_score:.1f} < {MIN_CONFIDENCE_SCORE}, "
                 f"trying fallback as '{alt_type}'")
        alt_scored = _tmdb_search_single_type(title, year, alt_type, language)
        if alt_scored and alt_scored[0][1] > best_score:
            best = alt_scored[0]
            actual_type = alt_type
            log.info(f"Fallback ({alt_type}) found better match: "
                     f"id={best[0].get('id')} score={best[1]:.1f}")

    if not best:
        return None, media_type

    log.info(f"Best match: id={best[0].get('id')} "
             f"title='{best[0].get('title') or best[0].get('name')}' "
             f"score={best[1]:.1f} type={actual_type}")
    return best[0], actual_type


def _tmdb_detail(tmdb_id: int, media_type: str, language: str) -> dict:
    """获取 TMDB 详情"""
    endpoint = f"movie/{tmdb_id}" if media_type == "movie" else f"tv/{tmdb_id}"
    params = {"api_key": TMDB_API_KEY, "language": language, "append_to_response": "credits,external_ids"}
    resp = requests.get(f"{TMDB_BASE}/{endpoint}", params=params, timeout=15)
    resp.raise_for_status()
    return resp.json()


def _generate_movie_nfo(detail: dict) -> str:
    """生成 Kodi 格式的电影 NFO"""
    root = ET.Element("movie")
    _add_text(root, "title", detail.get("title", ""))
    _add_text(root, "originaltitle", detail.get("original_title", ""))
    _add_text(root, "sorttitle", detail.get("title", ""))
    _add_text(root, "year", str(detail.get("release_date", ""))[:4])
    _add_text(root, "plot", detail.get("overview", ""))
    _add_text(root, "tagline", detail.get("tagline", ""))
    _add_text(root, "runtime", str(detail.get("runtime", 0)))
    _add_text(root, "premiered", detail.get("release_date", ""))
    _add_text(root, "tmdbid", str(detail.get("id", "")))

    ext_ids = detail.get("external_ids", {})
    if ext_ids.get("imdb_id"):
        uniqueid = ET.SubElement(root, "uniqueid", type="imdb", default="true")
        uniqueid.text = ext_ids["imdb_id"]
    uniqueid_tmdb = ET.SubElement(root, "uniqueid", type="tmdb")
    uniqueid_tmdb.text = str(detail.get("id", ""))

    for rating_src, rating_val in [("themoviedb", detail.get("vote_average", 0))]:
        ratings = ET.SubElement(root, "ratings")
        rating_el = ET.SubElement(ratings, "rating", name=rating_src, max="10", default="true")
        _add_text(rating_el, "value", f"{rating_val:.1f}")
        _add_text(rating_el, "votes", str(detail.get("vote_count", 0)))

    for genre in detail.get("genres", []):
        _add_text(root, "genre", genre["name"])
    for country in detail.get("production_countries", []):
        _add_text(root, "country", country["name"])
    for company in detail.get("production_companies", []):
        _add_text(root, "studio", company["name"])

    credits_data = detail.get("credits", {})
    for person in credits_data.get("cast", [])[:20]:
        actor = ET.SubElement(root, "actor")
        _add_text(actor, "name", person.get("name", ""))
        _add_text(actor, "role", person.get("character", ""))
        if person.get("profile_path"):
            _add_text(actor, "thumb", f"{TMDB_IMG}/w185{person['profile_path']}")
    for person in credits_data.get("crew", []):
        if person.get("job") == "Director":
            _add_text(root, "director", person.get("name", ""))

    return _prettify(root)


def _generate_tvshow_nfo(detail: dict) -> str:
    """生成 Kodi 格式的剧集 NFO"""
    root = ET.Element("tvshow")
    _add_text(root, "title", detail.get("name", ""))
    _add_text(root, "originaltitle", detail.get("original_name", ""))
    _add_text(root, "year", str(detail.get("first_air_date", ""))[:4])
    _add_text(root, "plot", detail.get("overview", ""))
    _add_text(root, "premiered", detail.get("first_air_date", ""))
    _add_text(root, "status", detail.get("status", ""))
    _add_text(root, "tmdbid", str(detail.get("id", "")))

    ext_ids = detail.get("external_ids", {})
    if ext_ids.get("imdb_id"):
        uniqueid = ET.SubElement(root, "uniqueid", type="imdb", default="true")
        uniqueid.text = ext_ids["imdb_id"]
    if ext_ids.get("tvdb_id"):
        uniqueid = ET.SubElement(root, "uniqueid", type="tvdb")
        uniqueid.text = str(ext_ids["tvdb_id"])
    uniqueid_tmdb = ET.SubElement(root, "uniqueid", type="tmdb")
    uniqueid_tmdb.text = str(detail.get("id", ""))

    for genre in detail.get("genres", []):
        _add_text(root, "genre", genre["name"])
    for company in detail.get("production_companies", []):
        _add_text(root, "studio", company["name"])

    credits_data = detail.get("credits", {})
    for person in credits_data.get("cast", [])[:20]:
        actor = ET.SubElement(root, "actor")
        _add_text(actor, "name", person.get("name", ""))
        _add_text(actor, "role", person.get("character", ""))
        if person.get("profile_path"):
            _add_text(actor, "thumb", f"{TMDB_IMG}/w185{person['profile_path']}")

    return _prettify(root)


def _add_text(parent, tag, text):
    el = ET.SubElement(parent, tag)
    el.text = str(text) if text else ""
    return el


def _prettify(elem):
    raw = ET.tostring(elem, encoding="unicode")
    parsed = minidom.parseString(raw)
    return parsed.toprettyxml(indent="  ", encoding=None)


def _download_image(url: str, save_path: Path) -> bool:
    """下载图片"""
    try:
        resp = requests.get(url, timeout=30, stream=True)
        resp.raise_for_status()
        save_path.parent.mkdir(parents=True, exist_ok=True)
        with open(save_path, "wb") as f:
            for chunk in resp.iter_content(8192):
                f.write(chunk)
        log.info(f"Downloaded: {save_path}")
        return True
    except Exception as e:
        log.warning(f"Failed to download {url}: {e}")
        return False


def _refresh_jellyfin():
    """触发 Jellyfin 刷新媒体库"""
    if not JELLYFIN_API_KEY:
        log.warning("No Jellyfin API key, skipping refresh")
        return False
    try:
        resp = requests.post(
            f"{JELLYFIN_URL}/Library/Refresh",
            headers={"X-Emby-Token": JELLYFIN_API_KEY},
            timeout=10
        )
        log.info(f"Jellyfin refresh triggered: {resp.status_code}")
        return True
    except Exception as e:
        log.warning(f"Jellyfin refresh failed: {e}")
        return False


@app.post("/scrape", response_model=ScrapeResult)
def scrape(req: ScrapeRequest):
    """刮削单个电影或剧集"""
    if not TMDB_API_KEY:
        raise HTTPException(500, "TMDB_API_KEY not configured")

    title, year = _clean_title(req.name)
    log.info(f"Scraping: '{req.name}' → title='{title}' year='{year}' type={req.media_type}")

    # 搜索或直接用 ID
    actual_type = req.media_type
    if req.tmdb_id:
        detail = _tmdb_detail(req.tmdb_id, req.media_type, req.language)
    else:
        result, actual_type = _tmdb_search(title, year, req.media_type, req.language)
        if not result:
            return ScrapeResult(success=False, message=f"TMDB 未找到: {title} ({year})")
        if actual_type != req.media_type:
            log.info(f"Type fallback: {req.media_type} → {actual_type}")
        detail = _tmdb_detail(result["id"], actual_type, req.language)

    # 确定目标目录 - 搜索所有目录
    target_dir = None
    search_dirs = [MOVIE_DIR, ANIME_DIR, TVSHOW_DIR]

    for base_dir in search_dirs:
        candidate = base_dir / req.name
        if candidate.exists():
            target_dir = candidate
            break

    if not target_dir:
        return ScrapeResult(success=False, message=f"目录不存在: {req.name} (searched: {[str(d) for d in search_dirs]})")

    # 生成 NFO（根据实际匹配类型，而非请求类型）
    if actual_type == "movie":
        nfo_content = _generate_movie_nfo(detail)
        # 查找视频文件来命名 NFO
        video_exts = {'.mkv', '.mp4', '.avi', '.ts', '.m2ts', '.wmv', '.flv', '.mov'}
        video_file = None
        for f in target_dir.iterdir():
            if f.suffix.lower() in video_exts:
                video_file = f
                break
        if video_file:
            nfo_path = video_file.with_suffix('.nfo')
        else:
            nfo_path = target_dir / "movie.nfo"
        result_title = detail.get("title", "")
        result_year = str(detail.get("release_date", ""))[:4]
    else:
        nfo_content = _generate_tvshow_nfo(detail)
        nfo_path = target_dir / "tvshow.nfo"
        result_title = detail.get("name", "")
        result_year = str(detail.get("first_air_date", ""))[:4]

    # 写入 NFO
    with open(nfo_path, "w", encoding="utf-8") as f:
        f.write(nfo_content)
    log.info(f"NFO written: {nfo_path}")

    # 下载海报和 fanart
    poster_path = ""
    if detail.get("poster_path"):
        poster_file = target_dir / "poster.jpg"
        if _download_image(f"{TMDB_IMG}/w500{detail['poster_path']}", poster_file):
            poster_path = str(poster_file)
    if detail.get("backdrop_path"):
        fanart_file = target_dir / "fanart.jpg"
        _download_image(f"{TMDB_IMG}/w1280{detail['backdrop_path']}", fanart_file)

    # 触发 Jellyfin 刷新
    _refresh_jellyfin()

    return ScrapeResult(
        success=True,
        title=result_title,
        year=result_year,
        tmdb_id=detail.get("id", 0),
        nfo_path=str(nfo_path),
        poster_path=poster_path,
        message="OK"
    )


@app.post("/scrape/batch")
def scrape_batch(items: List[ScrapeRequest]):
    """批量刮削"""
    results = []
    for item in items:
        try:
            result = scrape(item)
            results.append(result)
        except Exception as e:
            results.append(ScrapeResult(success=False, message=str(e)))
    _refresh_jellyfin()
    return results


@app.get("/health")
def health():
    return {"status": "ok", "tmdb_key_set": bool(TMDB_API_KEY), "jellyfin_key_set": bool(JELLYFIN_API_KEY)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=7879)
