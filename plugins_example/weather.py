"""Example Jarvis plugin. Copy this file into ~/.jarvis/plugins/ and restart Jarvis.

Any function decorated with @tool becomes something Jarvis can use. Type hints become the
input schema; the docstring explains the tool to Claude, so write it for Claude to read.
"""

import json
import urllib.parse
import urllib.request

from jarvis.tools import tool


@tool()
def get_weather(city: str) -> str:
    """Get the current weather and today's forecast for a city (uses the free wttr.in service).

    Args:
        city: City name, e.g. "Lisbon" or "San Francisco".
    """
    url = f"https://wttr.in/{urllib.parse.quote(city)}?format=j1"
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.load(r)
    now = data["current_condition"][0]
    today = data["weather"][0]
    return (f"{city}: {now['weatherDesc'][0]['value']}, {now['temp_C']}°C "
            f"(feels {now['FeelsLikeC']}°C), humidity {now['humidity']}%. "
            f"Today: {today['mintempC']}–{today['maxtempC']}°C.")


# A tool that needs your approval before it runs:
@tool(needs_approval=True)
def empty_trash() -> str:
    """Empty the user's trash folder (macOS/Linux). Destructive."""
    import shutil
    from pathlib import Path

    for p in (Path.home() / ".Trash", Path.home() / ".local/share/Trash/files"):
        if p.exists():
            for child in p.iterdir():
                shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink(missing_ok=True)
    return "Trash emptied."
