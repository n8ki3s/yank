import streamlit as st
import yt_dlp
import os
import sys
import shutil
import platform
import subprocess
import re
import threading
from contextlib import contextmanager

try:
    import pyperclip
except Exception:
    pyperclip = None

# ──────── 플랫폼 유틸 ────────
IS_WINDOWS = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"


def detect_server_mode():
    """앱이 사용자 PC가 아닌 서버(Docker 등)에서 도는지 판단한다.
    서버 모드에선 '폴더 열기'(서버에서 탐색기 실행)와 '붙여넣기'(서버 클립보드 읽기)가 의미가 없다.
    YANK_SERVER_MODE=1/0 환경변수로 강제할 수 있다."""
    forced = os.environ.get("YANK_SERVER_MODE", "").strip().lower()
    if forced in ("1", "true", "yes", "on"):
        return True
    if forced in ("0", "false", "no", "off"):
        return False
    if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
        return True
    # 화면이 없는 Linux (헤드리스 서버)
    if platform.system() == "Linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return True
    return False


SERVER_MODE = detect_server_mode()


def subprocess_flags():
    """Windows에서만 콘솔 창 숨김 플래그를 적용한다."""
    if IS_WINDOWS and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}

# ──────── 기본 설정 ────────
st.set_page_config(page_title="YANK - YouTube And Kut", page_icon="🎬", layout="wide")

# ──────── 세션 상태 초기화 ────────
if 'url_input' not in st.session_state: st.session_state.url_input = ""
if 'last_save_path' not in st.session_state: st.session_state.last_save_path = ""
if 'is_processing' not in st.session_state: st.session_state.is_processing = False
# 실행할 작업 종류: None | "download" | "cut" | "mp3"
# (Streamlit은 모든 탭 코드를 매번 실행하므로, is_processing만으로는 어떤 탭의 작업인지 구분할 수 없다)
if 'job' not in st.session_state: st.session_state.job = None
# 같은 세션에서 작업이 겹쳐 실행되지 않게 하는 잠금 (job_guard 참고)
if '_job_lock' not in st.session_state: st.session_state._job_lock = threading.Lock()
if 'cut_result' not in st.session_state: st.session_state.cut_result = None
if 'dl_result' not in st.session_state: st.session_state.dl_result = None
if 'mp3_result' not in st.session_state: st.session_state.mp3_result = None
if 'mp3_target' not in st.session_state: st.session_state.mp3_target = None
if 'cut_timestamps' not in st.session_state: st.session_state.cut_timestamps = ""
if 'chapter_msg' not in st.session_state: st.session_state.chapter_msg = None
if 'auto_url_for' not in st.session_state: st.session_state.auto_url_for = None

# ──────── 함수 ────────
def get_ffmpeg_path():
    # 1) 동봉된 Windows 바이너리 (Windows 실행 시)
    local_exe = os.path.join(os.getcwd(), 'ffmpeg.exe')
    if IS_WINDOWS and os.path.exists(local_exe):
        return local_exe
    # 2) 동봉된 실행 파일(확장자 없는 경우)
    local_bin = os.path.join(os.getcwd(), 'ffmpeg')
    if os.path.exists(local_bin):
        return local_bin
    # 3) 시스템 PATH에서 탐색 (mac/Linux: brew, apt 등)
    found = shutil.which('ffmpeg')
    if found:
        return found
    # 4) 최종 폴백
    return 'ffmpeg'


def get_ffprobe_path():
    local_exe = os.path.join(os.getcwd(), 'ffprobe.exe')
    if IS_WINDOWS and os.path.exists(local_exe):
        return local_exe
    local_bin = os.path.join(os.getcwd(), 'ffprobe')
    if os.path.exists(local_bin):
        return local_bin
    found = shutil.which('ffprobe')
    if found:
        return found
    return 'ffprobe'


def probe_duration(path):
    """ffprobe로 미디어 길이(초)를 읽는다. 실패하면 0."""
    try:
        out = subprocess.run(
            [get_ffprobe_path(), '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=nw=1:nk=1', path],
            capture_output=True, text=True, **subprocess_flags()
        )
        return float((out.stdout or "0").strip() or 0)
    except Exception:
        return 0.0


def _remove_quietly(path):
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


@contextmanager
def job_guard(name):
    """같은 세션에서 작업이 겹쳐 실행되지 않게 한다. with 블록 값은 '이 작업을 계속 진행할지'.

    작업 도중 재실행(R 키, 메뉴의 Rerun 등)이 일어나면 Streamlit은 이전 실행이 실제로 멈추기 전에
    새 실행을 시작한다(이전 실행은 다음 화면 갱신 때 멈춤). 그대로 두면 같은 다운로드·변환이 동시에 돌며
    같은 파일을 써서 깨진다. 그래서 이전 실행이 잠금을 풀 때까지 기다렸다가, 작업이 아직 남아 있으면
    이어서 진행한다 (다운로드는 받던 지점부터 이어 받는다)."""
    lock = st.session_state._job_lock
    acquired_now = lock.acquire(blocking=False)
    notice = None
    if not acquired_now:
        notice = st.empty()
        notice.info("⏳ 이전 실행이 멈추기를 기다리는 중... 잠시 후 이어서 진행합니다.")
        lock.acquire()
    try:
        if notice is not None:
            notice.empty()
        yield st.session_state.get('job') == name
    finally:
        lock.release()


def run_ffmpeg_with_progress(cmd, duration, on_progress):
    """ffmpeg를 실행하며 진행률(0~1)을 on_progress로 알린다.
    cmd는 [ffmpeg, ...인자..., 출력파일] 형태. duration(초)을 모르면(0) 진행률 없이 실행만 한다.
    실패하면 ffmpeg 오류 메시지 마지막 줄을 담아 RuntimeError를 던진다."""
    import tempfile
    full = [cmd[0], '-progress', 'pipe:1', '-nostats', '-loglevel', 'error'] + list(cmd[1:])
    # stderr를 파이프로 받으면 버퍼가 차서 멈출 수 있으므로 임시 파일로 받는다
    out_path = cmd[-1]
    with tempfile.TemporaryFile(mode='w+', encoding='utf-8', errors='replace') as errf:
        proc = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=errf,
                                text=True, encoding='utf-8', errors='replace', **subprocess_flags())
        try:
            for line in proc.stdout:
                # out_time_us / out_time_ms 모두 마이크로초 단위 (ffmpeg 관례)
                if duration > 0 and line.startswith(('out_time_us=', 'out_time_ms=')):
                    try:
                        sec = int(line.strip().split('=', 1)[1]) / 1_000_000
                    except ValueError:
                        continue   # 시작 직후의 'N/A'
                    on_progress(min(max(sec / duration, 0.0), 1.0))
            proc.wait()
        except BaseException:
            # 새로고침·창 닫기·재실행 등으로 작업이 중단되면 ffmpeg도 함께 멈추고 만들다 만 파일을 지운다.
            # (남겨 두면 백그라운드에서 계속 돌며, 다시 실행한 작업과 같은 파일을 동시에 쓴다)
            proc.kill()
            proc.wait()
            _remove_quietly(out_path)
            raise
        if proc.returncode != 0:
            _remove_quietly(out_path)
            errf.seek(0)
            err_lines = [l.strip() for l in errf.read().splitlines() if l.strip()]
            if err_lines:
                # 마지막 줄은 'Error opening output files' 같은 요약인 경우가 많아 원인이 담긴 앞줄도 함께 보여준다
                raise RuntimeError("ffmpeg 실패: " + " / ".join(err_lines[-3:]))
            code = proc.returncode
            if code > 2**31:   # Windows는 음수 종료 코드를 부호 없는 32비트로 돌려준다
                code -= 2**32
            raise RuntimeError(f"ffmpeg 실패 (종료 코드 {code})")
    on_progress(1.0)


def make_throttled(fn, min_interval=0.25):
    """진행률 갱신이 너무 잦으면 화면 전송이 밀리므로, 일정 간격으로만 fn을 호출한다 (100%는 항상 반영)."""
    import time
    last = [0.0]
    def wrapper(frac, *args, **kwargs):
        now = time.monotonic()
        if frac >= 1.0 or now - last[0] >= min_interval:
            last[0] = now
            fn(frac, *args, **kwargs)
    return wrapper


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f"{n:.1f}{unit}" if unit != 'B' else f"{int(n)}B"
        n /= 1024


def iter_downloaded_files(info):
    """yt-dlp extract_info 결과에서 실제로 저장된 최종 파일 경로와 해당 영상 정보를 뽑는다 (재생목록 포함)."""
    if not info:
        return
    if info.get('entries') is not None:
        for entry in info['entries'] or []:
            yield from iter_downloaded_files(entry)
        return
    for rd in info.get('requested_downloads') or []:
        path = rd.get('filepath') or rd.get('_filename')
        if path and os.path.exists(path):
            yield path, info


def read_url_from_file(path):
    """영상 파일 메타데이터(comment 태그)에서 유튜브 주소를 읽는다. 없으면 None."""
    if not path or not os.path.exists(path):
        return None
    try:
        out = subprocess.run(
            [get_ffprobe_path(), '-v', 'error',
             '-show_entries', 'format_tags=comment',
             '-of', 'default=nw=1:nk=1', path],
            capture_output=True, text=True, **subprocess_flags()
        )
        val = (out.stdout or '').strip()
        if val.startswith('http') and ('youtu' in val):
            return val
    except Exception:
        pass
    return None


def open_folder(path):
    norm_path = os.path.normpath(path)
    if not os.path.exists(norm_path):
        st.error(f"폴더 오류: {norm_path}")
        return
    try:
        if IS_WINDOWS:
            os.startfile(norm_path)  # type: ignore[attr-defined]
        elif IS_MAC:
            subprocess.run(['open', norm_path], check=False)
        else:
            subprocess.run(['xdg-open', norm_path], check=False)
    except Exception as e:
        st.error(f"폴더를 열 수 없습니다: {e}")


def paste_to_url():
    if pyperclip is None:
        st.warning("클립보드 기능(pyperclip)을 사용할 수 없습니다. 주소를 직접 붙여넣어 주세요.")
        return
    try:
        text = pyperclip.paste().strip()
        if text: st.session_state.url_input = text
    except Exception:
        pass

def parse_time(t):
    try:
        parts = list(map(int, t.split(':')))
        if len(parts) == 3: return parts[0]*3600 + parts[1]*60 + parts[2]
        elif len(parts) == 2: return parts[0]*60 + parts[1]
    except: return 0
    return 0

VIDEO_EXTS = ('.mp4', '.mkv', '.mov', '.avi', '.webm', '.flv', '.m4v', '.ts', '.wmv', '.mpg', '.mpeg')

def list_video_files(folder, limit=500):
    """폴더(하위 폴더 포함)를 스캔해 영상 파일의 상대경로 목록을 반환한다."""
    results = []
    if not folder or not os.path.isdir(folder):
        return results
    try:
        for root, _dirs, files in os.walk(folder):
            for name in files:
                if name.lower().endswith(VIDEO_EXTS):
                    full = os.path.join(root, name)
                    results.append(os.path.relpath(full, folder))
                    if len(results) >= limit:
                        return sorted(results)
    except Exception:
        pass
    return sorted(results)

def sec_to_ts(sec):
    """초 -> 'M:SS' 또는 'H:MM:SS' 문자열."""
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"

def fetch_chapters(url):
    """유튜브 URL에서 챕터를 추출해 '시간 제목' 여러 줄 문자열로 반환.
    챕터가 없으면 None을 반환한다."""
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
        'nocheckcertificate': True,
        'extract_flat': False,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    chapters = info.get('chapters') or []
    if not chapters:
        return None
    lines = []
    for ch in chapters:
        start = ch.get('start_time')
        if start is None:
            continue
        title = (ch.get('title') or '').strip()
        lines.append(f"{sec_to_ts(start)} {title}".rstrip())
    return "\n".join(lines) if lines else None


# 다운로드와 같은 클라이언트로 조회해야 다운로드가 되는 영상이면 미리보기도 된다
YT_EXTRACTOR_ARGS = {'youtube': {'player_client': ['visionos']}}


PREVIEW_PLAYLIST_LIMIT = 100   # 미리보기에서 재생목록은 이 개수까지만 센다 (큰 목록에서 화면이 멈추지 않게)

# 탭(/videos, /shorts 등) 없이 채널 자체를 가리키는 주소: 채널의 모든 탭을 훑느라 조회가 20초 이상 걸린다
CHANNEL_ROOT_RE = re.compile(
    r'^(?:https?://)?(?:www\.|m\.)?youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+)/?(?:[?#].*)?$',
    re.IGNORECASE,
)


def playlist_ref(url):
    """주소가 재생목록과 관련 있는지 판별한다.
    반환: ('video_in_playlist' | 'playlist' | None, 재생목록ID)
      - video_in_playlist: 영상 주소에 재생목록이 붙은 경우 (watch?v=..&list=.., youtu.be/ID?list=..)
      - playlist: 재생목록 자체 (playlist?list=..)
    자동 생성 믹스(list=RD..)는 yt-dlp가 어차피 영상 하나만 받으므로 None으로 취급한다."""
    from urllib.parse import urlparse, parse_qs
    full = url if re.match(r'^https?://', url, re.IGNORECASE) else 'https://' + url
    try:
        parsed = urlparse(full)
    except ValueError:
        return None, None
    host = (parsed.hostname or '').lower()
    if not (host == 'youtu.be' or host == 'youtube.com' or host.endswith('.youtube.com')):
        return None, None
    list_id = (parse_qs(parsed.query).get('list') or [''])[0]
    # RD(믹스)·UL(업로드 자동 목록)은 자동 생성 목록이라 영상 하나만 받는 게 맞다 (UL은 전체 조회 자체가 안 됨)
    if not list_id or list_id.upper().startswith(('RD', 'UL')):
        return None, None
    # /shorts/ID?list=, /live/ID?list= 는 yt-dlp가 noplaylist와 상관없이 재생목록 전체로 처리하므로
    # '영상'으로 보지 않는다 (→ 'playlist': 체크박스 없이 전체 다운로드 경고)
    has_video = (
        bool(parse_qs(parsed.query).get('v'))
        or (host == 'youtu.be' and parsed.path.strip('/') != '')
    )
    return ('video_in_playlist' if has_video else 'playlist'), list_id


def download_whole_playlist(url):
    """다운로드할 때 재생목록 전체를 받을지. 재생목록에 포함된 영상 주소는 체크박스를 켰을 때만 전체를 받는다.
    (재생목록 자체 주소는 yt-dlp가 noplaylist와 상관없이 전체를 받는다)"""
    kind, _ = playlist_ref(url)
    return kind == 'video_in_playlist' and bool(st.session_state.get('dl_whole_playlist'))


@st.cache_data(ttl=600, max_entries=50, show_spinner=False)
def fetch_video_info(url, noplaylist=False):
    """주소의 제목/채널/길이/썸네일을 조회한다 (다운로드 없음).
    성공한 결과만 10분간 캐시한다. 실패하면 예외를 던지므로 캐시되지 않는다 (실패 기억은 render_video_preview에서)."""
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
        'nocheckcertificate': True,
        'noplaylist': noplaylist,        # 다운로드와 같은 기준으로 조회해야 미리보기가 실제 다운로드와 일치
        'extract_flat': 'in_playlist',   # 재생목록이면 각 영상은 조회하지 않고 목록만
        'playlistend': PREVIEW_PLAYLIST_LIMIT,
        'extractor_args': YT_EXTRACTOR_ARGS,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise ValueError("영상 정보를 찾을 수 없습니다.")

    thumb = info.get('thumbnail')
    if not thumb and info.get('thumbnails'):
        thumb = (info['thumbnails'][-1] or {}).get('url')
    result = {
        'title': info.get('title') or "(제목 없음)",
        'uploader': info.get('uploader') or info.get('channel') or "",
        'duration': info.get('duration'),
        'thumbnail': thumb,
        'is_playlist': info.get('_type') == 'playlist',
        'count': None,
        'count_capped': False,
    }
    if result['is_playlist']:
        entries = info.get('entries') or []
        n = len(entries) if isinstance(entries, list) else 0
        total = info.get('playlist_count')
        if total:
            result['count'] = max(total, n)
        elif n >= PREVIEW_PLAYLIST_LIMIT:
            result['count'], result['count_capped'] = PREVIEW_PLAYLIST_LIMIT, True
        else:
            result['count'] = n or None
    return result


def md_escape(text):
    """st.markdown/caption에서 특수문자(*, _, $, [ 등)가 서식·수식으로 해석되지 않게 이스케이프."""
    return re.sub(r'([\\`*_{}\[\]()#+\-.!|<>~$])', r'\\\1', text)


def looks_like_video_ref(text):
    """다운로드가 받아들이는 입력인지 대략 판단: http(s) 주소, 스킴 없는 유튜브 주소, 11자리 영상 ID."""
    return bool(
        re.match(r'^https?://', text, re.IGNORECASE)
        or re.match(r'^(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/', text, re.IGNORECASE)
        or re.fullmatch(r'[\w-]{11}', text)
    )


def render_video_preview(url):
    """다운로드 탭: 입력한 주소의 영상 정보를 카드로 보여준다."""
    if not looks_like_video_ref(url):
        st.warning("주소 형식이 아닙니다. 붙여넣은 내용을 확인하세요.")
        return
    if CHANNEL_ROOT_RE.match(url):
        st.warning(
            "⚠️ 채널 주소입니다. 이대로 받으면 채널의 **모든 영상(동영상·라이브·쇼츠)** 이 다운로드됩니다. "
            "영상 하나만 받으려면 영상 주소를 붙여넣으세요."
        )
        return
    kind, _list_id = playlist_ref(url)
    whole = download_whole_playlist(url)
    noplaylist = not whole
    lookup_key = (url, noplaylist)

    # 실패한 조회는 기억해 두고, 주소가 바뀌거나 '다시 확인'을 누를 때만 다시 조회한다
    # (그러지 않으면 다른 버튼을 누를 때마다 실패 조회가 반복되어 화면이 멈춘다)
    fail = st.session_state.get('preview_fail')
    if fail and fail[0] == lookup_key:
        vinfo, err = None, fail[1]
    else:
        with st.spinner("영상 정보 확인 중..."):
            try:
                vinfo, err = fetch_video_info(url, noplaylist), None
            except Exception as e:
                lines = str(e).replace("ERROR: ", "").strip().splitlines()
                vinfo, err = None, (lines[0] if lines else "알 수 없는 오류")
                st.session_state.preview_fail = (lookup_key, err)

    if err:
        col_w, col_r = st.columns([5, 1])
        with col_w:
            st.warning(f"영상 정보를 가져오지 못했습니다: {md_escape(err)}")
        with col_r:
            st.button("🔄 다시 확인", key="preview_retry", use_container_width=True,
                      on_click=lambda: st.session_state.pop('preview_fail', None))
    else:
        render_video_card(vinfo, kind, whole)

    if kind == 'video_in_playlist':
        render_playlist_checkbox(disabled=False)


def render_playlist_checkbox(disabled):
    """'재생목록 전체 받기' 체크박스. 작업 중에도 (비활성으로) 그려야 한다:
    한 번이라도 안 그려지면 Streamlit이 위젯 상태를 지워서 작업이 끝난 뒤 체크가 풀린다."""
    st.checkbox(
        "📃 재생목록 전체 받기",
        key="dl_whole_playlist",
        disabled=disabled,
        help="끄면 붙여넣은 영상 하나만 받습니다. 켜면 이 영상이 속한 재생목록의 모든 영상을 받습니다.",
    )


def render_video_card(vinfo, kind, whole):
    with st.container(border=True):
        col_img, col_txt = st.columns([1, 4])
        with col_img:
            if vinfo['thumbnail']:
                st.image(vinfo['thumbnail'], width=160)
        with col_txt:
            st.markdown(f"**{md_escape(vinfo['title'])}**")
            meta = []
            if vinfo['is_playlist']:
                if vinfo['count']:
                    suffix = "개 이상" if vinfo['count_capped'] else "개"
                    meta.append(f"📃 재생목록 · 영상 {vinfo['count']}{suffix}")
                else:
                    meta.append("📃 재생목록")
            if vinfo['uploader']:
                meta.append(f"👤 {md_escape(vinfo['uploader'])}")
            if vinfo['duration']:
                meta.append(f"⏱️ {sec_to_ts(vinfo['duration'])}")
            if meta:
                st.caption("  ·  ".join(meta))
            if vinfo['is_playlist']:
                if whole:
                    st.caption("⚠️ '재생목록 전체 받기'를 켜서 목록의 영상이 모두 다운로드됩니다.")
                else:
                    st.caption("⚠️ 재생목록 주소라서 목록의 영상이 모두 다운로드됩니다.")
            elif kind == 'video_in_playlist':
                st.caption("📃 재생목록에 포함된 영상입니다. 이 영상 하나만 받습니다.")

# ──────── 콜백 ────────
def load_chapters_callback():
    """챕터 가져오기 버튼 콜백: URL에서 챕터를 읽어 타임스탬프 칸을 채운다."""
    url = st.session_state.get("chapter_url", "").strip()
    if not url:
        st.session_state.chapter_msg = ("warning", "유튜브 주소를 입력하세요.")
        return
    try:
        text = fetch_chapters(url)
        if text:
            st.session_state.cut_timestamps = text
            n = len(text.splitlines())
            st.session_state.chapter_msg = ("success", f"챕터 {n}개를 불러왔습니다.")
        else:
            st.session_state.chapter_msg = (
                "warning",
                "이 영상엔 챕터 정보가 없습니다. 설명란의 타임스탬프를 직접 붙여넣어 주세요.",
            )
    except Exception as e:
        st.session_state.chapter_msg = ("error", f"챕터를 불러오지 못했습니다: {e}")

# ──────── UI ────────
st.title("🎬 YANK : YouTube And Kut")

tab1, tab2 = st.tabs(["⬇️ 다운로드", "✂️ 자르기"])

# ──────── [탭1] 다운로드 ────────
with tab1:
    st.header("유튜브 영상 다운로드")

    # 이전 실행 결과 표시 + 토스트 알림 (rerun 후에도 유지)
    if st.session_state.dl_result:
        kind, msg = st.session_state.dl_result
        if kind == "success":
            st.success(msg)
            st.toast(msg, icon="🎉")
        else:
            st.error(msg)
            st.toast("다운로드 실패", icon="⚠️")
        st.session_state.dl_result = None

    if SERVER_MODE:
        # 서버에선 '붙여넣기' 버튼이 서버의 클립보드를 읽으므로 숨기고, 입력칸에서 직접 붙여넣게 한다
        url = st.text_input(
            "유튜브 주소",
            key="url_input",
            disabled=st.session_state.is_processing,
            placeholder="주소를 Ctrl+V(⌘+V)로 붙여넣고 Enter",
        )
    else:
        col_input, col_btn = st.columns([5, 1])
        with col_input:
            url = st.text_input(
                "유튜브 주소",
                key="url_input",
                disabled=st.session_state.is_processing,
                placeholder="주소를 붙여넣고 Enter",
            )
        with col_btn:
            st.markdown("<div style='margin-top: 28px;'></div>", unsafe_allow_html=True)
            st.button("📋 붙여넣기", on_click=paste_to_url, use_container_width=True, disabled=st.session_state.is_processing)

    # 주소가 바뀌면 '재생목록 전체 받기'를 끈다 (이전 주소에서 켜 둔 체크로 목록 전체를 받는 실수 방지)
    url_clean = (url or "").strip()
    if st.session_state.get('preview_url') != url_clean:
        st.session_state.preview_url = url_clean
        st.session_state.dl_whole_playlist = False

    # 붙여넣은 주소가 맞는지 확인할 수 있게 제목/채널/길이 미리보기 (다운로드 중엔 생략)
    if url_clean and not st.session_state.is_processing:
        render_video_preview(url_clean)
    elif url_clean and playlist_ref(url_clean)[0] == 'video_in_playlist':
        render_playlist_checkbox(disabled=True)

    default_dir = os.environ.get("DOWNLOAD_DIR") or os.path.join(os.path.expanduser("~"), "Downloads")
    save_path = st.text_input("저장 폴더", value=default_dir, disabled=st.session_state.is_processing)
    
    st.write("---")
    quality = st.radio(
        "화질 선택",
        ["최고화질 (AVC1/H.264)", "1080p (AVC1/H.264)", "720p (AVC1/H.264)", "MP3"],
        horizontal=True,
        disabled=st.session_state.is_processing
    )
    
    force_safe = st.checkbox("🛡️ 안전 모드 (다운 후 프리미어 최적화 재인코딩)", 
                             value=False, 
                             disabled=st.session_state.is_processing,
                             help="체크 시 다운로드 후 재인코딩을 수행합니다.")

    col_run, col_open = st.columns([1, 1])
    
    with col_run:
        # 버튼 잠금 로직 적용
        if st.button("🚀 다운로드 시작", type="primary", use_container_width=True, disabled=st.session_state.is_processing):
            if not url:
                st.warning("주소를 입력하세요.")
            else:
                # 체크박스는 다운로드 중엔 화면에 없어 값이 사라지므로, 누른 시점의 선택을 따로 저장한다
                st.session_state.dl_noplaylist = not download_whole_playlist(url.strip())
                st.session_state.job = "download"
                st.session_state.is_processing = True
                st.rerun()

    # 다운로드 진행률이 표시될 자리. 실제 작업은 두 탭을 모두 그린 뒤 파일 맨 끝에서 실행한다.
    dl_slot = st.container()

    with col_open:
        target = st.session_state.last_save_path if st.session_state.last_save_path else save_path
        if SERVER_MODE:
            # 서버에선 탐색기를 띄울 수 없으므로(사용자 PC가 아니라 서버에서 실행됨) 저장 위치만 알려준다
            st.markdown(f"📁 저장 위치: `{target.replace('`', '')}`")
            st.caption("서버(Docker)에서 실행 중이라 폴더를 직접 열 수 없습니다. NAS의 연결된 폴더(File Station 등)에서 확인하세요.")
        # 작업 중엔 비활성화
        elif st.button("📂 폴더 열기", use_container_width=True, disabled=st.session_state.is_processing):
            open_folder(target)

# ──────── [탭2] 자르기 ────────
with tab2:
    st.header("타임스탬프 자르기")

    # 이전 실행 결과 표시 + 토스트 알림 (rerun 후에도 유지)
    if st.session_state.cut_result:
        kind, msg = st.session_state.cut_result
        if kind == "success":
            st.success(msg)
            st.toast("자르기 완료!", icon="✂️")
        elif kind == "warning":
            st.warning(msg)
        else:
            st.error(msg)
            st.toast("자르기 실패", icon="⚠️")
        st.session_state.cut_result = None

    if st.session_state.mp3_result:
        kind, msg = st.session_state.mp3_result
        if kind == "success":
            st.success(msg)
            st.toast("MP3 변환 완료!", icon="🎵")
        else:
            st.error(msg)
            st.toast("MP3 변환 실패", icon="⚠️")
        st.session_state.mp3_result = None

    scan_dir = st.text_input(
        "📁 검색 폴더",
        value=default_dir,
        disabled=st.session_state.is_processing,
        help="이 폴더(하위 폴더 포함)를 읽어 영상 파일을 목록으로 보여줍니다.",
    )

    video_files = list_video_files(scan_dir)
    video_path = ""

    if video_files:
        # 하위 폴더(계층)별로 그룹화 → 폴더 먼저 선택, 그 안의 파일 선택
        folders = sorted({os.path.dirname(f) for f in video_files})
        folder_labels = ["[전체 보기]"] + [
            ("📁 " + (fd if fd else "(최상위 폴더)")) for fd in folders
        ]
        # 라벨 → 실제 폴더값 매핑 ('' 는 최상위)
        label_to_folder = {folder_labels[0]: None}
        for lbl, fd in zip(folder_labels[1:], folders):
            label_to_folder[lbl] = fd

        chosen_label = st.selectbox(
            f"📂 폴더 선택 ({len(folders)}개 폴더 / 영상 {len(video_files)}개)",
            options=folder_labels,
            disabled=st.session_state.is_processing,
        )
        chosen_folder = label_to_folder.get(chosen_label)

        if chosen_folder is None:
            # 전체 보기: 계층이 드러나도록 상대경로 그대로 표시
            file_options = video_files
        else:
            file_options = [f for f in video_files if os.path.dirname(f) == chosen_folder]

        selected = st.selectbox(
            f"🎞️ 영상 파일 선택 ({len(file_options)}개)",
            options=file_options,
            # 폴더를 고른 경우엔 파일명만, 전체 보기면 상대경로 전체를 보여줌
            format_func=(lambda p: p if chosen_folder is None else os.path.basename(p)),
            disabled=st.session_state.is_processing,
        )
        if selected:
            video_path = os.path.join(scan_dir, selected)
    else:
        st.info("해당 폴더에서 영상 파일을 찾지 못했습니다. 폴더 경로를 확인하거나 아래에 전체 경로를 직접 입력하세요.")

    manual_path = st.text_input(
        "또는 전체 경로 직접 입력 (선택)",
        disabled=st.session_state.is_processing,
        help="목록에 없는 파일은 전체 경로를 직접 입력하세요. 입력 시 위 선택보다 우선합니다.",
    )
    if manual_path.strip():
        video_path = manual_path.strip()

    if video_path:
        st.caption(f"대상 파일: `{video_path}`")
        if st.button("🎵 MP3로 변환", disabled=st.session_state.is_processing):
            if not os.path.exists(video_path):
                st.error(f"파일을 찾을 수 없습니다: {video_path}")
            else:
                st.session_state.mp3_target = video_path
                st.session_state.job = "mp3"
                st.session_state.is_processing = True
                st.rerun()

    # 선택한 파일에 저장된 유튜브 주소가 있으면 자동으로 읽어 챕터를 불러온다 (파일당 1회)
    if (video_path and os.path.exists(video_path)
            and not st.session_state.is_processing
            and st.session_state.auto_url_for != video_path):
        st.session_state.auto_url_for = video_path
        saved_url = read_url_from_file(video_path)
        if saved_url:
            st.session_state.chapter_url = saved_url
            try:
                auto_text = fetch_chapters(saved_url)
                if auto_text:
                    st.session_state.cut_timestamps = auto_text
                    st.session_state.chapter_msg = (
                        "success",
                        f"📌 파일에 저장된 주소에서 챕터 {len(auto_text.splitlines())}개를 자동으로 불러왔습니다.",
                    )
                else:
                    st.session_state.chapter_msg = (
                        "info",
                        "파일에 유튜브 주소는 있지만 챕터 정보가 없습니다. 타임스탬프를 직접 입력하세요.",
                    )
            except Exception as e:
                st.session_state.chapter_msg = ("warning", f"자동 챕터 로드 실패: {e}")

    # 유튜브 URL에서 챕터 자동 불러오기
    st.write("---")
    col_u1, col_u2 = st.columns([5, 1])
    with col_u1:
        st.text_input(
            "🔗 유튜브 주소 (챕터 자동 불러오기)",
            key="chapter_url",
            disabled=st.session_state.is_processing,
            help="챕터가 있는 영상이면 아래 타임스탬프 칸을 자동으로 채웁니다.",
        )
    with col_u2:
        st.markdown("<div style='margin-top: 28px;'></div>", unsafe_allow_html=True)
        st.button(
            "📥 챕터 가져오기",
            on_click=load_chapters_callback,
            use_container_width=True,
            disabled=st.session_state.is_processing,
        )

    if st.session_state.chapter_msg:
        ckind, cmsg = st.session_state.chapter_msg
        getattr(st, ckind if ckind in ("success", "warning", "error", "info") else "info")(cmsg)
        st.session_state.chapter_msg = None

    col_t1, col_t2 = st.columns([3, 1])
    with col_t1: timestamps = st.text_area(
        "타임스탬프",
        height=200,
        key="cut_timestamps",
        disabled=st.session_state.is_processing,
        placeholder="예시) 한 줄에 하나씩 '시간 제목'\n\n0:00 오프닝\n1:12 게스트 소개\n8:40 본격 토크\n25:30 Q&A\n42:15 클로징",
        help="각 줄의 시간이 그 구간의 시작점입니다. 분:초 또는 시:분:초 형식을 지원합니다.",
    )
    with col_t2:
        st.write("#### 설정")
        st.caption("정밀 자르기(재인코딩)로 동작합니다.")
        # 단순 자르기 모드는 정확도 문제로 화면에서 숨김 (항상 정밀 모드)
        fast_mode = False
        
    if st.button("✂️ 자르기 실행", type="primary", disabled=st.session_state.is_processing):
        if not video_path or not timestamps:
            st.error("파일과 타임스탬프를 확인하세요.")
        elif not os.path.exists(video_path):
            st.error(f"파일을 찾을 수 없습니다: {video_path}")
        else:
            st.session_state.job = "cut"
            st.session_state.is_processing = True
            st.rerun()

    # MP3 변환·자르기 진행률이 표시될 자리. 실제 작업은 파일 맨 끝에서 실행한다.
    tab2_slot = st.container()


# ──────── 작업 실행 ────────
# 두 탭의 위젯을 모두 (작업 중이면 비활성으로) 다시 그린 뒤에 실행한다.
# 탭 코드 중간에서 실행하면 아직 다시 그려지지 않은 다른 탭에 이전 화면의 "활성" 위젯이 남는데,
# 작업 도중 그걸 누르면 Streamlit이 새 실행을 시작해 같은 작업이 겹쳐 돌면서 파일이 깨질 수 있다.
if st.session_state.job == "download":
    with dl_slot, job_guard("download") as proceed:
        if not proceed:
            st.rerun()   # 이전 실행이 이미 작업을 끝냈으면 결과를 보여주러 다시 그린다
        ffmpeg_path = get_ffmpeg_path()
        status = st.empty()
        pbar = st.progress(0)

        try:
            if not url:
                raise ValueError("유튜브 주소가 비어 있습니다.")

            def item_prefix(info_dict):
                """재생목록이면 '[3/10] ' 같은 접두어."""
                idx = info_dict.get('playlist_index')
                n = info_dict.get('n_entries') or info_dict.get('playlist_count')
                return f"[{idx}/{n}] " if idx and n else (f"[{idx}] " if idx else "")

            def show_download(frac, d):
                info_dict = d.get('info_dict') or {}
                kind = "🔊 오디오" if info_dict.get('vcodec') == 'none' else "🎬 영상"
                if info_dict.get('vcodec') == 'none' and info_dict.get('acodec') == 'none':
                    kind = "📥 파일"
                parts = [f"{item_prefix(info_dict)}{kind} 받는 중 {frac * 100:.1f}%"]
                total = d.get('total_bytes') or d.get('total_bytes_estimate')
                if total:
                    parts.append(f"{fmt_bytes(d.get('downloaded_bytes'))} / {fmt_bytes(total)}")
                if d.get('speed'):
                    parts.append(f"{fmt_bytes(d['speed'])}/s")
                if d.get('eta') is not None:
                    parts.append(f"남은 시간 {sec_to_ts(d['eta'])}")
                pbar.progress(frac, text="  ·  ".join(parts))

            show_download_throttled = make_throttled(show_download)

            def progress_hook(d):
                if d['status'] == 'downloading':
                    total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                    downloaded = d.get('downloaded_bytes') or 0
                    frac = min(downloaded / total, 1.0) if total > 0 else 0.0
                    # 100%는 'finished'에서 표시하므로 여기선 99.9%까지만
                    show_download_throttled(min(frac, 0.999), d)
                    status.info("📥 다운로드 중... (다른 버튼 금지)")
                elif d['status'] == 'finished':
                    show_download(1.0, d)

            # yt-dlp 후처리(합치기·메타데이터)는 내부 진행률을 주지 않으므로 단계 이름만 보여준다
            PP_LABELS = {
                'Merger': "🔗 영상과 오디오를 합치는 중...",
                'Metadata': "🏷️ 메타데이터(원본 주소) 기록 중...",
            }

            def pp_hook(d):
                label = PP_LABELS.get(d.get('postprocessor'))
                if label and d.get('status') == 'started':
                    prefix = item_prefix(d.get('info_dict') or {})
                    status.info(f"{prefix}{label} (단계별 진행률은 표시되지 않습니다. 큰 파일은 수십 초 걸릴 수 있어요)")

            ydl_opts = {
                'outtmpl': os.path.join(save_path, '%(title)s.%(ext)s'),
                'progress_hooks': [progress_hook],
                'postprocessor_hooks': [pp_hook],
                'nocheckcertificate': True,
                'ffmpeg_location': ffmpeg_path,
                'merge_output_format': 'mp4',
                'continuedl': True,
                # 재생목록에 포함된 영상 주소(watch?v=..&list=..)는 기본적으로 그 영상 하나만 받는다
                'noplaylist': st.session_state.get('dl_noplaylist', True),
                'overwrites': True,
                'postprocessors': [{'key': 'FFmpegMetadata', 'add_metadata': True}],
                # android_vr: 대용량 다운로드 중 403 / web, ios, tv, tv_downgraded: "page needs to be reloaded" 버그 있어 제외
                # tv_embedded는 실재하지 않는 client명(오타)이라 조용히 무시되고 android만 적용되어 최고화질이 360p로 떨어지던 문제 수정
                'extractor_args': {'youtube': {'player_client': ['visionos']}},
            }
            
            if "최고화질" in quality:
                ydl_opts['format'] = 'bestvideo[vcodec^=avc1]+bestaudio[ext=m4a]/best[ext=mp4]/best'
            elif "1080p" in quality:
                ydl_opts['format'] = 'bestvideo[height<=1080][vcodec^=avc1]+bestaudio[ext=m4a]/best[height<=1080]/best'
            elif "720p" in quality:
                ydl_opts['format'] = 'bestvideo[height<=720][vcodec^=avc1]+bestaudio[ext=m4a]/best'
            elif "MP3" in quality:
                # MP3 변환은 yt-dlp(FFmpegExtractAudio)에 맡기면 진행률을 알 수 없어서,
                # 원본 오디오만 받은 뒤 아래에서 직접 ffmpeg로 변환한다. 메타데이터는 MP3 태그로 이어진다.
                ydl_opts['format'] = 'bestaudio'

            status.info("🚀 작업 시작...")
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
            files = list(iter_downloaded_files(info))
            if not files and ("MP3" in quality or force_safe):
                raise RuntimeError("다운로드된 파일을 찾지 못해 변환을 진행할 수 없습니다.")

            def convert_all(label, make_cmd, finalize, targets):
                """받은 파일마다 ffmpeg 변환을 돌리며 '라벨 (i/n) 42%'로 진행률을 표시한다."""
                n = len(targets)
                for i, (path, vinfo) in enumerate(targets):
                    step = f" ({i + 1}/{n})" if n > 1 else ""
                    name = os.path.basename(path)
                    status.info(f"{label}{step}: {md_escape(name)} (절대 끄지 마세요)")
                    dur = vinfo.get('duration') or probe_duration(path)
                    cmd, out_path = make_cmd(path)
                    update = make_throttled(
                        lambda frac: pbar.progress(
                            frac,
                            text=f"{label}{step} {frac * 100:.0f}%" if dur else f"{label}{step} (길이를 몰라 진행률 표시 불가)",
                        )
                    )
                    update(0.0)
                    run_ffmpeg_with_progress(cmd, dur, update)
                    finalize(path, out_path)

            if "MP3" in quality:
                def mp3_cmd(path):
                    out_path = os.path.splitext(path)[0] + ".mp3"
                    if os.path.abspath(out_path) == os.path.abspath(path):
                        out_path = os.path.splitext(path)[0] + "_audio.mp3"
                    return [ffmpeg_path, '-y', '-i', path, '-vn', '-c:a', 'libmp3lame', '-b:a', '192k', out_path], out_path

                def mp3_finalize(src, out_path):
                    if os.path.abspath(src) != os.path.abspath(out_path) and os.path.exists(src):
                        os.remove(src)   # 변환 전 원본 오디오(webm/m4a)는 지운다 (기존 동작과 동일)

                # 이미 MP3로 받아진 파일(유튜브 외 사이트)은 다시 인코딩하지 않고 그대로 둔다
                to_convert = [(p, v) for p, v in files if not p.lower().endswith(".mp3")]
                convert_all("🎵 MP3 변환", mp3_cmd, mp3_finalize, to_convert)

            elif force_safe:
                def safe_cmd(path):
                    base, _ext = os.path.splitext(path)
                    temp_name = base + "_temp_enc.mp4"
                    if os.path.exists(temp_name):
                        os.remove(temp_name)
                    return [
                        ffmpeg_path, '-y', '-i', path,
                        '-map_metadata', '0',
                        '-c:v', 'libx264', '-preset', 'superfast', '-crf', '23',
                        '-c:a', 'aac', '-b:a', '192k', temp_name,
                    ], temp_name

                def safe_finalize(src, temp_name):
                    final_name = os.path.splitext(src)[0] + ".mp4"
                    os.replace(temp_name, final_name)
                    if os.path.abspath(final_name) != os.path.abspath(src) and os.path.exists(src):
                        os.remove(src)

                convert_all("🛡️ 안전 모드 재인코딩", safe_cmd, safe_finalize, files)

            pbar.progress(1.0, text="완료")
            st.session_state.dl_result = ("success", f"🎉 다운로드 완료! → {save_path}")
            st.session_state.last_save_path = save_path
            
        except Exception as e:
            st.session_state.dl_result = ("error", f"오류: {e}")
        finally:
            st.session_state.is_processing = False
            st.session_state.job = None
            st.rerun()

if st.session_state.job == "mp3":
    with tab2_slot, job_guard("mp3") as proceed:
        if not proceed:
            st.rerun()   # 이전 실행이 이미 작업을 끝냈으면 결과를 보여주러 다시 그린다
        ffmpeg_exe = get_ffmpeg_path()
        src = st.session_state.mp3_target
        status = st.empty()
        pbar = st.progress(0)
        status.info("🎵 MP3 변환 중...")
        try:
            if not src or not os.path.exists(src):
                raise FileNotFoundError(f"파일을 찾을 수 없습니다: {src}")
            out = os.path.splitext(src)[0] + ".mp3"
            if os.path.abspath(out) == os.path.abspath(src):
                raise ValueError("이미 MP3 파일입니다.")
            total_dur = probe_duration(src)
            cmd = [ffmpeg_exe, '-y', '-i', src, '-vn', '-c:a', 'libmp3lame', '-b:a', '192k', out]
            run_ffmpeg_with_progress(cmd, total_dur, make_throttled(
                lambda frac: pbar.progress(frac, text=f"🎵 MP3 변환 {frac * 100:.0f}%")
            ))

            pbar.progress(1.0, text="🎵 MP3 변환 100%")
            status.success("✅ MP3 변환 완료!")
            st.session_state.mp3_result = ("success", f"🎵 MP3 변환 완료! → {out}")
        except Exception as e:
            status.empty()
            pbar.empty()
            st.session_state.mp3_result = ("error", f"오류: {e}")
        finally:
            st.session_state.is_processing = False
            st.session_state.job = None
            st.session_state.mp3_target = None
            st.rerun()

if st.session_state.job == "cut":
    with tab2_slot, job_guard("cut") as proceed:
        if not proceed:
            st.rerun()   # 이전 실행이 이미 작업을 끝냈으면 결과를 보여주러 다시 그린다
        ffmpeg_exe = get_ffmpeg_path()
        segments = []
        pattern = re.compile(r'(?:\[|\(|^)?(\d{1,2}:\d{2}(?::\d{2})?)(?:\]|\)|:|-)?\s*(.*)')

        try:
            if not video_path or not os.path.exists(video_path):
                raise FileNotFoundError(f"파일을 찾을 수 없습니다: {video_path}")
            lines = [l.strip() for l in (timestamps or "").split('\n') if l.strip()]
            for line in lines:
                m = pattern.search(line)
                if m:
                    clean_name = re.sub(r'[<>:"/\\|?*]', '_', re.sub(r'^[-: ]+', '', m.group(2)).strip()) or "NoTitle"
                    segments.append((parse_time(m.group(1)), clean_name))

            if not segments:
                st.session_state.cut_result = (
                    "warning",
                    "타임스탬프를 인식하지 못했습니다. 예) `0:00 인트로` 또는 `00:00:00 제목` 형식으로 입력하세요.",
                )
            else:
                folder = os.path.dirname(video_path)
                save_dir = os.path.join(folder, f"{os.path.splitext(os.path.basename(video_path))[0]}_편집본")
                os.makedirs(save_dir, exist_ok=True)
                bar = st.progress(0)
                total_len = probe_duration(video_path)
                n = len(segments)

                for i, (sec, title) in enumerate(segments):
                    out = os.path.join(save_dir, f"{i+1:02d}_{title}.mp4")
                    cmd = [ffmpeg_exe, '-y', '-ss', str(sec), '-i', video_path]
                    if i < n - 1:
                        seg_len = segments[i+1][0] - sec
                        cmd += ['-t', str(seg_len)]
                    else:
                        seg_len = max(total_len - sec, 0)

                    if fast_mode: cmd += ['-c', 'copy', '-avoid_negative_ts', 'make_zero', out]
                    else: cmd += ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '23', '-c:a', 'aac', out]

                    # 전체 막대 = (끝난 구간 + 현재 구간 진행률) / 구간 수, 글자는 현재 구간 기준
                    def show_cut(frac, i=i, title=title, seg_len=seg_len):
                        label = f"✂️ {i + 1}/{n} 구간 · {md_escape(title)}"
                        label += f" · {frac * 100:.0f}%" if seg_len > 0 else ""
                        bar.progress(min((i + frac) / n, 1.0), text=label)

                    show_cut(0.0)
                    run_ffmpeg_with_progress(cmd, seg_len, make_throttled(show_cut))
                
                st.session_state.cut_result = (
                    "success",
                    f"✂️ 자르기 완료! {len(segments)}개 파일 저장됨 → {save_dir}",
                )
                st.session_state.last_save_path = save_dir 
        except Exception as e:
            st.session_state.cut_result = ("error", f"오류: {e}")
        finally:
            st.session_state.is_processing = False
            st.session_state.job = None
            st.rerun()
