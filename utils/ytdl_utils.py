import os
import yt_dlp

YTDL_STATE = {}
YTSEARCH_STATE = {}

def fetch_formats(url: str) -> dict:
    """
    Blocking function to extract available formats info using yt-dlp without downloading.
    Should be run in an executor.
    """
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        return ydl.extract_info(url, download=False)

def download_video(url: str, format_id: str, is_audio: bool) -> dict:
    """
    Blocking function to download the selected format using yt-dlp.
    """
    ydl_opts = {
        'format': format_id,
        'outtmpl': 'downloads/%(title)s.%(ext)s',
        'quiet': True,
        'no_warnings': True,
    }

    if is_audio:
        ydl_opts['format'] = format_id if format_id else 'bestaudio/best'
        ydl_opts['postprocessors'] = [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'mp3',
            'preferredquality': '192',
        }]

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        file_path = ydl.prepare_filename(info)

        if is_audio:
            base_path = os.path.splitext(file_path)[0]
            if os.path.exists(base_path + ".mp3"):
                file_path = base_path + ".mp3"
        elif not os.path.exists(file_path):
            base_path = os.path.splitext(file_path)[0]
            for ext in ['.mkv', '.mp4', '.webm']:
                if os.path.exists(base_path + ext):
                    file_path = base_path + ext
                    break

        return {
            "file_path": file_path,
            "title": info.get("title", "Unknown Media")
        }

def fetch_search_results(query: str) -> dict:
    """
    Blocking function to search YouTube utilizing yt-dlp.
    """
    ydl_opts = {
        'extract_flat': 'in_playlist',
        'quiet': True,
        'no_warnings': True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        # Search the first 10 results
        return ydl.extract_info(f"ytsearch10:{query}", download=False)
