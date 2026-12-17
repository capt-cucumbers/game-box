import logging
import shutil
import tempfile
from collections.abc import Iterable
from pathlib import Path
from types import TracebackType

from game_box.core.base.models import PRESERVED_SIDECAR_NAMES
from game_box.core.utils import make_dir_if_none

logger = logging.getLogger(__name__)


class CopyManager:
    """Helper to copy directories while preserving specified files."""

    def __init__(
        self,
        source_dir: str | Path,
        target_dir: str | Path,
        preserved_items: Iterable[str] | None = None,
    ) -> None:
        self.source_dir = Path(source_dir)
        self.target_dir = Path(target_dir)
        self.temp_dir: Path | None = None
        self.preserved = False
        self.preserved_items: set[str] = (
            set(PRESERVED_SIDECAR_NAMES) if preserved_items is None else set(preserved_items)
        )

    def __enter__(self) -> "CopyManager":
        """Back up preserved files to a temporary directory."""
        if not self.target_dir.exists():
            return self

        self.temp_dir = Path(tempfile.mkdtemp(prefix="common_preserve_"))

        for item_p in self.target_dir.iterdir():
            item = item_p.name
            if item in self.preserved_items:
                dst = self.temp_dir / item

                try:
                    if item_p.is_dir():
                        shutil.copytree(item_p, dst)
                    else:
                        shutil.copy2(item_p, dst)
                    logger.debug(f"Copy manager preserved: {item}")
                except Exception as e:
                    logger.warning(f"Copy manager failed to preserve {item}: {e}")

        self.preserved = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Restore preserved files and clean up temporary directory."""
        if not self.preserved or not self.temp_dir:
            return

        if (
            not self.target_dir.exists()
            and exc_type is not None
            and self.temp_dir.exists()
            and any(self.temp_dir.iterdir())
        ):
            try:
                self.target_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.error(f"Copy manager failed to recreate {self.target_dir} for rollback restore: {e}")

        if self.target_dir.exists():
            for item_p in self.temp_dir.iterdir():
                item = item_p.name
                dst = self.target_dir / item

                try:
                    if dst.exists():
                        if dst.is_dir():
                            shutil.rmtree(dst)
                        else:
                            dst.unlink()

                    if item_p.is_dir():
                        shutil.copytree(item_p, dst)
                    else:
                        shutil.copy2(item_p, dst)
                    logger.debug(f"Copy manager restored: {item}")
                except Exception as e:
                    logger.error(f"Copy manager failed to restore {item}: {e}")

        if self.temp_dir and self.temp_dir.exists():
            try:
                shutil.rmtree(self.temp_dir)
            except Exception as e:
                logger.warning(f"Failed to cleanup temp dir {self.temp_dir}: {e}")

    @staticmethod
    def _copy_entry(src: Path, dst: Path) -> None:
        """Copy a file or directory entry to dst, replacing an existing entry at dst."""
        if dst.exists():
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)

    def copy(self) -> str | None:
        """
        Execute the full copy-refresh lifecycle safely via staging and swap.
        Stages source in a temp directory on target's parent before swapping, so failed
        copies never destroy an existing destination directory.
        """
        if not self.source_dir.is_dir():
            logger.error(f"  Failed to copy to {self.target_dir}: source directory does not exist: {self.source_dir}")
            return None

        staging_root: Path | None = None
        backup_root: Path | None = None
        backup_target: Path | None = None
        moved_backup = False

        try:
            parent_dir = self.target_dir.parent
            make_dir_if_none(parent_dir)

            staging_root = Path(tempfile.mkdtemp(prefix=f".{self.target_dir.name}.staging_", dir=parent_dir))
            staged_target = staging_root / self.target_dir.name
            shutil.copytree(self.source_dir, staged_target)

            if self.target_dir.exists():
                for item_p in self.target_dir.iterdir():
                    if item_p.name in self.preserved_items:
                        self._copy_entry(item_p, staged_target / item_p.name)

                backup_root = Path(tempfile.mkdtemp(prefix=f".{self.target_dir.name}.backup_", dir=parent_dir))
                backup_target = backup_root / self.target_dir.name
                shutil.move(str(self.target_dir), str(backup_target))
                moved_backup = True

            shutil.move(str(staged_target), str(self.target_dir))

            if backup_root and backup_root.exists():
                shutil.rmtree(backup_root)
                backup_root = None

            logger.info(f"  Successfully copied to: {self.target_dir}")
            return str(self.target_dir)

        except Exception as e:
            if moved_backup and backup_target and backup_target.exists() and not self.target_dir.exists():
                try:
                    shutil.move(str(backup_target), str(self.target_dir))
                except Exception as rollback_err:
                    logger.error(f"  Failed to restore backup for {self.target_dir}: {rollback_err}")
            if backup_root and backup_root.exists() and not any(backup_root.iterdir()):
                try:
                    shutil.rmtree(backup_root)
                except Exception as cleanup_err:
                    logger.warning(f"Failed to cleanup empty backup dir {backup_root}: {cleanup_err}")
            logger.error(f"  Failed to copy to {self.target_dir}: {e}")
            return None
        finally:
            if staging_root and staging_root.exists():
                try:
                    shutil.rmtree(staging_root)
                except Exception as cleanup_err:
                    logger.warning(f"Failed to cleanup staging dir {staging_root}: {cleanup_err}")
