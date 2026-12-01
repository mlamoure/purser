"""Reading a secret from the file a ``PURSER_*_FILE`` variable names (#760,
decision 156). ``purser.config.Settings`` calls ``read_secret_file`` for each
of the four secrets that may come from a file.

Nothing here may put a secret's value, or any part of it, into an exception
message, a chained exception or a log line: messages name the variable and
the path only.
"""

import os
import stat

# A secret file holds one value (a key, a URL); anything bigger is the wrong file.
MAX_SECRET_FILE_BYTES = 64 * 1024


class SecretFileError(Exception):
    """A ``PURSER_*_FILE`` secret cannot be used, or both forms are set.

    Deliberately not a ``ValueError``: pydantic wraps a ValueError raised in a
    validator into a ``ValidationError`` that carries the validator's input,
    which for a model validator is every setting, secrets included. This
    exception carries only its message, and the message names the variable
    and the path, never the file's content."""


def _plausible_path(path: str) -> bool:
    """Whether a ``_FILE`` value that cannot be opened may be quoted in the
    error: only an absolute path whose parent directory exists, other than
    the root (#870). Anything else may be the secret itself, put in the
    variable by mistake, and base64 secrets contain ``/`` as often as not;
    a relative path is rare in a container and loses little by not being
    shown. ``isdir`` reads only the parent, never the value's own file."""
    if not path.startswith("/") or "://" in path:
        return False
    # Normalized first, so "/./value" or "/x/../value" is seen to sit in "/".
    parent = os.path.dirname(os.path.normpath(path))
    return parent.strip("/") != "" and os.path.isdir(parent)


def _open_failure(variable: str, path: str, exc: OSError) -> str:
    """The one-line error for a secret file that cannot be opened."""
    uid = os.getuid() if hasattr(os, "getuid") else None
    as_uid = f" as uid {uid}" if uid is not None else ""
    if isinstance(exc, FileNotFoundError):
        reason = "it does not exist"
    elif isinstance(exc, PermissionError):
        reason = f"permission denied{as_uid}"
    else:
        reason = str(exc.strerror or type(exc).__name__)
    if not _plausible_path(path):
        return (
            f"{variable}: cannot open the file it names ({reason}); the value is not "
            "shown because it is not an absolute path in an existing directory, so it "
            "may be the secret itself: set the variable to the secret file's absolute path"
        )
    if isinstance(exc, FileNotFoundError):
        return f"{variable}: {path!r} does not exist"
    if isinstance(exc, PermissionError) and uid is not None:
        return (
            f"{variable}: permission denied reading {path!r}{as_uid}; make it readable "
            f"by uid {uid} (for example chown {uid} and chmod 400)"
        )
    return f"{variable}: cannot open {path!r} ({reason})"


def read_secret_file(variable: str, path: str) -> str:
    """The stripped content of the secret file ``path`` names, read once.

    Every failure raises ``SecretFileError`` with one line naming ``variable``
    and the path. The file is opened before it is checked (no race between a
    check and the read), non-blocking so a FIFO cannot hang startup, and
    following symlinks, as Kubernetes Secret volumes need. Python opens it
    non-inheritable, so no child process gets the descriptor."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise SecretFileError(_open_failure(variable, path, exc)) from None
    except ValueError:  # an embedded NUL; never echoed
        raise SecretFileError(f"{variable}: the value is not a valid path") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # a directory, FIFO, device, socket
            raise SecretFileError(f"{variable}: {path!r} is not a regular file")
        with open(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_SECRET_FILE_BYTES + 1)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise SecretFileError(f"{variable}: cannot read {path!r} ({reason})") from None
    finally:
        os.close(fd)
    if len(data) > MAX_SECRET_FILE_BYTES:
        raise SecretFileError(
            f"{variable}: {path!r} is larger than 64 KiB; it should hold only the value"
        )
    try:
        # utf-8-sig: a byte-order mark an editor added is not part of the value.
        value = data.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        # from None: the decode error's text quotes a byte of the content.
        raise SecretFileError(f"{variable}: {path!r} is not UTF-8 text") from None
    if not value:
        raise SecretFileError(f"{variable}: {path!r} is empty")
    return value
