import pathlib
import sys
import urllib.request

LIBS: dict[str, str] = {
    "htmx.js": "https://unpkg.com/htmx.org@2.0.9/dist/htmx.min.js",
    "alpine.js": "https://cdn.jsdelivr.net/npm/alpinejs@3.15.12/dist/cdn.min.js",
}

DEST_DIR = pathlib.Path("web/static/libs")
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
DOWNLOAD_TIMEOUT_SECONDS = 30


def download_lib(name: str, url: str, timeout: int = DOWNLOAD_TIMEOUT_SECONDS) -> bool:
    """Download a single library file with an explicit network timeout, skipping cached files."""
    target = DEST_DIR / name
    if target.exists():
        print(f"  {name} already cached locally. Skipping download.")
        return True

    print(f"  Downloading {name} from {url}...")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            target.write_bytes(response.read())
        print(f"  [OK] Saved to {target}")
        return True
    except Exception as e:
        print(f"  [ERROR] Failed downloading {name}: {e}")
        return False


def main() -> int:
    """Download all web libraries, returning a non-zero code on any failure."""
    print("[+] Downloading client libraries locally...")
    failures = [name for name, url in LIBS.items() if not download_lib(name, url)]
    if failures:
        print(f"[ERROR] Failed to download {len(failures)} library file(s).")
        return 1
    print("[OK] Web client libraries ready.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
