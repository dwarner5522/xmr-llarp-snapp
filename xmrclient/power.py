"""Is this computer running on battery? (Linux power_supply class.)"""

from pathlib import Path

SYS = Path("/sys/class/power_supply")


def _read(p):
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def on_battery(root=SYS):
    """True when there's a battery and no mains/USB supply is online."""
    try:
        supplies = list(Path(root).iterdir())
    except OSError:
        return False
    batteries = [s for s in supplies if _read(s / "type") == "Battery"]
    if not batteries:
        return False
    external = [s for s in supplies if _read(s / "type") in ("Mains", "USB", "USB_C", "USB_PD")]
    if any(_read(s / "online") == "1" for s in external):
        return False
    if external:
        return True
    # no external supply listed: go by the battery's own status
    return any(_read(b / "status") == "Discharging" for b in batteries)
