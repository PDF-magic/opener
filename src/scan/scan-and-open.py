#!/usr/bin/env python3
"""Scan selected local files while retaining macOS quarantine protections."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
# The source checkout and installed flat helper directory have distinct layouts.
import sys as _bootstrap_sys
from pathlib import Path as _BootstrapPath
_bootstrap_file = _BootstrapPath(__file__).resolve()
if _bootstrap_file.parent.name == 'scan' and _bootstrap_file.parent.parent.name == 'src':
    _bootstrap_sys.path.insert(0, str(_bootstrap_file.parents[2]))
    __import__("src.module-loader")
else:
    __import__("module-loader")
from scanner_concurrency_validation import validate_scanner_concurrency_limit
from scanner_filesystem_sandbox import (
    BLOCK_MESSAGE as SCANNER_SANDBOX_BLOCK_MESSAGE,
    ScannerFilesystemSandboxError, confined_scanner,
)
from scan_results import EFFECTIVE_POLICY_ID, ScanResult
from scanner_argument_validation import (
    InvalidScannerArguments, validate_scanner_arguments,
    validate_scanner_version_arguments, validated_file_size_options,
)
from functools import wraps
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
from file_launcher import (PDF_DEFAULT_BROWSER_UNAVAILABLE_MESSAGE,
                           PDF_TARGET_UNAVAILABLE_MESSAGE,
                           PDF_TARGET_VERIFICATION_MESSAGE,
                           intended_destination, launch_clean_file,
                           scanned_file_identity, pdf_fallback_application,
                           verify_launch_target, verify_local_file_available,
                           require_executable_path)
import os
import signal
import re
from pathlib import Path
from typing import Optional
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time

INSTALL_DIR = Path.home() / 'Library/Application Support/Studio/allow-and-open'
DATABASE = INSTALL_DIR / 'signatures'
STAMP = DATABASE / 'last-successful-update'
MAX_DATABASE_AGE = 48 * 60 * 60
MAX_FILE_SIZE = 512 * 1024 * 1024
PDF_SCAN_TIMEOUT = 30 * 60
CACHE_DB = INSTALL_DIR / 'clean-scan-cache.sqlite3'
SCAN_REQUEST_DB = INSTALL_DIR / 'scan-requests.sqlite3'
CACHE_TTL = 90 * 24 * 60 * 60
MAX_CONCURRENT_SCANS = 2
THUMBNAIL_SCAN_FLAG = '--scan-for-thumbnail'
THUMBNAIL_SCAN_BYTES = 1024 * 1024
THUMBNAIL_SCAN_TIMEOUT = 90
THUMBNAIL_QUEUE_TIMEOUT = 10
THUMBNAIL_RESULT_LIFETIME = 30
# A version probe outside an active scan must share the same cross-process cap.
_ACTIVE_SCAN_SLOT = ContextVar('active_scan_slot', default=False)
REQUESTING_APPLICATION_ENV = 'PDF_MAGIC_REQUESTING_APPLICATION'

PDF_LAUNCH_UNAVAILABLE_MESSAGE = (
    'The scan completed cleanly, but the selected PDF application could not open the file. '
    'Check that it is installed or choose another PDF-capable application in target-app.txt.'
)

UNREADABLE_SCAN_INPUT_MESSAGE = 'The selected file is unreadable; opening was stopped.'
NONEXISTENT_SCAN_INPUT_MESSAGE = 'The selected file or application does not exist; opening was stopped.'
MOUNTED_VOLUME_UNAVAILABLE_MESSAGE = 'The selected filesystem volume is unavailable; opening was stopped.'
SCAN_INPUT_BECAME_UNAVAILABLE_MESSAGE = 'The selected file became unavailable during scanning; opening was stopped.'
FILE_CHANGED_MESSAGE = 'The file changed while checking it; opening was stopped. Try again.'

# Only these fixed, path-free errors may appear in scan diagnostics.
# Unexpected system or scanner exceptions may contain private source paths.
SAFE_SCAN_FAILURES = frozenset((
    PDF_DEFAULT_BROWSER_UNAVAILABLE_MESSAGE,
    PDF_TARGET_UNAVAILABLE_MESSAGE,
    PDF_TARGET_VERIFICATION_MESSAGE,
    PDF_LAUNCH_UNAVAILABLE_MESSAGE,
    UNREADABLE_SCAN_INPUT_MESSAGE,
    NONEXISTENT_SCAN_INPUT_MESSAGE,
    MOUNTED_VOLUME_UNAVAILABLE_MESSAGE,
    SCAN_INPUT_BECAME_UNAVAILABLE_MESSAGE,
    'Application bundle contains a link outside the bundle; opening was stopped.',
    'The file exceeds the 512 MB scan limit; opening was stopped.',
    'A zero-length file cannot be scanned; opening was stopped.',
    'Only regular files and application bundles can be scanned.',
    'Select a file or application, rather than a folder.',
    'The malware scan timed out; opening was stopped.',
    'Malware was detected; opening was stopped.',
    'The scanner flagged a suspicious or unscannable item; opening was stopped.',
    'The malware scan could not finish; opening was stopped.',
    'The malware scan did not confirm a complete scan; opening was stopped.',
    FILE_CHANGED_MESSAGE,
    'The clean scan cache could not be verified; opening was stopped.',
    'ClamAV scanner version could not be verified. Reinstall ClamAV before opening files.',
    'Unsupported ClamAV scanner version. Install ClamAV 1.4 or 1.5 before opening files.',
    'The requested PDF is not available locally; opening was stopped.',
    SCANNER_SANDBOX_BLOCK_MESSAGE,
))



@dataclass(frozen=True)
class CleanScanResult:
    """A completed, verified clean scan, independent of app launch success."""

    status: str
    from_cache: bool
    scanner_version: Optional[str] = None
    signature_database_version: Optional[str] = None
    detection_names: tuple[str, ...] = ()
    # The installed Built-in gate remains effective for every completed scan,
    # independent of caller-supplied protection_level request metadata.
    effective_policy_id: str = field(default=EFFECTIVE_POLICY_ID, init=False)



@dataclass(frozen=True)
class ScanSecurityPolicySnapshot:
    """Request-scoped Built-in limits, not a selectable protection profile.

    Mandatory ClamAV flags, integrity checks, freshness, fail-closed verdicts
    and verified handoff remain unconditional. Only tighter timeouts are valid.
    """
    pdf_timeout_seconds: int = PDF_SCAN_TIMEOUT
    other_timeout_seconds: int = 180

    def __post_init__(self):
        for value, maximum in ((self.pdf_timeout_seconds, PDF_SCAN_TIMEOUT),
                               (self.other_timeout_seconds, 180)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError('Scan limits must be positive integers within Built-in bounds.')


class ActiveScanPolicy:
    """Atomically publish immutable Built-in limits for subsequent requests."""

    def __init__(self):
        self._lock = threading.Lock()
        self._current = ScanSecurityPolicySnapshot()

    def snapshot(self):
        with self._lock:
            return self._current

    def activate(self, policy):
        if type(policy) is not ScanSecurityPolicySnapshot:
            raise TypeError('Only validated Built-in policy snapshots can be activated.')
        with self._lock:
            self._current = policy


ACTIVE_SCAN_POLICY = ActiveScanPolicy()
DEFAULT_SCAN_POLICY = ScanSecurityPolicySnapshot()


def policy_cache_key(digest, is_pdf, policy):
    """Prevent reuse of a clean verdict under different effective limits."""
    if type(policy) is not ScanSecurityPolicySnapshot:
        raise TypeError('A validated scan security policy is required.')
    legacy = cache_key(digest, is_pdf)
    if policy == DEFAULT_SCAN_POLICY:
        return legacy  # Preserve existing cache behavior for unchanged Built-in.
    identity = (f'{policy.pdf_timeout_seconds}:{policy.other_timeout_seconds}').encode('ascii')
    return hashlib.sha256(b'bounded-scan-policy-v1\\0' + identity + b'\\0' + legacy).digest()


class LaunchFailedError(RuntimeError):
    """An app launch failed after verification; the clean scan result survives."""

    def __init__(self, scan_result, *, is_pdf=False):
        self.scan_result = scan_result
        super().__init__(
            PDF_LAUNCH_UNAVAILABLE_MESSAGE if is_pdf else
            'The scan completed cleanly, but the destination application could not open the file.'
        )



@contextmanager
def scan_slot(*, wait_timeout_seconds=None):
    """Wait for one of two cross-process slots shared by Finder and the native app.

    Advisory locks are held on open file descriptors, so an interrupted process
    automatically releases its slot. No file names, paths, or scan results are logged.
    """
    validate_scanner_concurrency_limit(MAX_CONCURRENT_SCANS)
    slot_dir = CACHE_DB.parent / 'scan-slots'
    slot_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if (slot_dir.is_symlink() or not slot_dir.is_dir()
            or slot_dir.stat().st_uid != os.getuid()):
        raise RuntimeError('The scan queue is unavailable; opening was stopped.')
    deadline = (time.monotonic() + wait_timeout_seconds
                if wait_timeout_seconds is not None else None)
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise RuntimeError('The scan queue is unavailable; opening was stopped.')
        for index in range(MAX_CONCURRENT_SCANS):
            lock_path = slot_dir / f'slot-{index}.lock'
            flags = os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(lock_path, flags, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise RuntimeError('The scan queue is unavailable; opening was stopped.')
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                token = _ACTIVE_SCAN_SLOT.set(True)
                try:
                    yield
                finally:
                    _ACTIVE_SCAN_SLOT.reset(token)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                return
            finally:
                os.close(fd)
        time.sleep(0.05)


@dataclass(frozen=True)
class ScanRequest:
    # A filename extension is a declared type, not proof of the file's contents.
    file_type: str
    # Optional origin metadata supplied by a caller; never a fetch or scan target.
    source_url: Optional[str] = None
    # Request metadata only; cancellation execution is a separate concern.
    cancellation_requested: bool = False
    # Capture caller selection as metadata; it never changes scan enforcement.
    protection_level: Optional[str] = None
    browser_download_identifier: Optional[str] = None

    @classmethod
    def from_path(cls, path, source_url=None, protection_level=None,
                  browser_download_identifier=None):
        return cls(file_type=path.suffix.lower().lstrip('.') or 'unknown',
                   source_url=source_url, protection_level=protection_level,
                   browser_download_identifier=browser_download_identifier)


@dataclass(frozen=True)
class BrowserDownloadRequest:
    """Optional browser correlation attached to a single requested path."""
    path: str
    browser_download_identifier: Optional[str] = None


def parse_scan_requests(args):
    """Keep ordinary file arguments compatible with optional browser metadata."""
    if args and args[0] == '--browser-download-id':
        if len(args) != 3:
            raise ValueError('A browser download ID requires one identifier and one file path.')
        identifier = args[1]
        if (not identifier or len(identifier) > 256 or
                any(ord(character) < 32 or ord(character) == 127
                    for character in identifier)):
            raise ValueError('The browser download ID must be a nonempty printable identifier.')
        return [BrowserDownloadRequest(args[2], identifier)]
    return [BrowserDownloadRequest(path) for path in args]


def require_accessible_volume(path):
    """Policy for local and mounted network volumes: require a usable mount.

    A mounted SMB/NFS regular file receives the same mandatory scanner,
    integrity and verified-opening checks as a local file. Never fetch a
    remote URL or assume a cached verdict makes an inaccessible mount safe.
    """
    try:
        os.statvfs(path)
    except (OSError, ValueError):
        raise RuntimeError(MOUNTED_VOLUME_UNAVAILABLE_MESSAGE) from None


def require_readable_file(path):
    """Fail closed when a selected file cannot be read or an app enumerated.

    Check access under the current process identity, not permission bits or
    os.access(). The subsequent full-byte hash and scanner verdict are still
    mandatory, including for each member of an application bundle.
    """
    try:
        if path.is_dir():
            # An .app can have a valid directory entry but deny enumeration.
            # Reject it at admission, before the scan queue or cache is touched.
            with os.scandir(path) as entries:
                next(entries, None)
        elif path.is_file():
            with path.open('rb') as stream:
                stream.read(1)
    except OSError as error:
        raise RuntimeError(UNREADABLE_SCAN_INPUT_MESSAGE) from error


def validate_scan_request(item):
    """Fail closed on invalid selections before hashing, scanning, or opening."""
    try:
        requested = os.fspath(item)
    except TypeError as error:
        raise RuntimeError('Scan request requires a file path.') from error
    if not isinstance(requested, str) or not requested or '\0' in requested:
        raise RuntimeError('Scan request requires a valid, nonempty file path.')
    if requested.lower().endswith('.pdf.icloud'):
        raise RuntimeError('The requested PDF is not available locally; opening was stopped.')
    try:
        path = Path(requested).expanduser().resolve(strict=True)
    except FileNotFoundError as error:
        raise RuntimeError(NONEXISTENT_SCAN_INPUT_MESSAGE) from error
    if not path.is_file() and not (path.is_dir() and path.suffix.lower() == '.app'):
        raise RuntimeError('Select a file or application, rather than a folder.')
    require_accessible_volume(path)
    require_readable_file(path)
    return path


NATIVE_CANCELLATION = 'PDF_MAGIC_NATIVE_CANCEL'


class ScanCancelled(RuntimeError):
    """A cancelled request must never permit an open or process the next file."""


def watch_parent_lifetime():
    """Abort a native-owned scan when its application closes its stdin pipe."""
    if os.environ.get('PDF_MAGIC_PARENT_LIFETIME') != '1':
        return
    def watch():
        try:
            os.read(sys.stdin.fileno(), 1)
        except (OSError, ValueError):
            pass
        # Existing native cancellation handlers stop ClamAV's process group.
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=watch, name='parent-lifetime', daemon=True).start()


def native_cancellation_enabled():
    return os.environ.get(NATIVE_CANCELLATION) == '1'


def _cancel_signal(signum, frame):
    raise ScanCancelled('The scan was cancelled; opening was stopped.')


@contextmanager
def cancellation_signals():
    if not native_cancellation_enabled():
        yield
        return
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError('Native cancellation requires the main thread.')
    tracked = (signal.SIGINT, signal.SIGTERM)
    previous = {sig: signal.getsignal(sig) for sig in tracked}
    try:
        for sig in tracked:
            signal.signal(sig, _cancel_signal)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def terminate_scanner_children(process):
    # An isolated session lets us stop a scanner and its descendants without
    # signalling the PDF opener or other concurrent scan processes.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
    else:
        # A direct scanner may exit while its child processes remain alive.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_scan_command(command, timeout):
    # Keep the mandatory ClamAV command intact; constrain only the child
    # process's filesystem access. The parent retains every integrity gate.
    with confined_scanner(command, scan=True) as (restricted, options):
        if not native_cancellation_enabled():
            return subprocess.run(restricted, capture_output=True, text=True,
                                  timeout=timeout, **options)
        process = subprocess.Popen(
            restricted, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True, **options)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            # Includes cancellation and timeouts: never leave scanner children alive.
            terminate_scanner_children(process)
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def cancellable_scan(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        with cancellation_signals():
            return function(*args, **kwargs)
    return wrapper


def read_signature_database_version():
    """Read the ClamAV database revisions used for this scan, not the engine version.

    Missing or ambiguous metadata must never be represented as a known version.
    Signature checks and actual scanner verdicts remain authoritative.
    """
    versions = []
    for name in ('main', 'daily', 'bytecode'):
        candidates = [DATABASE / (name + suffix) for suffix in ('.cld', '.cvd')
                      if (DATABASE / (name + suffix)).is_file()]
        if len(candidates) > 1 or (name != 'bytecode' and not candidates):
            return None
        if not candidates:
            continue
        try:
            with candidates[0].open('rb') as source:
                header = source.read(512)
        except OSError:
            return None
        parts = header.split(b':', 3)
        if len(parts) < 3 or parts[0] != b'ClamAV-VDB' or not (
                1 <= len(parts[2]) <= 10 and parts[2].isascii() and parts[2].isdigit()):
            return None
        versions.append(f'{name}={int(parts[2])}')
    return ','.join(versions)



# Match the paths supported by the installer and the existing scan gate. Do not
# trust an arbitrary PATH entry or execute any candidate during discovery.
CLAMAV_CANDIDATES = (
    '/opt/homebrew/bin/clamscan',
    '/usr/local/bin/clamscan',
    '/usr/local/clamav/bin/clamscan',
)


def detect_clamav_installation() -> Optional[str]:
    """Read-only detection of an installed, executable ClamAV scanner.

    A directory with execute/search permission is not a scanner. This reports
    binary availability, not signature freshness or a successful malware scan.
    """
    for candidate in CLAMAV_CANDIDATES:
        try:
            # Known locations only. Homebrew installations may use symlinks.
            require_executable_path(candidate, allow_symlink=True)
        except RuntimeError:
            # Inaccessible or unsafe candidates cannot authorize a scan.
            continue
        return str(candidate)
    return None


def scanner_path():
    scanner = detect_clamav_installation()
    if scanner is not None:
        # A discoverable executable is not necessarily a supported engine.
        # Fail before signature, cache, scan or handoff operations can run.
        require_supported_scanner_version(scanner)
        return scanner
    raise RuntimeError('ClamAV is unavailable. Run the Allow and Open installer again.')


def check_database():
    # Neither the signature directory nor the successful-update marker may
    # point outside the installed database. A symlinked marker could forge a
    # recent update, even if the main/daily files themselves are regular.
    if DATABASE.is_symlink() or not DATABASE.is_dir() or STAMP.is_symlink():
        raise RuntimeError('Malware signatures are unavailable. Run update-malware-signatures.sh.')
    try:
        age = time.time() - float(STAMP.read_text().strip())
    except (OSError, ValueError):
        raise RuntimeError('Malware signatures are unavailable. Run update-malware-signatures.sh.')
    # Only a real timestamp in the inclusive 48-hour window is acceptable.
    # In particular, float("nan") passes both < and > checks and must fail closed.
    if not 0 <= age <= MAX_DATABASE_AGE:
        raise RuntimeError('Malware signatures have not been checked in 48 hours. Run update-malware-signatures.sh.')
    # Filename matches alone are insufficient: empty placeholders and
    # directories masquerading as main.cvd / daily.cvd are not databases.
    # Do not follow symlinks outside the installed signature directory.
    def has_signature_file(name):
        for suffix in ('.cld', '.cvd'):
            candidate = DATABASE / (name + suffix)
            try:
                if (not candidate.is_symlink() and candidate.is_file() and
                        candidate.stat().st_size > 0):
                    return True
            except OSError:
                # An inaccessible or missing database cannot authorize opening.
                continue
        return False

    if not has_signature_file('daily') or not has_signature_file('main'):
        raise RuntimeError('The malware signature database is incomplete. Run update-malware-signatures.sh.')


def fingerprint(path):
    # Hash the full byte stream, including embedded PDF metadata. Never rely on
    # filename, size, modification time, or Finder metadata for cache validity.
    digest = hashlib.sha256()
    is_bundle = path.is_dir()
    digest.update(b'bundle-v1\0' if is_bundle else b'file-v1\0')
    paths = sorted(path.rglob('*')) if is_bundle else [path]
    if is_bundle:
        # ClamAV follows both file and directory links. Check the *entire*
        # bundle before reading any content or reusing a cached clean verdict.
        # Nonexistent and cyclic targets are not proven to be inside the bundle.
        root = path.resolve(strict=True)
        for entry in paths:
            if entry.is_symlink():
                try:
                    target = entry.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise RuntimeError(
                        'Application bundle contains a link outside the bundle; opening was stopped.'
                    ) from error
                if not target.is_relative_to(root):
                    raise RuntimeError(
                        'Application bundle contains a link outside the bundle; opening was stopped.'
                    )
    for entry in paths:
        # Include relative bundle paths, but let renamed identical files share a cache entry.
        if is_bundle:
            digest.update(os.fsencode(str(entry.relative_to(path))) + b'\0')
        if entry.is_symlink():
            digest.update(b'link\0' + os.fsencode(os.readlink(entry)) + b'\0')
        elif entry.is_file():
            # Open once, then inspect and hash through the same descriptor.
            # O_NOFOLLOW rejects a symlink substituted after entry.is_file().
            flags = os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0)
            try:
                fd = os.open(entry, flags)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        raise RuntimeError('Only regular files and application bundles can be scanned.')
                    size = info.st_size
                    # ClamAV may skip empty files, including app-bundle members.
                    if size == 0:
                        raise RuntimeError('A zero-length file cannot be scanned; opening was stopped.')
                    if size > MAX_FILE_SIZE and (is_bundle or path.suffix.lower() != '.pdf'):
                        raise RuntimeError('The file exceeds the 512 MB scan limit; opening was stopped.')
                    digest.update(b'bytes\0' + str(size).encode('ascii') + b'\0')
                    with os.fdopen(fd, 'rb', closefd=False) as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                            digest.update(chunk)
                finally:
                    os.close(fd)
            except OSError as error:
                # An unopenable, substituted, or unreadable input cannot be
                # cached or opened; do not expose its path in diagnostics.
                raise RuntimeError(UNREADABLE_SCAN_INPUT_MESSAGE) from error
        elif entry.is_dir():
            digest.update(b'directory\0')
        else:
            raise RuntimeError('Only regular files and application bundles can be scanned.')
    return digest.digest()


def symbolic_link_identity(item):
    """Snapshot each symlink traversed by the original user-selected path.

    Link chains are expanded one hop at a time so changing an intermediate
    alias cannot hide behind a previously resolved canonical scan target.
    The snapshot is ephemeral, never a scan-cache key or diagnostic.
    """
    try:
        pending = Path(os.fspath(item)).expanduser().absolute()
        links = []
        for _ in range(40):
            for component in reversed((pending, *pending.parents)):
                info = component.lstat()
                if not stat.S_ISLNK(info.st_mode):
                    continue
                target = os.readlink(component)
                links.append((str(component), info.st_dev, info.st_ino,
                              info.st_mtime_ns, info.st_ctime_ns, target))
                next_path = Path(target)
                if not next_path.is_absolute():
                    next_path = component.parent / next_path
                pending = next_path / pending.relative_to(component)
                break
            else:
                return pending.resolve(strict=True), tuple(links)
    except FileNotFoundError:
        # Preserve missing-file errors even when OS-managed ancestor links
        # (for example macOS /var -> /private/var) were traversed. A dangling
        # user-selected symlink still represents a changed selection.
        if not Path(os.fspath(item)).expanduser().is_symlink():
            raise RuntimeError(NONEXISTENT_SCAN_INPUT_MESSAGE) from None
        raise RuntimeError('The file changed while checking it; opening was stopped. Try again.') from None
    except (OSError, ValueError, RuntimeError):
        raise RuntimeError('The file changed while checking it; opening was stopped. Try again.') from None
    raise RuntimeError('The file changed while checking it; opening was stopped. Try again.')


def file_identity(path, include_ctime=True):
    """Capture filesystem identity for a file and every app-bundle entry.

    This complements content hashing: replacing a path with identical bytes
    must not silently substitute a different object for the one checked.
    Snapshots are transient and never enter the persistent clean-scan cache.
    """
    entries = [path] + sorted(path.rglob('*')) if path.is_dir() else [path]
    identity = []
    for entry in entries:
        info = entry.lstat()
        name = str(entry.relative_to(path)) if entry != path else ''
        details = (name, info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
                   info.st_size, info.st_mtime_ns)
        if include_ctime:
            details += (info.st_ctime_ns,)
        identity.append(details)
    return tuple(identity)


def verify_file_integrity(path, original_digest, original_identity,
                          allow_ctime_change=False):
    """Revalidate bytes and filesystem identity before any launch."""
    require_accessible_volume(path)
    expected = (tuple(entry[:-1] for entry in original_identity)
                if allow_ctime_change else original_identity)
    def current_identity():
        return file_identity(path, include_ctime=not allow_ctime_change)
    try:
        if (current_identity() != expected or fingerprint(path) != original_digest
                or current_identity() != expected):
            raise RuntimeError(FILE_CHANGED_MESSAGE)
    except OSError as error:
        # The file or app member can disappear or lose access during a scan.
        # Never leak the OS path, accept a verdict, reuse a cache, or open it.
        raise RuntimeError(SCAN_INPUT_BECAME_UNAVAILABLE_MESSAGE) from error
    require_accessible_volume(path)


def cache_key(digest, is_pdf):
    # Keep the existing 90-day cache for non-PDFs, but prevent older limited
    # PDF scans and differently configured non-PDF scans from bypassing a full PDF scan.
    return hashlib.sha256(b'pdf-unlimited-v1\0' + digest).digest() if is_pdf else digest


@contextmanager
def cache_connection():
    # Cache only a digest and verified scan timestamp in a private local database.
    CACHE_DB.parent.mkdir(parents=True, exist_ok=True)
    CACHE_DB.touch(mode=0o600, exist_ok=True)
    CACHE_DB.chmod(0o600)
    connection = sqlite3.connect(str(CACHE_DB), timeout=5)
    try:
        connection.execute('CREATE TABLE IF NOT EXISTS clean_scans '
                           '(digest TEXT PRIMARY KEY, scanned_at REAL NOT NULL, '
                           'scanner_version TEXT, signature_database_version TEXT)')
        if 'scanner_version' not in {
                column[1] for column in connection.execute('PRAGMA table_info(clean_scans)')}:
            connection.execute('ALTER TABLE clean_scans ADD COLUMN scanner_version TEXT')
        if 'signature_database_version' not in {
                row[1] for row in connection.execute('PRAGMA table_info(clean_scans)')}:
            connection.execute('ALTER TABLE clean_scans ADD COLUMN signature_database_version TEXT')
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def active_scan_lock(digest):
    # Lock stripes are keyed by the policy-specific digest and stay bounded.
    # Never unlink a lock file: a waiting process may still hold its inode.
    CACHE_DB.parent.mkdir(parents=True, exist_ok=True)
    lock_path = CACHE_DB.with_name(CACHE_DB.name + '.scan-lock-' + digest.hex()[:4])
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def cached_scan(digest):
    try:
        with cache_connection() as connection:
            row = connection.execute(
                'SELECT scanned_at, scanner_version, signature_database_version FROM clean_scans WHERE digest = ?',
                (digest.hex(),)).fetchone()
        age = time.time() - row[0] if row else -1
        if 0 <= age < CACHE_TTL:
            return CleanScanResult(status="clean", from_cache=True, scanner_version=row[1],
                                   signature_database_version=row[2])
    except (OSError, sqlite3.Error, TypeError, ValueError):
        # Bad or unavailable caches never provide a clean verdict.
        pass
    return None


def cached_clean(digest):
    return cached_scan(digest) is not None


def remember_clean(digest, scanner_version=None, signature_database_version=None):
    try:
        with cache_connection() as connection:
            now = time.time()
            connection.execute('DELETE FROM clean_scans WHERE scanned_at < ?',
                               (now - CACHE_TTL,))
            connection.execute(
                'INSERT OR REPLACE INTO clean_scans '
                '(digest, scanned_at, scanner_version, signature_database_version) '
                'VALUES (?, ?, ?, ?)',
                (digest.hex(), now, scanner_version, signature_database_version))
    except (OSError, sqlite3.Error):
        # Failure to save the cache does not invalidate a successful scan.
        pass


def scan_engine_version(scanner):
    """Return ClamAV's engine version, not its signature database revision."""
    version_command = [scanner, '--version']
    try:
        validate_scanner_version_arguments(version_command, scanner=scanner)
        # Scanner admission invokes this before scan_slot() in main(), and
        # advisory version discovery can run independently. Make both share
        # the two-slot cross-process cap with active scans. Reuse a slot
        # already owned by this request to avoid nested-lock deadlock.
        guard = nullcontext() if _ACTIVE_SCAN_SLOT.get() else scan_slot()
        with guard:
            with confined_scanner(version_command, scan=False) as (restricted, options):
                output = subprocess.check_output(
                    restricted, text=True, timeout=5, stderr=subprocess.DEVNULL,
                    **options)
    except (OSError, subprocess.SubprocessError, UnicodeError,
            InvalidScannerArguments, ScannerFilesystemSandboxError):
        return None
    match = re.match(
        r'^ClamAV ([0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9._-]+)?)(?:/|\s|$)',
        output.strip())
    return match.group(1) if match else None


def require_supported_scanner_version(scanner):
    """Reject unsupported and unverified ClamAV before a real scan can start.

    ClamAV 1.4 LTS and 1.5 are supported feature branches. Unverified,
    end-of-life, future and prerelease engines cannot authorize launching,
    even with a previously cached clean result.
    """
    version = scan_engine_version(scanner)
    if version is None or re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version) is None:
        raise RuntimeError(
            'ClamAV scanner version could not be verified. Reinstall ClamAV before opening files.')
    if re.fullmatch(r'1\.(?:4|5)\.[0-9]+', version) is None:
        raise RuntimeError(
            'Unsupported ClamAV scanner version. Install ClamAV 1.4 or 1.5 before opening files.')
    return version


def detect_installed_clamav_version():
    """Read the currently installed engine version without running a file scan.

    This advisory metadata is independent of cached scan-result provenance.
    An unknown version must never be interpreted as a clean scan or bypass
    the mandatory signature, integrity, and quarantine checks.
    """
    # Read-only advisory detection must not invoke admission checks. In
    # particular, unsupported installed versions may still be reported.
    try:
        scanner = detect_clamav_installation()
    except (OSError, RuntimeError):
        return None
    return scan_engine_version(scanner) if scanner is not None else None


def record_scan_destination(destination):
    """Record the intended launch target separately from clean-scan verdicts."""
    try:
        SCAN_REQUEST_DB.parent.mkdir(parents=True, exist_ok=True)
        # Never follow a user-supplied symlink when preparing the audit database.
        if SCAN_REQUEST_DB.is_symlink() or (
                SCAN_REQUEST_DB.exists() and not SCAN_REQUEST_DB.is_file()):
            raise OSError('The scan request database must be a regular file.')
        SCAN_REQUEST_DB.touch(mode=0o600, exist_ok=True)
        SCAN_REQUEST_DB.chmod(0o600)
        with sqlite3.connect(str(SCAN_REQUEST_DB), timeout=5) as connection:
            connection.execute(
                'CREATE TABLE IF NOT EXISTS scan_requests ('
                'id INTEGER PRIMARY KEY, requested_at REAL NOT NULL, '
                'intended_destination_application TEXT NOT NULL)')
            connection.execute(
                'INSERT INTO scan_requests (requested_at, intended_destination_application) '
                'VALUES (?, ?)', (time.time(), destination))
    except (OSError, sqlite3.Error) as error:
        # A request must not be opened if its intended destination was not recorded.
        raise RuntimeError('Unable to record the scan destination; opening was stopped.') from error


def record_scan_request(application):
    """Record the requesting entry point separately from intended destinations."""
    if not application or len(application) > 128 or any(char in application for char in '\r\n\0'):
        raise ValueError('Invalid requesting application name.')
    SCAN_REQUEST_DB.parent.mkdir(parents=True, exist_ok=True)
    if SCAN_REQUEST_DB.is_symlink() or (SCAN_REQUEST_DB.exists() and not SCAN_REQUEST_DB.is_file()):
        raise RuntimeError('The scan-request database must be a regular file, not a symbolic link.')
    SCAN_REQUEST_DB.touch(mode=0o600, exist_ok=True)
    SCAN_REQUEST_DB.chmod(0o600)
    connection = sqlite3.connect(str(SCAN_REQUEST_DB), timeout=5)
    try:
        with connection:
            connection.execute('CREATE TABLE IF NOT EXISTS scan_request_applications '
                               '(id INTEGER PRIMARY KEY, requested_at REAL NOT NULL, '
                               'requesting_application TEXT NOT NULL)')
            connection.execute('INSERT INTO scan_request_applications '
                               '(requested_at, requesting_application) VALUES (?, ?)',
                               (time.time(), application))
    finally:
        connection.close()



def record_opened_document_origin(document_origin):
    """Best-effort, path-free audit of the document that actually opened.

    The trusted scanner entry point determines "original" versus
    "generated-copy"; a protection label, filename or PDF cannot supply it.
    This is an observation recorded only *after* successful launch, not an
    opening permission or a change to the malware gate. Audit failures never
    make an already-opened document appear to have failed its clean scan.
    """
    if document_origin not in ("original", "generated-copy"):
        return False
    try:
        SCAN_REQUEST_DB.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if SCAN_REQUEST_DB.parent.is_symlink():
            return False
        flags = (os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW |
                 getattr(os, "O_CLOEXEC", 0))
        descriptor = os.open(SCAN_REQUEST_DB, flags, 0o600)
        try:
            details = os.fstat(descriptor)
            if (not stat.S_ISREG(details.st_mode) or
                    details.st_uid != os.getuid() or
                    details.st_nlink != 1 or details.st_mode & 0o077):
                return False
        finally:
            os.close(descriptor)
        with sqlite3.connect(str(SCAN_REQUEST_DB), timeout=5) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS opened_document_origins ("
                "id INTEGER PRIMARY KEY, opened_at REAL NOT NULL, "
                "document_origin TEXT NOT NULL "
                "CHECK (document_origin IN ('original', 'generated-copy')))"
            )
            connection.execute(
                "INSERT INTO opened_document_origins (opened_at, document_origin) "
                "VALUES (?, ?)",
                (time.time(), document_origin),
            )
        return True
    except (OSError, sqlite3.Error, ValueError):
        return False


def remove_quarantine(path):
    """Legacy post-scan hook: retain, never strip, macOS quarantine metadata.

    Keep the existing call site and integration hook for compatibility.
    A clean malware verdict does not cancel macOS Gatekeeper or other
    operating-system protections. This hook deliberately makes no changes.
    """
    return None


@dataclass(frozen=True)
class ScanDetection:
    """ClamAV evidence only; never a decision to open."""
    exit_code: int
    stdout: str
    stderr: str
    detection_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpeningDecision:
    """Scanner policy judgment before independent file-integrity/open checks."""
    allowed: bool
    reason: str = ''
    detection_names: tuple[str, ...] = ()


# ClamAV diagnostics are not successful file verdicts, even when their text
# happens to end with ": OK" or ": Empty file". Restrict this check to
# leading labels so paths containing "warning" remain valid scan targets.
_CLAMAV_DIAGNOSTIC_LINE = re.compile(
    r"^(?:(?:Lib)?ClamAV\s+)?(?:warning|warn|error|failed|skipped)\s*:",
    re.IGNORECASE,
)


def capture_detection(completed_process):
    """Record what ClamAV reported, without conferring opening permission."""
    names = ScanResult.from_clamav_output(completed_process.stdout).detection_names
    return ScanDetection(completed_process.returncode, completed_process.stdout,
                         completed_process.stderr, names)


def decide_opening(detection):
    """Apply the existing fail-closed policy; never mutate the detection record.

    A positive decision means only that the result passed the ClamAV gate.
    The file must still pass an independent before/after content check before
    quarantine metadata is retained and an application can be launched.
    """
    # Exit code 1 may also describe heuristic/unscannable items. Never
    # present scanner errors, incomplete results, or heuristics as malware.
    # Retain the exact fail-closed opening decision for all nonzero codes.
    if detection.exit_code == 1 and not detection.stderr.strip():
        if any(not name.startswith('Heuristics.') for name in detection.detection_names):
            return OpeningDecision(
                False, 'Malware was detected; opening was stopped.',
                detection_names=detection.detection_names)
        if detection.detection_names:
            return OpeningDecision(
                False, 'The scanner flagged a suspicious or unscannable item; opening was stopped.',
                detection_names=detection.detection_names)
    if detection.exit_code != 0:
        return OpeningDecision(
            False, 'The malware scan could not finish; opening was stopped.',
            detection_names=detection.detection_names)
    # ClamAV can emit warnings for unreadable or skipped inputs without a
    # detection. An explicit OK with no unexpected output is still required.
    lines = detection.stdout.splitlines()
    if (not any(line.endswith(': OK') for line in lines) or
            any(not line.endswith((': OK', ': Empty file')) or
                _CLAMAV_DIAGNOSTIC_LINE.match(line.lstrip())
                for line in lines) or
            detection.stderr.strip()):
        return OpeningDecision(
            False, 'The malware scan did not confirm a complete scan; opening was stopped.',
            detection_names=detection.detection_names)
    return OpeningDecision(True, detection_names=detection.detection_names)


def supported_request_path(item):
    """Reject unsupported path representations and filesystem entry types."""
    if not isinstance(item, (str, os.PathLike)):
        raise RuntimeError('Unsupported scan request type: expected a local filesystem path.')
    try:
        raw_path = os.fspath(item)
    except TypeError:
        raise RuntimeError('Unsupported scan request type: expected a local filesystem path.')
    # The gate handles local paths only, not URL schemes or remote resources.
    if not isinstance(raw_path, str) or not raw_path or '\0' in raw_path:
        raise RuntimeError('Unsupported scan request type: expected a valid local path.')
    if re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:(?://|/)', raw_path):
        raise RuntimeError('Unsupported scan request type: URL requests are not supported.')
    if raw_path.lower().endswith('.pdf.icloud'):
        raise RuntimeError('The requested PDF is not available locally; opening was stopped.')
    try:
        path = Path(raw_path).expanduser().resolve(strict=True)
    except FileNotFoundError as error:
        raise RuntimeError(NONEXISTENT_SCAN_INPUT_MESSAGE) from error
    if not path.is_file() and not (path.is_dir() and path.suffix.lower() == '.app'):
        raise RuntimeError('Unsupported scan request type: select a file or application bundle.')
    require_accessible_volume(path)
    require_readable_file(path)
    return path


class PDFMetadataChanged(Exception):
    """Request one new verification of the same PDF after a ctime-only change."""

    def __init__(self, identity, digest, destination):
        self.identity = identity
        self.digest = digest
        self.destination = destination


def _scan_and_open(item, scanner, *, source_url=None, protection_level=None,
                   browser_download_identifier=None, policy_snapshot=None,
                   force_rescan=False, expected_fingerprint=None, scan_only=False,
                   expected_selection=None, retry_snapshot=None, cache_scan_result=True):
    # The admission-time snapshot persists across queue waits and handoff.
    if policy_snapshot is None:
        policy_snapshot = ACTIVE_SCAN_POLICY.snapshot()
    if type(policy_snapshot) is not ScanSecurityPolicySnapshot:
        raise TypeError('Invalid scan security policy snapshot.')
    path = validate_scan_request(item)
    selection = symbolic_link_identity(item)
    if selection[0] != path or (expected_selection is not None and
                                selection != expected_selection):
        raise RuntimeError('The file changed while checking it; opening was stopped. Try again.')
    request_kwargs = {'source_url': source_url}
    if protection_level is not None:
        request_kwargs['protection_level'] = protection_level
    if browser_download_identifier is not None:
        request_kwargs['browser_download_identifier'] = browser_download_identifier
    request = ScanRequest.from_path(path, **request_kwargs)
    is_pdf = path.is_file() and request.file_type == 'pdf'
    if not cache_scan_result and not scan_only:
        raise ValueError("Only a scan-only request may opt out of the clean cache.")
    if scan_only and (not is_pdf or not force_rescan or expected_fingerprint is None):
        raise RuntimeError('Only a fresh generated PDF can be scanned without opening.')
    # Check the entire fixed argv before touching the clean cache, audit
    # storage, or an external scanner. Cached hits must not skip this gate.
    # Size options are validated centrally. PDFs retain no configured
    # size ceiling, but ClamAV's internal engine limits still fail closed.
    size_options = validated_file_size_options(is_pdf=is_pdf)
    command = [
        scanner, '--database=' + str(DATABASE), '--recursive',
        '--follow-file-symlinks=2', '--follow-dir-symlinks=2',
        '--alert-exceeds-max=yes', '--alert-encrypted=yes',
        *size_options,
        '--max-scantime=0', '--no-summary', '--', str(path)
    ]
    timeout = (policy_snapshot.pdf_timeout_seconds if is_pdf
               else policy_snapshot.other_timeout_seconds)
    validate_scanner_arguments(command, scanner=scanner,
        database=DATABASE, document=path, is_pdf=is_pdf, timeout=timeout)
    if is_pdf:
        verify_local_file_available(path)
    if scan_only:
        destination = None
    else:
        destination = intended_destination(path)
    # The optional fallback is an explicit PDF-only preference. Validate it
    # before scanning or handoff, and never derive it from the
    # default PDF handler (which may recursively invoke this opener).
    fallback = (pdf_fallback_application(primary=destination)
                if is_pdf and not scan_only else None)
    if not scan_only and (retry_snapshot is None or destination != retry_snapshot.destination):
        record_scan_destination(destination)
    identity = file_identity(path)
    before = fingerprint(path)
    if retry_snapshot is not None and (
            tuple(entry[:-1] for entry in identity) != retry_snapshot.identity
            or before != retry_snapshot.digest):
        raise RuntimeError(FILE_CHANGED_MESSAGE)
    if expected_fingerprint is not None and before != expected_fingerprint:
        raise RuntimeError(GENERATED_OUTPUT_CHANGED_MESSAGE)
    # Launch Services can update a PDF's last-used metadata while delivering
    # the open event. Restart the native request once if ctime alone changed.
    # Both the new baseline and the final handoff still require stable ctime.
    can_retry_metadata_change = (
        is_pdf and not force_rescan and retry_snapshot is None and sys.platform == 'darwin'
        and os.environ.get(REQUESTING_APPLICATION_ENV) == 'PDF Magic Opener'
    )

    def check_metadata_change():
        if not can_retry_metadata_change or symbolic_link_identity(item) != selection:
            return
        current = file_identity(path)
        original_without_ctime = tuple(entry[:-1] for entry in identity)
        if current != identity and tuple(entry[:-1] for entry in current) == original_without_ctime:
            raise PDFMetadataChanged(original_without_ctime, before, destination)

    if file_identity(path) != identity or symbolic_link_identity(item) != selection:
        check_metadata_change()
        raise RuntimeError(FILE_CHANGED_MESSAGE)

    def verify_selected_file(*, allow_metadata_retry=True):
        try:
            if symbolic_link_identity(item) != selection:
                raise RuntimeError(FILE_CHANGED_MESSAGE)
            verify_file_integrity(path, before, identity)
            if symbolic_link_identity(item) != selection:
                raise RuntimeError(FILE_CHANGED_MESSAGE)
        except RuntimeError as error:
            if allow_metadata_retry and str(error) == FILE_CHANGED_MESSAGE:
                check_metadata_change()
            # Missing selected paths after admission cannot silently reuse a
            # clean cache. Preserve distinct changed-symlink and volume errors.
            if str(error) != NONEXISTENT_SCAN_INPUT_MESSAGE:
                raise
            raise RuntimeError(SCAN_INPUT_BECAME_UNAVAILABLE_MESSAGE) from error

    cache_id = policy_cache_key(before, is_pdf, policy_snapshot)
    performed_scan = False
    scanner_version = None
    signature_version = None
    # Preserve the ordinary scanner's cache-miss check; generated copies must
    # run a fresh scan even if another request cached their identical content.
    def requires_scan():
        if force_rescan:
            return True
        if not cached_clean(cache_id):
            return True
        return False

    # Do not serialize an already cached clean hit. For a miss, a cross-process
    # lock prevents another identical-content request from racing its scan.
    if requires_scan():
        with (active_scan_lock(cache_id) if cache_scan_result else nullcontext()):
            # Recheck after waiting: the selected file may have changed.
            verify_selected_file()
            # Only a completed clean result under this exact policy is reusable.
            if requires_scan():
                signature_version_before = read_signature_database_version()
                try:
                    scan = run_scan_command(command, timeout=(policy_snapshot.pdf_timeout_seconds if is_pdf
                                else policy_snapshot.other_timeout_seconds))
                except subprocess.TimeoutExpired:
                    raise RuntimeError('The malware scan timed out; opening was stopped.')
                detection = capture_detection(scan)
                decision = decide_opening(detection)
                # Revalidate before applying the verdict. A metadata update
                # may restart a clean scan, but must never retry a denial.
                verify_selected_file(allow_metadata_retry=decision.allowed)
                if not decision.allowed:
                    failure = RuntimeError(decision.reason)
                    failure.scan_result = ScanResult(decision.detection_names)
                    raise failure
                signature_version_after = read_signature_database_version()
                signature_version = (signature_version_before
                                     if signature_version_before == signature_version_after else None)
                performed_scan = True
                scanner_version = scan_engine_version(scanner)
                if cache_scan_result:
                    remember_clean(cache_id, scanner_version, signature_version)
    verify_selected_file()
    if force_rescan and not performed_scan:
        raise RuntimeError('The malware scan did not confirm a complete scan; opening was stopped.')
    # Preserve the completed scan outcome before attempting to launch the file.
    scan_result = (CleanScanResult(status='clean', from_cache=False,
                                   scanner_version=scanner_version,
                                   signature_database_version=signature_version)
                   if performed_scan else cached_scan(cache_id))
    if scan_result is None:
        raise RuntimeError('The clean scan cache could not be verified; opening was stopped.')
    # Cache hits are not proof the file remains downloaded locally.
    if is_pdf:
        verify_local_file_available(path)
    if scan_only:
        # Fresh scan-only requests never choose, record, or launch an app.
        if scan_result.from_cache is not False:
            raise RuntimeError('A fresh generated PDF scan is required.')
        verify_selected_file()
        return scan_result
    # Verify a destination before opening; keep OS quarantine in place.
    # Fallback never overrides a failed scan, missing local bytes or a changed file.
    verified_fallback = None
    try:
        verify_launch_target(path, target_app=destination if is_pdf else None)
    except RuntimeError:
        if not is_pdf or fallback is None:
            raise
        verify_launch_target(path, target_app=fallback)
        destination = fallback
        # Preserve the initial requested destination and additionally record
        # the fallback handoff; audit failures must block opening.
        record_scan_destination(destination)
    else:
        if is_pdf and fallback is not None:
            try:
                verify_launch_target(path, target_app=fallback)
            except RuntimeError:
                # A failed optional fallback must not block a verified primary.
                pass
            else:
                verified_fallback = fallback
    # Stable legacy hook: leave com.apple.quarantine and Gatekeeper protections intact.
    remove_quarantine(path)
    # This native availability probe can take up to ten seconds. Complete it
    # BEFORE the final byte/identity validation rather than widening the
    # validation-to-launch interval while a separate process runs.
    if is_pdf:
        verify_local_file_available(path)
    # The native helper receives this exact root identity and rejects a
    # replacement immediately before its NSWorkspace handoff.
    with scanned_file_identity(identity):
        verify_selected_file()
        try:
            launch_clean_file(path, target_app=destination if is_pdf else None)
        except (OSError, subprocess.SubprocessError, RuntimeError) as error:
            if verified_fallback is None:
                raise LaunchFailedError(scan_result, is_pdf=is_pdf) from error
            # Finish slow cloud and audit operations BEFORE the fallback's
            # last full-byte and selection check. An altered file cannot be
            # handed to a different user-selected PDF application.
            verify_local_file_available(path)
            record_scan_destination(verified_fallback)
            verify_selected_file(allow_metadata_retry=False)
            try:
                launch_clean_file(path, target_app=verified_fallback)
            except (OSError, subprocess.SubprocessError, RuntimeError) as fallback_error:
                raise LaunchFailedError(scan_result, is_pdf=is_pdf) from fallback_error
    # Capture what actually opened, never merely what was requested or scanned.
    # A generated-copy origin is established solely by the validated, forced
    # re-scan entry point, not by user-controlled path or protection metadata.
    record_opened_document_origin(
        'generated-copy' if force_rescan and expected_fingerprint is not None
        else 'original'
    )
    return scan_result


GENERATED_OUTPUT_CHANGED_MESSAGE = (
    'The generated PDF differs from the sanitized copy; opening was stopped.'
)

def _fingerprint_generated_pdf_bytes(contents):
    """Reproduce the existing single-file fingerprint without trusting a path."""
    if type(contents) is not bytes or not contents:
        raise ValueError('Generated PDF contents must be immutable nonempty bytes.')
    digest = hashlib.sha256()
    digest.update(b'file-v1\0')
    digest.update(b'bytes\0' + str(len(contents)).encode('ascii') + b'\0')
    digest.update(contents)
    return digest.digest()


@cancellable_scan
def scan_and_open_generated_copy(item, offer):
    """Re-scan a user-saved sanitized copy before any existing PDF handoff.

    This optional Maximum-only entrypoint never uses a cached clean result.
    Validate the offer again, bind the exact saved PDF bytes to its original
    conversion result, and reuse the complete existing signature freshness,
    ClamAV, file-integrity, destination, quarantine and launch gates.
    """
    # Optional Maximum dependencies are imported only after a generated
    # copy is explicitly requested, never on ordinary Built-in scans.
    from maximum_generated_rescan import verified_generated_pdf_bytes
    generated_bytes = verified_generated_pdf_bytes(offer)
    if generated_bytes is None:
        raise RuntimeError('The sanitized PDF copy could not be verified; opening was stopped.')

    # The output path is supplied by the saving UI, not the untrusted PDF.
    path = supported_request_path(item)
    if path.suffix.lower() != '.pdf' or not path.is_file():
        raise RuntimeError('A saved PDF is required for re-scanning; opening was stopped.')
    expected = _fingerprint_generated_pdf_bytes(generated_bytes)

    # The existing normal scanner may trust a content-addressed cache. A
    # generated output must be freshly scanned regardless of earlier scans,
    # including those of an identical file or of its original source.
    scanner = scanner_path()
    policy_snapshot = ACTIVE_SCAN_POLICY.snapshot()
    with scan_slot():
        check_database()
        return _scan_and_open(
            path, scanner, policy_snapshot=policy_snapshot,
            force_rescan=True, expected_fingerprint=expected,
        )


@cancellable_scan
def scan_generated_copy_without_open(item, offer):
    """Scan a verified generated PDF freshly, without any application handoff.

    This optional Maximum save-only path shares the installed scan arguments,
    signature freshness, concurrency, policy and file-integrity checks. It
    cannot use a cached clean verdict or authorize opening a document.
    """
    from maximum_generated_rescan import verified_generated_pdf_bytes
    generated_bytes = verified_generated_pdf_bytes(offer)
    if generated_bytes is None:
        raise RuntimeError('The sanitized PDF copy could not be verified.')
    path = supported_request_path(item)
    if path.suffix.lower() != '.pdf' or not path.is_file():
        raise RuntimeError('A generated PDF is required for a fresh scan.')
    expected = _fingerprint_generated_pdf_bytes(generated_bytes)
    scanner = scanner_path()
    policy_snapshot = ACTIVE_SCAN_POLICY.snapshot()
    with scan_slot():
        check_database()
        return _scan_and_open(
            path, scanner, policy_snapshot=policy_snapshot,
            force_rescan=True, expected_fingerprint=expected, scan_only=True,
        )


@cancellable_scan
def scan_and_open(item, scanner, *, source_url=None, protection_level=None, browser_download_identifier=None):
    # Reject unsupported requests before allocating shared scanner queue slots.
    path = supported_request_path(item)
    # Capture the original alias before the queue wait; canonicalizing for
    # ClamAV and the launcher must not lose symlink substitutions.
    selection = symbolic_link_identity(item)
    if selection[0] != path:
        raise RuntimeError('The file changed while checking it; opening was stopped. Try again.')
    # Freeze policy before waiting for a slot, not after starting the scanner.
    # Changes are visible to new requests only.
    policy_snapshot = ACTIVE_SCAN_POLICY.snapshot()
    # Both Finder and the native PDF opener must respect the same process-wide cap.
    with scan_slot():
        if symbolic_link_identity(item) != selection:
            raise RuntimeError('The file changed while checking it; opening was stopped. Try again.')
        options = dict(policy_snapshot=policy_snapshot, expected_selection=selection)
        if source_url is not None or protection_level is not None or browser_download_identifier is not None:
            options.update(source_url=source_url, protection_level=protection_level,
                           browser_download_identifier=browser_download_identifier)
        try:
            return _scan_and_open(item, scanner, **options)
        except PDFMetadataChanged as change:
            # Finder may apply more than one metadata update during handoff.
            time.sleep(0.5)
            return _scan_and_open(item, scanner, retry_snapshot=change, **options)


def safe_scan_failure(error):
    # Whitelist only messages controlled by this scanner. In particular,
    # OSError and CalledProcessError can include absolute selected paths.
    if type(error) in (RuntimeError, LaunchFailedError) and str(error) in SAFE_SCAN_FAILURES:
        return str(error)
    return 'The request could not be processed; opening was stopped.'


def main(items):
    if not items:
        print('No files were selected for scanning.', file=sys.stderr)
        return 1

    valid_items = []
    result = 0
    for index, item in enumerate(items, start=1):
        try:
            validate_scan_request(item.path if isinstance(item, BrowserDownloadRequest) else item)
        except (OSError, RuntimeError) as error:
            print(f'Scan request {index}: {safe_scan_failure(error)}', file=sys.stderr)
            result = 1
        else:
            valid_items.append((index, item))
    if not valid_items:
        return 1

    try:
        scanner = scanner_path()
        check_database()
    except (OSError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    for index, item in valid_items:
        try:
            # An update or external change can invalidate the database
            # between items in a batch. The first item's preflight must not
            # authorize scanning or cached-clean handoff for later items.
            check_database()
            record_scan_request(os.environ.get(REQUESTING_APPLICATION_ENV, 'Command Line'))
            if isinstance(item, BrowserDownloadRequest):
                if item.browser_download_identifier is None:
                    scan_and_open(item.path, scanner)
                else:
                    scan_and_open(item.path, scanner,
                                  browser_download_identifier=item.browser_download_identifier)
            else:
                scan_and_open(item, scanner)
        except ScanCancelled:
            print('The scan was cancelled; opening was stopped.', file=sys.stderr)
            return 1
        except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
            print(f'Scan request {index}: {safe_scan_failure(error)}', file=sys.stderr)
            result = 1
    return result


@contextmanager
def installation_read_lock():
    # The optional updater holds this lock while replacing installed helpers.
    lock = INSTALL_DIR / 'repository-update/install.lock'
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        yield
        return
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise OSError('Invalid application update lock')
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


def run_scan_requests(requests):
    watch_parent_lifetime()
    with installation_read_lock():
        return main(requests)


def thumbnail_result(status, **fields):
    return {'protocolVersion': 1, 'status': status, **fields}


@cancellable_scan
def scan_thumbnail_bytes(contents):
    """Fresh no-launch verdict for an explicit, bounded immutable PDF snapshot."""
    if (type(contents) is not bytes or not 6 <= len(contents) <= THUMBNAIL_SCAN_BYTES
            or not contents.startswith(b'%PDF-')):
        return thumbnail_result('denied')
    try:
        # The supplied bytes are the entire input. No path, URL, chosen viewer,
        # output location or caller-tunable scanner flags are accepted.
        with installation_read_lock(), scan_slot(wait_timeout_seconds=THUMBNAIL_QUEUE_TIMEOUT):
            try:
                scanner = scanner_path()
                engine = require_supported_scanner_version(scanner)
                check_database()
                signatures = read_signature_database_version()
            except (OSError, RuntimeError):
                return thumbnail_result('unavailable')
            if not signatures or len(signatures) > 96 or len(engine) > 32:
                return thumbnail_result('unavailable')
            policy = ACTIVE_SCAN_POLICY.snapshot()
            policy = ScanSecurityPolicySnapshot(
                min(THUMBNAIL_SCAN_TIMEOUT, policy.pdf_timeout_seconds), policy.other_timeout_seconds)
            temporary_root = '/private/tmp' if sys.platform == 'darwin' else '/tmp'
            with tempfile.TemporaryDirectory(prefix='pdf-magic-thumb-', dir=temporary_root) as directory:
                pdf = Path(directory).resolve() / 'snapshot.pdf'
                fd = os.open(pdf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as file:
                    file.write(contents)
                result = _scan_and_open(
                    pdf, scanner, policy_snapshot=policy, force_rescan=True,
                    expected_fingerprint=_fingerprint_generated_pdf_bytes(contents),
                    scan_only=True, cache_scan_result=False,
                )
                check_database()
                if (result.status != 'clean' or result.from_cache is not False
                        or result.effective_policy_id != EFFECTIVE_POLICY_ID
                        or result.scanner_version != engine
                        or result.signature_database_version != signatures
                        or read_signature_database_version() != signatures
                        or require_supported_scanner_version(scanner) != engine):
                    return thumbnail_result('denied')
                completed = int(time.time())
                return thumbnail_result(
                    'clean', sha256=hashlib.sha256(contents).hexdigest(),
                    effectivePolicy=EFFECTIVE_POLICY_ID, scannerVersion=engine,
                    signatureDatabase=signatures, scannedAt=completed,
                    expiresAt=completed + THUMBNAIL_RESULT_LIFETIME,
                )
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        # Scanner output and exceptions can contain private temporary paths.
        return thumbnail_result('denied')


def run_thumbnail_cli(args, source, destination):
    if args != [THUMBNAIL_SCAN_FLAG]:
        result = thumbnail_result('denied')
    elif sys.platform != 'darwin':
        result = thumbnail_result('unavailable')
    else:
        try:
            result = scan_thumbnail_bytes(source.read(THUMBNAIL_SCAN_BYTES + 1))
        except (OSError, ScanCancelled):
            result = thumbnail_result('denied')
    print(json.dumps(result, separators=(',', ':')), file=destination)
    return 0 if result['status'] == 'clean' else 1


if __name__ == '__main__':
    if sys.argv[1:2] == [THUMBNAIL_SCAN_FLAG]:
        sys.exit(run_thumbnail_cli(sys.argv[1:], sys.stdin.buffer, sys.stdout))
    try:
        requests = parse_scan_requests(sys.argv[1:])
    except ValueError:
        print('Invalid browser download identifier; opening was stopped.', file=sys.stderr)
        sys.exit(2)
    try:
        sys.exit(run_scan_requests(requests))
    except OSError:
        print('The application update lock is unavailable; opening was stopped.', file=sys.stderr)
        sys.exit(1)
