import os
import subprocess

import psutil


_GPU_COUNTER = r"""
$samples = (Get-Counter '\GPU Engine(*)\Utilization Percentage' -MaxSamples 2 -SampleInterval 1 -ErrorAction Stop)[-1].CounterSamples
$samples | ForEach-Object {
    if ($_.InstanceName -match '^pid_(\d+)_.*engtype_(3d|compute)') {
        '{0} {1}' -f $Matches[1], ([math]::Round($_.CookedValue))
    }
}
"""


def steam_games():
    if os.name != "nt":
        return {}
    games = {}
    for proc in psutil.process_iter(("pid", "exe", "create_time"), ad_value=None):
        executable = (proc.info["exe"] or "").lower().replace("/", "\\")
        if "\\steamapps\\common\\" in executable:
            games[proc.info["pid"]] = proc.info["create_time"]
    return games


def busy_gpu_games(games):
    if not games:
        return {}
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _GPU_COUNTER],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    busy = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2 or not all(part.isdecimal() for part in parts):
            continue
        pid, utilization = map(int, parts)
        if pid in games and utilization >= 5:
            busy[pid] = games[pid]
    return busy
