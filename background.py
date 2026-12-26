"""Private Windows supervisor for the PC worker and its loopback SSH tunnel."""

import os
import subprocess
import sys
import time
from pathlib import Path


def main():
    import msvcrt

    root = Path(__file__).resolve().parent
    local = root / ".local"
    with (local / "supervisor.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
        while not (local / "worker.stop").exists():
            log = local / "worker.log"
            if log.exists() and log.stat().st_size > 1_000_000:
                log.replace(local / "worker.previous.log")
            with log.open("ab") as output:
                proc = subprocess.Popen(
                    [
                        str(Path(sys.executable).with_name("python.exe")),
                        "-B",
                        "launch.py",
                        "--no-browser",
                    ],
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=output,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    env={**os.environ, "PYTHONUTF8": "1"},
                )
                proc.wait()
            time.sleep(15)


if __name__ == "__main__":
    main()
