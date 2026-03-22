#!/bin/sh
# ========================================================================
# hook.sh - QB 下载完成自动处理 + 手动刮削工具
# ========================================================================
# 用法:
#   自动模式 (cron 每10分钟):
#     /etc/hook/hook.sh
#
#   手动模式 - 从 .hdlink 硬链接 + 整理 + 刮削:
#     /etc/hook/hook.sh -m <type> <name_or_path>
#
#     type: movie | tv
#     name: .hdlink 下的文件夹名，或完整路径
#
#   仅刮削模式 - 对分类目录下已有的文件夹调用刮削API:
#     /etc/hook/hook.sh -s <type> <folder_name>
#
#   示例:
#     hook.sh -m movie "Free.Guy.2021.1080p.BluRay.x264.DTS-WiKi"
#     hook.sh -m tv "Anna.S01.1080p.AMZN.WEB-DL.DDP.2.0.H.264-CMCTV"
#     hook.sh -m tv -d tvshow "Some.Show.S01"   # 目标 tvshow/ 而非默认 anime/
#     hook.sh -s movie "Fight.Club.1999"          # 仅刮削, 不整理
#     hook.sh -s tv "Playing.Go.2025"
#
#   选项:
#     -m <type>   手动模式: 从 .hdlink 硬链接+整理+刮削
#     -s <type>   仅刮削: 对已有文件夹调用刮削API
#     -d <dir>    指定目标分类目录 (movie/tvshow/anime)
#                 默认: movie→movie, tv→anime
#     -h          显示帮助
# ========================================================================

set -eu

# ========== 配置 ==========
QBTORRENT_URL="http://127.0.0.1:8083/"
CATEGORY_LIST="anime,movie,tvshow,music,study,game"
DEST_ROOT="/mnt/nas"
HDLINK_DIR="/mnt/nas/.hdlink"
SCRAPER_API="http://YOUR_SCRAPER_API_HOST:7879"

COMPLETE_HASH_FILE="$(dirname "$0")/complete_hash.txt"
LOG_FILE="$(dirname "$0")/hooks.log"
VIDEO_EXTS="mkv|mp4|avi|ts|m2ts|wmv|flv|mov|rmvb"

# ========== 工具函数 ==========
log() {
    echo "$(date '+%y-%m-%d %H:%M')[$1]: $2" >>"$LOG_FILE"
}

get_torrent_info_by_hash() {
    curl -sfS "${QBTORRENT_URL%/}/api/v2/torrents/info?hashes=$1" | jq -re '.[0]'
}

format_completion_date() {
    date -d "@$1" "+%Y-%m-%d %H:%M"
}

# 从文件夹/文件名提取: 标题 年份 季号
# 输出格式: TITLE|YEAR|SEASON
parse_name() {
    _raw="$1"
    _bracket_year=$(echo "$_raw" | sed -n 's/.*\[\(1[0-9]\{3\}\|20[0-9]\{2\}\)\].*/\1/p')
    _bracket_title=$(echo "$_raw" | sed -n 's/\[[0-9]\{4\}\]\[\([^]]*\)\].*/\1/p')
    _season=$(echo "$_raw" | grep -oE '[^a-zA-Z][Ss][0-9][0-9]?' | grep -oE '[Ss][0-9]+' | head -1 | tr 'a-z' 'A-Z')
    _year=""
    if [ -n "$_bracket_year" ]; then
        _year="$_bracket_year"
    else
        _year=$(echo "$_raw" | grep -oE '[^a-zA-Z](19[0-9][0-9]|20[0-9][0-9])[^0-9]' | head -1 | grep -oE '[0-9]{4}')
        if [ -z "$_year" ]; then
            _year=$(echo "$_raw" | grep -oE '(19[0-9][0-9]|20[0-9][0-9])' | head -1)
        fi
    fi
    _title=""
    if [ -n "$_bracket_title" ]; then
        _title="$_bracket_title"
    else
        _clean="$_raw"
        _clean=$(echo "$_clean" | sed -E 's/[.-]?[Ss][0-9]{1,2}([Ee][0-9]{1,2})?//g')
        if [ -n "$_year" ]; then
            _clean=$(echo "$_clean" | sed "s/[( .]*${_year}.*//")
        else
            _clean=$(echo "$_clean" | sed -E 's/[.](1080[pi]|2160p|720p|4K|UHD|BluRay|WEB|HDTV|DVDRip).*//')
        fi
        _title=$(echo "$_clean" | sed 's/([^)]*)//g' | tr '._' ' ' | sed 's/\[//g;s/\]//g' | sed 's/^ *//;s/[. -]*$//;s/^ *//')
    fi
    echo "${_title}|${_year}|${_season}"
}

# 创建标准化电影目录: Title.Year/Title.Year.ext
organize_movie() {
    _src="$1"       # .hdlink 下的源路径
    _dest_dir="$2"  # 分类目录 (movie)
    _name="$3"      # 种子名

    _parsed=$(parse_name "$_name")
    _title=$(echo "$_parsed" | cut -d'|' -f1)
    _year=$(echo "$_parsed" | cut -d'|' -f2)

    # 构建标准目录名
    if [ -n "$_year" ]; then
        _std_name=$(echo "$_title" | tr ' ' '.')
        _std_name="${_std_name}.${_year}"
    else
        _std_name=$(echo "$_title" | tr ' ' '.')
    fi

    _target_dir="${_dest_dir}/${_std_name}"
    mkdir -p "$_target_dir"

    if [ -d "$_src" ]; then
        # 源是目录：找到视频文件，硬链接进标准目录
        for _f in "$_src"/*; do
            _fname=$(basename "$_f")
            _ext=$(echo "$_fname" | grep -oiE "\.(${VIDEO_EXTS})$" || true)
            if [ -n "$_ext" ]; then
                # 视频文件重命名为 标准名.ext
                ln "$_f" "${_target_dir}/${_std_name}${_ext}" 2>/dev/null || \
                cp -l "$_f" "${_target_dir}/${_std_name}${_ext}" 2>/dev/null || true
            else
                # 非视频文件（字幕等）原样链接
                ln "$_f" "${_target_dir}/${_fname}" 2>/dev/null || \
                cp -l "$_f" "${_target_dir}/${_fname}" 2>/dev/null || true
            fi
        done
    else
        # 源是单文件
        _ext=$(echo "$_name" | grep -oiE "\.(${VIDEO_EXTS})$" || true)
        if [ -n "$_ext" ]; then
            ln "$_src" "${_target_dir}/${_std_name}${_ext}" 2>/dev/null || \
            cp -l "$_src" "${_target_dir}/${_std_name}${_ext}" 2>/dev/null || true
        else
            ln "$_src" "${_target_dir}/${_name}" 2>/dev/null || \
            cp -l "$_src" "${_target_dir}/${_name}" 2>/dev/null || true
        fi
    fi

    log "INFO" "Movie organized: ${_target_dir}"
    echo "$_target_dir"
}

# 创建标准化剧集目录: ShowName/S01/S01E01.ext
organize_tv() {
    _src="$1"       # .hdlink 下的源路径
    _dest_dir="$2"  # 分类目录 (anime/tvshow)
    _name="$3"      # 种子名

    _parsed=$(parse_name "$_name")
    _title=$(echo "$_parsed" | cut -d'|' -f1)
    _year=$(echo "$_parsed" | cut -d'|' -f2)
    _season=$(echo "$_parsed" | cut -d'|' -f3)

    # 默认 S01
    if [ -z "$_season" ]; then
        _season="S01"
    fi

    # 构建标准名
    if [ -n "$_year" ]; then
        _show_name=$(echo "$_title" | tr ' ' '.')
        _show_dir="${_show_name}.${_year}"
    else
        _show_name=$(echo "$_title" | tr ' ' '.')
        _show_dir="${_show_name}"
    fi

    _target_base="${_dest_dir}/${_show_dir}"
    _target_season="${_target_base}/${_season}"
    mkdir -p "$_target_season"

    if [ -d "$_src" ]; then
        # 源是目录：遍历每个视频文件，提取集号
        _ep_counter=1
        for _f in $(find "$_src" -maxdepth 1 -type f | sort); do
            _fname=$(basename "$_f")
            _ext=$(echo "$_fname" | grep -oiE "\.(${VIDEO_EXTS})$" || true)
            if [ -z "$_ext" ]; then
                # 非视频文件原样链接到季目录
                ln "$_f" "${_target_season}/${_fname}" 2>/dev/null || \
                cp -l "$_f" "${_target_season}/${_fname}" 2>/dev/null || true
                continue
            fi

            # 尝试从文件名提取 S01E01 格式
            _ep_tag=$(echo "$_fname" | grep -oiE '[Ss][0-9]{1,2}[Ee][0-9]{1,2}' | head -1 | tr 'a-z' 'A-Z')
            if [ -z "$_ep_tag" ]; then
                # 尝试提取 E01 或 EP01 或 - 01
                _ep_num=$(echo "$_fname" | grep -oiE '[Ee][Pp]?([0-9]{1,3})' | head -1 | grep -oE '[0-9]+')
                if [ -z "$_ep_num" ]; then
                    # 尝试提取方括号里的数字或 " - 01" 模式
                    _ep_num=$(echo "$_fname" | grep -oE ' - ([0-9]{1,3})' | head -1 | grep -oE '[0-9]+')
                fi
                if [ -z "$_ep_num" ]; then
                    _ep_num=$_ep_counter
                fi
                _ep_tag=$(printf "${_season}E%02d" "$_ep_num")
            fi

            _new_name="${_ep_tag}${_ext}"
            ln "$_f" "${_target_season}/${_new_name}" 2>/dev/null || \
            cp -l "$_f" "${_target_season}/${_new_name}" 2>/dev/null || true
            _ep_counter=$((_ep_counter + 1))
        done
    else
        # 单文件（单集）
        _ext=$(echo "$_name" | grep -oiE "\.(${VIDEO_EXTS})$" || true)
        _ep_tag=$(echo "$_name" | grep -oiE '[Ss][0-9]{1,2}[Ee][0-9]{1,2}' | head -1 | tr 'a-z' 'A-Z')
        if [ -z "$_ep_tag" ]; then
            _ep_tag="${_season}E01"
        fi
        if [ -n "$_ext" ]; then
            ln "$_src" "${_target_season}/${_ep_tag}${_ext}" 2>/dev/null || \
            cp -l "$_src" "${_target_season}/${_ep_tag}${_ext}" 2>/dev/null || true
        fi
    fi

    log "INFO" "TV organized: ${_target_base}/${_season}"
    echo "$_target_base"
}


# 调用刮削 API
call_scraper() {
    _folder_name="$1"
    _media_type="$2"
    _result=$(curl -sf -X POST "${SCRAPER_API}/scrape" \
        -H "Content-Type: application/json" \
        -d "{\"name\": \"${_folder_name}\", \"media_type\": \"${_media_type}\"}" \
        --connect-timeout 10 --max-time 60 2>/dev/null || echo '{"success":false}')
    _success=$(echo "$_result" | jq -r '.success' 2>/dev/null || echo "false")
    _title=$(echo "$_result" | jq -r '.title' 2>/dev/null || echo "")
    _tmdb_id=$(echo "$_result" | jq -r '.tmdb_id' 2>/dev/null || echo "")
    if [ "$_success" = "true" ]; then
        log "INFO" "Scraped: ${_folder_name} -> ${_title} (tmdb:${_tmdb_id})"
        echo "OK scraped: ${_title} (TMDB: ${_tmdb_id})"
    else
        _msg=$(echo "$_result" | jq -r '.message' 2>/dev/null || echo "unknown")
        log "WARN" "Scrape failed: ${_folder_name} - ${_msg}"
        echo "FAIL scrape: ${_folder_name} - ${_msg}"
    fi
}

# ========== 手动模式: .hdlink -> 整理 + 刮削 ==========
manual_process() {
    _type="$1"      # movie | tv
    _input="$2"     # 名称或路径
    _dest_name="$3" # 目标分类目录名

    _name=$(basename "$_input")

    # 查找源
    _src=""
    if [ -e "$_input" ]; then
        _src="$_input"
    elif [ -e "${HDLINK_DIR}/${_name}" ]; then
        _src="${HDLINK_DIR}/${_name}"
    else
        echo "Error: not found '${_name}'"
        echo "  tried: ${_input}"
        echo "  tried: ${HDLINK_DIR}/${_name}"
        exit 1
    fi

    _dest="${DEST_ROOT}/${_dest_name}"
    echo "src: $_src"
    echo "type: $_type -> dest: $_dest"
    echo "---"

    case "$_type" in
        movie)
            _organized_dir=$(organize_movie "$_src" "$_dest" "$_name")
            _folder_basename=$(basename "$_organized_dir")
            echo "organized: $_organized_dir"
            call_scraper "$_folder_basename" "movie"
            ;;
        tv)
            _organized_dir=$(organize_tv "$_src" "$_dest" "$_name")
            _folder_basename=$(basename "$_organized_dir")
            echo "organized: $_organized_dir"
            call_scraper "$_folder_basename" "tv"
            ;;
        *)
            echo "Error: type must be movie or tv"
            exit 1
            ;;
    esac
}

# ========== 仅刮削模式 ==========
scrape_only() {
    _type="$1"
    _name="$2"
    echo "scrape: $_name (type: $_type)"
    call_scraper "$_name" "$_type"
}

# ========== 自动模式 (QB cron) ==========
auto_mode() {
    log "INFO" "Start"
    touch "$COMPLETE_HASH_FILE"

    _completed_hashes=$(curl -sfS "${QBTORRENT_URL%/}/api/v2/torrents/info?filter=completed&sort=completion_on&reverse=true&limit=3" |
        jq -r '.[].hash')

    for _hash in $_completed_hashes; do
        if ! _info=$(get_torrent_info_by_hash "$_hash"); then
            log "ERROR" "torrent[hash=$_hash] not found"
            continue
        fi

        _name="$(echo "$_info" | jq -r '.name')"
        _save_path="$(echo "$_info" | jq -r '.save_path')"

        if ! _category_name=$(echo "$_info" | jq -re '.category'); then
            log "INFO" "torrent[name=$_name] category is empty, skipped"
            continue
        fi

        if grep -q "^${_hash}," "$COMPLETE_HASH_FILE"; then
            continue
        fi

        if ! echo "$CATEGORY_LIST" | grep -qw "$_category_name"; then
            log "INFO" "torrent[name=$_name, category=$_category_name] not in CATEGORY_LIST, skipped"
            continue
        fi

        _src_path="${_save_path}${_name}"
        _dest="$(echo "${DEST_ROOT}/${_category_name}")"

        log "INFO" "Processing: $_name [category=$_category_name]"

        _organized_dir=""
        case "$_category_name" in
            movie)
                _organized_dir=$(organize_movie "$_src_path" "$_dest" "$_name")
                _folder_basename=$(basename "$_organized_dir")
                call_scraper "$_folder_basename" "movie"
                ;;
            anime|tvshow)
                _organized_dir=$(organize_tv "$_src_path" "$_dest" "$_name")
                _folder_basename=$(basename "$_organized_dir")
                call_scraper "$_folder_basename" "tv"
                ;;
            *)
                cp -rl "$_src_path" "$_dest/" 2>/dev/null || true
                log "INFO" "Direct hardlink: $_name -> $_dest"
                ;;
        esac

        _completion_on=$(echo "$_info" | jq -r '.completion_on')
        _formatted=$(format_completion_date "$_completion_on")
        echo "${_hash},$(date '+%Y-%m-%d %H:%M'),${_formatted},${_name}" >> "$COMPLETE_HASH_FILE"
        log "INFO" "Done: $_name"
    done
}

# ========== 入口 ==========
show_help() {
    sed -n '3,31p' "$0" | sed 's/^# \{0,1\}//'
}

_mode=""
_type=""
_dest_override=""

while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help) show_help; exit 0 ;;
        -m) _mode="manual"; _type="$2"; shift 2 ;;
        -s) _mode="scrape"; _type="$2"; shift 2 ;;
        -d) _dest_override="$2"; shift 2 ;;
        *)  break ;;
    esac
done

case "$_mode" in
    manual)
        if [ -z "${1:-}" ]; then
            echo "Error: missing name/path argument"
            echo "Usage: $0 -m <movie|tv> [-d <target_dir>] <name_or_path>"
            exit 1
        fi
        if [ -z "$_dest_override" ]; then
            case "$_type" in
                movie) _dest_override="movie" ;;
                tv)    _dest_override="anime" ;;
            esac
        fi
        manual_process "$_type" "$1" "$_dest_override"
        ;;
    scrape)
        if [ -z "${1:-}" ]; then
            echo "Error: missing folder name"
            echo "Usage: $0 -s <movie|tv> <folder_name>"
            exit 1
        fi
        scrape_only "$_type" "$1"
        ;;
    *)
        auto_mode
        ;;
esac
