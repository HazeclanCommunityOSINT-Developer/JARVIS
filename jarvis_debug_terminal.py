"""Short-lived browser terminal isolated in a local container."""
import fcntl
import hmac
import os
import pty
import re
import secrets
import select
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time


MAX_INPUT_BYTES = 4096
MAX_OUTPUT_CHARS = 200_000
SESSION_IDLE_SECONDS = 15 * 60
CONTAINER_IMAGE = "jarvis-debug:latest"
CONTAINER_WORKDIR = "/workspace"
_ANSI_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))"
)


def _clean_terminal_text(text):
    return _ANSI_ESCAPE.sub("", text)


class BrowserTerminal:
    """Run an interactive shell with only the JARVIS workspace mounted."""

    def __init__(self, startup_directory=None, idle_seconds=SESSION_IDLE_SECONDS):
        workspace = startup_directory or os.path.join(
            os.path.expanduser("~"), "jarvis"
        )
        workspace = os.path.abspath(workspace)
        if os.path.islink(workspace):
            raise ValueError("The JARVIS workspace path cannot be a symbolic link.")
        self._workspace = os.path.realpath(workspace)
        self._idle_seconds = max(60, int(idle_seconds))
        self._session = None
        self._lock = threading.RLock()

    @staticmethod
    def _runtime():
        for name in ("podman", "docker"):
            executable = shutil.which(name)
            if executable:
                return name, executable
        raise RuntimeError(
            "The isolated terminal needs Podman or Docker installed and available "
            "to the JARVIS user."
        )

    def _has_nested_mount(self):
        prefix = self._workspace.rstrip(os.path.sep) + os.path.sep
        with open("/proc/self/mountinfo", encoding="utf-8") as mountinfo:
            for line in mountinfo:
                fields = line.split()
                if len(fields) < 5:
                    continue
                mountpoint = re.sub(
                    r"\\([0-7]{3})",
                    lambda match: chr(int(match.group(1), 8)),
                    fields[4],
                )
                if mountpoint.startswith(prefix):
                    return True
        return False

    def _container_args(self, runtime, executable, name):
        args = [
            executable, "run", "--rm", "--interactive", "--tty",
            "--pull=never", "--name", name,
            "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=128", "--memory=1g", "--cpus=2",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
            "--mount",
            f"type=bind,source={self._workspace},target={CONTAINER_WORKDIR},rw",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--workdir", CONTAINER_WORKDIR,
            "--env", "HOME=/tmp",
            "--env", "TERM=xterm-256color",
        ]
        if runtime == "podman":
            args.append("--userns=keep-id")
        args.extend([CONTAINER_IMAGE, "/bin/bash", "--noprofile", "--norc", "-i"])
        return args

    def _read_available(self, session):
        chunks = []
        while True:
            try:
                chunk = os.read(session["fd"], 8192)
            except BlockingIOError:
                break
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        if not chunks:
            return
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        text = _clean_terminal_text(raw)
        if text:
            session["output"] += text
            session["total"] += len(text)
            if len(session["output"]) > MAX_OUTPUT_CHARS:
                session["output"] = session["output"][-MAX_OUTPUT_CHARS:]

    @staticmethod
    def _running(session):
        if session["exit_code"] is not None:
            return False
        try:
            pid, status = os.waitpid(session["pid"], os.WNOHANG)
        except ChildProcessError:
            session["exit_code"] = 0
            return False
        if pid:
            session["exit_code"] = os.waitstatus_to_exitcode(status)
            return False
        return True

    @staticmethod
    def _remove_container(session):
        try:
            result = subprocess.run(
                [session["runtime_path"], "rm", "--force", session["container"]],
                capture_output=True, text=True, timeout=8, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Timed out while stopping the terminal container.") from exc
        except OSError as exc:
            raise RuntimeError(f"Could not stop the terminal container: {exc}") from exc
        if result.returncode and not re.search(
                r"(?:no such container|no such object|no container|not found)",
                result.stderr, re.IGNORECASE):
            message = result.stderr.strip() or "container runtime returned an error"
            raise RuntimeError(f"Could not stop the terminal container: {message}")

    def _terminate(self, session):
        try:
            if self._running(session):
                try:
                    os.killpg(session["pid"], signal.SIGHUP)
                except OSError:
                    try:
                        os.kill(session["pid"], signal.SIGHUP)
                    except OSError:
                        pass
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline and self._running(session):
                    time.sleep(0.02)
                if self._running(session):
                    try:
                        os.killpg(session["pid"], signal.SIGKILL)
                    except OSError:
                        try:
                            os.kill(session["pid"], signal.SIGKILL)
                        except OSError:
                            pass
                    try:
                        _, status = os.waitpid(session["pid"], 0)
                        session["exit_code"] = os.waitstatus_to_exitcode(status)
                    except ChildProcessError:
                        session["exit_code"] = 0
            self._read_available(session)
            self._remove_container(session)
        finally:
            try:
                os.close(session["fd"])
            except OSError:
                pass

    def start(self):
        with self._lock:
            previous = self._session
            if previous:
                self._read_available(previous)
                if self._running(previous):
                    raise RuntimeError("A browser terminal session is already active.")
                self._terminate(previous)
                previous["closed"].set()
                self._session = None

            if not os.path.isdir(self._workspace):
                raise RuntimeError(f"JARVIS workspace does not exist: {self._workspace}")
            if "," in self._workspace:
                raise RuntimeError("The JARVIS workspace path cannot contain commas.")
            if self._has_nested_mount():
                raise RuntimeError(
                    "The JARVIS workspace contains a mounted filesystem; "
                    "remove nested mounts before starting the isolated terminal."
                )
            if os.getuid() == 0:
                raise RuntimeError("The isolated terminal cannot start from a root JARVIS process.")
            runtime, runtime_path = self._runtime()
            try:
                image = subprocess.run(
                    [runtime_path, "image", "inspect", CONTAINER_IMAGE],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10, check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("Timed out checking the isolated terminal image.") from exc
            except OSError as exc:
                raise RuntimeError(f"Could not check the local container image: {exc}") from exc
            if image.returncode:
                raise RuntimeError(
                    f"Container image {CONTAINER_IMAGE} is not available locally. "
                    "Build it using the Debug terminal instructions in README.md."
                )

            container = f"jarvis-debug-{secrets.token_hex(8)}"
            args = self._container_args(runtime, runtime_path, container)
            env = {
                key: value for key, value in os.environ.items()
                if key in {"HOME", "PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR"}
            }
            pid, fd = pty.fork()
            if pid == 0:
                try:
                    os.execvpe(runtime_path, args, env)
                except BaseException:
                    os._exit(127)
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            now = time.monotonic()
            self._session = {
                "pid": pid,
                "fd": fd,
                "token": secrets.token_urlsafe(32),
                "container": container,
                "runtime_path": runtime_path,
                "created": now,
                "last_activity": now,
                "output": "",
                "total": 0,
                "exit_code": None,
                "closed": threading.Event(),
            }
            session = self._session
            threading.Thread(
                target=self._expire_when_idle,
                args=(session,),
                name="jarvis-browser-terminal-expiry",
                daemon=True,
            ).start()
            return {
                "token": session["token"],
                "directory": self._workspace,
                "pid": pid,
                "message": "Isolated terminal started in ~/jarvis.",
            }

    def _expire_when_idle(self, session):
        while not session["closed"].wait(5):
            with self._lock:
                if self._session is not session:
                    return
                if time.monotonic() - session["last_activity"] <= self._idle_seconds:
                    continue
                try:
                    self._terminate(session)
                except RuntimeError as exc:
                    print(f"[debug-terminal] {exc}")
                    continue
                self._session = None
                session["closed"].set()
                return

    def _authorized_session(self, token):
        session = self._session
        if (not session or not isinstance(token, str)
                or not hmac.compare_digest(session["token"], token)):
            raise PermissionError("The browser terminal session is missing or expired.")
        if time.monotonic() - session["last_activity"] > self._idle_seconds:
            self._terminate(session)
            self._session = None
            session["closed"].set()
            raise PermissionError("The browser terminal expired after inactivity.")
        session["last_activity"] = time.monotonic()
        return session

    def read(self, token, cursor=0):
        with self._lock:
            session = self._authorized_session(token)
            self._read_available(session)
            running = self._running(session)
            total = session["total"]
            start = total - len(session["output"])
            if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
                raise ValueError("Invalid terminal output cursor.")
            offset = min(max(cursor, start), total)
            return {
                "output": session["output"][offset - start:],
                "cursor": total,
                "running": running,
                "exit_code": session["exit_code"],
            }

    def write(self, token, text, interrupt=False):
        with self._lock:
            session = self._authorized_session(token)
            if interrupt:
                data = b"\x03"
            else:
                if not isinstance(text, str) or "\x00" in text:
                    raise ValueError("Terminal input must be text without NUL characters.")
                encoded = text.encode("utf-8")
                if len(encoded) > MAX_INPUT_BYTES:
                    raise ValueError("Terminal input exceeds 4096 bytes.")
                data = encoded + b"\n"
            if not self._running(session):
                raise RuntimeError("The browser terminal process has exited.")
            _, writable, _ = select.select([], [session["fd"]], [], 1)
            if not writable:
                raise RuntimeError("The terminal is not accepting input.")
            os.write(session["fd"], data)
            return {"message": "Input sent."}

    def close(self, token):
        with self._lock:
            session = self._authorized_session(token)
            self._terminate(session)
            self._session = None
            session["closed"].set()
            return {"message": "Isolated terminal stopped."}

    def close_active(self):
        with self._lock:
            session = self._session
            if not session:
                return
            self._terminate(session)
            self._session = None
            session["closed"].set()

    def resize(self, token, columns, rows):
        with self._lock:
            session = self._authorized_session(token)
            if (isinstance(columns, bool) or not isinstance(columns, int)
                    or not 20 <= columns <= 300):
                raise ValueError("Terminal width must be between 20 and 300 columns.")
            if isinstance(rows, bool) or not isinstance(rows, int) or not 5 <= rows <= 120:
                raise ValueError("Terminal height must be between 5 and 120 rows.")
            fcntl.ioctl(
                session["fd"], termios.TIOCSWINSZ,
                struct.pack("HHHH", rows, columns, 0, 0),
            )
            try:
                os.killpg(session["pid"], signal.SIGWINCH)
            except OSError:
                pass
            return {"message": "Terminal size updated."}
