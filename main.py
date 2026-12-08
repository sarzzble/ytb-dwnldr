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

app = FastAPI(title="Local YouTube Downloader")

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys._MEIPASS)
else:
    BASE_DIR = Path(__file__).resolve().parent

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


def run_yt_dlp_sync(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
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
        # Tarayıcı ilk 20 saniye içinde hiç bağlanmadıysa kapat
        if not client_state["connected"] and (now - start_time > 20):
            os._exit(0)
        # Bağlı sekme kapandıktan 5 saniye sonra kapat (F5 yenilemesini etkilemez)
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

        last_error_line = ""
        playlist_info = ""

        for raw_line in process.stdout:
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
                last_error_line = line

        process.wait()

        if process.returncode != 0:
            shutil.rmtree(temp_dir, ignore_errors=True)
            tasks[task_id].update({
                "status": "error",
                "message": last_error_line or "İndirme sırasında bir hata oluştu.",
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
            archive_name = subfolders[0].name if subfolders else "youtube_playlist"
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

    cmd = [str(YT_DLP_EXE), "--dump-single-json", "--flat-playlist", req.url]
    result = await asyncio.to_thread(run_yt_dlp_sync, cmd)

    if result.returncode != 0:
        raise HTTPException(status_code=400, detail="Video bilgisi alınamadı. Linki kontrol edin.")

    info = json.loads(result.stdout)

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
            "uploader": info.get("uploader") or info.get("channel") or "YouTube",
        }

    return {
        "is_playlist": False,
        "title": info.get("title"),
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration_string") or "Bilinmiyor",
        "uploader": info.get("uploader") or "Bilinmiyor",
    }


@app.post("/api/download")
async def start_download(req: DownloadRequest):
    if not YT_DLP_EXE.exists():
        raise HTTPException(status_code=500, detail="yt-dlp.exe bulunamadı.")

    task_id = str(uuid.uuid4())
    temp_dir = Path(tempfile.mkdtemp(prefix="ytb_dwnldr_"))

    tasks[task_id] = {
        "status": "queued",
        "percent": 0.0,
        "temp_dir": str(temp_dir),
        "message": "Hazırlanıyor...",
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
        playlist_flag,
        "--newline",
        "--progress-template", "PROGRESS|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        "-o", output_template,
    ]

    if req.quality == "mp3":
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
    elif req.quality in ("1080", "720", "480"):
        cmd += [
            "-f", f"bestvideo[height<={req.quality}][ext=mp4]+bestaudio[ext=m4a]/best[height<={req.quality}][ext=mp4]/best[height<={req.quality}]",
            "--merge-output-format", "mp4",
        ]
    else:
        cmd += [
            "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--merge-output-format", "mp4",
        ]

    cmd.append(req.url)

    thread = threading.Thread(
        target=download_worker,
        args=(task_id, cmd, temp_dir, req.is_playlist),
        daemon=True,
    )
    thread.start()

    return {"task_id": task_id}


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
            if task["status"] in ("completed", "error"):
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
    result = await asyncio.to_thread(run_yt_dlp_sync, [str(YT_DLP_EXE), "-U"])
    return {"output": (result.stdout or result.stderr).strip()}


def is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def open_browser():
    time.sleep(1.0)
    webbrowser.open("http://127.0.0.1:8000")


if __name__ == "__main__":
    # Uygulama zaten çalışıyorsa yeni kopya açmak yerine mevcut sekmeyi aç ve çık
    if is_port_in_use(8000):
        webbrowser.open("http://127.0.0.1:8000")
        sys.exit(0)

    threading.Thread(target=open_browser, daemon=True).start()
    threading.Thread(target=heartbeat_watchdog, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=8000, log_config=None)