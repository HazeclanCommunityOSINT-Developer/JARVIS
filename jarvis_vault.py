"""Private local-only voice transcript and WAV storage."""
from datetime import datetime
import json
import os
import secrets
import stat
import threading
import wave


DEFAULT_VAULT_DIR = os.path.expanduser("~/.local/share/jarvis/vault")
MAX_AUDIO_SECONDS = 120
MAX_VAULT_BYTES = 1024 * 1024 * 1024
MAX_TRANSCRIPT_CHARS = 4000


class ConversationVault:
    def __init__(self, path=DEFAULT_VAULT_DIR):
        self.path = os.path.abspath(os.path.expanduser(path))
        self._lock = threading.Lock()

    @property
    def index_path(self):
        return os.path.join(self.path, "transcripts.jsonl")

    def _ensure_directory(self):
        os.makedirs(self.path, mode=0o700, exist_ok=True)
        info = os.lstat(self.path)
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise RuntimeError("The voice vault path must be a real directory, not a symlink.")
        os.chmod(self.path, 0o700)

    def _vault_size(self):
        total = 0
        with os.scandir(self.path) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
        return total

    def _write_wav(self, pcm16, sample_rate, prefix):
        if (isinstance(sample_rate, bool) or not isinstance(sample_rate, int)
                or not 8000 <= sample_rate <= 48000):
            raise ValueError("WAV sample rate must be between 8000 and 48000 Hz.")
        if not isinstance(pcm16, bytes) or len(pcm16) < 2 or len(pcm16) % 2:
            raise ValueError("WAV data must contain signed 16-bit PCM samples.")
        if len(pcm16) > sample_rate * 2 * MAX_AUDIO_SECONDS:
            raise ValueError("WAV recording exceeds the 2-minute vault limit.")
        self._ensure_directory()
        if self._vault_size() + len(pcm16) + 128 > MAX_VAULT_BYTES:
            raise RuntimeError("The private voice vault has reached its 1 GB storage limit.")
        filename = f"{prefix}-{datetime.now().astimezone():%Y%m%d-%H%M%S}-{secrets.token_hex(6)}.wav"
        path = os.path.join(self.path, filename)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as file_obj:
                with wave.open(file_obj, "wb") as wav_file:
                    wav_file.setnchannels(1)
                    wav_file.setsampwidth(2)
                    wav_file.setframerate(sample_rate)
                    wav_file.writeframes(pcm16)
        except Exception:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        os.chmod(path, 0o600)
        return filename

    def record(self, speaker, source, text, pcm16=None, sample_rate=16000):
        speaker = str(speaker or "unknown")[:24]
        source = str(source or "unknown")[:40]
        text = str(text or "").strip()[:MAX_TRANSCRIPT_CHARS]
        if not text:
            return None
        with self._lock:
            self._ensure_directory()
            audio_file = (self._write_wav(pcm16, sample_rate, speaker.casefold())
                          if pcm16 is not None else None)
            record = {
                "time": datetime.now().astimezone().isoformat(timespec="seconds"),
                "speaker": speaker,
                "source": source,
                "text": text,
                "audio_file": audio_file,
            }
            line = json.dumps(record, ensure_ascii=False) + "\n"
            if self._vault_size() + len(line.encode("utf-8")) > MAX_VAULT_BYTES:
                if audio_file:
                    os.unlink(os.path.join(self.path, audio_file))
                raise RuntimeError("The private voice vault has reached its 1 GB storage limit.")
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(self.index_path, flags, 0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as index_file:
                index_file.write(line)
                index_file.flush()
                os.fsync(index_file.fileno())
            return {
                "time": record["time"],
                "speaker": speaker,
                "source": source,
                "text": text,
                "has_audio": bool(audio_file),
            }

    def recent(self, limit=50):
        limit = max(1, min(int(limit), 100))
        with self._lock:
            self._ensure_directory()
            try:
                flags = os.O_RDONLY
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(self.index_path, flags)
            except FileNotFoundError:
                return []
            with os.fdopen(fd, "rb") as index_file:
                index_file.seek(0, os.SEEK_END)
                position = index_file.tell()
                tail = b""
                while position and tail.count(b"\n") <= limit:
                    size = min(8192, position)
                    position -= size
                    index_file.seek(position)
                    tail = index_file.read(size) + tail
                lines = tail.splitlines()[-limit:]
        records = []
        for line in lines:
            try:
                item = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(item, dict):
                continue
            records.append({
                "time": str(item.get("time", ""))[:40],
                "speaker": str(item.get("speaker", ""))[:24],
                "source": str(item.get("source", ""))[:40],
                "text": str(item.get("text", ""))[:MAX_TRANSCRIPT_CHARS],
                "has_audio": bool(item.get("audio_file")),
            })
        return records

    def stats(self):
        with self._lock:
            self._ensure_directory()
            wav_count = 0
            with os.scandir(self.path) as entries:
                for entry in entries:
                    if (entry.is_file(follow_symlinks=False)
                            and entry.name.endswith(".wav")):
                        wav_count += 1
            return {
                "wav_count": wav_count,
                "size_bytes": self._vault_size(),
                "max_bytes": MAX_VAULT_BYTES,
                "directory_mode": oct(stat.S_IMODE(os.stat(self.path).st_mode)),
            }
