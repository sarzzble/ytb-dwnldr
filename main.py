import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="Video İndirici (YouTube & Instagram)")

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys._MEIPASS)
else:
    BASE_DIR = Path(__file__).resolve().parent

BIN_DIR = BASE_DIR / "yt-dlp"
YT_DLP_EXE = BIN_DIR / "yt-dlp.exe"

SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

tasks: dict[str, dict] = {}
info_cache: dict[str, str] = {}
client_state = {
    "connected": False,
    "last_seen": time.time(),
}


class InfoRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    quality: str = "best"
    is_playlist: bool = False


def is_valid_url(url: str) -> bool:
    u = url.strip().lower()
    return u.startswith("http://") or u.startswith("https://")


def parse_url_context(url: str) -> dict:
    """Linkin platformunu ve oynatma listesi durumunu analiz eder."""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    query = parse_qs(parsed.query)

    is_instagram = "instagram.com" in host
    is_youtube = "youtube.com" in host or "youtu.be" in host

    is_pure_playlist = False
    has_attached_playlist = False
    playlist_url = ""

    if is_youtube:
        has_video_id = ("v" in query and bool(query["v"][0])) or ("youtu.be" in host and len(path.strip("/")) > 0)
        list_id = query["list"][0] if ("list" in query and query["list"][0]) else ""
        is_downloadable_list = bool(list_id) and not list_id.startswith("RD")

        if path.startswith("/playlist") or (is_downloadable_list and not has_video_id):
            is_pure_playlist = True
        elif has_video_id and is_downloadable_list:
            has_attached_playlist = True
            playlist_url = f"https://www.youtube.com/playlist?list={list_id}"

    return {
        "platform": "instagram" if is_instagram else ("youtube" if is_youtube else "other"),
        "is_instagram": is_instagram,
        "is_pure_playlist": is_pure_playlist,
        "has_attached_playlist": has_attached_playlist,
        "playlist_url": playlist_url,
    }


def extract_available_heights(info: dict) -> list[int]:
    """Videonun format listesinden mevcut çözünürlük (height) değerlerini çıkarır."""
    heights: set[int] = set()
    for fmt in info.get("formats") or []:
        vcodec = fmt.get("vcodec")
        height = fmt.get("height")
        if vcodec and vcodec != "none" and isinstance(height, int) and height >= 144:
            heights.add(height)

    if not heights and isinstance(info.get("height"), int) and info["height"] >= 144:
        heights.add(info["height"])

    return sorted(heights, reverse=True)


def kill_process_tree(proc: subprocess.Popen | None):
    if not proc or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                creationflags=SUBPROCESS_FLAGS,
            )
        else:
            proc.kill()
    except Exception:
        pass


def run_yt_dlp_sync(cmd: list[str], timeout: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=SUBPROCESS_FLAGS,
    )


def build_playlist_preview(pl_info: dict) -> dict:
    entries = [e for e in (pl_info.get("entries") or []) if e]
    first_thumb = ""
    if entries and entries[0].get("thumbnails"):
        first_thumb = entries[0]["thumbnails"][-1].get("url", "")
    elif entries and entries[0].get("thumbnail"):
        first_thumb = entries[0]["thumbnail"]

    return {
        "title": f"Oynatma Listesi: {pl_info.get('title', 'Adsız Liste')}",
        "thumbnail": pl_info.get("thumbnail") or first_thumb,
        "duration": f"Toplam {len(entries)} video (ZIP)",
        "uploader": pl_info.get("uploader") or pl_info.get("channel") or "YouTube Listesi",
        "qualities": [2160, 1440, 1080, 720, 480],
    }


def cleanup_temp_dir(temp_dir: str, task_id: str):
    shutil.rmtree(temp_dir, ignore_errors=True)
    tasks.pop(task_id, None)


def shutdown_process():
    time.sleep(0.3)
    os._exit(0)


def heartbeat_watchdog():
    """Tarayıcı sekmesi kapandığında sunucuyu otomatik kapatır."""
    start_time = time.time()
    while True:
        time.sleep(1.5)
        now = time.time()
        if not client_state["connected"] and (now - start_time > 20):
            os._exit(0)
        if client_state["connected"] and (now - client_state["last_seen"] > 5):
            os._exit(0)


def download_worker(task_id: str, cmd: list[str], temp_dir: Path, is_playlist: bool, is_instagram: bool):
    tasks[task_id]["status"] = "downloading"
    tasks[task_id]["message"] = "İndirme başlatılıyor..."

    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=SUBPROCESS_FLAGS,
        )
        tasks[task_id]["process"] = process

        last_error_line = ""
        playlist_info = ""

        for raw_line in process.stdout:
            if tasks.get(task_id, {}).get("cancelled"):
                break

            line = raw_line.strip()
            if not line:
                continue

            if "[download] Downloading item" in line:
                parts = line.split("Downloading item")[-1].strip()
                playlist_info = f"[Liste: {parts}] "

            elif line.startswith("PROGRESS|"):
                parts = line.split("|")
                if len(parts) >= 4:
                    pct_str = parts[1].replace("%", "").strip()
                    speed = parts[2].strip()
                    eta = parts[3].strip()
                    try:
                        pct = float(pct_str)
                    except ValueError:
                        pct = tasks[task_id]["percent"]

                    tasks[task_id].update({
                        "status": "downloading",
                        "percent": pct,
                        "message": f"{playlist_info}İndiriliyor... %{pct:.1f} ({speed} - Kalan: {eta})",
                    })
            elif "[Merger]" in line or "[ExtractAudio]" in line or "ffmpeg" in line.lower():
                tasks[task_id].update({
                    "status": "processing",
                    "percent": 99.0,
                    "message": f"{playlist_info}FFmpeg ile işleniyor...",
                })
            elif "ERROR:" in line:
                last_error_line = line.split("ERROR:", 1)[-1].strip()

        process.wait()

        if tasks.get(task_id, {}).get("cancelled"):
            shutil.rmtree(temp_dir, ignore_errors=True)
            tasks[task_id].update({
                "status": "cancelled",
                "message": "İndirme kullanıcı tarafından iptal edildi.",
            })
            return

        if process.returncode != 0:
            shutil.rmtree(temp_dir, ignore_errors=True)
            tasks[task_id].update({
                "status": "error",
                "message": last_error_line or "İndirme sırasında bir hata oluştu.",
            })
            return

        files = [f for f in temp_dir.rglob("*") if f.is_file() and f.name != "cached_info.json"]
        if not files:
            shutil.rmtree(temp_dir, ignore_errors=True)
            tasks[task_id].update({
                "status": "error",
                "message": "İndirilen dosya oluşturulamadı.",
            })
            return

        if len(files) == 1 and not is_playlist:
            ready_file = files[0]
        else:
            subfolders = [d for d in temp_dir.iterdir() if d.is_dir()]
            archive_name = subfolders[0].name if subfolders else ("instagram_gonderi" if is_instagram else "video_playlist")
            zip_base = temp_dir / archive_name
            zip_path = shutil.make_archive(
                str(zip_base),
                "zip",
                root_dir=subfolders[0] if subfolders else temp_dir,
            )
            ready_file = Path(zip_path)

        tasks[task_id].update({
            "status": "completed",
            "percent": 100.0,
            "file_path": str(ready_file),
            "filename": ready_file.name,
            "message": "Hazır! Dosya tarayıcıya aktarılıyor...",
        })

    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        tasks[task_id].update({
            "status": "error",
            "message": f"Sistem hatası: {exc}",
        })


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    index_file = BASE_DIR / "static" / "index.html"
    return index_file.read_text(encoding="utf-8")


@app.post("/api/heartbeat")
async def heartbeat():
    client_state["connected"] = True
    client_state["last_seen"] = time.time()
    return {"ok": True}


@app.post("/api/shutdown")
async def shutdown():
    threading.Thread(target=shutdown_process, daemon=True).start()
    return {"status": "closing"}


@app.post("/api/info")
async def get_video_info(req: InfoRequest):
    if not YT_DLP_EXE.exists():
        raise HTTPException(status_code=500, detail="yt-dlp.exe bulunamadı.")

    url = req.url.strip()
    if not is_valid_url(url):
        raise HTTPException(status_code=400, detail="Geçersiz link. URL 'http://' veya 'https://' ile başlamalıdır.")

    ctx = parse_url_context(url)

    if ctx["is_instagram"]:
        main_cmd = [
            str(YT_DLP_EXE),
            "--force-ipv4",
            "--socket-timeout", "45",
            "--retries", "3",
            "--no-warnings",
            "--dump-json",
            url,
        ]
    else:
        main_cmd = [
            str(YT_DLP_EXE),
            "--force-ipv4",
            "--socket-timeout", "15",
            "--no-warnings",
            "--dump-single-json",
            "--flat-playlist" if ctx["is_pure_playlist"] else "--no-playlist",
            url,
        ]

    try:
        if ctx["has_attached_playlist"]:
            pl_cmd = [
                str(YT_DLP_EXE),
                "--force-ipv4",
                "--socket-timeout", "15",
                "--no-warnings",
                "--dump-single-json",
                "--flat-playlist",
                ctx["playlist_url"],
            ]
            result, pl_result = await asyncio.gather(
                asyncio.to_thread(run_yt_dlp_sync, main_cmd, 35),
                asyncio.to_thread(run_yt_dlp_sync, pl_cmd, 25),
                return_exceptions=True,
            )
            if isinstance(result, Exception):
                raise result
        else:
            result = await asyncio.to_thread(run_yt_dlp_sync, main_cmd, 45)
            pl_result = None
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=408, detail="Bağlantı zaman aşımına uğradı. Lütfen bağlantınızı veya linki kontrol edin.")

    if result.returncode != 0 or not result.stdout.strip():
        err_detail = "Video bilgisi alınamadı. Linki kontrol edin."
        if result.stderr and "ERROR:" in result.stderr:
            raw_err = result.stderr.split("ERROR:")[-1].strip().splitlines()[0]
            err_detail = f"Bilgi alınamadı: {raw_err}"
        raise HTTPException(status_code=400, detail=err_detail)

    try:
        lines = [line for line in result.stdout.strip().splitlines() if line.strip()]
        if ctx["is_instagram"] and len(lines) > 1:
            entries = [json.loads(line) for line in lines]
            first = entries[0]
            carousel_preview = {
                "title": f"Instagram Çoklu Gönderi ({len(entries)} video)",
                "thumbnail": first.get("thumbnail") or "",
                "duration": f"Toplam {len(entries)} video (ZIP)",
                "uploader": first.get("uploader") or "Instagram",
                "qualities": [],
            }
            return {
                "platform": "instagram",
                "is_playlist": True,
                "is_pure_playlist": True,
                "has_playlist_option": True,
                "playlist_preview": carousel_preview,
                **carousel_preview,
            }
        info = json.loads(lines[0])
        if ctx["is_instagram"]:
            info_cache[url] = lines[0]
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Sunucudan gelen video verisi okunamadı.")

    # Saf YouTube Oynatma Listesi
    if ctx["is_pure_playlist"] and (info.get("_type") == "playlist" or "entries" in info):
        pl_preview = build_playlist_preview(info)
        return {
            "platform": ctx["platform"],
            "is_playlist": True,
            "is_pure_playlist": True,
            "has_playlist_option": True,
            "playlist_preview": pl_preview,
            **pl_preview,
        }

    # Tekil Video
    playlist_preview = None
    if pl_result and not isinstance(pl_result, Exception) and pl_result.returncode == 0 and pl_result.stdout.strip():
        try:
            pl_json = json.loads(pl_result.stdout)
            if pl_json.get("_type") == "playlist" or "entries" in pl_json:
                playlist_preview = build_playlist_preview(pl_json)
        except Exception:
            playlist_preview = None

    qualities = [] if ctx["is_instagram"] else extract_available_heights(info)

    return {
        "platform": ctx["platform"],
        "is_playlist": False,
        "is_pure_playlist": False,
        "has_playlist_option": playlist_preview is not None,
        "playlist_preview": playlist_preview,
        "title": info.get("title") or "Başlıksız Video",
        "thumbnail": info.get("thumbnail") or "",
        "duration": info.get("duration_string") or "Bilinmiyor",
        "uploader": info.get("uploader") or info.get("channel") or "Bilinmiyor",
        "qualities": qualities,
    }


@app.post("/api/download")
async def start_download(req: DownloadRequest):
    if not YT_DLP_EXE.exists():
        raise HTTPException(status_code=500, detail="yt-dlp.exe bulunamadı.")

    url = req.url.strip()
    if not is_valid_url(url):
        raise HTTPException(status_code=400, detail="Geçersiz link. Lütfen geçerli bir URL girin.")

    ctx = parse_url_context(url)

    task_id = str(uuid.uuid4())
    temp_dir = Path(tempfile.mkdtemp(prefix="ytb_dwnldr_"))

    tasks[task_id] = {
        "status": "queued",
        "percent": 0.0,
        "temp_dir": str(temp_dir),
        "message": "Hazırlanıyor...",
        "process": None,
        "cancelled": False,
    }

    if ctx["is_instagram"]:
        output_template = (
            str(temp_dir / "%(uploader)s_%(id)s" / "%(autonumber)s - %(uploader)s_%(id)s.%(ext)s")
            if req.is_playlist
            else str(temp_dir / "%(uploader)s_%(id)s.%(ext)s")
        )
        cmd = [
            str(YT_DLP_EXE),
            "--force-ipv4",
            "--socket-timeout", "45",
            "--retries", "3",
            "-N", "4",
            "--ffmpeg-location", str(BIN_DIR),
            "--newline",
            "--progress-template", "PROGRESS|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
            "-o", output_template,
        ]
        if req.quality == "mp3":
            cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]

        cached_json = info_cache.get(url)
        if cached_json and not req.is_playlist:
            info_file = temp_dir / "cached_info.json"
            info_file.write_text(cached_json, encoding="utf-8")
            cmd += ["--load-info-json", str(info_file)]
        else:
            cmd.append(url)
    else:
        target_url = ctx["playlist_url"] if (req.is_playlist and ctx["playlist_url"]) else url
        output_template = (
            str(temp_dir / "%(playlist_title)s" / "%(playlist_index)s - %(title)s.%(ext)s")
            if req.is_playlist
            else str(temp_dir / "%(title)s.%(ext)s")
        )
        playlist_flag = "--yes-playlist" if req.is_playlist else "--no-playlist"

        cmd = [
            str(YT_DLP_EXE),
            "--force-ipv4",
            "--ffmpeg-location", str(BIN_DIR),
            "--socket-timeout", "25",
            playlist_flag,
            "--newline",
            "--progress-template", "PROGRESS|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
            "-o", output_template,
        ]
        if req.quality == "mp3":
            cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
        elif req.quality.isdigit():
            cmd += [
                "-f", f"bestvideo[height<={req.quality}]+bestaudio/best[height<={req.quality}]/best",
                "--merge-output-format", "mp4",
            ]
        else:
            cmd += [
                "-f", "bestvideo+bestaudio/best",
                "--merge-output-format", "mp4",
            ]
        cmd.append(target_url)

    thread = threading.Thread(
        target=download_worker,
        args=(task_id, cmd, temp_dir, req.is_playlist, ctx["is_instagram"]),
        daemon=True,
    )
    thread.start()

    return {"task_id": task_id}


@app.post("/api/cancel/{task_id}")
async def cancel_download(task_id: str):
    task = tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Aktif görev bulunamadı.")

    task["cancelled"] = True
    task["status"] = "cancelled"
    task["message"] = "İndirme iptal ediliyor..."
    kill_process_tree(task.get("process"))
    shutil.rmtree(task["temp_dir"], ignore_errors=True)
    return {"status": "cancelled"}


@app.get("/api/progress/{task_id}")
async def stream_progress(task_id: str):
    if task_id not in tasks:
        raise HTTPException(status_code=404, detail="Görev bulunamadı.")

    async def event_generator():
        while True:
            task = tasks.get(task_id)
            if not task:
                break
            payload = {
                "status": task["status"],
                "percent": task["percent"],
                "message": task["message"],
            }
            yield f"data: {json.dumps(payload)}\n\n"
            if task["status"] in ("completed", "error", "cancelled"):
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/fetch-file/{task_id}")
async def fetch_completed_file(task_id: str, background_tasks: BackgroundTasks):
    task = tasks.get(task_id)
    if not task or task.get("status") != "completed":
        raise HTTPException(status_code=404, detail="Dosya hazır değil veya süresi dolmuş.")

    file_path = Path(task["file_path"])
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Dosya bulunamadı.")

    background_tasks.add_task(cleanup_temp_dir, task["temp_dir"], task_id)

    return FileResponse(path=file_path, filename=task["filename"])


@app.post("/api/update")
async def update_yt_dlp():
    result = await asyncio.to_thread(run_yt_dlp_sync, [str(YT_DLP_EXE), "-U"], 30)
    return {"output": (result.stdout or result.stderr).strip()}


def is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def open_browser():
    time.sleep(1.0)
    webbrowser.open("http://127.0.0.1:8000")


if __name__ == "__main__":
    if is_port_in_use(8000):
        webbrowser.open("http://127.0.0.1:8000")
        sys.exit(0)

    threading.Thread(target=open_browser, daemon=True).start()
    threading.Thread(target=heartbeat_watchdog, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=8000, log_config=None)