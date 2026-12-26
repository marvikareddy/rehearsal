"""Runs the Java replay engine as a child process."""
import json
import os
import queue
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from .config import settings
from .sandbox import Clone


class ReplayError(RuntimeError):
    pass


class Replay:
    def __init__(self, clone: Clone, workload: Path, out: Path, speed: float, on_window: Callable[[dict], None]):
        s = settings()
        self.on_window = on_window
        self.messages: queue.Queue[dict | None] = queue.Queue()
        self.errors: list[str] = []
        # A minimal environment: the engine has no need for application secrets.
        env = {k: v for k, v in os.environ.items() if not k.startswith("REHEARSAL_")}
        self.process = subprocess.Popen(
            [s.java, "-Xmx384m", "-jar", str(s.engine_jar), "--url", clone.jdbc, "--user", clone.role,
             "--workload", str(workload), "--out", str(out), "--speed", str(speed),
             "--max-seconds", str(s.max_rehearsal_seconds + 60)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
            encoding="utf-8", env=env | {"REPLAY_PASSWORD": clone.password})
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_errors, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            message = json.loads(line)
            if message["type"] == "window":
                self.on_window(message)
            else:
                self.messages.put(message)
        self.messages.put(None)

    def _read_errors(self) -> None:
        for line in self.process.stderr:
            self.errors = (self.errors + [line.rstrip()])[-20:]

    def _expect(self, kind: str, timeout: float) -> dict:
        try:
            message = self.messages.get(timeout=timeout)
        except queue.Empty:
            raise ReplayError(f"replay engine did not send '{kind}' within {timeout:.0f} s") from None
        if not message or message["type"] != kind:
            raise ReplayError("replay engine stopped: " + " | ".join(self.errors[-3:]))
        return message

    def _send(self, text: str) -> None:
        try:
            self.process.stdin.write(text + "\n")
            self.process.stdin.flush()
        except OSError as e:
            raise ReplayError("replay engine stopped: " + " | ".join(self.errors[-3:])) from e

    def wait_ready(self) -> dict:
        return self._expect("ready", 45)

    def go(self) -> float:
        self._send("GO")
        return self._expect("started", 10)["epoch_ms"]

    def check(self) -> None:
        if self.process.poll() is not None:
            raise ReplayError("replay engine stopped early: " + " | ".join(self.errors[-3:]))

    def stop(self) -> None:
        self._send("STOP")
        self._expect("done", 20)
        self.process.wait(10)

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(10)
