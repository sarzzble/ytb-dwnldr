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
import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="Local Video Downloader")

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys._MEIPASS)
    APP_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
    APP_DIR = BASE_DIR

BIN_DIR = BASE_DIR / "yt-dlp"
YT_DLP_EXE = BIN_DIR / "yt-dlp.exe"

SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

tasks: dict[str, dict] = {}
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


def get_cookie_args() -> list[str]:
    """Uygulama klasöründe cookies.txt varsa otomatik olarak yt-dlp'ye ekler."""
    cookie_file = APP_DIR / "cookies.txt"
    if cookie_file.exists() and cookie_file.is_file():
        return ["--cookies", str(cookie_file)]
    return []


def is_valid_url(url: str) -> bool:
    u = url.strip().lower()
    return u.startswith("http://") or u.startswith("https://")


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
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=SUBPROCESS_FLAGS,
    )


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


def download_worker(task_id: str, cmd: list[str], temp_dir: Path, is_playlist: bool):
    tasks[task_id]["status"] = "downloading"
    tasks[task_id]["message"] = "İndirme başlatılıyor..."

    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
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
            err_msg = last_error_line or "İndirme sırasında bir hata oluştu."
            if "login" in err_msg.lower() or "cookies" in err_msg.lower() or "instagram" in err_msg.lower():
                err_msg += " (Instagram için uygulama klasörüne cookies.txt eklemeniz gerekebilir.)"
            tasks[task_id].update({
                "status": "error",
                "message": err_msg,
            })
            return

        files = [f for f in temp_dir.rglob("*") if f.is_file()]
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
            archive_name = subfolders[0].name if subfolders else "video_playlist"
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

    cmd = [
        str(YT_DLP_EXE),
        "--socket-timeout", "10",
        "--no-warnings",
        "--dump-single-json",
        "--flat-playlist",
        *get_cookie_args(),
        url,
    ]

    try:
        result = await asyncio.to_thread(run_yt_dlp_sync, cmd, 15)
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=408,
            detail="Bağlantı zaman aşımına uğradı. Instagram linkiyse oturum (cookies.txt) gerekebilir.",
        )

    if result.returncode != 0 or not result.stdout.strip():
        err_detail = "Video bilgisi alınamadı. Linki veya erişim izinlerini kontrol edin."
        if result.stderr and "ERROR:" in result.stderr:
            raw_err = result.stderr.split("ERROR:")[-1].strip().splitlines()[0]
            err_detail = f"Bilgi alınamadı: {raw_err}"
        raise HTTPException(status_code=400, detail=err_detail)

    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Sunucudan gelen video verisi okunamadı.")

    if info.get("_type") == "playlist" or "entries" in info:
        entries = list(info.get("entries") or [])
        first_thumb = ""
        if entries and entries[0].get("thumbnails"):
            first_thumb = entries[0]["thumbnails"][-1].get("url", "")
        return {
            "is_playlist": True,
            "title": f"Oynatma Listesi: {info.get('title', 'Adsız Liste')}",
            "thumbnail": info.get("thumbnail") or first_thumb,
            "duration": f"{len(entries)} video",
            "uploader": info.get("uploader") or info.get("channel") or "Liste",
            "qualities": [2160, 1440, 1080, 720, 480],
        }

    qualities = extract_available_heights(info)

    return {
        "is_playlist": False,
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

    if req.is_playlist:
        output_template = str(temp_dir / "%(playlist_title)s" / "%(playlist_index)s - %(title)s.%(ext)s")
        playlist_flag = "--yes-playlist"
    else:
        output_template = str(temp_dir / "%(title)s.%(ext)s")
        playlist_flag = "--no-playlist"

    cmd = [
        str(YT_DLP_EXE),
        "--ffmpeg-location", str(BIN_DIR),
        "--socket-timeout", "15",
        playlist_flag,
        "--newline",
        "--progress-template", "PROGRESS|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        *get_cookie_args(),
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

    cmd.append(url)

    thread = threading.Thread(
        target=download_worker,
        args=(task_id, cmd, temp_dir, req.is_playlist),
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