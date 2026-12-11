from collections import deque
import codecs
from dataclasses import dataclass, field
import io
import os
import selectors
import signal
import subprocess
import threading
import time

from .config import UserError


LOG_LINE_LIMIT = 8192
PIPE_DRAIN_GRACE = 0.3
PROCESS_CHECK_INTERVAL = 0.05


def terminate(process):
    # Always target the session, including children left after the leader exits.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        # Restricted execution environments can disallow group signals.
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
        return
    time.sleep(0.3)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS can return EPERM for an already-dead group before wait() reaps it.
        if process.poll() is None:
            process.kill()


def capture(argv, cwd, timeout=12, env=None):
    try:
        with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                terminate(process)
                # Close our pipe ends instead of waiting for EOF from detached descendants.
                raise UserError(f"コマンドがタイムアウトしました: {argv[0]}") from exc
        if process.returncode:
            message = (stderr or stdout).decode(errors="replace")[-6000:]
            raise UserError(message.strip() or f"exit {process.returncode}")
        return stdout.decode(errors="replace")
    except OSError as exc:
        raise UserError(str(exc)) from exc


@dataclass
class Job:
    label: str
    argv: list[str]
    cwd: object
    env: dict
    timeout: float | None = None
    lines: deque = field(default_factory=lambda: deque(maxlen=1500))
    code: int | None = None
    process: object = None
    done: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)
    revision: int = field(default=0, init=False)

    def append(self, text):
        self._append_lines(text.splitlines() or [text])

    def _append_lines(self, lines):
        if not lines:
            return
        with self.lock:
            self.lines.extend(lines)
            self.revision += 1

    def output(self):
        with self.lock:
            return list(self.lines)

    @property
    def status(self):
        if not self.done.is_set():
            return "cancelling" if self.cancelled else "running"
        return "cancelled" if self.cancelled else f"exit {self.code}"

    def run(self):
        try:
            if self.cancelled:
                self.code = -signal.SIGTERM
                return
            process = self.process = subprocess.Popen(self.argv, cwd=self.cwd, env=self.env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True)
            try:
                with process.stdout:
                    self._collect_output(process)
            finally:
                if process.returncode is None:
                    terminate(process)
                self.code = process.wait()
        except OSError as exc:
            self.append(str(exc))
            self.code = 127
        finally:
            self.done.set()

    def _collect_output(self, process):
        decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")("replace"), True)
        pending = ""

        def record(chunk, final=False):
            nonlocal pending
            parts = (pending + decoder.decode(chunk, final)).split("\n")
            pending = parts.pop()
            complete = [line[i:i + LOG_LINE_LIMIT]
                        for line in parts
                        for i in range(0, len(line) or 1, LOG_LINE_LIMIT)]
            # Keep a final fragment until the newline arrives, even at an exact boundary.
            while len(pending) > LOG_LINE_LIMIT:
                complete.append(pending[:LOG_LINE_LIMIT])
                pending = pending[LOG_LINE_LIMIT:]
            if final and pending:
                complete.append(pending)
            self._append_lines(complete)

        timed_out = False
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        drain_until = None
        terminating = False
        pipe_open = True
        fd = process.stdout.fileno()
        with selectors.DefaultSelector() as output:
            output.register(fd, selectors.EVENT_READ)
            while True:
                exited = process.poll() is not None
                if exited and not pipe_open:
                    break
                now = time.monotonic()
                if exited and drain_until is None:
                    drain_until = now + PIPE_DRAIN_GRACE
                drain_expired = drain_until is not None and now >= drain_until
                if terminating:
                    if drain_expired:
                        break
                else:
                    timed_out = not exited and not self.cancelled and deadline is not None and now >= deadline
                    if self.cancelled or timed_out or drain_expired:
                        terminate(process)
                        terminating = True
                        # A descendant that creates its own session can still hold the pipe.
                        drain_until = time.monotonic() + PIPE_DRAIN_GRACE

                if not pipe_open:
                    time.sleep(PROCESS_CHECK_INTERVAL)
                elif output.select(PROCESS_CHECK_INTERVAL):
                    chunk = os.read(fd, 65536)
                    if chunk:
                        record(chunk)
                    else:
                        output.unregister(fd)
                        pipe_open = False
        record(b"", final=True)
        if timed_out:
            self.append("[timeout]")

    def cancel(self):
        with self.lock:
            if self.done.is_set():
                return
            self.cancelled = True


class Jobs:
    def __init__(self):
        self.items = []

    def start(self, label, argv, cwd, env, timeout=None):
        if any(j.label == label and not j.done.is_set() for j in self.items):
            raise UserError("同じ操作が実行中です")
        job = Job(label, argv, cwd, env, timeout)
        self.items.append(job)
        # Keep session history bounded; active jobs are retained.
        finished = [j for j in self.items if j.done.is_set()]
        for old in finished[:-99]:
            self.items.remove(old)
        threading.Thread(target=job.run, daemon=True).start()
        return job

    def close(self):
        for job in self.items:
            if not job.done.is_set():
                job.cancel()
        for job in self.items:
            job.done.wait(5)
