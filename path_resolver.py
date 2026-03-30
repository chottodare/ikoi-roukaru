#!/usr/bin/env python3
"""
PathResolver - Multi-location video storage manager
Handles multiple download locations with automatic disk-space-based routing
"""

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, List, Dict, Generator

logger = logging.getLogger(__name__)


@dataclass
class LocationConfig:
    """Configuration for a download location"""
    id: str
    path: str
    name: str
    priority: int
    min_free_gb: float = 10.0
    enabled: bool = True
    mount_device: Optional[str] = None
    mount_point: Optional[str] = None
    auto_mount: bool = False

    def __post_init__(self):
        # Convert string path to Path object for internal use
        self._path_obj = Path(self.path)

    @property
    def path_obj(self) -> Path:
        return self._path_obj


class PathResolver:
    """
    Manages multiple video storage locations with automatic disk-space-based routing.

    Responsibilities:
    - Track all configured download locations
    - Select appropriate location for new downloads based on disk space
    - Resolve video file paths across all locations
    - Provide unified file discovery across locations
    - Handle mount/unmount for removable storage
    """

    MIN_FREE_GB = 10  # Minimum free space required before using fallback

    def __init__(self, sync_info_file: Path, default_videos_dir: Path):
        self.sync_info_file = sync_info_file
        self.default_videos_dir = default_videos_dir
        self.locations: List[LocationConfig] = []
        self.video_index: Dict[str, str] = {}  # {video_title: location_id}
        self.load_config()

    def load_config(self):
        """Load configuration from sync_info.json with backward compatibility"""
        sync_info = self._load_sync_info()

        # Backward compatibility: if no download_locations, create default
        if 'download_locations' not in sync_info:
            logger.info("Migrating to multi-location configuration")
            sync_info['download_locations'] = self._create_default_config()
            sync_info['download_policy'] = {
                'mode': 'disk_space_aware',
                'min_free_gb': self.MIN_FREE_GB,
                'prefer_primary': True
            }
            self._save_sync_info(sync_info)

        # Load locations
        self.locations = [
            LocationConfig(**loc)
            for loc in sync_info.get('download_locations', [])
            if loc.get('enabled', True)
        ]

        # Migrate stale paths to default location
        self._migrate_stale_locations()

        # Load video location index
        self.video_index = sync_info.get('video_locations', {})

        # Mount removable media if needed
        self._ensure_mounts()

        logger.info(f"PathResolver initialized with {len(self.locations)} location(s)")

    def _create_default_config(self) -> List[Dict]:
        """Create default single-location config for migration"""
        primary_path = str(self.default_videos_dir.resolve())

        # Build initial video index
        video_locations = {}
        if self.default_videos_dir.exists():
            for video_file in self.default_videos_dir.glob('*.mp4'):
                video_locations[video_file.stem] = 'primary'

        # Save video locations to sync_info
        sync_info = self._load_sync_info()
        sync_info['video_locations'] = video_locations
        self._save_sync_info(sync_info)

        logger.info(f"Migration complete: {len(video_locations)} videos indexed")

        return [{
            'id': 'primary',
            'path': primary_path,
            'name': 'Primary Disk',
            'priority': 1,
            'min_free_gb': self.MIN_FREE_GB,
            'enabled': True
        }]

    def _migrate_stale_locations(self):
        """Migrate locations that no longer exist to default location"""
        default_path = str(self.default_videos_dir.resolve())
        migrated = False

        for loc in self.locations:
            if not loc.path_obj.exists():
                logger.warning(f"Location '{loc.path}' does not exist, migrating to '{default_path}'")
                loc._path_obj = Path(default_path)
                loc.path  # Access property to update internal state
                migrated = True

        if migrated:
            # Update sync_info.json with migrated paths
            sync_info = self._load_sync_info()
            for loc_dict in sync_info.get('download_locations', []):
                loc_config = next((l for l in self.locations if l.id == loc_dict.get('id')), None)
                if loc_config:
                    loc_dict['path'] = str(loc_config.path_obj)
            self._save_sync_info(sync_info)
            logger.info("Migrated stale locations in sync_info.json")

    def get_all_locations(self) -> List[Path]:
        """Return list of all active location paths"""
        return [loc.path_obj for loc in self.locations if loc.enabled]

    def get_primary_location(self) -> Optional[Path]:
        """Return the primary (highest priority) location"""
        if self.locations:
            return self.locations[0].path_obj
        return None

    def select_download_location(self) -> tuple[Optional[Path], Optional[dict]]:
        """
        Select best location for a new download based on disk space.

        Returns:
        - (Path, None) - success: selected location
        - (None, dict) - failure: health report with error details
        """
        all_errors = []

        for loc in sorted(self.locations, key=lambda l: l.priority):
            if not loc.enabled:
                continue

            health = self.check_location_health(loc)

            # Log for debugging
            if health['error_type']:
                all_errors.append({
                    'name': loc.name,
                    'id': loc.id,
                    'path': loc.path,
                    **health
                })
                logger.warning(f"Location '{loc.name}' unavailable: {health['error_message']}")
                continue

            # Location is healthy and has space
            if health['accessible'] and health['free_gb'] >= loc.min_free_gb:
                logger.info(f"Selected location '{loc.name}' with {health['free_gb']:.1f}GB free")
                return loc.path_obj, None

        # All locations failed - return detailed error
        error_report = {
            'message': 'No suitable download location available',
            'checked_locations': all_errors,
            'suggestion': self._get_location_error_suggestion(all_errors)
        }

        logger.error(f"No suitable location: {error_report}")
        return None, error_report

    def _get_location_error_suggestion(self, errors: list) -> str:
        """Generate helpful suggestion based on all location errors"""
        error_types = [e['error_type'] for e in errors]

        if 'not_mounted' in error_types:
            return "Mount required device using 'mount <device> <mount_point>' or enable auto_mount in settings."
        if 'not_found' in error_types:
            return "Create required directories or check if paths are correct in sync_info.json."
        if 'no_space' in error_types:
            return "Free up disk space or add a new storage location."
        if 'permission_denied' in error_types:
            return "Fix file permissions for storage directories."

        return "Check storage configuration and system status."

    def check_location_health(self, location: LocationConfig) -> dict:
        """
        Perform detailed health check on a single location.

        Returns dict with:
        - exists: bool - path exists
        - accessible: bool - path is readable/writable
        - free_gb: float - free disk space in GB
        - error_type: str | None - 'not_found', 'not_mounted', 'no_space', 'permission_denied', 'disk_check_failed'
        - error_message: str | None
        """
        result = {
            'exists': False,
            'accessible': False,
            'free_gb': 0.0,
            'error_type': None,
            'error_message': None
        }

        loc_path = location.path_obj

        # Check if path exists
        if not loc_path.exists():
            # Check if it's a mount issue
            if location.mount_device and location.mount_point:
                # Try to mount
                mount_success = self._mount_location(location)
                if not mount_success:
                    result['error_type'] = 'not_mounted'
                    result['error_message'] = f"Device {location.mount_device} not mounted at {location.mount_point}"
                    return result
                # If mount succeeded, re-check
                if not loc_path.exists():
                    result['error_type'] = 'not_found'
                    result['error_message'] = f"Path {location.path} does not exist"
                    return result
            else:
                result['error_type'] = 'not_found'
                result['error_message'] = f"Path {location.path} does not exist"
                return result

        result['exists'] = True

        # Check accessibility (read/write)
        try:
            test_file = loc_path / '.ikoi_write_test'
            test_file.touch()
            test_file.unlink()
            result['accessible'] = True
        except PermissionError:
            result['error_type'] = 'permission_denied'
            result['error_message'] = f"No write permission for {location.path}"
            return result
        except Exception as e:
            result['error_type'] = 'not_accessible'
            result['error_message'] = str(e)
            return result

        # Check disk space
        try:
            disk_usage = shutil.disk_usage(loc_path)
            free_gb = disk_usage.free / (1024**3)
            result['free_gb'] = round(free_gb, 2)

            if free_gb < location.min_free_gb:
                result['error_type'] = 'no_space'
                result['error_message'] = f"Only {free_gb:.1f}GB free, needs {location.min_free_gb}GB"
        except Exception as e:
            result['error_type'] = 'disk_check_failed'
            result['error_message'] = f"Cannot check disk space: {e}"

        return result

    def get_locations_status(self) -> dict:
        """
        Get detailed status of all locations for UI display.
        Returns dict with location_id -> status mapping.
        """
        status = {}
        for loc in self.locations:
            health = self.check_location_health(loc)
            status[loc.id] = {
                'name': loc.name,
                'path': loc.path,
                'id': loc.id,
                'priority': loc.priority,
                'enabled': loc.enabled,
                'exists': health['exists'],
                'accessible': health['accessible'],
                'free_gb': health['free_gb'],
                'error_type': health['error_type'],
                'error_message': health['error_message'],
                'is_healthy': health['accessible'] and health['free_gb'] >= loc.min_free_gb
            }
        return status

    def find_video_file(self, video_title: str) -> Optional[Path]:
        """
        Find a video file across all locations.

        Strategy:
        1. Check video_index for known location
        2. If indexed, verify file exists at that location
        3. If not indexed or file missing, scan all locations
        4. Update index if found in different location
        """
        # Sanitize video_title to prevent path traversal
        if '..' in video_title or '/' in video_title or '\\' in video_title:
            logger.error(f"Invalid video title: {video_title}")
            return None

        # Check index first
        if video_title in self.video_index:
            loc_id = self.video_index[video_title]
            loc_path = self._get_location_by_id(loc_id)
            if loc_path:
                file_path = loc_path / f"{video_title}.mp4"
                if file_path.exists():
                    return file_path
                else:
                    # File moved - clear stale index entry
                    del self.video_index[video_title]
                    self._save_video_index()

        # Not indexed or missing - scan all locations
        for loc in self.locations:
            if not loc.enabled:
                continue
            loc_path = loc.path_obj
            video_file = loc_path / f"{video_title}.mp4"
            if video_file.exists():
                # Update index
                self.video_index[video_title] = loc.id
                self._save_video_index()
                return video_file

        return None

    def find_subtitle_file(self, video_title: str, lang='en') -> Optional[Path]:
        """Find subtitle file across all locations"""
        if '..' in video_title or '/' in video_title or '\\' in video_title:
            return None

        # Check index first
        if video_title in self.video_index:
            loc_id = self.video_index[video_title]
            loc_path = self._get_location_by_id(loc_id)
            if loc_path:
                sub_path = loc_path / f"{video_title}.{lang}.vtt"
                if sub_path.exists():
                    return sub_path

        # Scan all locations
        for loc in self.locations:
            if not loc.enabled:
                continue
            loc_path = loc.path_obj
            sub_file = loc_path / f"{video_title}.{lang}.vtt"
            if sub_file.exists():
                return sub_file

        return None

    def find_thumbnail_file(self, video_title: str) -> Optional[Path]:
        """Find thumbnail file across all locations"""
        if '..' in video_title or '/' in video_title or '\\' in video_title:
            return None

        # Check index first
        if video_title in self.video_index:
            loc_id = self.video_index[video_title]
            loc_path = self._get_location_by_id(loc_id)
            if loc_path:
                thumb_path = loc_path / f"{video_title}.jpg"
                if thumb_path.exists():
                    return thumb_path

        # Scan all locations
        for loc in self.locations:
            if not loc.enabled:
                continue
            loc_path = loc.path_obj
            thumb_file = loc_path / f"{video_title}.jpg"
            if thumb_file.exists():
                return thumb_file

        return None

    def glob_videos(self, pattern='*.mp4') -> Generator[Path, None, None]:
        """
        Glob video files across all locations.
        Generator yields paths as they're discovered.
        """
        for loc in self.locations:
            if not loc.enabled:
                continue
            loc_path = loc.path_obj
            if not loc_path.exists():
                continue
            for video_file in loc_path.glob(pattern):
                yield video_file

    def record_video_location(self, video_title: str, location_path: Path):
        """Record where a video was downloaded"""
        loc_id = self._get_location_id_by_path(location_path)
        if loc_id:
            self.video_index[video_title] = loc_id
            self._save_video_index()

    def get_disk_usage_all(self) -> Dict[str, Dict]:
        """Return disk usage for all locations"""
        usage = {}
        for loc in self.locations:
            if not loc.enabled:
                continue
            try:
                loc_path = loc.path_obj
                disk = shutil.disk_usage(loc_path)
                usage[loc.id] = {
                    'name': loc.name,
                    'path': str(loc_path),
                    'used_gb': round(disk.used / (1024**3), 2),
                    'free_gb': round(disk.free / (1024**3), 2),
                    'total_gb': round(disk.total / (1024**3), 2),
                    'percent': round(disk.used / disk.total * 100, 1),
                    'enabled': True
                }
            except Exception as e:
                usage[loc.id] = {
                    'name': loc.name,
                    'error': str(e),
                    'enabled': False
                }
        return usage

    def rebuild_video_index(self) -> int:
        """Rebuild the video location index by scanning all locations"""
        sync_info = self._load_sync_info()
        video_locations = {}

        for loc in self.locations:
            if not loc.enabled:
                continue
            loc_path = loc.path_obj
            if not loc_path.exists():
                continue

            # Scan for mp4 files
            for video_file in loc_path.glob('*.mp4'):
                video_title = video_file.stem
                video_locations[video_title] = loc.id

        sync_info['video_locations'] = video_locations
        self._save_sync_info(sync_info)
        self.video_index = video_locations

        logger.info(f"Rebuilt video index with {len(video_locations)} entries")
        return len(video_locations)

    def _mount_location(self, location: LocationConfig) -> bool:
        """Mount a location if it's removable media"""
        if not location.mount_device:
            return True  # Not a removable device

        try:
            mount_point = Path(location.mount_point)

            # Check if already mounted
            result = subprocess.run(
                ['mountpoint', '-q', str(mount_point)],
                capture_output=True
            )
            if result.returncode == 0:
                return True  # Already mounted

            # Create mount point if needed
            mount_point.mkdir(parents=True, exist_ok=True)

            # Mount the device
            result = subprocess.run(
                ['mount', location.mount_device, location.mount_point],
                capture_output=True,
                timeout=10
            )

            if result.returncode == 0:
                logger.info(f"Mounted {location.mount_device} at {location.mount_point}")
                return True
            else:
                logger.error(f"Failed to mount {location.mount_device}: {result.stderr.decode()}")
                return False
        except Exception as e:
            logger.error(f"Mount error for {location.mount_device}: {e}")
            return False

    def _ensure_mounts(self):
        """Ensure all removable locations are mounted"""
        for loc in self.locations:
            if loc.enabled and loc.mount_device and loc.auto_mount:
                self._mount_location(loc)

    def _get_location_by_id(self, loc_id: str) -> Optional[Path]:
        """Get Path object for location by ID"""
        for loc in self.locations:
            if loc.id == loc_id:
                return loc.path_obj
        return None

    def _get_location_id_by_path(self, path: Path) -> Optional[str]:
        """Get location ID from path"""
        path_str = str(path.resolve())
        for loc in self.locations:
            if Path(loc.path).resolve() == path:
                return loc.id
        return None

    def _load_sync_info(self) -> dict:
        """Load sync_info.json"""
        if self.sync_info_file.exists():
            try:
                return json.loads(self.sync_info_file.read_text())
            except json.JSONDecodeError as e:
                logger.error(f"Corrupted sync_info.json: {e}")
                # Backup corrupted file
                backup = self.sync_info_file.with_suffix('.json.corrupted')
                self.sync_info_file.replace(backup)
                logger.info(f"Backed up corrupted file to {backup}")
                return {}
            except Exception as e:
                logger.error(f"Error loading sync_info.json: {e}")
                return {}
        return {}

    def _save_sync_info(self, data: dict):
        """Save to sync_info.json"""
        temp = self.sync_info_file.with_suffix('.tmp')
        temp.write_text(json.dumps(data, indent=2))
        temp.replace(self.sync_info_file)

    def _save_video_index(self):
        """Save video location index to sync_info.json"""
        sync_info = self._load_sync_info()
        sync_info['video_locations'] = self.video_index
        self._save_sync_info(sync_info)
