import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from game_box.app.config import BASE_DIR
from game_box.app.executor import get_plugin_managers
from game_box.core.base.models import (
    IMAGE_ASSET_SLOTS,
    IMAGES_FOLDER_NAME,
    IMAGES_PROCESSED_FOLDER_NAME,
    MEDIA_FOLDER_NAME,
)

logger = logging.getLogger(__name__)

media_router: APIRouter = APIRouter()


def _resolve_game_media_dir(app_config: object, source_id: str, game_id: str, manifest_game: dict) -> Path:
    """Resolve the media sidecar root directory using manifest entry or app.config.media_root_dir."""
    media = manifest_game.get("media") or {}
    media_root = getattr(app_config, "media_root_dir", None)
    media_dir_str = media.get("media_dir") if isinstance(media, dict) else None

    if media_dir_str:
        candidate = Path(media_dir_str)
        if candidate.is_absolute() and candidate.is_dir():
            return candidate
        if media_root:
            return Path(media_root) / game_id

    if media_root:
        return Path(media_root) / game_id

    if game_dir := manifest_game.get("game_dir"):
        return Path(game_dir) / MEDIA_FOLDER_NAME

    return BASE_DIR / "media" / source_id / game_id


def _placeholder_or_404(detail: str) -> FileResponse:
    """Return optional static placeholder image if present, otherwise raise HTTP 404."""
    placeholder = BASE_DIR / "web" / "static" / "placeholder.jpg"
    if placeholder.is_file():
        return FileResponse(placeholder)
    raise HTTPException(status_code=404, detail=detail)


def _is_within_directory(candidate: Path, root: Path) -> bool:
    """Return True when resolved candidate stays inside resolved root."""
    try:
        return candidate.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _resolve_media_file(source_id: str, game_id: str, image_type: str) -> tuple[str, Path | str]:
    """Resolve media file or fallback state cleanly off the asyncio event loop."""
    clean_type = image_type.strip().lower()
    if clean_type not in IMAGE_ASSET_SLOTS:
        return ("invalid_slot", f"Unsupported image slot: {image_type}")

    app = get_plugin_managers(source_id)
    if not app or not app.game_manager:
        return ("missing_source", "Platform source not found.")

    manifest_game = app.game_manager.get_manifest_game(game_id)
    if not manifest_game:
        return ("placeholder", "Game not found in manifest.")

    media = manifest_game.get("media") or {}
    image_paths = media.get("image_paths", {}) if isinstance(media, dict) else {}
    game_media_dir = _resolve_game_media_dir(app.config, source_id, game_id, manifest_game)
    processed_dir = game_media_dir / IMAGES_FOLDER_NAME / IMAGES_PROCESSED_FOLDER_NAME

    candidate_types = [clean_type]
    if clean_type == "hero":
        candidate_types.extend(["background", "cover"])
    elif clean_type == "background":
        candidate_types.extend(["hero", "cover"])

    image_file: Path | None = None
    extensions = (".png", ".jpg", ".jpeg", ".webp")
    allowed_abs_extensions = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico"})

    for cand in candidate_types:
        image_path_str = image_paths.get(cand) if isinstance(image_paths, dict) else None
        if isinstance(image_path_str, str) and image_path_str.strip():
            p = Path(image_path_str.strip())
            if p.is_absolute() and p.is_file() and p.suffix.lower() in allowed_abs_extensions:
                image_file = p
                break
            for root_dir, rel_candidate in (
                (game_media_dir, game_media_dir / p),
                (processed_dir, processed_dir / p.name),
                (game_media_dir, game_media_dir / p.name),
            ):
                if rel_candidate.is_file() and _is_within_directory(rel_candidate, root_dir):
                    image_file = rel_candidate
                    break
            if image_file is not None:
                break

        for search_dir in (processed_dir, game_media_dir):
            for ext in extensions:
                target = search_dir / f"{cand}{ext}"
                if target.is_file() and _is_within_directory(target, search_dir):
                    image_file = target
                    break
            if image_file is not None:
                break
        if image_file is not None:
            break

    if image_file and image_file.is_file():
        return ("file", image_file)

    placeholder = BASE_DIR / "web" / "static" / "placeholder.jpg"
    if placeholder.is_file():
        return ("file", placeholder)
    return ("placeholder", "Media image not found.")


@media_router.get("/api/v1/media/{source_id}/{game_id}/{image_type}")
async def serve_media(source_id: str, game_id: str, image_type: str) -> FileResponse:
    """Serve game artwork directly from processed/local disk paths, falling back to placeholder."""
    kind, payload = await asyncio.to_thread(_resolve_media_file, source_id, game_id, image_type)
    if kind in ("missing_source", "invalid_slot"):
        raise HTTPException(status_code=404, detail=str(payload))
    if kind == "file" and isinstance(payload, Path):
        return FileResponse(payload)
    return await asyncio.to_thread(_placeholder_or_404, str(payload))
