"""Download (resumable, multi-threaded) and optionally install ODA File Converter.

ODA File Converter is the free Open Design Alliance tool that converts between
DWG and DXF.  This CAD app uses it as the DWG read/write engine (ezdxf writes
DXF, ODA converts DXF <-> DWG).

Usage:
    python tools/get_oda.py                 # download to %TEMP%
    python tools/get_oda.py --install       # download and install silently
    python tools/get_oda.py --threads 24
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

PAGE = "https://www.opendesign.com/guestfiles/get?filename=ODAFileConverter_QT6_vc16_amd64dll.msi"
CHUNK = 256 * 1024
TMP = os.path.join(os.environ.get("TEMP") or ".", "ODAFileConverter.msi")


def resolve(url: str = PAGE) -> tuple[str, int]:
    req = urllib.request.Request(url, method="GET", headers={"Range": "bytes=0-0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        final = resp.geturl()
        cr = resp.headers.get("Content-Range")
        if cr and "/" in cr:
            return final, int(cr.rsplit("/", 1)[1])
        length = resp.headers.get("Content-Length")
        return final, int(length) if length else 0


class Downloader:
    def __init__(self, dest: str, threads: int):
        self.dest = dest
        self.state_path = dest + ".state.json"
        self.lock = threading.Lock()
        self.threads = threads
        self.url, self.size = resolve()
        while self.size == 0:
            time.sleep(2)
            self.url, self.size = resolve()
        self.total_chunks = (self.size + CHUNK - 1) // CHUNK
        self.done: set[int] = set()
        self.failed = 0
        self._load_state()
        if not os.path.exists(dest):
            with open(dest, "wb") as fh:
                fh.truncate(self.size)
        elif os.path.getsize(dest) != self.size:
            with open(dest, "r+b") as fh:
                fh.truncate(self.size)

    def _load_state(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("size") == self.size:
                self.done = set(data.get("done", []))
        except Exception:
            self.done = set()

    def _save_state(self) -> None:
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"size": self.size, "done": sorted(self.done)}, fh)
            os.replace(tmp, self.state_path)
        except Exception:
            pass

    def _fetch(self, index: int) -> None:
        start = index * CHUNK
        end = min(start + CHUNK, self.size) - 1
        tries = 0
        while tries < 40:
            try:
                req = urllib.request.Request(self.url, headers={"Range": f"bytes={start}-{end}"})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    data = resp.read()
                if len(data) != end - start + 1:
                    raise IOError("short read")
                with open(self.dest, "r+b") as fh:
                    fh.seek(start)
                    fh.write(data)
                with self.lock:
                    self.done.add(index)
                return
            except Exception:
                tries += 1
                time.sleep(min(1.0 + tries * 0.5, 10.0))
                try:
                    self.url, _ = resolve()
                except Exception:
                    pass
        with self.lock:
            self.failed += 1

    def run(self) -> str:
        pending = [i for i in range(self.total_chunks) if i not in self.done]
        print(f"download {self.size/1e6:.1f} MB, {len(pending)}/{self.total_chunks} chunks to fetch")
        queue = list(pending)
        qlock = threading.Lock()

        def worker() -> None:
            while True:
                with qlock:
                    if not queue:
                        return
                    idx = queue.pop()
                self._fetch(idx)

        workers = [threading.Thread(target=worker, daemon=True) for _ in range(self.threads)]
        for w in workers:
            w.start()
        last = 0.0
        while any(w.is_alive() for w in workers):
            time.sleep(1.0)
            if time.time() - last > 5:
                last = time.time()
                with self.lock:
                    got = len(self.done)
                self._save_state()
                pct = 100.0 * got / self.total_chunks
                print(f"\r{pct:5.1f}%  {got*CHUNK/1e6:6.2f}/{self.size/1e6:.1f} MB", end="", flush=True)
        for w in workers:
            w.join()
        print()
        self._save_state()
        with self.lock:
            got = len(self.done)
        if got < self.total_chunks:
            raise SystemExit(f"incomplete: {got}/{self.total_chunks} chunks (run again to resume)")
        try:
            os.remove(self.state_path)
        except OSError:
            pass
        print("saved:", self.dest)
        return self.dest


def install(msi: str) -> None:
    print("installing silently (may take a minute) ...")
    subprocess.run(["msiexec", "/i", msi, "/qn", "/norestart"], check=False)
    print(r"installed to C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--dest", default=TMP)
    ap.add_argument("--threads", type=int, default=24)
    a = ap.parse_args()
    path = Downloader(a.dest, a.threads).run()
    if a.install:
        install(path)
