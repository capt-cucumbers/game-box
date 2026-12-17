"""Compile pre-built Tailwind CSS + DaisyUI bundle into web/static/libs/tailwind.css."""

import argparse
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

TAILWIND_VERSION = "4.3.5"
DAISYUI_VERSION = "5.7.0"
SOURCE_DIRECTIVE_RE = re.compile(r'^(@source\s+["\'])([^"\']+)(["\']\s*;\s*)$')

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"
INPUT_CSS = WEB_DIR / "tailwind.css"
OUTPUT_CSS = WEB_DIR / "static" / "libs" / "tailwind.css"


def _find_tool(name: str) -> str:
    """Locate a Node CLI binary across Windows (.cmd) and POSIX environments."""
    for candidate in (f"{name}.cmd", name):
        found = shutil.which(candidate)
        if found:
            return found
    raise RuntimeError(f"Required Node.js CLI tool '{name}' was not found on PATH.")


def _rewrite_input_css(source_css: Path, base_dir: Path) -> str:
    """Rewrite relative @source directives in source_css to resolved forward-slash paths."""
    lines: list[str] = []
    for raw_line in source_css.read_text(encoding="utf-8").splitlines():
        match = SOURCE_DIRECTIVE_RE.match(raw_line.strip())
        if match:
            prefix, target, suffix = match.groups()
            resolved = (base_dir / target).resolve().as_posix()
            lines.append(f"{prefix}{resolved}{suffix}")
        else:
            lines.append(raw_line)
    return "\n".join(lines) + "\n"


def _ensure_node_packages(work_dir: Path, npm_bin: str) -> None:
    """Install tailwindcss, @tailwindcss/cli, and daisyui inside work_dir if missing."""
    required = (
        work_dir / "node_modules" / "tailwindcss",
        work_dir / "node_modules" / "@tailwindcss" / "cli",
        work_dir / "node_modules" / "daisyui",
    )
    if all(pkg.exists() for pkg in required):
        return

    pkg_json = work_dir / "package.json"
    if not pkg_json.exists():
        pkg_json.write_text('{"name": "gamebox-css-build", "private": true}\n', encoding="utf-8", newline="\n")

    subprocess.run(
        [
            npm_bin,
            "install",
            "--no-audit",
            "--no-fund",
            f"tailwindcss@{TAILWIND_VERSION}",
            f"@tailwindcss/cli@{TAILWIND_VERSION}",
            f"daisyui@{DAISYUI_VERSION}",
        ],
        cwd=work_dir,
        check=True,
    )


def build_css(
    input_css: Path = INPUT_CSS,
    output_css: Path = OUTPUT_CSS,
    work_dir: Path | None = None,
) -> Path:
    """Compile Tailwind CSS + DaisyUI from input_css into minified output_css."""
    if not input_css.is_file():
        raise FileNotFoundError(f"Tailwind entry stylesheet not found: {input_css}")

    npm_bin = _find_tool("npm")
    npx_bin = _find_tool("npx")
    rewritten_css = _rewrite_input_css(input_css, input_css.parent)
    output_css.parent.mkdir(parents=True, exist_ok=True)

    def _compile_in(build_dir: Path) -> None:
        _ensure_node_packages(build_dir, npm_bin)
        staged_input = build_dir / "input.css"
        staged_output = build_dir / "output.css"
        staged_input.write_text(rewritten_css, encoding="utf-8", newline="\n")
        subprocess.run(
            [
                npx_bin,
                "--no-install",
                "@tailwindcss/cli",
                "-i",
                str(staged_input),
                "-o",
                str(staged_output),
                "--minify",
            ],
            cwd=build_dir,
            check=True,
        )
        compiled = staged_output.read_text(encoding="utf-8").replace("\r\n", "\n")
        output_css.write_text(compiled, encoding="utf-8", newline="\n")

    if work_dir is not None:
        work_dir.mkdir(parents=True, exist_ok=True)
        _compile_in(work_dir)
    else:
        with tempfile.TemporaryDirectory(prefix="gamebox-tailwind-") as tmp_dir:
            _compile_in(Path(tmp_dir))

    return output_css


def main() -> None:
    """CLI entrypoint for rebuilding web/static/libs/tailwind.css."""
    parser = argparse.ArgumentParser(description="Compile pre-built Tailwind CSS + DaisyUI bundle.")
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Optional build directory to reuse node_modules instead of a fresh temporary directory.",
    )
    args = parser.parse_args()
    out = build_css(work_dir=args.work_dir)
    print(f"Built {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
