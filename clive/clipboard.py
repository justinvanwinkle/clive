import json
import mimetypes
import os
import platform
import select
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from contextlib import suppress
from email.message import Message
from pathlib import Path
from urllib.parse import unquote
from urllib.parse import urlsplit

from clive.constants import CLIPBOARD_FILE_FORMATS
from clive.constants import CLIPBOARD_IMAGE_FILENAMES


class Clipboard:
    """Read or replace the system clipboard without terminal input/output."""

    def __init__(
        self,
        timeout_seconds,
        *,
        max_bytes,
        runner=None,
        system=None,
        environment=None,
        which=None,
    ):
        if timeout_seconds <= 0:
            message = "clipboard timeout must be positive"
            raise ValueError(message)
        self._timeout_seconds = timeout_seconds
        if max_bytes <= 0:
            message = "clipboard byte limit must be positive"
            raise ValueError(message)
        self._max_bytes = max_bytes
        self._runner = runner
        self._environment = dict(
            os.environ if environment is None else environment
        )
        self._which = shutil.which if which is None else which
        self._system = platform.system() if system is None else system
        self._lock = threading.Lock()

    def read(self):
        """Return (bytes, MIME type); absence or failure raises RuntimeError."""
        with self._operation():
            backend = self._backend()
            if backend == "wayland":
                offered = self._run(["wl-paste", "--list-types"])
                mime = self._select_format(offered)
                data = self._run(["wl-paste", "--no-newline", "--type", mime])
            elif backend == "x11":
                command = ["xclip", "-selection", "clipboard", "-o", "-t"]
                offered = self._run([*command, "TARGETS"])
                mime = self._select_format(offered)
                data = self._run([*command, mime])
                if mime == "UTF8_STRING":
                    mime = "text/plain;charset=utf-8"
            elif backend == "macos":
                return self._read_native(self._macos_read_command())
            else:
                return self._read_native(self._wsl_read_command())
            return data, mime

    def copy(self, data, mime="text/plain"):
        """Replace clipboard bytes in the given format; return backend name."""
        if not isinstance(data, bytes):
            message = "clipboard copy requires bytes"
            raise TypeError(message)
        if len(data) > self._max_bytes:
            message = f"clipboard exceeds {self._max_bytes} bytes"
            raise ValueError(message)
        if (
            not isinstance(mime, str)
            or not mime
            or any(
                character.isspace() or ord(character) < 32 for character in mime
            )
        ):
            message = "clipboard MIME type must be a nonempty token"
            raise ValueError(message)
        with self._operation():
            backend = self._backend()
            if backend == "wayland":
                command = ["wl-copy", "--type", mime]
            elif backend == "x11":
                command = ["xclip", "-selection", "clipboard", "-i", "-t", mime]
            else:
                if mime.split(";", 1)[0] != "text/plain":
                    message = f"{backend} clipboard supports plain text only"
                    raise RuntimeError(message)
                # Never silently replace malformed bytes or transcode binary.
                data.decode("utf-8")
                if b"\x00" in data:
                    message = "native text clipboard cannot preserve NUL bytes"
                    raise ValueError(message)
                if backend == "macos":
                    # Set an explicit text representation: pbcopy can interpret
                    # RTF-looking input as rich text instead of literal text.
                    command = [
                        "osascript",
                        "-l",
                        "JavaScript",
                        "-e",
                        (
                            "ObjC.import('AppKit'); ObjC.import('Foundation'); "
                            "var data = $.NSFileHandle."
                            "fileHandleWithStandardInput"
                            ".readDataToEndOfFile; "
                            "var text = $.NSString.alloc.initWithDataEncoding("
                            "data, $.NSUTF8StringEncoding); "
                            "var board = $.NSPasteboard.generalPasteboard; "
                            "board.clearContents; "
                            "if (!board.setStringForType(text, "
                            "$.NSPasteboardTypeString)) "
                            "throw Error('copy failed');"
                        ),
                    ]
                else:
                    script = (
                        "[Console]::InputEncoding = "
                        "[System.Text.UTF8Encoding]::new($false); "
                        "Set-Clipboard -Value ([Console]::In.ReadToEnd())"
                    )
                    command = self._powershell(script)
            # Clipboard utilities may fork an owner that outlives their parent.
            # Its stdout is not a result pipe to wait for or retain in Clive.
            self._run(command, data, discard_output=True)
            return backend

    def _backend(self):
        if self._system == "Darwin":
            self._require("osascript")
            return "macos"
        if self._system != "Linux":
            message = f"clipboard unsupported on {self._system}"
            raise RuntimeError(message)
        if self._environment.get("WSL_DISTRO_NAME") or self._environment.get(
            "WSL_INTEROP"
        ):
            self._require("powershell.exe")
            return "wsl"
        if self._environment.get("WAYLAND_DISPLAY"):
            self._require("wl-paste", "wl-copy")
            return "wayland"
        if self._environment.get("DISPLAY"):
            self._require("xclip")
            return "x11"
        message = "no accessible system clipboard (Wayland/X11/WSL unavailable)"
        raise RuntimeError(message)

    def _require(self, *commands):
        for command in commands:
            if self._which(command) is None:
                message = f"clipboard requires installed command: {command}"
                raise RuntimeError(message)

    @contextmanager
    def _operation(self):
        if not self._lock.acquire(timeout=self._timeout_seconds):
            message = "clipboard operation is busy"
            raise TimeoutError(message)
        try:
            yield
        finally:
            self._lock.release()

    def _run(self, command, data=None, *, framed=False, discard_output=False):
        environment = self._environment
        if self._system == "Darwin":
            environment = dict(environment, LC_ALL="en_US.UTF-8")
        try:
            maximum = self._max_bytes + int(framed)
            if self._runner is None:
                result = self._run_bounded(
                    command, data, environment, maximum, discard_output
                )
            else:
                result = self._runner(
                    command,
                    input=b"" if data is None else data,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=self._timeout_seconds,
                    env=environment,
                    check=False,
                )
        except subprocess.TimeoutExpired as error:
            message = f"clipboard command timed out: {command[0]}"
            raise TimeoutError(message) from error
        except OSError as error:
            message = f"clipboard command could not start: {command[0]}"
            raise RuntimeError(message) from error
        if result.returncode:
            # Backend diagnostics may contain clipboard content: don't echo it.
            message = (
                f"clipboard command failed: {command[0]} "
                f"(exit {result.returncode})"
            )
            raise RuntimeError(message)
        if len(result.stdout) > maximum:
            message = f"clipboard exceeds {self._max_bytes} bytes"
            raise ValueError(message)
        return result.stdout

    def _run_bounded(self, command, data, environment, maximum, discard_output):
        deadline = time.monotonic() + self._timeout_seconds
        with tempfile.TemporaryFile() as source:
            if data is not None:
                source.write(data)
                source.seek(0)
            stdout = subprocess.DEVNULL if discard_output else subprocess.PIPE
            process = subprocess.Popen(
                command,
                stdin=source,
                stdout=stdout,
                stderr=subprocess.DEVNULL,
                env=environment,
                start_new_session=True,
            )
            succeeded = False
            try:
                output = bytearray()
                if process.stdout is not None:
                    descriptor = process.stdout.fileno()
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(
                                command, self._timeout_seconds
                            )
                        readable, _, _ = select.select(
                            [descriptor], [], [], remaining
                        )
                        if not readable:
                            continue
                        chunk = os.read(
                            descriptor, min(65536, maximum + 1 - len(output))
                        )
                        if not chunk:
                            break
                        output.extend(chunk)
                        if len(output) > maximum:
                            message = (
                                f"clipboard exceeds {self._max_bytes} bytes"
                            )
                            raise ValueError(message)
                process.wait(timeout=max(0, deadline - time.monotonic()))
                succeeded = process.returncode == 0
                return subprocess.CompletedProcess(
                    command, process.returncode, bytes(output), b""
                )
            finally:
                # Reads own no persistent service. Successful copies do: leave
                # the utility's normal clipboard owner alive until replacement.
                if not succeeded or not discard_output:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                if process.stdout is not None:
                    process.stdout.close()
                process.wait(timeout=self._timeout_seconds)

    def _read_native(self, command):
        # One tagged byte plus the original representation avoids base64 and
        # does not confuse an empty text clipboard with an unavailable one.
        packet = self._run(command, framed=True)
        if packet[:1] == b"T":
            return packet[1:], "text/plain;charset=utf-8"
        if packet[:1] == b"P":
            return packet[1:], "image/png"
        if packet[:1] == b"F":
            paths = json.loads(packet[1:])
            if not isinstance(paths, list) or not paths:
                message = "invalid native clipboard file selection"
                raise ValueError(message)
            urls = []
            for value in paths:
                if not isinstance(value, str):
                    message = "clipboard file paths must be strings"
                    raise ValueError(message)
                path = Path(value)
                if self._system == "Linux":
                    path = Path(
                        self._run(["wslpath", "-u", value]).decode().strip()
                    )
                urls.append(path.as_uri())
            return "\n".join(urls).encode(), "text/uri-list"
        message = "clipboard has no supported representation"
        raise RuntimeError(message)

    def _macos_read_command(self):
        return [
            "osascript",
            "-l",
            "JavaScript",
            "-e",
            (
                "ObjC.import('AppKit'); ObjC.import('Foundation'); "
                "var board = $.NSPasteboard.generalPasteboard; "
                "var files = board.propertyListForType("
                "$('NSFilenamesPboardType')); "
                "var text = board.stringForType($.NSPasteboardTypeString); "
                "var data, tag; "
                "if (!files.isNil() && files.count > 0) { tag = 'F'; "
                "data = $(JSON.stringify(ObjC.deepUnwrap(files)))"
                ".dataUsingEncoding($.NSUTF8StringEncoding); } "
                "else if (!text.isNil()) { tag = 'T'; "
                "data = text.dataUsingEncoding($.NSUTF8StringEncoding); } "
                "else { tag = 'P'; "
                "data = board.dataForType($.NSPasteboardTypePNG); "
                "if (data.isNil()) { "
                "var tiff = board.dataForType($.NSPasteboardTypeTIFF); "
                "if (tiff.isNil()) "
                "throw Error('clipboard has no text or image'); "
                "var image = $.NSBitmapImageRep.imageRepWithData(tiff); "
                "data = image.representationUsingTypeProperties("
                "$.NSBitmapImageFileTypePNG, $({})); } } "
                "var out = $.NSFileHandle.fileHandleWithStandardOutput; "
                "out.writeData($(tag).dataUsingEncoding("
                "$.NSUTF8StringEncoding)); "
                "out.writeData(data);"
            ),
        ]

    def _wsl_read_command(self):
        return self._powershell(
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$out = [Console]::OpenStandardOutput(); "
            "$format = [System.Windows.Forms.TextDataFormat]::UnicodeText; "
            "if ([System.Windows.Forms.Clipboard]::ContainsFileDropList()) { "
            "$files = @([System.Windows.Forms.Clipboard]::GetFileDropList()); "
            "$json = ConvertTo-Json -InputObject $files -Compress; "
            "$data = [System.Text.Encoding]::UTF8.GetBytes($json); "
            "$out.WriteByte(70); $out.Write($data, 0, $data.Length); "
            "} elseif ([System.Windows.Forms.Clipboard]::"
            "ContainsText($format)) { "
            "$text = [System.Windows.Forms.Clipboard]::GetText($format); "
            "$data = [System.Text.Encoding]::UTF8.GetBytes($text); "
            "$out.WriteByte(84); $out.Write($data, 0, $data.Length); "
            "} elseif ([System.Windows.Forms.Clipboard]::ContainsImage()) { "
            "$image = [System.Windows.Forms.Clipboard]::GetImage(); "
            "$stream = [System.IO.MemoryStream]::new(); "
            "try { $image.Save($stream, "
            "[System.Drawing.Imaging.ImageFormat]::Png); "
            "$out.WriteByte(80); $stream.Position = 0; "
            "$stream.CopyTo($out); } "
            "finally { $stream.Dispose(); $image.Dispose(); } "
            "} else { throw 'clipboard has no text or image' }; $out.Flush();"
        )

    def _select_format(self, offered):
        formats = offered.decode("utf-8", errors="strict").splitlines()
        for preferred in (
            *CLIPBOARD_FILE_FORMATS,
            "text/plain;charset=utf-8",
            "text/plain",
            "UTF8_STRING",
            "image/png",
        ):
            if preferred in formats:
                return preferred
        for mime in formats:
            if "/" in mime and not any(c.isspace() for c in mime):
                return mime
        message = "clipboard has no supported representation"
        raise RuntimeError(message)

    def _powershell(self, script):
        return [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-STA",
            "-Command",
            "$ErrorActionPreference = 'Stop'; " + script,
        ]


def clipboard_contents(data, mime, *, max_bytes):
    """Decode a selected native representation into files to materialize."""
    if mime in CLIPBOARD_FILE_FORMATS:
        return _selected_files(data, mime, max_bytes)
    header = Message()
    header["content-type"] = mime
    media_type = header.get_content_type()
    if media_type.startswith("text/"):
        text = data.decode(header.get_content_charset() or "utf-8")
        data = text.encode("utf-8")
        kind = "text"
        extension = mimetypes.MimeTypes().guess_extension(media_type) or ".txt"
        filename = f"text{extension}"
        mime = media_type
    elif media_type in CLIPBOARD_IMAGE_FILENAMES:
        kind = "binary"
        filename = CLIPBOARD_IMAGE_FILENAMES[media_type]
    else:
        message = f"unsupported clipboard representation: {mime}"
        raise ValueError(message)
    if len(data) > max_bytes:
        message = f"clipboard content exceeds {max_bytes} bytes"
        raise ValueError(message)
    return [{"data": data, "kind": kind, "mime": mime, "filename": filename}]


def _selected_files(data, mime, max_bytes):
    lines = data.decode("utf-8").splitlines()
    if mime == "x-special/gnome-copied-files" and (
        not lines or lines.pop(0) not in {"copy", "cut"}
    ):
        message = "invalid clipboard file selection"
        raise ValueError(message)
    contents = []
    file_types = mimetypes.MimeTypes()
    remaining = max_bytes
    for line in lines:
        if not line or line.startswith("#"):
            continue
        uri = urlsplit(line)
        if uri.scheme != "file" or uri.netloc not in {"", "localhost"}:
            message = "clipboard file selection must contain local file URLs"
            raise ValueError(message)
        path = Path(unquote(uri.path))
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            message = "clipboard selections must be regular files"
            raise ValueError(message)
        with os.fdopen(descriptor, "rb") as source:
            payload = source.read(remaining + 1)
        remaining -= len(payload)
        if remaining < 0:
            message = f"clipboard files exceed {max_bytes} bytes"
            raise ValueError(message)
        media_type = file_types.guess_type(path.name)[0]
        kind = "binary"
        if media_type is not None and media_type.startswith("text/"):
            try:
                payload.decode("utf-8")
            except UnicodeDecodeError:
                pass
            else:
                kind = "text"
        contents.append({
            "data": payload,
            "kind": kind,
            "mime": media_type or "application/octet-stream",
            "filename": path.name,
        })
    if not contents:
        message = "clipboard file selection is empty"
        raise ValueError(message)
    return contents
