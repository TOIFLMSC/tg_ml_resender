"""Start the private panel and the PC worker without a PowerShell dependency."""

import argparse
import json
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def config(name):
    return json.loads((ROOT / ".local" / name).read_text(encoding="utf-8-sig"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    control = ROOT / ".local"
    if sys.platform == "win32":
        import msvcrt

        lock = (control / "worker.lock").open("a+b")
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            if not args.no_browser:
                (control / "open.request").touch()
                return
            raise
    ssh = config("ssh.json")
    owner = config("config.json")
    port = int(owner["port"])
    base = f"http://127.0.0.1:{port}"
    if config("worker.json")["url"] != base:
        raise ValueError("Worker and server ports must match")
    with socket.socket() as port_check:
        port_check.bind(("127.0.0.1", port))
    cmd = [
        "ssh",
        "-NT",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=25",
        "-i",
        ssh["identity"],
        "-L",
        f"127.0.0.1:{port}:127.0.0.1:{port}",
        ssh["host"],
    ]
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL) as tunnel:
        try:
            for _ in range(60):
                if tunnel.poll() is not None:
                    raise ConnectionError("SSH tunnel failed")
                time.sleep(0.25)
                try:
                    with urllib.request.urlopen(base + "/healthz", timeout=5) as response:
                        if json.load(response)["status"] == "ok" and tunnel.poll() is None:
                            break
                except OSError:
                    continue
            else:
                raise TimeoutError("Panel did not answer")
            print("Agent Hub", base, flush=True)
            if not args.no_browser:
                webbrowser.open(base + "/#login=" + owner["ui_key"])
            worker = [sys.executable, "-m", "app.worker"]
            if args.once:
                worker.append("--once")
            with subprocess.Popen(worker, cwd=ROOT) as proc:
                try:
                    while proc.poll() is None:
                        if args.no_browser and (control / "worker.stop").exists():
                            return
                        request = control / "open.request"
                        if request.exists():
                            request.unlink()
                            webbrowser.open(base + "/#login=" + owner["ui_key"])
                        if tunnel.poll() is not None:
                            raise ConnectionError("SSH tunnel closed")
                        time.sleep(0.5)
                    if proc.returncode:
                        raise RuntimeError("Worker stopped")
                finally:
                    if proc.poll() is None:
                        proc.terminate()
        finally:
            if tunnel.poll() is None:
                tunnel.terminate()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
