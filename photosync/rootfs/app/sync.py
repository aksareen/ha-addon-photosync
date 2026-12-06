import json
import os
import signal
import socket
import subprocess
import threading
import time
import urllib.request  # used by rclone RC API calls

RCLONE_CONFIG = "/data/rclone.conf"


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _rc_call(port, endpoint):
    url = f"http://127.0.0.1:{port}/{endpoint}"
    req = urllib.request.Request(
        url, data=b"{}", method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def _wait_for_rc(port, proc, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if _rc_call(port, "core/version"):
            return True
        time.sleep(0.3)
    return False


def _read_lines(stream, callback):
    try:
        for line in stream:
            stripped = line.rstrip("\n")
            if stripped and callback:
                callback(stripped)
    except Exception:
        pass


def _drive_mounted(mount_path, expected_dev=None):
    """True only if mount_path is a real mount point (a separate filesystem
    from /media), and — when expected_dev is given — still the same device.

    When a USB drive is unplugged, /media/<label> can remain as a plain
    directory on Home Assistant's internal disk. Writing there would silently
    fill the internal SSD, so every write path must pass this check first.
    """
    try:
        if not os.path.ismount(mount_path):
            return False
        if expected_dev is not None and os.stat(mount_path).st_dev != expected_dev:
            return False
        return True
    except OSError:
        return False


def _verify_sync(remote_path, dest, exclude_patterns, cwd=None):
    cmd = [
        "rclone", "check", f"koofr:{remote_path}/", dest + "/",
        "--one-way", "--size-only",
        "--config", RCLONE_CONFIG,
    ]
    for pat in exclude_patterns:
        cmd.extend(["--exclude", pat])
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=600,
                            cwd=cwd)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown"
        raise RuntimeError(f"Post-sync verification failed: {detail}")


def _result_from(stats, status, error=None):
    return {
        "status": status,
        "error": error,
        "files_transferred": stats.get("files_transferred", 0),
        "bytes_transferred": stats.get("bytes_transferred", 0),
        "errors": stats.get("errors_count", 0),
    }


def run_sync(drive_label, mount_path, folder_name, remote_path, exclude_patterns,
             mirror=False,
             cancel_event=None,
             on_start=None, on_progress=None, on_stats=None):
    """Sync a single Koofr remote_path → <drive>/<folder_name>.

    mirror=False → ``rclone copy`` (add-only, never deletes).
    mirror=True  → ``rclone sync``: deletions/moves on Koofr propagate to the
    drive. Koofr is the source of truth and the drive a downstream mirror, so a
    wrongly-removed file is recovered by re-syncing from Koofr.

    Returns a result dict: ``{"status": "complete"|"failed"|"cancelled",
    "error", "files_transferred", "bytes_transferred", "errors"}``.
    """
    dest = os.path.join(mount_path, folder_name)

    # Never write unless the USB drive is actually mounted. Otherwise
    # /media/<label> is just a folder on the internal disk.
    if not _drive_mounted(mount_path):
        msg = (f"Drive not mounted at {mount_path} — refusing to sync so "
               f"nothing is written to internal storage")
        print(f"[photosync] {msg}")
        if on_progress:
            on_progress(f"[photosync] {msg}")
        return _result_from({}, "failed", msg)
    drive_dev = os.stat(mount_path).st_dev

    os.makedirs(dest, exist_ok=True)

    # rclone runs with its working directory ON the drive and a relative
    # destination. If the drive is pulled mid-sync, the relative path still
    # resolves against the (now dead) drive and writes fail, instead of an
    # absolute /media/<label>/... path silently landing on the internal disk.
    rel_dest = "./" + folder_name

    def _cancelled():
        return cancel_event and cancel_event.is_set()

    proc = None
    last_stats = {}
    start_time = time.time()
    drive_lost = False
    try:
        rc_port = _find_free_port()
        src = f"koofr:{remote_path}/"
        rc_args = [
            "--config", RCLONE_CONFIG,
            "--rc", f"--rc-addr=127.0.0.1:{rc_port}", "--rc-no-auth",
            "--stats", "0", "--check-first", "-v",
        ]

        if mirror:
            # Koofr WebDAV exposes no modtime/hash → compare by size only.
            # Koofr is the source of truth; the drive is a plain downstream
            # mirror, so deletions/moves on Koofr propagate (files removed, no
            # stale duplicates). Recover by re-syncing from Koofr if needed.
            cmd = ["rclone", "sync", src, rel_dest + "/", *rc_args, "--size-only"]
        else:
            cmd = ["rclone", "copy", src, rel_dest + "/", *rc_args]

        for pat in exclude_patterns:
            cmd.extend(["--exclude", pat])

        print(f"[photosync] sync {drive_label}/{folder_name} "
              f"({'mirror' if mirror else 'copy'}): {' '.join(cmd)}")

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, cwd=mount_path,
        )
        if on_start:
            on_start(proc.pid)

        reader = threading.Thread(
            target=_read_lines, args=(proc.stdout, on_progress), daemon=True,
        )
        reader.start()

        rc_ok = _wait_for_rc(rc_port, proc)
        # Watch the drive for the whole run (even if the RC API never came up)
        # and stop rclone the moment the drive disappears.
        while proc.poll() is None:
            if _cancelled():
                proc.terminate()
                break
            if not _drive_mounted(mount_path, drive_dev):
                drive_lost = True
                proc.terminate()
                break
            if rc_ok:
                raw = _rc_call(rc_port, "core/stats")
                if raw:
                    xferring = raw.get("transferring") or []
                    current = xferring[0].get("name", "") if xferring else ""
                    if xferring or raw.get("transfers", 0) > 0:
                        phase = "downloading"
                    else:
                        phase = "scanning"
                    last_stats = {
                        "phase": phase,
                        "bytes_transferred": raw.get("bytes", 0),
                        "total_bytes": raw.get("totalBytes", 0),
                        "files_transferred": raw.get("transfers", 0),
                        "total_files": raw.get("totalTransfers", 0),
                        "speed": raw.get("speed", 0),
                        "eta_seconds": raw.get("eta"),
                        "elapsed_seconds": time.time() - start_time,
                        "errors_count": raw.get("errors", 0),
                        "current_file": current,
                        "checking": raw.get("checks", 0),
                        "total_checks": raw.get("totalChecks", 0),
                    }
                    if on_stats:
                        on_stats(last_stats)
            time.sleep(1)

        proc.wait()
        reader.join(timeout=5)

        if drive_lost:
            msg = (f"Drive {drive_label} disconnected during sync — stopped "
                   f"rclone so nothing is written to internal storage")
            print(f"[photosync] {msg}")
            if on_progress:
                on_progress(f"[photosync] {msg}")
            return _result_from(last_stats, "failed", msg)

        if _cancelled():
            if on_progress:
                on_progress("[photosync] Sync cancelled")
            return _result_from(last_stats, "cancelled")

        if proc.returncode != 0:
            return _result_from(
                last_stats, "failed",
                f"rclone exited with code {proc.returncode}",
            )

        # Post-sync verification
        if _cancelled():
            return _result_from(last_stats, "cancelled")
        if on_progress:
            on_progress("[photosync] Verifying sync...")
        if on_stats:
            on_stats({
                **last_stats,
                "phase": "verifying",
                "speed": 0,
                "eta_seconds": None,
                "current_file": "",
                "elapsed_seconds": time.time() - start_time,
            })

        try:
            _verify_sync(remote_path, rel_dest, exclude_patterns, cwd=mount_path)
        except Exception as e:
            return _result_from(last_stats, "failed", str(e))
        if on_progress:
            on_progress("[photosync] All files verified")

        subprocess.run(["sync"], timeout=60)
        return _result_from(last_stats, "complete")

    except Exception as e:
        print(f"[photosync] exception: {e}")
        return _result_from(last_stats, "failed", str(e))
    finally:
        if proc and proc.poll() is None:
            proc.terminate()


def pause_sync(pid):
    try:
        os.kill(pid, signal.SIGSTOP)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def resume_sync(pid):
    try:
        os.kill(pid, signal.SIGCONT)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def cancel_sync(pid):
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def send_notification(message, title="PhotoSync", notify_service=None):
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    _call_ha_service(
        "persistent_notification/create",
        {"message": message, "title": title},
        token,
    )
    if notify_service:
        _call_ha_service(
            "notify/send_message",
            {"message": message, "title": title, "entity_id": notify_service},
            token,
        )


def _call_ha_service(service_path, payload, token):
    url = f"http://supervisor/core/api/services/{service_path}"
    try:
        result = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "-X", "POST",
             "-H", f"Authorization: Bearer {token}",
             "-H", "Content-Type: application/json",
             "-d", json.dumps(payload),
             url],
            capture_output=True, text=True, timeout=15,
        )
        code = result.stdout.strip()
        if code == "200":
            print(f"[photosync] notified: {service_path} ({code})")
        else:
            print(f"[photosync] notify failed: {service_path} (HTTP {code})")
    except Exception as e:
        print(f"[photosync] notify failed: {service_path} ({e})")
