import logging
from collections import Counter
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageFilter, ImageOps, PngImagePlugin

PngImagePlugin.MAX_TEXT_CHUNK = 100 * 1024 * 1024
logger = logging.getLogger(__name__)

IMAGE_PROFILES: dict[str, dict[str, Any]] = {
    "icon": {"format": "PNG", "aspect": 1.0, "size": (256, 256), "convert_rgba": True},
    "logo": {
        "format": "PNG",
        "trim": True,
        "max_dim": (800, None),
        "size_mb": 0.8,
        "convert_rgba": True,
    },
    "hero": {"format": "JPEG", "aspect": 96 / 31, "size": (3840, 1240), "size_mb": 1.2},
    "background": {
        "format": "JPEG",
        "aspect": 16 / 9,
        "size": (3840, 2160),
        "size_mb": 1.8,
    },
    "screenshot": {
        "format": "JPEG",
        "max_dim": (1920, 1080),
        "size_mb": 1.0,
        "prefix": True,
    },
    "box": {"format": "JPEG", "max_dim": (1920, 1080), "size_mb": 1.0, "prefix": True},
    "cart": {"format": "JPEG", "max_dim": (1920, 1080), "size_mb": 1.0, "prefix": True},
    "advertisement": {
        "format": "JPEG",
        "max_dim": (1920, 1080),
        "size_mb": 1.0,
        "prefix": True,
    },
    "disc": {"format": "JPEG", "max_dim": (1920, 1080), "size_mb": 1.0},
    "cover": {"custom": "_process_cover"},
}


class ImageProcessor:
    """Resizes and optimizes images."""

    def process_image(
        self,
        image_type: str,
        source_path: str | Path,
        destination_dir: str | Path,
        target_name: str | None = None,
    ) -> str | None:
        """
        Process and save an image according to its registered type profile.
        Args:
            image_type: Profile key (e.g. 'icon', 'hero', 'cover').
            source_path: Absolute path to the source image.
            destination_dir: Directory where the processed image is saved.
            target_name: Output filename stem; defaults to source stem.
        Returns:
            Absolute path to the saved image, or None on failure.
        """
        src_p = Path(source_path)
        if not src_p.exists():
            logger.warning(f"Source file not found: {source_path}. Skipping.")
            return None

        destination_basename = target_name or src_p.stem

        base_type = image_type
        if "-" in image_type:
            parts = image_type.rsplit("-", 1)
            if parts[1].isdigit():
                base_type = parts[0]

        profile = self._resolve_profile(base_type)
        if not profile:
            logger.warning(f"Unknown image type '{image_type}' (base: '{base_type}'). Skipping processing.")
            return None

        fmt = profile.get("format", "JPEG")
        ext = ".png" if fmt.upper() == "PNG" else ".jpg"
        destination_path = str(Path(destination_dir) / (destination_basename + ext))

        try:
            with Image.open(src_p) as img:
                if "custom" in profile:
                    custom_method = getattr(self, profile["custom"])
                    output_path = custom_method(img, destination_path)
                else:
                    output_path = self._apply_profile(img, profile, destination_path)
        except Exception as e:
            logger.error(f"Failed to process '{source_path}': {e}")
            return None

        return output_path

    def _resolve_profile(self, base_type: str) -> dict[str, Any] | None:
        """Return the IMAGE_PROFILES entry for a base image type, including prefix-matched types."""
        if base_type in IMAGE_PROFILES:
            return IMAGE_PROFILES[base_type]
        for key, config in IMAGE_PROFILES.items():
            if config.get("prefix") and base_type.startswith(key):
                return config
        return None

    def _apply_profile(self, img: Image.Image, profile: dict[str, Any], destination_path: str) -> str:
        """Apply crop, resize, and format operations defined in a profile dict, then save."""
        if profile.get("convert_rgba") and "A" not in img.getbands():
            img = img.convert("RGBA")

        if profile.get("trim"):
            img = self._trim_transparent_border(img)

        if "aspect" in profile:
            img = self._enforce_aspect(img, target_aspect=profile["aspect"])

        if "size" in profile:
            target_w, target_h = profile["size"]
            img = self._resize_to_target_dimensions(img, target_w, target_h)

        if "max_dim" in profile:
            max_w, max_h = profile["max_dim"]
            img = self._resize_to_max_dimension(img, max_width=max_w, max_height=max_h)

        fmt = profile.get("format", "JPEG")
        size_mb = profile.get("size_mb")

        if size_mb:
            return self._optimize_and_save_image(img, destination_path, target_size_mb=size_mb, output_format=fmt)
        else:
            return self._save_image(img, destination_path, output_format=fmt)

    def _process_cover(self, img: Image.Image, destination_path: str) -> str:
        """Smart-crop and resize a cover image to the closest 2:3 or 3:4 aspect ratio target."""
        orig_w, orig_h = img.size
        orig_aspect = orig_w / orig_h

        img = self._detect_and_crop_borders(img)
        img_aspect = img.width / img.height
        aspect_2_3 = 2 / 3
        aspect_3_4 = 3 / 4

        diff_2_3 = abs(orig_aspect - aspect_2_3)
        diff_3_4 = abs(orig_aspect - aspect_3_4)

        if diff_2_3 <= diff_3_4:
            target_aspect = aspect_2_3
            target_w, target_h = 600, 900
        else:
            target_aspect = aspect_3_4
            target_w, target_h = 600, 800

        rel_diff = max(img_aspect / target_aspect, target_aspect / img_aspect) - 1.0

        resample_filter = Image.Resampling.LANCZOS
        if img.width < 500 or img.height < 500:
            resample_filter = Image.Resampling.NEAREST

        if rel_diff > 0.15:
            img = self._create_padded_blurred_image(img, target_w, target_h, resample_filter)
        else:
            img = self._enforce_aspect(img, target_aspect=target_aspect)
            img = img.resize((target_w, target_h), resample_filter)

        return self._optimize_and_save_image(img, destination_path, target_size_mb=0.6, output_format="JPEG")

    def _create_padded_blurred_image(
        self,
        img: Image.Image,
        target_w: int,
        target_h: int,
        resample_filter: Image.Resampling = Image.Resampling.LANCZOS,
    ) -> Image.Image:
        """Compose a foreground image centred over a blurred, darkened background fill."""
        img_rgb = img.convert("RGB")
        target_size = (target_w, target_h)

        bg_img = ImageOps.fit(img_rgb, target_size, method=Image.Resampling.LANCZOS)
        bg_blurred = bg_img.filter(ImageFilter.GaussianBlur(radius=15))
        bg_dark = Image.eval(bg_blurred, lambda x: int(x * 0.4))

        # Foreground: Scale to fit inside the target size
        inner_img = ImageOps.contain(img_rgb, target_size, method=resample_filter)

        x_offset = (target_w - inner_img.width) // 2
        y_offset = (target_h - inner_img.height) // 2
        bg_dark.paste(inner_img, (x_offset, y_offset))

        return bg_dark

    def _detect_and_crop_borders(self, img: Image.Image, tolerance: int = 15) -> Image.Image:
        """Detect and crop uniform background borders from a cover image."""
        img_rgb = img.convert("RGB")
        w, h = img.size

        corners = [
            img_rgb.getpixel((0, 0)),
            img_rgb.getpixel((w - 1, 0)),
            img_rgb.getpixel((0, h - 1)),
            img_rgb.getpixel((w - 1, h - 1)),
        ]

        bg_color = Counter(corners).most_common(1)[0][0]
        bg_img = Image.new("RGB", img.size, bg_color)

        diff = ImageChops.difference(img_rgb, bg_img)
        diff_gray = diff.convert("L")
        thresholded = diff_gray.point(lambda p: 255 if p > tolerance else 0)

        bbox = thresholded.getbbox()
        if bbox:
            left, top, right, bottom = bbox
            content_w = right - left
            content_h = bottom - top
            content_area = content_w * content_h
            total_area = w * h

            content_ratio = content_area / total_area
            if content_ratio < 0.88:
                logger.info(
                    f"Significant blank space detected ({content_ratio:.1%} content area). "
                    f"Cropping cover to content bounding box {bbox}."
                )
                return img.crop(bbox)

        return img

    def _enforce_aspect(self, img: Image.Image, target_aspect: float) -> Image.Image:
        """Centre-crop an image to match the target aspect ratio."""
        img_aspect = img.width / img.height
        if abs(img_aspect - target_aspect) < 0.01:
            return img

        if img_aspect > target_aspect:
            target_height = img.height
            target_width = int(target_height * target_aspect)
        else:
            target_width = img.width
            target_height = int(target_width / target_aspect)

        left = (img.width - target_width) / 2
        top = (img.height - target_height) / 2
        right = (img.width + target_width) / 2
        bottom = (img.height + target_height) / 2

        return img.crop((left, top, right, bottom))

    def _resize_to_target_dimensions(self, img: Image.Image, target_width: int, target_height: int) -> Image.Image:
        """Resize an image to exact pixel dimensions using LANCZOS resampling."""
        if img.width == target_width and img.height == target_height:
            return img
        return img.resize((target_width, target_height), Image.Resampling.LANCZOS)

    def _resize_to_max_dimension(
        self,
        img: Image.Image,
        max_width: int | None = None,
        max_height: int | None = None,
    ) -> Image.Image:
        """Scale an image down proportionally so neither dimension exceeds the given max."""
        current_width = img.width
        current_height = img.height

        if (max_width is None and max_height is None) or (
            (max_width is None or current_width <= max_width) and (max_height is None or current_height <= max_height)
        ):
            return img

        scale_factors = []
        if max_width is not None and current_width > max_width:
            scale_factors.append(max_width / current_width)

        if max_height is not None and current_height > max_height:
            scale_factors.append(max_height / current_height)

        scale = min(scale_factors) if scale_factors else 1.0
        return img.resize(
            (int(current_width * scale), int(current_height * scale)),
            Image.Resampling.LANCZOS,
        )

    def _trim_transparent_border(self, img: Image.Image) -> Image.Image:
        """Crop away fully-transparent border pixels from a RGBA image."""
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)
        return img

    def _save_image(self, img: Image.Image, destination_path: str, output_format: str = "JPEG") -> str:
        """Save an image to disk without quality reduction."""
        p_out = Path(destination_path)
        p_out.parent.mkdir(parents=True, exist_ok=True)
        img.save(p_out, format=output_format)
        return str(p_out)

    def _optimize_and_save_image(
        self,
        img: Image.Image,
        destination_path: str,
        target_size_mb: float = 2.0,
        output_format: str = "JPEG",
    ) -> str:
        """Iteratively reduce JPEG quality until the file fits within the target size in MB."""
        p_out = Path(destination_path)
        p_out.parent.mkdir(parents=True, exist_ok=True)

        if output_format.upper() in ["JPEG", "JPG"] and img.mode != "RGB":
            img = img.convert("RGB")

        p_temp = p_out.with_name(f".{p_out.name}.tmp")

        quality = 95
        while quality >= 10:
            try:
                img.save(p_temp, format=output_format, quality=quality)
                if p_temp.stat().st_size / (1024 * 1024) <= target_size_mb:
                    break
            except Exception as e:
                logger.error(f"Error saving temp quality {quality}: {e}")
                break
            quality -= 5

        try:
            p_temp.replace(p_out)
        except Exception as e:
            logger.error(f"Error renaming/cleaning: {e}")
            if p_temp.exists():
                p_temp.unlink()

        return str(p_out)
