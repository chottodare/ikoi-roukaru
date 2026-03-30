#!/usr/bin/env python3
"""
Ikoi Rōkaru Server (イコイ. ローカル) v2.0.0
YouTube video library management with:
- Playlist health checking and validation
- Multi-storage support (code in dev/projects, data in COLD)
- Cookie support for private/restricted videos
- User authentication and profiles
"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import tempfile
from datetime import datetime, timedelta
from http.server import HTTPServer, ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote
import shutil
import mimetypes
import requests
import bcrypt
import secrets

# Import PathResolver for multi-location support
from path_resolver import PathResolver

# ==================== STORAGE CONFIGURATION ====================
# Data directory (COLD storage) - can be overridden via IKOI_DATA_DIR env var
DATA_DIR = Path(os.getenv('IKOI_DATA_DIR', '/mnt/data/cold/youtube-thumbnails/videos'))
# Code directory (dev/projects)
CODE_DIR = Path(__file__).parent
# Videos directory - points to DATA for compatibility
VIDEOS_DIR = DATA_DIR

# Configuration
PORT = 1401  # DDMM format: Jan 4 = 0401 → 401 < 1000 → 1401
HOST = '0.0.0.0'  # Allow Tailscale access

# Data files
WATCH_HISTORY_FILE = DATA_DIR / 'watch_history.json'
SYNC_INFO_FILE = DATA_DIR / 'sync_info.json'
SYNC_LOG_FILE = DATA_DIR / 'sync_logs.json'
SUMMARIES_FILE = DATA_DIR / 'summaries.json'
VIDEO_METADATA_CACHE = DATA_DIR / '.video_metadata.json'

# User authentication and profiles
USERS_FILE = DATA_DIR / 'users.json'
USER_PROFILES_FILE = DATA_DIR / 'user_profiles.json'
SESSION_DURATION_DAYS = 7

# Thumbnails directory
THUMBNAILS_DIR = DATA_DIR / '.thumbnails'
THUMBNAILS_DIR.mkdir(exist_ok=True)

# Gemini API Configuration
GEMINI_API_KEY_FILE = Path.home() / '.secrets/gemini_key'
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
# Gemini flash has ~1M token limit, but we'll use character limit for safety
MAX_TRANSCRIPT_CHARS = 500000

# Agent Configuration
AGENT_URL = os.getenv('SUMMARIZER_AGENT_URL', 'http://seijaku:9002')
USE_AGENT = True
AGENT_TIMEOUT = 60

# Placeholder playlist - user can update this
DEFAULT_PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLUYr4iHO-sCeVjRouLToU5lcL6hSBolmK"

# Server tracking
SERVER_START_TIME = time.time()
SERVER_VERSION = "2.0.0"
ACTIVE_IPS = set()
TOTAL_REQUESTS = 0
TRACKING_LOCK = threading.Lock()
SYNC_STATUS = {"status": "idle", "message": "", "last_check": None}
SYNC_LOCK = threading.Lock()

def update_sync_status(status: str, message: str = "", error: str = None):
    """Update both sync_info.json and global SYNC_STATUS"""
    global SYNC_STATUS
    sync_info = {}
    if SYNC_INFO_FILE.exists():
        try:
            sync_info = json.loads(SYNC_INFO_FILE.read_text())
        except:
            pass

    sync_info['sync_status'] = status
    if error:
        sync_info['sync_error'] = error
    elif message:
        sync_info['sync_message'] = message

    # Save to file
    temp_file = SYNC_INFO_FILE.with_suffix('.tmp')
    temp_file.write_text(json.dumps(sync_info, indent=2))
    temp_file.replace(SYNC_INFO_FILE)

    # Update global
    with SYNC_LOCK:
        SYNC_STATUS = {
            "status": status,
            "message": message or error or "",
            "last_check": datetime.now().isoformat()
        }

# Playlist management
PLAYLISTS_FILE = VIDEOS_DIR / 'playlists.json'
ACTIVE_PLAYLOCK_FILE = VIDEOS_DIR / '.active_sync_playlist.txt'

# YouTube authentication (cookies)
# Cookies file should be in Netscape format for yt-dlp
# Export from browser: Use extension "Get cookies.txt LOCALLY" or similar
COOKIES_FILE = VIDEOS_DIR / 'cookies-yt.txt'

def validate_cookies_format(cookies_path: Path) -> dict:
    """
    Validate cookies file format before passing to yt-dlp.

    Returns:
        dict with keys:
        - valid: bool
        - format: str | None - 'netscape', 'json', 'unknown'
        - error: str | None
        - line_count: int
    """
    if not cookies_path.exists():
        return {
            'valid': False,
            'format': None,
            'error': 'Cookies file not found',
            'line_count': 0
        }

    try:
        content = cookies_path.read_text(encoding='utf-8', errors='ignore')
        lines = content.strip().split('\n')
        line_count = len(lines)

        if line_count == 0:
            return {
                'valid': False,
                'format': 'empty',
                'error': 'Cookies file is empty',
                'line_count': 0
            }

        # Check for Netscape format (starts with headers)
        first_line = lines[0].strip()
        if first_line.startswith('#') or ('\t' in lines[1] if len(lines) > 1 else False):
            # Netscape format has tab-separated values
            # Header line: # Netscape HTTP Cookie File
            if '# Netscape' in first_line or '# HTTP Cookie File' in first_line:
                return {
                    'valid': True,
                    'format': 'netscape',
                    'error': None,
                    'line_count': line_count
                }

        # Check for JSON format
        content_stripped = content.strip()
        if content_stripped.startswith('{') and content_stripped.endswith('}'):
            try:
                json.loads(content)
                return {
                    'valid': False,
                    'format': 'json',
                    'error': 'Cookies file is in JSON format. yt-dlp requires Netscape format.',
                    'line_count': line_count,
                    'hint': 'Export cookies using "Get cookies.txt LOCALLY" extension in Netscape format.'
                }
            except json.JSONDecodeError:
                pass

        # Unknown format
        return {
            'valid': False,
            'format': 'unknown',
            'error': 'Cookies file format not recognized. Must be Netscape format.',
            'line_count': line_count
        }

    except Exception as e:
        return {
            'valid': False,
            'format': None,
            'error': f'Error reading cookies file: {str(e)}',
            'line_count': 0
        }

# Video metadata cache (in-memory)
VIDEO_CACHE = {}
VIDEO_CACHE_LOCK = threading.Lock()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


# ==================== AUTH HELPERS ====================

def load_users():
    """Load users database from file"""
    if USERS_FILE.exists():
        try:
            return json.loads(USERS_FILE.read_text())
        except (json.JSONDecodeError, IOError):
            pass
    return {"version": 1, "users": {}, "sessions": {}}


def save_users(data):
    """Atomic save of users database"""
    temp_file = USERS_FILE.with_suffix('.tmp')
    temp_file.write_text(json.dumps(data, indent=2))
    temp_file.replace(USERS_FILE)


def load_user_profiles():
    """Load user profiles from file"""
    if USER_PROFILES_FILE.exists():
        try:
            return json.loads(USER_PROFILES_FILE.read_text())
        except (json.JSONDecodeError, IOError):
            pass
    return {"version": 1, "profiles": {}}


def save_user_profiles(data):
    """Atomic save of user profiles"""
    temp_file = USER_PROFILES_FILE.with_suffix('.tmp')
    temp_file.write_text(json.dumps(data, indent=2))
    temp_file.replace(USER_PROFILES_FILE)


def hash_password(password: str) -> str:
    """Hash password with bcrypt"""
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')


def verify_password(password: str, password_hash: str) -> bool:
    """Verify password against hash"""
    try:
        return bcrypt.checkpw(password.encode('utf-8'), password_hash.encode('utf-8'))
    except Exception:
        return False


def generate_session_token():
    """Generate secure random session token"""
    return secrets.token_urlsafe(32)


def get_session_username(request_handler):
    """Get username from session cookie"""
    cookie_header = request_handler.headers.get('Cookie')
    if not cookie_header:
        return None

    cookies = {}
    for part in cookie_header.split(';'):
        part = part.strip()
        if '=' in part:
            key, value = part.split('=', 1)
            cookies[key.strip()] = value.strip()

    session_token = cookies.get('session')
    if not session_token:
        return None

    users_db = load_users()
    sessions = users_db.get('sessions', {})

    if session_token in sessions:
        session = sessions[session_token]
        try:
            expires_at = datetime.fromisoformat(session['expires_at'])
            if datetime.now() < expires_at:
                return session['username']
            else:
                # Remove expired session
                del sessions[session_token]
                save_users(users_db)
        except (ValueError, KeyError):
            # Invalid session format, remove it
            if session_token in sessions:
                del sessions[session_token]
                save_users(users_db)

    return None


def set_session_cookie(request_handler, session_token):
    """Set session cookie in response"""
    max_age = SESSION_DURATION_DAYS * 86400
    cookie = f"session={session_token}; HttpOnly; SameSite=Strict; Max-Age={max_age}; Path=/"
    request_handler.send_header('Set-Cookie', cookie)


def clear_session_cookie(request_handler):
    """Clear session cookie"""
    request_handler.send_header('Set-Cookie', 'session=; HttpOnly; SameSite=Strict; Max-Age=0; Path=/')

# ==================== END AUTH HELPERS ====================


class VideoLibraryHandler(SimpleHTTPRequestHandler):
    """Custom handler that serves API endpoints and static files"""

    # Class variable to hold PathResolver instance (shared across all requests)
    path_resolver = None

    def __init__(self, *args, **kwargs):
        # Initialize PathResolver on first request
        if VideoLibraryHandler.path_resolver is None:
            VideoLibraryHandler.path_resolver = PathResolver(SYNC_INFO_FILE, VIDEOS_DIR)
            logger.info(f"Initialized PathResolver with {len(VideoLibraryHandler.path_resolver.locations)} location(s)")

        # Set directory for static files (use primary location)
        super().__init__(*args, directory=str(VIDEOS_DIR), **kwargs)

    def log_request(self, code='-', size='-'):
        """Track active IPs and request count"""
        global ACTIVE_IPS, TOTAL_REQUESTS
        client_ip = self.client_address[0]
        with TRACKING_LOCK:
            ACTIVE_IPS.add(client_ip)
            TOTAL_REQUESTS += 1
        super().log_request(code, size)

    def log_message(self, format, *args):
        """Suppress default request logging"""
        pass

    def cleanup_request(self):
        """Called when request is done"""
        global ACTIVE_IPS
        client_ip = self.client_address[0]
        with TRACKING_LOCK:
            ACTIVE_IPS.discard(client_ip)
        try:
            super().cleanup_request()
        except:
            pass

    def end_headers(self):
        """Add CORS headers for Tailscale access"""
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        # Cache-busting for HTML/JS to always get latest version
        if self.path.endswith('.html') or self.path.endswith('.js') or self.path == '/':
            self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Expires', '0')
        super().end_headers()

    def do_OPTIONS(self):
        """Handle preflight requests"""
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        """Route GET requests"""
        parsed = urlparse(self.path)
        path = parsed.path

        # API routes
        if path == '/':
            self.serve_index()
        elif path == '/api/health':
            self.api_get_health()
        elif path == '/api/videos':
            self.api_get_videos(parsed.query)
        elif path == '/api/watch':
            self.api_get_watch_history()
        elif path.startswith('/api/watch/'):
            video_id = path.split('/')[-1]
            self.api_get_watch_video(video_id)
        elif path == '/api/categories':
            self.api_get_categories()
        elif path == '/api/recent':
            self.api_get_recent_videos()
        elif path == '/api/sync/status':
            self.api_get_sync_status()
        elif path == '/api/logs':
            self.api_get_logs()
        elif path == '/api/summaries':
            self.api_get_all_summaries()
        elif path.startswith('/api/summaries/'):
            video_id = path.split('/')[-1]
            self.api_get_summary(video_id)
        elif path.startswith('/api/videos/') and '/subtitles/status' in path:
            # GET /api/videos/{video_id}/subtitles/status?lang=auto
            parts = path.split('/')
            video_id = parts[3]
            params = parse_qs(parsed.query)
            lang = params.get('lang', ['auto'])[0]
            self.api_get_subtitle_status(video_id, lang)
        elif path.startswith('/videos/'):
            # Serve video files with proper MIME type
            self.serve_video(path[8:])
        elif path.startswith('/thumbnails/'):
            # Serve thumbnail images
            self.serve_thumbnail(path[12:])  # '/thumbnails/' is 12 chars
        elif path.startswith('/api/channel/fetch'):
            # Fetch video list from channel/playlist
            self.api_channel_fetch(parsed.query)
        elif path == '/api/auth/me':
            # Get current authenticated user
            self.api_auth_me()
        elif path == '/api/auth/users':
            # List all users (for login dropdown)
            self.api_auth_users()
        elif path == '/api/settings':
            # Get user settings
            self.api_get_settings()
        elif path == '/api/locations/status':
            # Get status of all download locations
            self.api_locations_status()
        elif path == '/api/playlists':
            # Get all playlists
            self.api_playlists_get()
        elif path.startswith('/api/subtitles/'):
            # Serve subtitle files
            parts = path.split('/')
            if len(parts) >= 5:
                video_id = parts[3]
                lang = parts[4]
                self.serve_subtitle(video_id, lang)
            else:
                self.send_error(404, "Not Found")
        else:
            # Default to static file serving
            super().do_GET()

    def do_POST(self):
        """Route POST requests"""
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith('/api/watch/'):
            video_id = path.split('/')[-1]
            self.api_save_watch_progress(video_id)
        elif path.startswith('/api/skip/'):
            video_id = path.split('/')[-1]
            self.api_skip_video(video_id)
        elif path.startswith('/api/favorite/'):
            video_id = path.split('/')[-1]
            self.api_toggle_favorite(video_id)
        elif path.startswith('/api/summaries/'):
            video_id = path.split('/')[-1]
            self.api_generate_summary(video_id)
        elif path == '/api/sync/refresh':
            self.api_sync_refresh()
        elif path == '/api/thumbnails/generate':
            self.api_generate_thumbnails()
        elif path == '/api/channel/download':
            # Download selected videos from channel
            self.api_channel_download()
        elif path == '/api/channel/summarize':
            # Summarize selected videos
            self.api_channel_summarize()
        elif path == '/api/auth/register':
            # Register new user
            self.api_auth_register()
        elif path == '/api/auth/login':
            # Login user
            self.api_auth_login()
        elif path == '/api/auth/logout':
            # Logout user
            self.api_auth_logout()
        elif path == '/api/settings':
            # Save user settings
            self.api_save_settings()
        elif path == '/api/cookies/validate':
            # Validate cookies file format
            self.api_cookies_validate()
        elif path.startswith('/api/cookies/clear'):
            # Clear or delete cookies file
            self.api_cookies_clear()
        elif path.startswith('/api/cookies/upload'):
            # Upload new cookies file
            self.api_cookies_upload()
        elif path == '/api/playlists':
            # Create new playlist
            self.api_playlists_create()
        elif path.startswith('/api/playlists/') and path.endswith('/sync'):
            # Sync specific playlist
            playlist_id = path.split('/')[3]
            self.api_playlists_sync(playlist_id)
        elif path.startswith('/api/playlists/') and path.endswith('/validate'):
            # Validate specific playlist
            playlist_id = path.split('/')[3]
            self.api_playlists_validate(playlist_id)
        elif path.startswith('/api/subtitles/') and '/download/' in path:
            # Download subtitles from YouTube
            parts = path.split('/')
            video_id = parts[3]
            lang = parts[5]
            self.api_download_subtitles(video_id, lang)
        else:
            self.send_error(404, "Not Found")

    def do_PUT(self):
        """Route PUT requests"""
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith('/api/playlists/'):
            parts = path.split('/')
            if len(parts) >= 5 and parts[4] == 'validate':
                # PUT /api/playlists/:id/validate
                playlist_id = parts[3]
                self.api_playlists_validate(playlist_id)
            else:
                playlist_id = parts[3]
                self.api_playlists_update(playlist_id)
        else:
            self.send_error(404, "Not Found")

    def do_DELETE(self):
        """Route DELETE requests"""
        from urllib.parse import unquote

        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith('/api/videos/'):
            video_id = unquote(path.split('/')[-1])
            self.api_delete_video(video_id)
        elif path.startswith('/api/playlists/'):
            playlist_id = path.split('/')[3]
            self.api_playlists_delete(playlist_id)
        else:
            self.send_error(404, "Not Found")

    def serve_index(self):
        """Serve the main index.html"""
        index_path = VIDEOS_DIR / 'index.html'
        if index_path.exists():
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(index_path.read_bytes())
        else:
            self.send_error(404, "index.html not found")

    def serve_video(self, filename):
        """Serve video files with proper MIME type from any location"""
        filename = unquote(filename)  # Decode URL encoding (%20 → space, etc.)

        # Path safety: reject traversal attempts
        if '..' in filename or filename.startswith('/'):
            self.send_error(400, "Invalid path")
            return

        # Extract title without extension
        title = Path(filename).stem

        # Find video across all locations using PathResolver
        file_path = self.path_resolver.find_video_file(title)

        if not file_path or not file_path.exists():
            self.send_error(404, "File not found")
            return

        # Ensure file is within allowed locations
        allowed = False
        for loc in self.path_resolver.get_all_locations():
            try:
                if str(file_path.resolve()).startswith(str(loc.resolve())):
                    allowed = True
                    break
            except:
                pass

        if not allowed:
            self.send_error(403, "Access denied")
            return

        # Determine content type
        ext = file_path.suffix.lower()
        content_type = {
            '.mp4': 'video/mp4',
            '.webm': 'video/webm',
            '.mkv': 'video/x-matroska',
            '.vtt': 'text/vtt',
        }.get(ext, 'application/octet-stream')

        # Support range requests for video seeking
        file_size = file_path.stat().st_size
        range_header = self.headers.get('Range')

        if range_header:
            # Parse and validate Range header
            try:
                start, end = self.parse_range(range_header, file_size)
                if start < 0 or end < 0 or start > end or start >= file_size:
                    raise ValueError("Invalid range")
                end = min(end, file_size - 1)
            except (ValueError, AttributeError):
                # Return 416 Range Not Satisfiable
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{file_size}')
                self.send_header('Content-Type', content_type)
                self.end_headers()
                return

            self.send_response(206)  # Partial Content
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Range', f'bytes {start}-{end}/{file_size}')
            self.send_header('Content-Length', str(end - start + 1))
            self.send_header('Accept-Ranges', 'bytes')
            self.end_headers()

            with open(file_path, 'rb') as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining:
                    chunk = f.read(min(8192, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        else:
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(file_size))
            self.send_header('Accept-Ranges', 'bytes')
            self.end_headers()
            self.wfile.write(file_path.read_bytes())

    def serve_thumbnail(self, filename):
        """Serve video thumbnail from any location (YouTube downloaded first, local generation as backup)"""
        filename = unquote(filename)

        # Path safety
        if '..' in filename or filename.startswith('/'):
            logger.warning(f"Invalid thumbnail path requested: '{filename}'")
            self.send_error(400, "Invalid path")
            return

        # Remove .jpg extension if present
        title = filename.replace('.jpg', '')

        # Log request for debugging
        logger.info(f"Thumbnail request: '{title}'")

        # Find thumbnail across all locations using PathResolver
        thumb_path = self.path_resolver.find_thumbnail_file(title)

        if thumb_path and thumb_path.exists():
            # Serve existing thumbnail (from YouTube or previously generated)
            logger.debug(f"Found thumbnail at: {thumb_path}")
            self.send_response(200)
            self.send_header('Content-Type', 'image/jpeg')
            # Add ETag based on file modification time (use hash for Unicode safety)
            from urllib.parse import quote
            mtime = int(thumb_path.stat().st_mtime)
            etag_name = quote(thumb_path.name, safe='')
            self.send_header('ETag', f'"{etag_name}-{mtime}"')
            self.send_header('Cache-Control', 'public, max-age=86400, must-revalidate')
            self.send_header('Content-Length', str(thumb_path.stat().st_size))
            self.end_headers()
            self.wfile.write(thumb_path.read_bytes())
            return

        # Thumbnail doesn't exist - try to generate from video file (backup)
        logger.debug(f"Thumbnail not found for '{title}', trying to generate")
        mp4_path = self.path_resolver.find_video_file(title)
        if mp4_path and mp4_path.exists():
            # Determine thumbnail location (same dir as video)
            thumb_path = mp4_path.parent / f"{title}.jpg"
            logger.info(f"Generating thumbnail for '{title}' from {mp4_path}")
            self._generate_single_thumbnail(mp4_path, thumb_path)
            # Retry serving
            if thumb_path.exists():
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                from urllib.parse import quote
                mtime = int(thumb_path.stat().st_mtime)
                etag_name = quote(thumb_path.name, safe='')
                self.send_header('ETag', f'"{etag_name}-{mtime}"')
                self.send_header('Cache-Control', 'public, max-age=86400, must-revalidate')
                self.send_header('Content-Length', str(thumb_path.stat().st_size))
                self.end_headers()
                self.wfile.write(thumb_path.read_bytes())
                return

        # Return placeholder SVG if still no thumbnail
        logger.debug(f"No thumbnail or video found for '{title}', using placeholder")
        self.send_response(200)
        self.send_header('Content-Type', 'image/svg+xml')
        # No-cache for placeholder so it refreshes when thumbnail becomes available
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        self.send_header('Pragma', 'no-cache')
        self.end_headers()
        # SVG with title text for better UX
        safe_title = title[:30].replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="100%" height="100%" fill="%231a1a2e"/><rect width="100%" height="100%" fill="url(%23g)"/><defs><linearGradient id="g" x1="0%25" y1="0%25" x2="100%25" y2="100%25"><stop offset="0%25" stop-color="%231a1a2e"/><stop offset="100%25" stop-color="%230f3460"/></linearGradient></defs><text x="50%25" y="50%25" dominant-baseline="middle" text-anchor="middle" fill="%234a6fa5" font-size="14" font-family="sans-serif">{safe_title}</text></svg>'
        self.wfile.write(svg.encode())

    def _generate_single_thumbnail(self, mp4_path, thumb_path):
        """Generate a single thumbnail from video file using ffmpeg"""
        try:
            result = subprocess.run(
                [
                    'ffmpeg', '-i', str(mp4_path),
                    '-ss', '00:00:10',  # Seek to 10 seconds
                    '-vframes', '1',  # Extract 1 frame
                    '-q:v', '2',  # High quality
                    '-y',  # Overwrite
                    str(thumb_path)
                ],
                capture_output=True,
                text=True,
                timeout=10
            )
            return result.returncode == 0 and thumb_path.exists()
        except:
            return False

    def parse_range(self, range_header, file_size):
        """Parse Range header and return start, end positions"""
        match = re.match(r'bytes=(\d+)-(\d*)', range_header)
        if match:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else file_size - 1
            return start, min(end, file_size - 1)
        return 0, file_size - 1

    # API Endpoints

    def api_get_videos(self, query=''):
        """Return list of videos with metadata (supports pagination, sorting by latest watched)"""
        # Parse pagination params
        params = parse_qs(query)
        offset = int(params.get('offset', [0])[0])
        limit = int(params.get('limit', [10])[0])  # Default to 10 videos per page
        sort = params.get('sort', ['recent'])[0]  # Options: recent, name, date

        # Load watch history for sorting
        watch_history = self.load_watch_history()

        videos = []

        for mp4_file in sorted(self.path_resolver.glob_videos('*.mp4')):
            title = mp4_file.stem

            # Use cached metadata (much faster than scanning each time)
            meta = self.get_video_metadata(title, mp4_file)

            # Get watch history data
            history = watch_history.get(title, {})
            last_played = history.get('last_played', '')
            watched = history.get('watched', False)
            position = history.get('position', 0)
            favorite = history.get('favorite', False)

            # Check for subtitles
            video_id = meta['id']
            has_subs = any([
                (VIDEOS_DIR / f"{video_id}.pl.vtt").exists(),
                (VIDEOS_DIR / f"{video_id}.en.vtt").exists(),
                (VIDEOS_DIR / f"{video_id}.pol.vtt").exists(),
                (VIDEOS_DIR / f"{video_id}.eng.vtt").exists(),
                (VIDEOS_DIR / f"{video_id}.pl.srt").exists(),
                (VIDEOS_DIR / f"{video_id}.en.srt").exists(),
            ])

            videos.append({
                'id': meta['id'],
                'title': meta['title'],
                'file': meta['file'],
                'thumbnail': meta['title'],  # Use video title (matches actual filename)
                'subtitle': meta['subtitle'],
                'youtube_id': meta.get('youtube_id', ''),  # YouTube ID for subtitle download
                'size': meta['size'],
                'duration': meta['duration'],
                'category': meta['category'],
                'added_date': meta['added_date'],
                'mtime': meta.get('mtime', int(mp4_file.stat().st_mtime)),  # For cache-busting
                'last_played': last_played,
                'watched': watched,
                'position': position,
                'favorite': favorite,
                'hasSubtitles': has_subs
            })

        # Save cache for next time
        self.save_video_cache()

        # Sort videos based on sort parameter
        if sort == 'recent':
            # Sort by last_played (most recent first), then by added_date for unwatched
            videos.sort(key=lambda v: (
                v['last_played'] or '1970-01-01T00:00:00',
                v['added_date']
            ), reverse=True)
        elif sort == 'name':
            # Sort alphabetically by title
            videos.sort(key=lambda v: v['title'].lower())
        elif sort == 'date':
            # Sort by added date (newest first)
            videos.sort(key=lambda v: v['added_date'], reverse=True)

        # Apply pagination
        total = len(videos)
        videos = videos[offset:offset + limit]

        self.send_json({
            'videos': videos,
            'total': total,
            'offset': offset,
            'limit': limit,
            'has_more': offset + limit < total,
            'sort': sort
        })

    def api_get_watch_history(self):
        """Return watch history for all videos"""
        history = self.load_watch_history()
        self.send_json(history)

    def api_get_health(self):
        """Return server health and usage stats with multi-location disk info"""
        uptime = time.time() - SERVER_START_TIME
        videos = list(self.path_resolver.glob_videos('*.mp4'))
        total_size = sum(v.stat().st_size for v in videos) / (1024**3)

        # Get sync status
        with SYNC_LOCK:
            sync = SYNC_STATUS.copy()

        # Get disk usage for all locations
        disk_usages = self.path_resolver.get_disk_usage_all()

        # Check if cookies file exists
        cookies_exists = COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0

        self.send_json({
            'status': 'healthy',
            'uptime_seconds': int(uptime),
            'uptime_formatted': format_uptime(uptime),
            'active_ips_count': len(ACTIVE_IPS),
            'total_requests': TOTAL_REQUESTS,
            'videos_count': len(videos),
            'total_size_gb': round(total_size, 2),
            'sync_status': sync,
            'disk_usages': disk_usages,
            'cookies_exists': cookies_exists,
            'server_name': 'Ikoi Rōkaru',
            'server_version': SERVER_VERSION
        })

    def api_locations_status(self):
        """GET /api/locations/status - Get status of all download locations"""
        status = self.path_resolver.get_locations_status()
        self.send_json({'locations': status, 'total': len(status)})

    def api_get_watch_video(self, video_id):
        """Return watch history for a specific video"""
        history = self.load_watch_history()
        data = history.get(video_id, {'position': 0, 'watched': False})
        self.send_json(data)

    def api_save_watch_progress(self, video_id):
        """Save watch progress for a video"""
        content_length = int(self.headers.get('Content-Length', 0))
        if content_length > 0:
            try:
                data = json.loads(self.rfile.read(content_length))
            except (json.JSONDecodeError, ValueError):
                self.send_json({'error': 'Invalid JSON'}, status=400)
                return

            # Validate required fields
            if not isinstance(data.get('position'), (int, float)):
                self.send_json({'error': 'Missing or invalid position field'}, status=400)
                return

            history = self.load_watch_history()
            history[video_id] = {
                **history.get(video_id, {}),
                'position': data.get('position', 0),
                'watched': data.get('watched', False),
                'last_played': datetime.now().isoformat()
            }
            self.save_watch_history(history)
            self.send_json({'status': 'ok'})
        else:
            self.send_json({'error': 'Empty request body'}, status=400)

    def api_skip_video(self, video_id):
        """Mark a video as skipped"""
        history = self.load_watch_history()
        history[video_id] = {
            **history.get(video_id, {}),
            'skipped': True,
            'skipped_at': datetime.now().isoformat()
        }
        self.save_watch_history(history)
        self.send_json({'status': 'ok'})

    def api_toggle_favorite(self, video_id):
        """Toggle favorite status for a video"""
        history = self.load_watch_history()
        current = history.get(video_id, {})
        new_favorite_status = not current.get('favorite', False)

        history[video_id] = {
            **current,
            'favorite': new_favorite_status,
            'favorited_at': datetime.now().isoformat() if new_favorite_status else None
        }
        self.save_watch_history(history)
        self.send_json({'status': 'ok', 'favorite': new_favorite_status})

    def api_delete_video(self, video_id):
        """Delete a video and its associated files"""
        from pathlib import Path

        # Find video file
        mp4_file = VIDEOS_DIR / f"{video_id}.mp4"
        if not mp4_file.exists():
            self.send_json({'error': 'Video not found'}, status=404)
            return

        # Files to delete
        files_to_delete = [
            mp4_file,
            VIDEOS_DIR / f"{video_id}.jpg",  # thumbnail
            VIDEOS_DIR / f"{video_id}.srt",  # subtitle
            VIDEOS_DIR / f"{video_id}.vtt",  # vtt subtitle
        ]

        for file in files_to_delete:
            if file.exists():
                file.unlink()

        # Clear from cache
        if hasattr(self, '_video_cache'):
            self._video_cache.clear()

        self.send_json({'status': 'ok'})

    def api_get_categories(self):
        """Return list of all categories"""
        categories = set()
        for mp4_file in self.path_resolver.glob_videos('*.mp4'):
            category = self.extract_category(mp4_file.stem)
            if category:
                categories.add(category)
        self.send_json(sorted(list(categories)))

    def api_get_sync_status(self):
        """Return sync status information"""
        sync_info = self.load_sync_info()
        self.send_json(sync_info)

    def api_get_recent_videos(self):
        """Return 5 most recently downloaded videos by added_date"""
        videos = []
        for mp4_file in sorted(self.path_resolver.glob_videos('*.mp4')):
            title = mp4_file.stem
            meta = self.get_video_metadata(title, mp4_file)
            videos.append({
                'id': meta['id'],
                'title': meta['title'],
                'file': meta['file'],
                'thumbnail': f"{meta['title']}.jpg",
                'added_date': meta['added_date'],
                'category': meta['category']
            })
        # Sort by added_date (newest first), take top 5
        videos.sort(key=lambda v: v['added_date'], reverse=True)
        recent = videos[:5]
        self.send_json({'videos': recent, 'count': len(recent)})

    def api_get_logs(self):
        """Return sync logs"""
        if SYNC_LOG_FILE.exists():
            try:
                logs = json.loads(SYNC_LOG_FILE.read_text())
                # Return in reverse order (newest first)
                self.send_json(list(reversed(logs)))
            except:
                self.send_json([])
        else:
            self.send_json([])

    def api_sync_refresh(self):
        """Trigger a playlist sync with yt-dlp in background"""
        sync_info = self.load_sync_info()
        playlist_url = sync_info.get('playlist_url', DEFAULT_PLAYLIST_URL)

        # Check if already syncing
        with SYNC_LOCK:
            if sync_info.get('sync_status') == 'running':
                self.send_json({
                    'status': 'error',
                    'message': 'Sync already in progress'
                }, status=409)
                return

        try:
            # Check if yt-dlp is available
            result = subprocess.run(
                ['yt-dlp', '--version'],
                capture_output=True,
                text=True,
                timeout=5
            )

            if result.returncode != 0:
                self.send_json({
                    'status': 'error',
                    'message': 'yt-dlp not found. Please install it first.'
                }, status=500)
                return

            # Ensure download archive file exists
            archive_file = VIDEOS_DIR / '.download_archive.txt'
            archive_file.touch(exist_ok=True)

            # Update sync info to show running
            with SYNC_LOCK:
                sync_info['sync_status'] = 'running'
                sync_info['sync_started'] = datetime.now().isoformat()
                self.save_sync_info(sync_info)
                SYNC_STATUS["status"] = "running"
                SYNC_STATUS["message"] = "Sync in progress"
                SYNC_STATUS["last_check"] = datetime.now().isoformat()

            # Start background sync thread (invalidate cache after)
            self.invalidate_video_cache()

            thread = threading.Thread(
                target=self._run_sync,
                args=(playlist_url, archive_file),
                daemon=True
            )
            thread.start()

            self.send_json({
                'status': 'started',
                'message': 'Sync started in background. New videos and thumbnails will be downloaded.'
            }, status=202)

        except subprocess.TimeoutExpired:
            self.send_json({
                'status': 'error',
                'message': 'yt-dlp check timed out'
            }, status=500)
        except Exception as e:
            self.send_json({
                'status': 'error',
                'message': str(e)
            }, status=500)

    def _run_sync(self, playlist_url, archive_file):
        """Background sync worker with comprehensive logging"""
        sync_info = self.load_sync_info()

        # Use PathResolver to select download location based on disk space
        download_location, location_error = self.path_resolver.select_download_location()

        if not download_location:
            # Detailed error message based on actual problem
            error_details = location_error.get('checked_locations', [])
            primary_error = location_error.get('suggestion', 'Check storage configuration')

            self.add_sync_log('error', 'No suitable download location', {
                'message': primary_error,
                'details': error_details
            })
            with SYNC_LOCK:
                sync_info['sync_status'] = 'failed'
                sync_info['sync_error'] = primary_error
                sync_info['location_error_details'] = error_details
                self.save_sync_info(sync_info)
                SYNC_STATUS["status"] = "failed"
                SYNC_STATUS["message"] = primary_error
                SYNC_STATUS["last_check"] = datetime.now().isoformat()
            return

        video_count_before = len(list(self.path_resolver.glob_videos('*.mp4')))

        # Check disk space before starting
        disk_usage = shutil.disk_usage(download_location)
        disk_free_gb = disk_usage.free / (1024**3)

        if disk_free_gb < 1:
            self.add_sync_log('error', 'Not enough disk space', {
                'location': str(download_location),
                'free_gb': round(disk_free_gb, 2),
                'required_gb': 1
            })
            with SYNC_LOCK:
                sync_info['sync_status'] = 'failed'
                sync_info['sync_error'] = f'Only {disk_free_gb:.1f}GB free space remaining'
                self.save_sync_info(sync_info)
                SYNC_STATUS["status"] = "failed"
                SYNC_STATUS["message"] = f'Only {disk_free_gb:.1f}GB free space'
                SYNC_STATUS["last_check"] = datetime.now().isoformat()
            return

        self.add_sync_log('info', 'Sync started', {
            'playlist': playlist_url,
            'download_location': str(download_location),
            'disk_free_gb': round(disk_free_gb, 2)
        })

        try:
            # Check internet connectivity
            try:
                import socket
                socket.create_connection(("www.youtube.com", 443), timeout=5)
            except OSError:
                self.add_sync_log('error', 'No internet connection', {
                    'message': 'Cannot reach YouTube. Check your internet connection.'
                })
                with SYNC_LOCK:
                    sync_info['sync_status'] = 'failed'
                    sync_info['sync_error'] = 'No internet connection'
                    self.save_sync_info(sync_info)
                return

            # Main yt-dlp download command
            cmd = [
                'yt-dlp',
                # Force YouTube to use Android client (avoid SABR streaming)
                '--extractor-args', 'youtube:player_client=android,web',
                # Format selector: prefer 1080p or lower to avoid SABR streaming issues
                '-f', 'bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best',
                '-o', str(download_location / '%(title)s.%(ext)s'),  # Use selected download location
                '--write-subs',
                '--sub-langs', 'en',
                '--embed-subs',
                '--write-thumbnail',  # Download thumbnails
                '--convert-thumbnails', 'jpg',  # Convert to JPG
                '--download-archive', str(archive_file),
                '--playlist-end', '50',  # Limit to 50 newest videos
                '--ignore-errors',  # Continue on download errors
                '--newline',  # Each download on new line for easier parsing
            ]

            # Add cookies if file exists (Netscape format)
            # This is required for age-restricted, private, or region-locked videos
            if COOKIES_FILE.exists():
                cmd.extend(['--cookies', str(COOKIES_FILE)])
                logger.info(f"Using cookies file: {COOKIES_FILE}")
            else:
                logger.warning(f"Cookies file not found at {COOKIES_FILE} - some videos may fail (403/private)")

            cmd.append(playlist_url)

            logger.info(f"Running yt-dlp sync for: {playlist_url}")
            self.add_sync_log('info', 'Starting download from playlist', {'max_videos': 50})

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=3600  # 1 hour timeout
            )

            # Parse output for useful information
            output = result.stdout + result.stderr
            downloaded_count = output.count('[download] 100%')
            videos_found = output.count('Downloading video')
            already_downloaded = output.count('has already been downloaded')
            errors = []

            # Check for specific error patterns with categories
            # Authentication/Authorization errors
            if "Sign in to confirm you're not a bot" in output:
                errors.append('AUTH_REQUIRED: YouTube requires authentication (configure cookies)')
            if 'HTTP Error 403' in output or 'Forbidden' in output:
                errors.append('AUTH_RESTRICTED: Videos are private, region-locked, or require login')
            if 'login to confirm' in output.lower():
                errors.append('AUTH_REQUIRED: Video requires login to view')

            # Video availability errors
            if 'Video unavailable' in output or 'video is private' in output.lower():
                errors.append('VIDEO_UNAVAILABLE: Some videos are private, deleted, or region-restricted')
            if 'This video is private' in output:
                errors.append('VIDEO_PRIVATE: Video is marked as private')
            if 'region' in output.lower() and 'restrict' in output.lower():
                errors.append('VIDEO_REGION_LOCKED: Video is not available in your region')

            # Format/Streaming errors (SABR, etc.)
            if 'Only images are available' in output or 'only images are available for download' in output.lower():
                errors.append('FORMAT_UNAVAILABLE: Only thumbnails available (video requires authentication)')
            if 'SABR' in output or 'missing a url' in output:
                errors.append('FORMAT_ISSUE: YouTube forcing new streaming protocol (try with cookies)')
            if 'Requested format is not available' in output:
                errors.append('FORMAT_MISMATCH: Selected format not available (video may require auth)')

            # Network/Rate limiting errors
            if 'HTTP Error 429' in output or 'Too Many Requests' in output:
                errors.append('RATE_LIMITED: YouTube is blocking too many requests (wait before retry)')
            if 'network' in output.lower() and 'error' in output.lower():
                errors.append('NETWORK_ERROR: Connection issue during download')

            # System errors
            if 'No subtitle formats found' in output:
                errors.append('SUBTITLE_UNAVAILABLE: Some videos have no subtitles')
            if 'disk' in output.lower() and 'full' in output.lower():
                errors.append('DISK_FULL: Not enough disk space')
            if 'No space left' in output:
                errors.append('DISK_FULL: Not enough disk space')

            video_count_after = len(list(self.path_resolver.glob_videos('*.mp4')))
            new_videos = max(0, video_count_after - video_count_before)

            if result.returncode == 0:
                with SYNC_LOCK:
                    sync_info['sync_status'] = 'completed'
                    sync_info['last_sync'] = datetime.now().isoformat()
                    sync_info['last_sync_count'] = video_count_after
                    self.save_sync_info(sync_info)
                    SYNC_STATUS["status"] = "completed"
                    SYNC_STATUS["message"] = ""
                    SYNC_STATUS["last_check"] = datetime.now().isoformat()

                # Rebuild video index to track where videos are stored
                self.path_resolver.rebuild_video_index()

                # Invalidate cache so new videos are picked up
                self.invalidate_video_cache()
                logger.info("Sync completed successfully")

                if new_videos > 0:
                    self.add_sync_log('success', f'Downloaded {new_videos} new video(s)', {
                        'total_videos': video_count_after,
                        'new_videos': new_videos,
                        'thumbnails': downloaded_count
                    })
                else:
                    self.add_sync_log('info', 'No new videos found', {
                        'total_videos': video_count_after,
                        'already_downloaded': already_downloaded
                    })

            else:
                # Still mark as completed if we got some videos (yt-dlp returns non-zero on partial failures)
                logger.warning(f"Sync completed with errors: {result.stderr[-200:]}")
                with SYNC_LOCK:
                    sync_info['sync_status'] = 'completed_with_warnings'
                    sync_info['last_sync'] = datetime.now().isoformat()
                    sync_info['last_sync_count'] = video_count_after
                    if result.stderr:
                        sync_info['sync_warning'] = result.stderr[-500:]
                    self.save_sync_info(sync_info)
                    SYNC_STATUS["status"] = "completed_with_warnings"
                    SYNC_STATUS["message"] = "Sync finished with errors"
                    SYNC_STATUS["last_check"] = datetime.now().isoformat()

                # Rebuild video index
                self.path_resolver.rebuild_video_index()

                self.invalidate_video_cache()

                # Log warnings with details
                if errors:
                    self.add_sync_log('warning', 'Sync completed with errors', {
                        'errors': errors,
                        'new_videos': new_videos,
                        'total_videos': video_count_after
                    })
                else:
                    self.add_sync_log('warning', 'Sync completed with warnings', {
                        'details': result.stderr[-500:] if result.stderr else 'Unknown error',
                        'new_videos': new_videos
                    })

        except subprocess.TimeoutExpired:
            logger.error("Sync timed out")
            self.add_sync_log('error', 'Sync timed out', {
                'message': 'Download took longer than 1 hour and was cancelled'
            })
            with SYNC_LOCK:
                sync_info['sync_status'] = 'failed'
                sync_info['sync_error'] = 'Sync timed out after 1 hour'
                self.save_sync_info(sync_info)
        except Exception as e:
            logger.error(f"Sync error: {e}")
            self.add_sync_log('error', 'Sync failed', {
                'error': str(e),
                'type': type(e).__name__
            })
            with SYNC_LOCK:
                sync_info['sync_status'] = 'failed'
                sync_info['sync_error'] = str(e)
                self.save_sync_info(sync_info)

    # Thumbnail generation

    def generate_missing_thumbnails(self):
        """Generate thumbnails for videos that don't have them using ffmpeg"""
        generated = []
        failed = []

        for mp4_file in self.path_resolver.glob_videos('*.mp4'):
            title = mp4_file.stem
            # Thumbnail should be in same directory as video
            thumb_path = mp4_file.parent / f"{title}.jpg"

            if not thumb_path.exists():
                try:
                    # Generate thumbnail at 30% mark or 10 seconds
                    result = subprocess.run(
                        [
                            'ffmpeg', '-i', str(mp4_file),
                            '-ss', '00:00:10',  # Seek to 10 seconds
                            '-vframes', '1',  # Extract 1 frame
                            '-q:v', '2',  # High quality
                            '-y',  # Overwrite
                            str(thumb_path)
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10
                    )
                    if result.returncode == 0 and thumb_path.exists():
                        generated.append(title)
                        logger.info(f"Generated thumbnail for: {title}")
                    else:
                        failed.append(title)
                except subprocess.TimeoutExpired:
                    failed.append(title)
                except Exception as e:
                    logger.error(f"Failed to generate thumbnail for {title}: {e}")
                    failed.append(title)

        return {'generated': generated, 'failed': failed}

    def api_generate_thumbnails(self):
        """API endpoint to generate missing thumbnails in background"""
        # Start background generation
        thread = threading.Thread(
            target=self._generate_thumbnails_bg,
            daemon=True
        )
        thread.start()

        self.send_json({
            'status': 'started',
            'message': 'Thumbnail generation started in background'
        }, status=202)

    def _generate_thumbnails_bg(self):
        """Background thumbnail generation worker"""
        logger.info("Starting thumbnail generation")
        result = self.generate_missing_thumbnails()
        logger.info(f"Thumbnail generation complete: {len(result['generated'])} generated, {len(result['failed'])} failed")

    # Summary API endpoints

    def load_summaries(self):
        """Load summaries from file"""
        if SUMMARIES_FILE.exists():
            try:
                return json.loads(SUMMARIES_FILE.read_text())
            except:
                return {}
        return {}

    def save_summaries(self, data):
        """Save summaries to file (atomic write)"""
        temp_file = SUMMARIES_FILE.with_suffix('.tmp')
        temp_file.write_text(json.dumps(data, indent=2))
        temp_file.replace(SUMMARIES_FILE)

    def add_to_subtitle_sync_list(self, video_id):
        """Add video to the list that needs subtitle sync"""
        sync_info = self.load_sync_info()
        needs_list = sync_info.get('needs_subtitle_sync', [])
        if video_id not in needs_list:
            needs_list.append(video_id)
            sync_info['needs_subtitle_sync'] = needs_list
            self.save_sync_info(sync_info)

    def api_get_all_summaries(self):
        """Return all summaries"""
        summaries = self.load_summaries()
        self.send_json(summaries)

    def api_get_summary(self, video_id):
        """Get cached summary for a specific video"""
        video_id = unquote(video_id)
        summaries = self.load_summaries()

        if video_id in summaries:
            self.send_json(summaries[video_id])
        else:
            self.send_json({
                'error': 'No summary found',
                'message': 'Generate a summary first using POST /api/summaries/{video_id}'
            }, status=404)

    def api_get_subtitle_status(self, video_id: str, language: str = 'auto') -> None:
        """
        Sprawdza status napisów dla wideo.

        Args:
            video_id: ID wideo (YouTube ID)
            language: Kod języka ('auto', 'pl', 'en')

        Zwraca JSON:
            - status: "ok" | "missing" | "error"
            - path: ścieżka do pliku (gdy status="ok")
            - language: język napisów
            - errorCode: kod błędu (gdy status="error")
            - errorMessage: wiadomość o błędzie
        """
        from urllib.parse import unquote
        video_id = unquote(video_id)

        # Map language codes
        lang_map = {'auto': 'en', 'pl': 'pl', 'en': 'en'}
        lang = lang_map.get(language, 'en')

        try:
            vtt_file = self.path_resolver.find_subtitle_file(video_id, lang)

            if vtt_file and vtt_file.exists():
                self.send_json({
                    'status': 'ok',
                    'path': str(vtt_file.name),
                    'language': lang,
                    'video_id': video_id
                })
            else:
                self.send_json({
                    'status': 'missing',
                    'errorCode': 'MISSING_SUBTITLES',
                    'errorMessage': f'Nie znaleziono napisów w języku {lang} dla wideo {video_id}',
                    'video_id': video_id,
                    'requested_language': lang
                }, status=404)

        except Exception as e:
            logger.error(f"Error checking subtitles: {e}")
            self.send_json({
                'status': 'error',
                'errorCode': 'READ_ERROR',
                'errorMessage': f'Błąd odczytu pliku napisów: {str(e)}',
                'video_id': video_id
            }, status=500)

    def api_generate_summary(self, video_id):
        """Generate a new summary using Claude Agent (with Gemini fallback)"""
        video_id = unquote(video_id)

        # Parse request body for options
        content_length = int(self.headers.get('Content-Length', 0))
        language = 'en'
        detail = 'brief'

        if content_length > 0:
            try:
                data = json.loads(self.rfile.read(content_length))
                language = data.get('language', 'en')
                detail = data.get('detail', 'brief')
            except (json.JSONDecodeError, ValueError):
                pass  # Use defaults

        # Get subtitle file path - use PathResolver to find across all locations
        vtt_file = self.path_resolver.find_subtitle_file(video_id, language)

        # Check if we have a cached summary with same options
        summaries = self.load_summaries()
        cache_key = video_id
        if cache_key in summaries:
            cached = summaries[cache_key]
            if cached.get('language') == language and cached.get('detail') == detail:
                self.send_json(cached)
                return

        # Try Claude Agent first (sends VTT path, not transcript)
        if USE_AGENT:
            if not vtt_file or not vtt_file.exists():
                self.add_to_subtitle_sync_list(video_id)
                # Fall through to Gemini (might have different language subtitle)
            else:
                try:
                    response = requests.post(
                        f"{AGENT_URL}/summarize",
                        json={
                            "video_id": video_id,
                            "vtt_path": str(vtt_file),
                            "language": language,
                            "detail": detail
                        },
                        timeout=AGENT_TIMEOUT
                    )
                    if response.status_code == 200:
                        result = response.json()
                        # Save summary
                        summaries[cache_key] = result
                        self.save_summaries(summaries)
                        self.send_json(result)
                        return
                except requests.Timeout:
                    logger.info(f"Agent timeout for {video_id}, using Gemini fallback")
                except requests.RequestException as e:
                    logger.info(f"Agent failed: {e}, using Gemini fallback")

        # Fallback: Gemini API (existing implementation)
        # Load API key
        api_key = load_gemini_key()
        if not api_key:
            self.send_json({
                'error': 'API key not found',
                'message': 'Create ~/.secrets/gemini_key with your Gemini API key'
            }, status=400)
            return

        # Get subtitle file (try en.vtt if language-specific doesn't exist)
        if not vtt_file or not vtt_file.exists():
            vtt_file = self.path_resolver.find_subtitle_file(video_id, 'en')

        if not vtt_file or not vtt_file.exists():
            # Add to subtitle sync list
            self.add_to_subtitle_sync_list(video_id)
            self.send_json({
                'error': 'No subtitles found',
                'errorCode': 'MISSING_SUBTITLES',
                'errorMessage': 'Nie można wygenerować podsumowania bez napisów. Pobierz napisy najpierw.',
                'video_id': video_id,
                'requested_language': language,
                'action_required': 'download_subtitles'
            }, status=404)
            return

        # Extract and clean subtitle text
        transcript = extract_vtt_text(vtt_file)
        if not transcript or len(transcript) < 50:
            self.send_json({
                'error': 'No usable subtitle text',
                'message': 'Subtitles file is empty or contains no usable text.'
            }, status=400)
            return

        # Truncate if too long
        transcript = truncate_text(transcript, MAX_TRANSCRIPT_CHARS)

        # Build prompt and call Gemini API
        prompt = build_summary_prompt(transcript, language, detail)

        try:
            response = requests.post(
                f"{GEMINI_API_URL}?key={api_key}",
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=60
            )

            if response.status_code == 429:
                self.send_json({
                    'error': 'API quota exceeded',
                    'message': 'Gemini API quota limit reached. Try again later.'
                }, status=429)
                return

            response.raise_for_status()
            result = response.json()

            # Extract summary text from response
            try:
                summary_text = result['candidates'][0]['content']['parts'][0]['text'].strip()
            except (KeyError, IndexError):
                self.send_json({
                    'error': 'Invalid API response',
                    'message': 'Gemini API returned an unexpected response format.'
                }, status=502)
                return

            # Save summary
            summary_data = {
                'summary': summary_text,
                'language': language,
                'detail': detail,
                'generated_at': datetime.now().isoformat(),
                'source': 'gemini',
                'word_count': len(summary_text.split())
            }

            summaries[cache_key] = summary_data
            self.save_summaries(summaries)

            self.send_json(summary_data)

        except requests.Timeout:
            self.send_json({
                'error': 'Request timeout',
                'message': 'Gemini API request timed out. Try again.'
            }, status=504)
        except requests.RequestException as e:
            self.send_json({
                'error': 'API request failed',
                'message': f'Failed to call Gemini API: {str(e)}'
            }, status=502)

    # Channel Browser API endpoints

    def api_channel_fetch(self, query=''):
        """Fetch video list from channel/playlist without downloading"""
        params = parse_qs(query)
        url = params.get('url', [''])[0]
        limit = int(params.get('limit', ['20'])[0])

        if not url:
            self.send_json({'error': 'Missing url parameter'}, status=400)
            return

        # Validate URL is from YouTube
        if not any(domain in url for domain in ['youtube.com', 'youtu.be']):
            self.send_json({'error': 'Only YouTube URLs are supported'}, status=400)
            return

        try:
            # Use yt-dlp to fetch metadata without downloading
            cmd = [
                'yt-dlp',
                '--flat-playlist',
                '--print', '%(id)s|||%(title)s|||%(duration)s|||%(description)s|||%(thumbnail)s',
                '--playlist-end', str(limit),
                url
            ]

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60
            )

            if result.returncode != 0:
                error_msg = result.stderr[-500:] if result.stderr else 'Unknown error'
                self.send_json({
                    'error': 'Failed to fetch channel',
                    'details': error_msg
                }, status=500)
                return

            videos = []
            for line in result.stdout.strip().split('\n'):
                if '|||' in line:
                    parts = line.split('|||')
                    video_id = parts[0] if len(parts) > 0 else ''
                    title = parts[1] if len(parts) > 1 else 'Unknown'
                    duration = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
                    description = parts[3] if len(parts) > 3 else ''
                    thumbnail = parts[4] if len(parts) > 4 else ''

                    videos.append({
                        'id': video_id,
                        'title': title,
                        'duration': duration,
                        'duration_formatted': format_duration(duration),
                        'description': description[:500] if description else '',  # Truncate long descriptions
                        'thumbnail': thumbnail,
                        'url': f'https://www.youtube.com/watch?v={video_id}'
                    })

            self.send_json({
                'videos': videos,
                'count': len(videos),
                'source_url': url
            })

        except subprocess.TimeoutExpired:
            self.send_json({'error': 'Request timeout'}, status=504)
        except Exception as e:
            self.send_json({'error': str(e)}, status=500)

    def api_channel_download(self):
        """Download selected videos from channel/playlist"""
        content_length = int(self.headers.get('Content-Length', 0))
        if content_length == 0:
            self.send_json({'error': 'Empty request body'}, status=400)
            return

        try:
            data = json.loads(self.rfile.read(content_length))
            video_ids = data.get('video_ids', [])
            location_id = data.get('location', 'auto')

            if not video_ids:
                self.send_json({'error': 'No video IDs provided'}, status=400)
                return

            # Select download location
            download_path = None
            if location_id != 'auto':
                download_path = self.path_resolver._get_location_by_id(location_id)

            if not download_path:
                download_path = self.path_resolver.select_download_location()

            if not download_path:
                self.send_json({
                    'error': 'No suitable download location',
                    'message': 'All locations have insufficient disk space'
                }, status=507)
                return

            # Start background download
            thread = threading.Thread(
                target=self._download_videos_from_list,
                args=(video_ids, download_path),
                daemon=True
            )
            thread.start()

            self.send_json({
                'status': 'started',
                'message': f'Downloading {len(video_ids)} video(s) to {download_path}',
                'location': str(download_path),
                'count': len(video_ids)
            }, status=202)

        except json.JSONDecodeError:
            self.send_json({'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            self.send_json({'error': str(e)}, status=500)

    def api_channel_summarize(self):
        """Summarize selected videos (or fetch from cache)"""
        content_length = int(self.headers.get('Content-Length', 0))
        if content_length == 0:
            self.send_json({'error': 'Empty request body'}, status=400)
            return

        try:
            data = json.loads(self.rfile.read(content_length))
            video_ids = data.get('video_ids', [])
            language = data.get('language', 'en')
            detail = data.get('detail', 'brief')

            if not video_ids:
                self.send_json({'error': 'No video IDs provided'}, status=400)
                return

            results = []
            for video_id in video_ids:
                # Check if video exists and has subtitles
                vtt_file = self.path_resolver.find_subtitle_file(video_id, language)

                if not vtt_file or not vtt_file.exists():
                    results.append({
                        'video_id': video_id,
                        'error': 'No subtitles found',
                        'message': 'This video has no subtitles. Download with subtitles first.'
                    })
                    continue

                # Check cache
                summaries = self.load_summaries()
                cache_key = video_id

                if cache_key in summaries:
                    cached = summaries[cache_key]
                    if cached.get('language') == language and cached.get('detail') == detail:
                        results.append({
                            'video_id': video_id,
                            'summary': cached,
                            'cached': True
                        })
                        continue

                # Generate new summary
                try:
                    transcript = extract_vtt_text(vtt_file)
                    if not transcript or len(transcript) < 50:
                        results.append({
                            'video_id': video_id,
                            'error': 'No usable subtitle text'
                        })
                        continue

                    transcript = truncate_text(transcript, MAX_TRANSCRIPT_CHARS)

                    # Try Agent first
                    if USE_AGENT:
                        try:
                            response = requests.post(
                                f"{AGENT_URL}/summarize",
                                json={
                                    "video_id": video_id,
                                    "vtt_path": str(vtt_file),
                                    "language": language,
                                    "detail": detail
                                },
                                timeout=AGENT_TIMEOUT
                            )
                            if response.status_code == 200:
                                result = response.json()
                                summaries[cache_key] = result
                                self.save_summaries(summaries)
                                results.append({
                                    'video_id': video_id,
                                    'summary': result,
                                    'cached': False
                                })
                                continue
                        except (requests.Timeout, requests.RequestException):
                            pass  # Fallback to Gemini

                    # Fallback to Gemini
                    api_key = load_gemini_key()
                    if api_key:
                        prompt = build_summary_prompt(transcript, language, detail)
                        response = requests.post(
                            f"{GEMINI_API_URL}?key={api_key}",
                            json={"contents": [{"parts": [{"text": prompt}]}]},
                            timeout=60
                        )

                        if response.status_code == 200:
                            result = response.json()
                            summary_text = result['candidates'][0]['content']['parts'][0]['text'].strip()

                            summary_data = {
                                'summary': summary_text,
                                'language': language,
                                'detail': detail,
                                'generated_at': datetime.now().isoformat(),
                                'source': 'gemini'
                            }

                            summaries[cache_key] = summary_data
                            self.save_summaries(summaries)

                            results.append({
                                'video_id': video_id,
                                'summary': summary_data,
                                'cached': False
                            })
                        else:
                            results.append({
                                'video_id': video_id,
                                'error': 'API error',
                                'status': response.status_code
                            })
                    else:
                        results.append({
                            'video_id': video_id,
                            'error': 'No summarizer available',
                            'message': 'Neither Agent nor Gemini API key is configured'
                        })

                except Exception as e:
                    results.append({
                        'video_id': video_id,
                        'error': str(e)
                    })

            self.send_json({'results': results})

        except json.JSONDecodeError:
            self.send_json({'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            self.send_json({'error': str(e)}, status=500)

    # ==================== PLAYLIST MANAGEMENT API ====================

    def api_playlists_get(self):
        """GET /api/playlists - List all playlists"""
        playlists = self.load_playlists()
        sync_info = self.load_sync_info()
        active_sync = sync_info.get('sync_status') == 'running'

        result = []
        for p in playlists:
            p_copy = p.copy()
            p_copy['is_syncing'] = False
            if active_sync and ACTIVE_PLAYLOCK_FILE.exists():
                try:
                    active_id = ACTIVE_PLAYLOCK_FILE.read_text().strip()
                    p_copy['is_syncing'] = (active_id == p['id'])
                except:
                    pass
            result.append(p_copy)

        self.send_json({'playlists': result})

    def api_playlists_create(self):
        """POST /api/playlists - Create new playlist"""
        content_length = int(self.headers.get('Content-Length', 0))
        if content_length == 0:
            self.send_json({'error': 'Empty request body'}, status=400)
            return

        try:
            data = json.loads(self.rfile.read(content_length))
            name = data.get('name', '').strip()
            url = data.get('url', '').strip()

            # Validation
            if not name:
                self.send_json({'error': 'Name is required'}, status=400)
                return
            if not url:
                self.send_json({'error': 'URL is required'}, status=400)
                return
            if not any(domain in url for domain in ['youtube.com', 'youtu.be']):
                self.send_json({'error': 'Only YouTube URLs are supported'}, status=400)
                return

            # Check for duplicate URLs
            playlists = self.load_playlists()
            for p in playlists:
                if p['url'] == url:
                    self.send_json({'error': 'A playlist with this URL already exists'}, status=409)
                    return

            # Generate unique ID
            import uuid
            new_id = str(uuid.uuid4())[:8]

            new_playlist = {
                'id': new_id,
                'name': name,
                'url': url,
                'location': data.get('location', 'auto'),
                'limit': data.get('limit', 50),
                'summary_language': data.get('summary_language'),
                'summary_detail': data.get('summary_detail'),
                'created_at': datetime.now().isoformat(),
                'last_synced': None,
                'sync_status': 'never',
                'is_active': True
            }

            playlists.append(new_playlist)
            self.save_playlists(playlists)

            logger.info(f"Created new playlist: {new_playlist['name']} ({new_id})")
            self.send_json({
                'status': 'created',
                'playlist': new_playlist
            }, status=201)

        except json.JSONDecodeError:
            self.send_json({'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.error(f"Error creating playlist: {e}")
            self.send_json({'error': str(e)}, status=500)

    def api_playlists_update(self, playlist_id):
        """PUT /api/playlists/:id - Update playlist"""
        content_length = int(self.headers.get('Content-Length', 0))
        if content_length == 0:
            self.send_json({'error': 'Empty request body'}, status=400)
            return

        try:
            data = json.loads(self.rfile.read(content_length))
            playlists = self.load_playlists()

            for i, p in enumerate(playlists):
                if p['id'] == playlist_id:
                    # Update fields
                    if 'name' in data:
                        p['name'] = data['name'].strip()
                    if 'url' in data:
                        # Check duplicate if URL changed
                        new_url = data['url'].strip()
                        if new_url != p['url']:
                            for other in playlists:
                                if other['id'] != playlist_id and other['url'] == new_url:
                                    self.send_json({'error': 'URL already exists in another playlist'}, status=409)
                                    return
                            p['url'] = new_url
                            p['last_synced'] = None
                            p['sync_status'] = 'never'
                    if 'location' in data:
                        p['location'] = data['location']
                    if 'limit' in data:
                        p['limit'] = data['limit']
                    if 'summary_language' in data:
                        p['summary_language'] = data['summary_language']
                    if 'summary_detail' in data:
                        p['summary_detail'] = data['summary_detail']

                    playlists[i] = p
                    self.save_playlists(playlists)

                    logger.info(f"Updated playlist: {p['name']} ({playlist_id})")
                    self.send_json({
                        'status': 'updated',
                        'playlist': p
                    })
                    return

            self.send_json({'error': 'Playlist not found'}, status=404)

        except json.JSONDecodeError:
            self.send_json({'error': 'Invalid JSON'}, status=400)
        except Exception as e:
            logger.error(f"Error updating playlist: {e}")
            self.send_json({'error': str(e)}, status=500)

    def api_playlists_delete(self, playlist_id):
        """DELETE /api/playlists/:id - Delete playlist"""
        playlists = self.load_playlists()

        for i, p in enumerate(playlists):
            if p['id'] == playlist_id:
                # Check if this is the only playlist - prevent deletion
                if len(playlists) == 1:
                    self.send_json({
                        'error': 'Cannot delete the only playlist',
                        'message': 'Add another playlist first'
                    }, status=400)
                    return

                deleted = playlists.pop(i)
                self.save_playlists(playlists)

                logger.info(f"Deleted playlist: {deleted['name']} ({playlist_id})")
                self.send_json({
                    'status': 'deleted',
                    'playlist': deleted
                })
                return

        self.send_json({'error': 'Playlist not found'}, status=404)

    def api_playlists_sync(self, playlist_id):
        """POST /api/playlists/:id/sync - Sync specific playlist"""
        playlists = self.load_playlists()
        playlist = None

        for p in playlists:
            if p['id'] == playlist_id:
                playlist = p
                break

        if not playlist:
            self.send_json({'error': 'Playlist not found'}, status=404)
            return

        # Check if already syncing (any playlist)
        sync_info = self.load_sync_info()
        with SYNC_LOCK:
            if sync_info.get('sync_status') == 'running':
                self.send_json({
                    'status': 'error',
                    'message': 'Another sync is already in progress'
                }, status=409)
                return

        try:
            # Check if yt-dlp is available
            result = subprocess.run(
                ['yt-dlp', '--version'],
                capture_output=True,
                text=True,
                timeout=5
            )

            if result.returncode != 0:
                self.send_json({
                    'status': 'error',
                    'message': 'yt-dlp not found. Please install it first.'
                }, status=500)
                return

            # Check health status before sync (unless force=true)
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            force_sync = params.get('force', ['false'])[0].lower() == 'true'

            health_status = playlist.get('health_status')
            if not force_sync and health_status in ['deleted', 'private']:
                self.send_json({
                    'status': 'error',
                    'message': f'Playlist is {health_status}. Cannot sync.',
                    'health_status': health_status,
                    'health_error': playlist.get('health_error', 'Unknown error'),
                    'suggestion': 'Use Validate button to recheck or update the playlist URL.'
                }, status=400)
                return

            # Write active playlist lock file
            ACTIVE_PLAYLOCK_FILE.write_text(playlist_id)

            # Ensure download archive file exists
            archive_file = VIDEOS_DIR / '.download_archive.txt'
            archive_file.touch(exist_ok=True)

            # Update sync info to show running
            with SYNC_LOCK:
                sync_info['sync_status'] = 'running'
                sync_info['sync_started'] = datetime.now().isoformat()
                sync_info['current_playlist_id'] = playlist_id
                sync_info['current_playlist_name'] = playlist['name']
                self.save_sync_info(sync_info)

            # Invalidate cache
            self.invalidate_video_cache()

            # Start background sync thread with playlist-specific settings
            thread = threading.Thread(
                target=self._run_playlist_sync,
                args=(playlist, archive_file),
                daemon=True
            )
            thread.start()

            logger.info(f"Started sync for playlist: {playlist['name']} ({playlist_id})")
            self.send_json({
                'status': 'started',
                'message': f'Sync started for "{playlist["name"]}"',
                'playlist': playlist
            }, status=202)

        except subprocess.TimeoutExpired:
            self.send_json({
                'status': 'error',
                'message': 'yt-dlp check timed out'
            }, status=500)
        except Exception as e:
            logger.error(f"Error starting playlist sync: {e}")
            self.send_json({
                'status': 'error',
                'message': str(e)
            }, status=500)

    # ==================== PLAYLIST HEALTH VALIDATION ====================

    def validate_playlist_url(self, url, use_cookies=True):
        """Check if playlist URL is accessible before starting sync

        Returns dict with:
        - status: "ok" | "deleted" | "private" | "unavailable"
        - accessible: bool (if ok)
        - error: str (if not ok)
        """
        cmd = [
            'yt-dlp',
            '--flat-playlist',
            '--print', '%(id)s',
            '--playlist-end', '1',
            '--ignore-errors',
        ]
        # Add cookies if available
        if use_cookies and COOKIES_FILE.exists():
            cmd.extend(['--cookies', str(COOKIES_FILE)])
        cmd.append(url)

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            # Parse result for health status
            if result.returncode == 0 and result.stdout.strip():
                return {"status": "ok", "accessible": True}
            elif 'HTTP Error 404' in result.stderr:
                return {"status": "deleted", "error": "Playlist not found (404)"}
            elif 'HTTP Error 403' in result.stderr or 'private' in result.stderr.lower():
                return {"status": "private", "error": "Playlist is private or restricted (403)"}
            elif 'Sign in' in result.stderr:
                return {"status": "auth_required", "error": "Authentication required (use cookies)"}
            else:
                error_msg = result.stderr[-500:] if result.stderr else "Unknown error"
                return {"status": "unavailable", "error": error_msg}
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "error": "Validation timeout"}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def api_playlists_validate(self, playlist_id):
        """POST /api/playlists/:id/validate - Validate playlist accessibility"""
        playlists = self.load_playlists()
        playlist = None

        for p in playlists:
            if p['id'] == playlist_id:
                playlist = p
                break

        if not playlist:
            self.send_json({'error': 'Playlist not found'}, status=404)
            return

        # Run validation
        health = self.validate_playlist_url(playlist['url'])

    def api_cookies_validate(self):
        """GET /api/cookies/validate - Validate cookies file format"""
        result = validate_cookies_format(COOKIES_FILE)
        self.send_json(result)

    def api_cookies_clear(self):
        """POST /api/cookies/clear - Clear or delete cookies file"""
        if COOKIES_FILE.exists():
            # Backup before deleting
            backup_path = COOKIES_FILE.with_suffix('.txt.backup')
            shutil.copy(COOKIES_FILE, backup_path)
            COOKIES_FILE.unlink()
            logger.info(f"Cookies file cleared. Backup saved to {backup_path}")
            self.send_json({
                'status': 'cleared',
                'backup': str(backup_path)
            })
        else:
            self.send_json({
                'status': 'no_file',
                'message': 'No cookies file found'
            })

    def api_cookies_upload(self):
        """POST /api/cookies/upload - Upload new cookies file"""
        content_length = int(self.headers.get('Content-Length', 0))

        if content_length > 1024 * 1024:  # 1MB limit
            self.send_json({'error': 'File too large (max 1MB)'}, status=400)
            return

        post_data = self.rfile.read(content_length)

        # Validate format before saving
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False) as tmp:
            tmp.write(post_data.decode('utf-8', errors='ignore'))
            tmp_path = Path(tmp.name)

        validation = validate_cookies_format(tmp_path)

        if not validation['valid']:
            tmp_path.unlink()
            self.send_json({
                'error': 'Invalid cookies format',
                'details': validation['error'],
                'format_detected': validation['format']
            }, status=400)
            return

        # Backup existing and save new
        if COOKIES_FILE.exists():
            backup_path = COOKIES_FILE.with_suffix('.txt.backup')
            shutil.copy(COOKIES_FILE, backup_path)

        shutil.copy(tmp_path, COOKIES_FILE)
        tmp_path.unlink()

        logger.info(f"Cookies file uploaded successfully ({validation['line_count']} lines)")
        self.send_json({
            'status': 'uploaded',
            'line_count': validation['line_count'],
            'backup': str(backup_path) if COOKIES_FILE.exists() else None
        })

        # Update playlist health status
        for i, p in enumerate(playlists):
            if p['id'] == playlist_id:
                playlists[i]['health_status'] = health['status']
                playlists[i]['last_health_check'] = datetime.now().isoformat()
                if 'error' in health:
                    playlists[i]['health_error'] = health['error'][:200]  # Truncate long errors
                else:
                    playlists[i].pop('health_error', None)
                break
        self.save_playlists(playlists)

        self.send_json({
            'playlist_id': playlist_id,
            'playlist_name': playlist.get('name', 'Unknown'),
            'health': health
        })

    # ==================== END PLAYLIST HEALTH VALIDATION ====================

    def _run_playlist_sync(self, playlist, archive_file):
        """Background sync worker for specific playlist"""
        sync_info = self.load_sync_info()

        # Use playlist's location setting
        location_id = playlist.get('location', 'auto')
        download_location = None
        location_error = None

        if location_id == 'auto':
            download_location, location_error = self.path_resolver.select_download_location()
        else:
            # Map location string to actual location
            # Try to get specific location by ID
            for loc in sync_info.get('download_locations', []):
                if loc.get('id') == location_id and loc.get('enabled', True):
                    download_location = Path(loc['path'])
                    break

            # Validate the specific location
            if download_location and not download_location.exists():
                download_location = None
                location_error = {
                    'message': f'Selected location "{loc["path"]}" does not exist',
                    'suggestion': 'Create the directory or check path configuration'
                }

        if not download_location:
            # Use error from tuple if available, otherwise generic error
            error_msg = location_error.get('message', 'No suitable download location') if location_error else 'No suitable download location'
            error_details = location_error.get('details', {'message': error_msg}) if location_error else {'message': error_msg}

            self.add_sync_log(
                'error',
                f'No suitable download location for "{playlist["name"]}"',
                error_details,
                playlist_id=playlist['id'],
                playlist_name=playlist['name']
            )
            with SYNC_LOCK:
                sync_info['sync_status'] = 'failed'
                sync_info['sync_error'] = 'No location with sufficient disk space'
                self.save_sync_info(sync_info)
            # Clean up lock file
            if ACTIVE_PLAYLOCK_FILE.exists():
                ACTIVE_PLAYLOCK_FILE.unlink()
            return

        self.add_sync_log(
            'info',
            f'Starting sync for "{playlist["name"]}"',
            {
                'url': playlist['url'],
                'location': str(download_location),
                'limit': playlist.get('limit', 50)
            },
            playlist_id=playlist['id'],
            playlist_name=playlist['name']
        )

        # Build yt-dlp command
        limit = playlist.get('limit', 50)

        # Build command with optional cookies
        cmd = [
            'yt-dlp',
            # Force YouTube to use Android client (avoid SABR streaming)
            '--extractor-args', 'youtube:player_client=android,web',
            # Format selector: prefer 1080p or lower, handle SABR streaming
            '-f', 'bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best',
            '-o', str(download_location / '%(title)s.%(ext)s'),
            '--write-subs',
            '--sub-langs', 'en',
            '--write-thumbnail',
            '--convert-thumbnails', 'jpg',
            '--download-archive', str(archive_file),
            '--ignore-errors',  # Continue on download errors
            '--newline',
            '--playlist-end', str(limit),
            # YouTube-specific options to avoid SABR issues
            '--no-playlist',  # Handle single videos if needed
        ]

        # Add cookies if file exists (Netscape format)
        if COOKIES_FILE.exists():
            cmd.extend(['--cookies', str(COOKIES_FILE)])
            logger.info(f"Using cookies file: {COOKIES_FILE}")
        else:
            logger.warning(f"Cookies file not found at {COOKIES_FILE} - some videos may fail")

        cmd.append(playlist['url'])

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=3600  # 1 hour timeout
            )

            # Update playlist sync status
            playlists = self.load_playlists()
            for i, p in enumerate(playlists):
                if p['id'] == playlist['id']:
                    p['last_synced'] = datetime.now().isoformat()
                    if result.returncode == 0:
                        p['sync_status'] = 'completed'
                    else:
                        p['sync_status'] = 'failed'
                    playlists[i] = p
                    break
            self.save_playlists(playlists)

            # Update sync_info
            with SYNC_LOCK:
                sync_info['sync_status'] = 'completed' if result.returncode == 0 else 'failed'
                sync_info['last_sync'] = datetime.now().isoformat()
                if result.returncode != 0:
                    sync_info['sync_error'] = 'Sync failed - check logs'
                self.save_sync_info(sync_info)

            if result.returncode == 0:
                self.add_sync_log(
                    'success',
                    f'Sync completed for "{playlist["name"]}"',
                    {'location': str(download_location)},
                    playlist_id=playlist['id'],
                    playlist_name=playlist['name']
                )
            else:
                self.add_sync_log(
                    'error',
                    f'Sync failed for "{playlist["name"]}"',
                    {'stderr': result.stderr[-500:] if result.stderr else 'Unknown error'},
                    playlist_id=playlist['id'],
                    playlist_name=playlist['name']
                )

        except subprocess.TimeoutExpired:
            self.add_sync_log(
                'error',
                f'Sync timeout for "{playlist["name"]}"',
                playlist_id=playlist['id'],
                playlist_name=playlist['name']
            )
            with SYNC_LOCK:
                sync_info['sync_status'] = 'failed'
                sync_info['sync_error'] = 'Sync timed out'
                self.save_sync_info(sync_info)
        except Exception as e:
            self.add_sync_log(
                'error',
                f'Sync error for "{playlist["name"]}": {str(e)}',
                playlist_id=playlist['id'],
                playlist_name=playlist['name']
            )
            with SYNC_LOCK:
                sync_info['sync_status'] = 'failed'
                sync_info['sync_error'] = str(e)
                self.save_sync_info(sync_info)
        finally:
            # Clean up lock file
            if ACTIVE_PLAYLOCK_FILE.exists():
                try:
                    ACTIVE_PLAYLOCK_FILE.unlink()
                except:
                    pass

    # ==================== END PLAYLIST MANAGEMENT API ====================

    def _download_videos_from_list(self, video_ids, download_path):
        """Background worker to download videos from list"""
        sync_info = self.load_sync_info()

        self.add_sync_log('info', 'Batch download started', {
            'count': len(video_ids),
            'location': str(download_path)
        })

        archive_file = VIDEOS_DIR / '.download_archive.txt'
        archive_file.touch(exist_ok=True)

        downloaded = 0
        failed = 0

        for video_id in video_ids:
            try:
                url = f'https://www.youtube.com/watch?v={video_id}'

                cmd = [
                    'yt-dlp',
                    # Format selector: prefer 1080p or lower, handle SABR streaming
                    '-f', 'bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best',
                    '-o', str(download_path / '%(title)s.%(ext)s'),
                    '--write-subs',
                    '--sub-langs', 'en',
                    '--write-thumbnail',
                    '--convert-thumbnails', 'jpg',
                    '--download-archive', str(archive_file),
                    '--ignore-errors',
                    '--newline',
                ]

                # Add cookies if file exists (Netscape format)
                if COOKIES_FILE.exists():
                    cmd.append('--cookies')
                    cmd.append(str(COOKIES_FILE))

                cmd.append(url)

                result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)

                # Fallback for SABR streaming / 403 errors - try with Android client
                if result.returncode != 0 and b'SABR' in result.stderr or b'403' in result.stderr:
                    logger.info(f"SABR/403 detected for {video_id}, retrying with Android client...")
                    cmd_android = [
                        'yt-dlp',
                        '--extractor-args', 'youtube:player_client=android',
                        '-f', 'best[height<=720]/best',  # Android client works better with unified format
                        '-o', str(download_path / '%(title)s.%(ext)s'),
                        '--write-subs',
                        '--sub-langs', 'en',
                        '--write-thumbnail',
                        '--convert-thumbnails', 'jpg',
                        '--download-archive', str(archive_file),
                        '--ignore-errors',
                        '--newline',
                    ]
                    if COOKIES_FILE.exists():
                        cmd_android.append('--cookies')
                        cmd_android.append(str(COOKIES_FILE))
                    cmd_android.append(url)
                    result = subprocess.run(cmd_android, capture_output=True, text=True, timeout=600)

                if result.returncode == 0:
                    # Save YouTube ID for future subtitle downloads
                    # Find the downloaded video file and store the YouTube ID
                    import glob
                    downloaded_files = list(download_path.glob('*.mp4'))
                    if downloaded_files:
                        # Get the most recently modified file
                        latest_video = max(downloaded_files, key=lambda p: p.stat().st_mtime)
                        # Store YouTube ID in a sidecar file
                        id_file = latest_video.with_suffix('.youtube_id')
                        id_file.write_text(video_id)
                        logger.info(f"Saved YouTube ID {video_id} for {latest_video.name}")

                    downloaded += 1
                else:
                    failed += 1

            except subprocess.TimeoutExpired:
                failed += 1
            except Exception as e:
                logger.error(f"Error downloading {video_id}: {e}")
                failed += 1

        # Rebuild video index after download
        self.path_resolver.rebuild_video_index()
        self.invalidate_video_cache()

        self.add_sync_log('success', 'Batch download completed', {
            'downloaded': downloaded,
            'failed': failed,
            'location': str(download_path)
        })

    # Helper methods

    def send_json(self, data, status=200):
        """Send JSON response"""
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def load_watch_history(self):
        """Load watch history from file"""
        if WATCH_HISTORY_FILE.exists():
            try:
                return json.loads(WATCH_HISTORY_FILE.read_text())
            except:
                return {}
        return {}

    def save_watch_history(self, data):
        """Save watch history to file (atomic write)"""
        # Write to temp file first, then rename for atomicity
        temp_file = WATCH_HISTORY_FILE.with_suffix('.tmp')
        temp_file.write_text(json.dumps(data, indent=2))
        temp_file.replace(WATCH_HISTORY_FILE)

    def load_sync_info(self):
        """Load sync info from file"""
        if SYNC_INFO_FILE.exists():
            try:
                return json.loads(SYNC_INFO_FILE.read_text())
            except:
                return {}
        # Initialize with default
        default = {
            'playlist_url': DEFAULT_PLAYLIST_URL,
            'last_sync': None,
            'last_sync_count': 0,
            'needs_subtitle_sync': []
        }
        self.save_sync_info(default)
        return default

    def save_sync_info(self, data):
        """Save sync info to file (atomic write)"""
        # Write to temp file first, then rename for atomicity
        temp_file = SYNC_INFO_FILE.with_suffix('.tmp')
        temp_file.write_text(json.dumps(data, indent=2))
        temp_file.replace(SYNC_INFO_FILE)

    def load_playlists(self):
        """Load playlists from playlists.json or migrate from sync_info.json"""
        if PLAYLISTS_FILE.exists():
            try:
                data = json.loads(PLAYLISTS_FILE.read_text())
                return data.get('playlists', [])
            except Exception as e:
                logger.error(f"Error loading playlists: {e}")
        return self._migrate_playlists()

    def save_playlists(self, playlists):
        """Save playlists configuration with atomic write"""
        data = {'version': 1, 'playlists': playlists}
        temp_file = PLAYLISTS_FILE.with_suffix('.tmp')
        temp_file.write_text(json.dumps(data, indent=2))
        temp_file.replace(PLAYLISTS_FILE)

    def _migrate_playlists(self):
        """Migrate single playlist from sync_info.json to playlists.json"""
        sync_info = self.load_sync_info()
        migrated = [{
            'id': 'default',
            'name': 'Main Playlist',
            'url': sync_info.get('playlist_url', DEFAULT_PLAYLIST_URL),
            'location': 'auto',
            'limit': 50,
            'summary_language': None,
            'summary_detail': None,
            'created_at': datetime.now().isoformat(),
            'last_synced': sync_info.get('last_sync'),
            'sync_status': sync_info.get('sync_status', 'never'),
            'is_active': True
        }]
        self.save_playlists(migrated)
        logger.info(f"Migrated single playlist to playlists.json with {len(migrated)} playlist(s)")
        return migrated

    def get_playlist_by_id(self, playlist_id):
        """Get playlist by ID"""
        playlists = self.load_playlists()
        for p in playlists:
            if p['id'] == playlist_id:
                return p
        return None

    def add_sync_log(self, level, message, details=None, playlist_id=None, playlist_name=None):
        """Add a log entry to sync logs"""
        logs = []
        if SYNC_LOG_FILE.exists():
            try:
                logs = json.loads(SYNC_LOG_FILE.read_text())
            except:
                logs = []

        log_entry = {
            'timestamp': datetime.now().isoformat(),
            'level': level,  # info, warning, error, success
            'message': message,
            'details': details
        }
        # Add playlist context if provided
        if playlist_id:
            log_entry['playlist_id'] = playlist_id
        if playlist_name:
            log_entry['playlist_name'] = playlist_name

        # Keep only last 100 log entries
        logs.append(log_entry)
        if len(logs) > 100:
            logs = logs[-100:]

        # Atomic write
        temp_file = SYNC_LOG_FILE.with_suffix('.tmp')
        temp_file.write_text(json.dumps(logs, indent=2))
        temp_file.replace(SYNC_LOG_FILE)

    def load_video_cache(self):
        """Load video metadata cache from file"""
        global VIDEO_CACHE
        with VIDEO_CACHE_LOCK:
            if VIDEO_CACHE:
                return VIDEO_CACHE  # Already loaded

            if VIDEO_METADATA_CACHE.exists():
                try:
                    VIDEO_CACHE = json.loads(VIDEO_METADATA_CACHE.read_text())
                    logger.info(f"Loaded video cache with {len(VIDEO_CACHE)} entries")
                except:
                    VIDEO_CACHE = {}
            return VIDEO_CACHE

    def save_video_cache(self):
        """Save video metadata cache to file"""
        with VIDEO_CACHE_LOCK:
            temp_file = VIDEO_METADATA_CACHE.with_suffix('.tmp')
            temp_file.write_text(json.dumps(VIDEO_CACHE, indent=2))
            temp_file.replace(VIDEO_METADATA_CACHE)

    def invalidate_video_cache(self):
        """Invalidate video cache (call after sync/download)"""
        global VIDEO_CACHE
        with VIDEO_CACHE_LOCK:
            VIDEO_CACHE = {}
            if VIDEO_METADATA_CACHE.exists():
                VIDEO_METADATA_CACHE.unlink()
            logger.info("Video cache invalidated")

    def get_video_metadata(self, title, mp4_file):
        """Get video metadata with caching"""
        cache = self.load_video_cache()

        # Check if we have cached metadata and file hasn't changed
        mtime = mp4_file.stat().st_mtime
        if title in cache:
            cached = cache[title]
            # Verify cache is still valid (file hasn't changed)
            if cached.get('mtime') == mtime:
                return cached

        # Build fresh metadata
        # Find subtitle using PathResolver across all locations
        subtitle_file = self.path_resolver.find_subtitle_file(title, 'en')
        size_bytes = mp4_file.stat().st_size
        size = self.format_size(size_bytes)
        duration = self.get_duration(mp4_file)
        category = self.extract_category(title)

        # Try to read YouTube ID from sidecar file
        youtube_id = ''
        id_file = mp4_file.with_suffix('.youtube_id')
        if id_file.exists():
            try:
                youtube_id = id_file.read_text().strip()
            except:
                pass

        metadata = {
            'id': title,
            'title': title,
            'file': mp4_file.name,
            'subtitle': subtitle_file.name if subtitle_file else '',
            'youtube_id': youtube_id,  # YouTube ID for subtitle downloads
            'size': size,
            'duration': duration,
            'category': category,
            'mtime': mtime,
            'added_date': datetime.fromtimestamp(mtime).isoformat(),
            'location': str(mp4_file.parent)  # Track which location
        }

        # Cache it
        with VIDEO_CACHE_LOCK:
            cache[title] = metadata

        return metadata

    def format_size(self, bytes_size):
        """Format bytes to human readable size"""
        for unit in ['B', 'KB', 'MB', 'GB']:
            if bytes_size < 1024:
                return f"{bytes_size:.1f} {unit}"
            bytes_size /= 1024
        return f"{bytes_size:.1f} TB"

    def get_duration(self, video_file):
        """Get video duration using ffprobe if available, otherwise estimate"""
        try:
            result = subprocess.run(
                ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                 '-of', 'default=noprint_wrappers=1:nokey=1', str(video_file)],
                capture_output=True, text=True, timeout=2
            )
            if result.returncode == 0:
                return float(result.stdout.strip())
        except:
            pass
        return 0  # Unknown duration

    def extract_category(self, title):
        """Extract category from video title using simple heuristics"""
        # Polish content detection
        polish_chars = set('ąćęłńóśźżĄĆĘŁŃÓŚŹŻ')
        if any(c in polish_chars for c in title):
            return 'Polish'

        # Category keywords (ordered from most specific to most general)
        categories = {
            'Japanese': ['japan', 'japanese', 'anime', 'tokyo', 'samurai', 'ninja', 'sakura'],
            'Korean': ['korea', 'korean', 'k-drama', 'kdrama', 'seoul', 'kpop'],
            'Music': ['music', 'song', 'concert', 'album', 'band', 'guitar', 'piano', 'orchestra'],
            'Sports': ['sport', 'football', 'soccer', 'basketball', 'olympics', 'match', 'championship'],
            'News': ['news', 'report', 'breaking', 'journal', 'documentary'],
            'Education': ['tutorial', 'course', 'learn', 'how to', 'lesson', 'lecture', 'workshop'],
            'Nature': ['nature', 'wildlife', 'animal', 'forest', 'ocean', 'mountain', 'planet', 'space'],
            'Food': ['food', 'cooking', 'recipe', 'chef', 'kitchen', 'baking', 'restaurant'],
            'Travel': ['travel', 'trip', 'adventure', 'vacation', 'explore', 'journey', 'tour'],
            'Comedy': ['comedy', 'funny', 'humor', 'memes', 'parody', 'satire', 'standup'],
            'TV Series': ['series', 'episode', 'season', 'tv show', 'sitcom', 'drama'],
            'Tech': ['linux', 'programming', 'code', 'developer', 'api', 'software', 'review', 'unbox'],
            'Gaming': ['game', 'play', 'steam', 'ps5', 'xbox', 'nintendo', 'gaming', 'gameplay'],
            'Science': ['physics', 'chemistry', 'biology', 'science', 'research', 'experiment'],
            'History': ['history', 'war', 'ancient', 'medieval', 'empire', 'civilization'],
            'Movies': ['movie', 'film', 'cinema', 'oscar', 'director'],
            'AI': ['ai', 'artificial intelligence', 'machine learning', 'chatgpt', 'openai', 'llm'],
            'Hardware': ['cpu', 'gpu', 'ram', 'motherboard', 'pc', 'computer', 'hardware'],
        }

        title_lower = title.lower()
        for category, keywords in categories.items():
            if any(kw in title_lower for kw in keywords):
                return category

        return 'Other'


def load_gemini_key():
    """Load Gemini API key from secrets file"""
    if GEMINI_API_KEY_FILE.exists():
        return GEMINI_API_KEY_FILE.read_text().strip()
    return None


def extract_vtt_text(vtt_path):
    """Parse VTT file and extract clean text (remove timestamps, styling)"""
    if not vtt_path.exists():
        return None

    content = vtt_path.read_text(encoding='utf-8')
    lines = content.split('\n')

    text_parts = []
    skip_next = False

    for line in lines:
        line = line.strip()

        # Skip empty lines
        if not line:
            continue

        # Skip WEBVTT header
        if line == 'WEBVTT':
            continue

        # Skip timestamp lines (contain -->)
        if '-->' in line:
            skip_next = False  # Reset after timestamp
            continue

        # Skip position/index lines (digits only or contains NOTE)
        if line.isdigit() or line.startswith('NOTE'):
            continue

        # Remove style tags
        line = re.sub(r'<c[^>]*>', '', line)  # <c.colorE5E5E5>
        line = re.sub(r'</c>', '', line)
        line = re.sub(r'<[^>]+>', '', line)  # Any other tags

        # Skip if line becomes empty after cleaning
        if not line:
            continue

        text_parts.append(line)

    return ' '.join(text_parts)


def truncate_text(text, max_chars):
    """Truncate text to fit API limits while keeping sentence boundaries"""
    if len(text) <= max_chars:
        return text

    # Truncate at the last sentence ending before the limit
    truncated = text[:max_chars]
    last_period = truncated.rfind('. ')
    last_exclamation = truncated.rfind('! ')
    last_question = truncated.rfind('? ')

    # Use the latest sentence ending
    last_end = max(last_period, last_exclamation, last_question)
    if last_end > max_chars * 0.8:  # At least 80% of limit
        return text[:last_end + 1]

    return truncated


def build_summary_prompt(transcript, language='en', detail='brief'):
    """Build the Gemini API prompt for summarization"""
    lang_map = {
        'en': 'English',
        'pl': 'Polish',
        'polish': 'Polish',
        'english': 'English'
    }
    target_lang = lang_map.get(language.lower(), 'English')

    if detail == 'brief':
        prompt = (
            f"Summarize the following video transcript in 2-3 sentences. "
            f"Focus on main topics and key takeaways. "
            f"Output the summary in {target_lang}.\n\n"
            f"Transcript:\n{transcript}"
        )
    else:  # detailed
        prompt = (
            f"Provide a detailed summary of the following video transcript. "
            f"Include main topics, key points, and conclusions. "
            f"Output the summary in {target_lang}.\n\n"
            f"Transcript:\n{transcript}"
        )

    return prompt


def format_uptime(seconds):
    """Format uptime as readable string"""
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 3600:
        minutes = int(seconds / 60)
        return f"{minutes}m"
    elif seconds < 86400:
        hours = int(seconds / 3600)
        minutes = int((seconds % 3600) / 60)
        return f"{hours}h {minutes}m"
    else:
        days = int(seconds / 86400)
        hours = int((seconds % 86400) / 3600)
        return f"{days}d {hours}h"


    # ==================== AUTH API METHODS ====================

    def get_request_data(self):
        """Parse JSON data from POST request body"""
        content_length = int(self.headers.get('Content-Length', 0))
        if content_length == 0:
            return None
        try:
            return json.loads(self.rfile.read(content_length))
        except json.JSONDecodeError:
            return None

    def api_auth_me(self):
        """Get current authenticated user"""
        username = get_session_username(self)
        if username:
            self.send_json({'username': username})
        else:
            self.send_json({'username': None}, status=401)

    def api_auth_users(self):
        """List all registered users"""
        users_db = load_users()
        users = list(users_db.get('users', {}).keys())
        self.send_json({'users': users})

    def api_auth_register(self):
        """Register a new user"""
        data = self.get_request_data()
        if not data:
            self.send_json({'error': 'Invalid request'}, status=400)
            return

        username = data.get('username', '').strip()
        password = data.get('password', '')

        if len(username) < 3:
            self.send_json({'error': 'Username must be at least 3 characters'}, status=400)
            return

        if len(password) < 6:
            self.send_json({'error': 'Password must be at least 6 characters'}, status=400)
            return

        if not re.match(r'^[a-zA-Z0-9_-]+$', username):
            self.send_json({'error': 'Username can only contain letters, numbers, hyphens and underscores'}, status=400)
            return

        users_db = load_users()

        if username in users_db['users']:
            self.send_json({'error': 'Username already exists'}, status=409)
            return

        users_db['users'][username] = {
            'password_hash': hash_password(password),
            'created_at': datetime.now().isoformat(),
            'last_login': None
        }

        save_users(users_db)
        logger.info(f"New user registered: {username}")
        self.send_json({'status': 'created', 'username': username}, status=201)

    def api_auth_login(self):
        """Authenticate user and create session"""
        data = self.get_request_data()
        if not data:
            self.send_json({'error': 'Invalid request'}, status=400)
            return

        username = data.get('username', '').strip()
        password = data.get('password', '')

        users_db = load_users()
        user = users_db['users'].get(username)

        if not user or not verify_password(password, user['password_hash']):
            self.send_json({'error': 'Invalid username or password'}, status=401)
            return

        # Create session
        session_token = generate_session_token()
        expires_at = datetime.now() + timedelta(days=SESSION_DURATION_DAYS)

        # Clean old sessions for this user
        users_db.setdefault('sessions', {})
        users_db['sessions'] = {
            k: v for k, v in users_db['sessions'].items()
            if v.get('username') != username
        }

        users_db['sessions'][session_token] = {
            'username': username,
            'created_at': datetime.now().isoformat(),
            'expires_at': expires_at.isoformat()
        }

        # Update last login
        users_db['users'][username]['last_login'] = datetime.now().isoformat()

        save_users(users_db)

        # Set session cookie and send response
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        set_session_cookie(self, session_token)
        self.end_headers()
        self.wfile.write(json.dumps({
            'status': 'logged_in',
            'username': username
        }).encode())

        logger.info(f"User logged in: {username}")

    def api_auth_logout(self):
        """End user session"""
        cookie_header = self.headers.get('Cookie')
        username = None

        if cookie_header:
            cookies = {}
            for part in cookie_header.split(';'):
                part = part.strip()
                if '=' in part:
                    key, value = part.split('=', 1)
                    cookies[key.strip()] = value.strip()

            session_token = cookies.get('session')
            if session_token:
                users_db = load_users()
                sessions = users_db.get('sessions', {})
                if session_token in sessions:
                    username = sessions[session_token].get('username')
                    del sessions[session_token]
                    save_users(users_db)

        # Clear cookie and send response
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        clear_session_cookie(self)
        self.end_headers()
        self.wfile.write(json.dumps({'status': 'logged_out'}).encode())

        if username:
            logger.info(f"User logged out: {username}")

    # ==================== SETTINGS API METHODS ====================

    def _get_current_user(self):
        """Get current username or send 401 response"""
        username = get_session_username(self)
        if not username:
            self.send_json({'error': 'Authentication required'}, status=401)
            return None
        return username

    def api_get_settings(self):
        """Get settings for current user"""
        username = self._get_current_user()
        if not username:
            return

        profiles_db = load_user_profiles()
        profile = profiles_db['profiles'].get(username, {})

        self.send_json({
            'settings': profile.get('settings', {}),
            'version': profile.get('version', 1),
            'updated_at': profile.get('updated_at')
        })

    def api_save_settings(self):
        """Save settings for current user with conflict detection"""
        username = self._get_current_user()
        if not username:
            return

        data = self.get_request_data()
        if not data:
            self.send_json({'error': 'Invalid request'}, status=400)
            return

        new_settings = data.get('settings', {})
        client_version = data.get('version', 0)
        action = data.get('action', 'auto')  # 'auto', 'force_client', 'force_server'

        profiles_db = load_user_profiles()
        profile = profiles_db['profiles'].get(username, {})
        server_version = profile.get('version', 1)

        # Conflict detection
        if client_version != server_version and action == 'auto':
            self.send_json({
                'status': 'conflict',
                'server_version': server_version,
                'server_settings': profile.get('settings', {}),
                'server_updated_at': profile.get('updated_at'),
                'client_version': client_version,
                'message': 'Settings were modified elsewhere. Please choose which version to keep.'
            }, status=409)
            return

        # Save new settings
        profiles_db['profiles'][username] = {
            'settings': new_settings,
            'version': server_version + 1,
            'updated_at': datetime.now().isoformat(),
            'updated_by': username
        }

        save_user_profiles(profiles_db)

        self.send_json({
            'status': 'saved',
            'version': server_version + 1
        })

        logger.info(f"Settings saved for user: {username}")

    def serve_subtitle(self, video_id, lang):
        """Serve subtitle file for a video"""
        from urllib.parse import unquote
        video_id = unquote(video_id)

        # Map language codes
        lang_map = {'pl': 'pol', 'en': 'eng', 'auto': 'en'}
        yt_lang = {'pl': 'pl', 'en': 'en', 'auto': 'en'}.get(lang, 'en')

        vtt_path = VIDEOS_DIR / f"{video_id}.{yt_lang}.vtt"
        srt_path = VIDEOS_DIR / f"{video_id}.{yt_lang}.srt"

        if vtt_path.exists():
            self.send_file(vtt_path, 'text/vtt')
        elif srt_path.exists():
            # Convert SRT to VTT on the fly
            content = srt_path.read_text(encoding='utf-8', errors='ignore')
            vtt_content = "WEBVTT\n\n" + content.replace(',', '.')
            self.send_response(200)
            self.send_header('Content-Type', 'text/vtt;charset=utf-8')
            self.send_header('Cache-Control', 'public, max-age=3600')
            self.end_headers()
            self.wfile.write(vtt_content.encode('utf-8'))
        else:
            # No subtitles available - return empty VTT
            self.send_response(200)
            self.send_header('Content-Type', 'text/vtt;charset=utf-8')
            self.end_headers()
            self.wfile.write(b"WEBVTT\n\n")

    def api_download_subtitles(self, video_id, lang):
        """Download subtitles from YouTube for a video"""
        from urllib.parse import unquote
        import subprocess
        import json

        video_id = unquote(video_id)

        # Map language codes
        yt_lang_map = {'pl': 'pl', 'en': 'en', 'auto': 'en'}
        yt_lang = yt_lang_map.get(lang, 'en')

        # Check if video exists
        mp4_file = VIDEOS_DIR / f"{video_id}.mp4"
        if not mp4_file.exists():
            self.send_json({'success': False, 'errorCode': 'VIDEO_NOT_FOUND', 'errorMessage': 'Video not found'}, status=404)
            return

        # Get YouTube URL from metadata or search by title
        meta = self.get_video_metadata(video_id, mp4_file)
        yt_url = meta.get('youtube_id', '')

        if not yt_url:
            # Fallback: try to search YouTube by title
            # This is less reliable but works for some videos
            search_query = video_id.replace(' - ', ' ').replace(' | ', ' ')
            yt_url = f'ytsearch:{search_query}'

        else:
            # Build URL from YouTube ID
            yt_url = f'https://www.youtube.com/watch?v={yt_url}'

        try:
            # Download subtitles using yt-dlp
            # Use title for output file (not ID) to match existing files
            vtt_path = VIDEOS_DIR / f"{video_id}.{yt_lang}.vtt"
            cmd = [
                'yt-dlp',
                '--write-subs',
                '--write-auto-sub' if lang == 'auto' else '--skip-download',
                '--sub-lang', yt_lang,
                '--sub-format', 'vtt',
                '--output', str(VIDEOS_DIR / f"{video_id}.%(ext)s"),
            ]

            # Add cookies if file exists (Netscape format)
            if COOKIES_FILE.exists():
                cmd.extend(['--cookies', str(COOKIES_FILE)])

            cmd.append(yt_url)

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)

            if vtt_path.exists():
                self.send_json({'success': True, 'lang': yt_lang, 'video_id': video_id})
                logger.info(f"Downloaded subtitles for {video_id} in {yt_lang}")
            else:
                # Analizuj stderr aby określić konkretny błąd
                stderr = result.stderr.strip().lower() if hasattr(result, 'stderr') else ''

                if 'no subtitle' in stderr or 'subtitles not available' in stderr:
                    error_code = 'NO_SUBTITLES_SOURCE'
                    error_msg = 'YouTube nie udostępnia napisów dla tego wideo w wybranym języku'
                    http_status = 400
                elif 'network' in stderr or 'connection' in stderr or 'timeout' in stderr:
                    error_code = 'NETWORK_ERROR'
                    error_msg = 'Błąd sieci podczas pobierania napisów'
                    http_status = 500
                elif 'http error' in stderr:
                    error_code = 'DOWNLOADER_ERROR'
                    error_msg = 'Błąd downloadera yt-dlp'
                    http_status = 500
                else:
                    error_code = 'DOWNLOADER_ERROR'
                    error_msg = f'Nie udało się pobrać napisów'
                    http_status = 500

                self.send_json({
                    'success': False,
                    'errorCode': error_code,
                    'errorMessage': error_msg,
                    'video_id': video_id,
                    'requested_lang': yt_lang
                }, status=http_status)
        except subprocess.TimeoutExpired:
            self.send_json({'success': False, 'errorCode': 'NETWORK_ERROR', 'errorMessage': 'Download timed out'}, status=504)
        except OSError as e:
            logger.error(f"Disk error writing subtitle file: {e}")
            self.send_json({
                'success': False,
                'errorCode': 'DISK_ERROR',
                'errorMessage': 'Brak miejsca na dysku lub brak uprawnień do zapisu',
                'video_id': video_id
            }, status=500)
        except Exception as e:
            logger.error(f"Error downloading subtitles: {e}")
            self.send_json({
                'success': False,
                'errorCode': 'UNKNOWN_ERROR',
                'errorMessage': str(e),
                'video_id': video_id
            }, status=500)


def format_duration(seconds):
    """Format duration in seconds to readable string (HH:MM:SS)"""
    if not seconds or seconds <= 0:
        return "0:00"

    hours = int(seconds / 3600)
    minutes = int((seconds % 3600) / 60)
    secs = int(seconds % 60)

    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    else:
        return f"{minutes}:{secs:02d}"


def run_server():
    """Start the HTTP server"""
    server_address = (HOST, PORT)
    httpd = ThreadingHTTPServer(server_address, VideoLibraryHandler)

    print(f"==========================================")
    print(f"  Ikoi Rōkaru Server (イコイ. ローカル)")
    print(f"==========================================")
    print(f"  Running at: http://{HOST}:{PORT}")
    print(f"  Local access: http://localhost:{PORT}")
    print(f"  Data directory: {DATA_DIR}")
    print(f"  Code directory: {CODE_DIR}")
    print(f"==========================================")
    print()
    print(f"  Press Ctrl+C to stop")
    print()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
        httpd.server_close()


if __name__ == '__main__':
    # Ensure data files exist
    if not WATCH_HISTORY_FILE.exists():
        WATCH_HISTORY_FILE.write_text('{}')

    if not SYNC_INFO_FILE.exists():
        sync_info = {
            'playlist_url': DEFAULT_PLAYLIST_URL,
            'last_sync': None,
            'last_sync_count': 0,
            'needs_subtitle_sync': []
        }
        SYNC_INFO_FILE.write_text(json.dumps(sync_info, indent=2))

    # Ensure summaries file exists
    if not SUMMARIES_FILE.exists():
        SUMMARIES_FILE.write_text('{}')

    run_server()
