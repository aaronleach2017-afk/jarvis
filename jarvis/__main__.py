"""Start Jarvis:  python -m jarvis"""
import os
import sys
import threading
import webbrowser


def main() -> None:
    from .config import settings

    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
            or os.path.exists(os.path.expanduser("~/.config/anthropic"))):
        print("[jarvis] warning: no Claude credentials found. "
              "Run `ant auth login` or set ANTHROPIC_API_KEY, then restart.")

    import uvicorn

    url = f"http://{settings.host}:{settings.port}"
    if "--no-browser" not in sys.argv:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run("jarvis.server:app", host=settings.host, port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
