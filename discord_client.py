import glob
import logging
import os
import subprocess
import sys
import time


def _find_windows_discord_executable():
    """Find the installed Discord desktop executable on Windows."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise FileNotFoundError("Environment variable LOCALAPPDATA is not set.")

    candidates = glob.glob(
        os.path.join(local_app_data, "Discord", "app-*", "Discord.exe")
    )
    if not candidates:
        raise FileNotFoundError(
            "Discord.exe was not found under %LOCALAPPDATA%\\Discord."
        )

    return max(candidates, key=os.path.getmtime)


def run_discord():
    """
    Run the Discord desktop client.
    This function blocks while Discord is running, so it can be used as a
    multiprocessing target managed by the supervisor.
    """
    if sys.platform == "win32":
        cmd = [_find_windows_discord_executable()]
    else:
        cmd = [
            "xvfb-run",
            "--auto-servernum",
            "--server-args=-screen 0 1280x1024x24",
            "discord",
            "--no-sandbox",
        ]

    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        process.wait()  # Block until the Discord process exits or crashes.
    except Exception as e:
        logging.error("Failed to launch Discord: %s", e)
        raise  # Keep a nonzero exit code so the supervisor can retry.


def find_discord_ipc_socket():
    """Find a Discord IPC socket or named pipe, or return None."""
    if sys.platform == "win32":
        with os.scandir(r"\\?\pipe") as pipe_entries:
            return next(
                (
                    entry.path
                    for entry in pipe_entries
                    if entry.name.startswith("discord-ipc-")
                ),
                None,
            )

    candidates = glob.glob("/tmp/discord-ipc-*")
    if hasattr(os, "getuid"):
        candidates += glob.glob(f"/run/user/{os.getuid()}/discord-ipc-*")
    return candidates[0] if candidates else None


def wait_for_discord_ipc(timeout=60, interval=1):
    """
    Poll until a Discord IPC endpoint appears or the timeout is reached.
    Return True if an endpoint is found, or False if the timeout is reached.
    """
    start = time.time()
    while time.time() - start < timeout:
        socket_path = find_discord_ipc_socket()
        if socket_path:
            logging.info("Discord IPC endpoint found: %s", socket_path)
            return True
        time.sleep(interval)

    logging.error("Timed out waiting %d seconds for a Discord IPC endpoint.", timeout)
    return False
