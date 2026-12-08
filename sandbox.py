import json
import os
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
from importlib.util import find_spec
from pathlib import Path

from extraction_worker import MAX_LOCATION, MAX_OUTPUT, MAX_SECTIONS

EXTRACTOR_VERSION = "1"
MAX_INPUT = 96 * 1024**2


class ExtractionError(ValueError):
    pass


def _bind(source: Path, target: str) -> list[str]:
    return ["--ro-bind", str(source.resolve(strict=True)), target]


def _system_libraries() -> list[str]:
    mounts: list[str] = []
    multiarch = sysconfig.get_config_var("MULTIARCH")
    for directory in map(Path, ("/lib", "/lib64", "/usr/lib", "/usr/lib64")):
        if not directory.is_dir():
            continue
        if multiarch and (libraries := directory / multiarch).is_dir():
            mounts += _bind(libraries, str(libraries))
            for loader in directory.glob("ld*.so*"):
                if loader.is_file():
                    mounts += _bind(loader, str(loader))
        else:
            mounts += _bind(directory, str(directory))
    return mounts


def _run(
    fd: int,
    target: str,
    mounts: list[str],
    command: list[str],
    *,
    cpu: int,
    memory: int,
    scratch: int,
    timeout: int,
    output_limit: int = 0,
) -> tuple[int, bytes]:
    bubblewrap = shutil.which("bwrap")
    prlimit = shutil.which("prlimit")
    if not bubblewrap or not prlimit:
        raise ExtractionError("PDF and EPUB processing requires Bubblewrap and prlimit.")
    args = [
        str(Path(bubblewrap).resolve(strict=True)),
        "--unshare-user",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-uts",
        "--disable-userns",
        "--cap-drop",
        "ALL",
        "--die-with-parent",
        "--new-session",
        "--as-pid-1",
        "--clearenv",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "TMPDIR",
        "/tmp",
        "--dev",
        "/dev",
        "--size",
        str(scratch),
        "--tmpfs",
        "/tmp",
        "--chdir",
        "/tmp",
        "--ro-bind-fd",
        str(fd),
        target,
        *_system_libraries(),
        *_bind(Path(prlimit), "/prlimit"),
        *mounts,
        "--remount-ro",
        "/",
        "--",
        "/prlimit",
        f"--cpu={cpu}",
        f"--as={memory}",
        "--core=0",
        "--nproc=1",
        f"--fsize={output_limit or scratch}",
        "--nofile=64",
        "--",
        *command,
    ]
    with tempfile.TemporaryFile() as output:
        completed = subprocess.run(
            args,
            env={},
            pass_fds=(fd,),
            stdin=subprocess.DEVNULL,
            stdout=output if output_limit else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        output.seek(0)
        return completed.returncode, output.read(output_limit + 1) if output_limit else b""


def _scan(fd: int, target: str) -> None:
    scanner = shutil.which(os.environ.get("RESEARCH_LIBRARY_CLAMSCAN", "clamscan"))
    if not scanner:
        raise ExtractionError("PDF and EPUB processing requires local ClamAV (clamscan).")
    database = Path(os.environ.get("RESEARCH_LIBRARY_CLAMAV_DATABASE", "/var/lib/clamav"))
    if not (database.is_file() or database.is_dir()):
        raise ExtractionError("The local ClamAV signature database is unavailable.")
    database_target = f"/signatures/{database.name}" if database.is_file() else "/signatures"
    mounts = _bind(Path(scanner), "/clamscan") + _bind(database, database_target)
    cert_args = []
    if cert_dir := os.environ.get("RESEARCH_LIBRARY_CLAMAV_CERTS"):
        certificates = Path(cert_dir)
        if not certificates.is_dir():
            raise ExtractionError("The configured ClamAV certificate directory is unavailable.")
        mounts += _bind(certificates, "/scanner-certs")
        cert_args.append("--cvdcertsdir=/scanner-certs")
    elif (certificates := Path("/etc/clamav/certs")).is_dir():
        mounts += _bind(certificates, str(certificates))
    if library_dir := os.environ.get("RESEARCH_LIBRARY_CLAMAV_LIBDIR"):
        libraries = Path(library_dir)
        if not libraries.is_dir():
            raise ExtractionError("The configured ClamAV library directory is unavailable.")
        mounts += _bind(libraries, "/scanner-libs")
        mounts += ["--setenv", "LD_LIBRARY_PATH", "/scanner-libs"]
    status, _ = _run(
        fd,
        target,
        mounts,
        [
            "/clamscan",
            f"--database={database_target}",
            *cert_args,
            "--no-summary",
            "--infected",
            "--alert-exceeds-max=yes",
            "--alert-encrypted=yes",
            "--max-filesize=96M",
            "--max-scansize=224M",
            "--max-files=4096",
            "--max-recursion=16",
            "--max-scantime=20000",
            target,
        ],
        cpu=35,
        memory=3 * 1024**3,
        scratch=128 * 1024**2,
        timeout=45,
    )
    if status == 1:
        raise ExtractionError("ClamAV rejected this document as unsafe or beyond its scan limits.")
    if status != 0:
        raise ExtractionError("ClamAV could not complete the document scan in the sandbox.")


def _extract(fd: int, target: str, suffix: str) -> bytes:
    project = Path(__file__).resolve().parent
    pdf = find_spec("pypdf")
    if pdf is None or pdf.origin is None:
        raise ExtractionError("The isolated PDF reader is unavailable.")
    stdlib = Path(sysconfig.get_path("stdlib"))
    stdlib_target = f"/runtime/{sys.platlibdir}/{stdlib.name}"
    mounts = (
        _bind(Path(sys.executable), "/runtime/bin/python")
        + _bind(stdlib, stdlib_target)
        + _bind(Path(pdf.origin).parent, "/app/pypdf")
        + _bind(project / "extraction_worker.py", "/app/extraction_worker.py")
        + _bind(project / "documents.py", "/app/documents.py")
    )
    for folder in ("site-packages", "dist-packages"):
        if (stdlib / folder).is_dir():
            target_folder = f"{stdlib_target}/{folder}"
            mounts += ["--tmpfs", target_folder, "--remount-ro", target_folder]
    libdir = sysconfig.get_config_var("LIBDIR")
    if libdir:
        for name in {sysconfig.get_config_var(key) for key in ("LDLIBRARY", "INSTSONAME")}:
            if name and (library := Path(libdir, name)).is_file():
                mounts += _bind(library, f"/runtime/lib/{name}")
        mounts += ["--setenv", "LD_LIBRARY_PATH", "/runtime/lib"]
    status, output = _run(
        fd,
        target,
        mounts,
        ["/runtime/bin/python", "-I", "-B", "-S", "/app/extraction_worker.py", suffix, target],
        cpu=10,
        memory=768 * 1024**2,
        scratch=16 * 1024**2,
        timeout=15,
        output_limit=MAX_OUTPUT,
    )
    if status == 11:
        raise ExtractionError("The document exceeds the extraction limits.")
    if status != 0:
        raise ExtractionError("The document could not be read by the isolated extractor.")
    return output


def _sections(response: bytes) -> list[tuple[str, str]]:
    if len(response) > MAX_OUTPUT:
        raise ExtractionError("The document exceeds the extraction limits.")
    try:
        rows = json.loads(response.decode("utf-8"))
        if not isinstance(rows, list) or len(rows) > MAX_SECTIONS:
            raise ValueError
        sections = []
        for row in rows:
            if not isinstance(row, list) or len(row) != 2:
                raise ValueError
            location, text = row
            if (
                not isinstance(location, str)
                or len(location) > MAX_LOCATION
                or not isinstance(text, str)
            ):
                raise ValueError
            location.encode("utf-8")
            text.encode("utf-8")
            sections.append((location, text))
        return sections
    except (RecursionError, ValueError) as error:
        raise ExtractionError("The isolated extractor returned invalid text.") from error


def extract(path: Path, suffix: str) -> list[tuple[str, str]]:
    if sys.platform != "linux":
        raise ExtractionError("Isolated PDF and EPUB processing requires Linux.")
    if suffix not in {".pdf", ".epub"}:
        raise ExtractionError("The isolated worker only accepts PDF and EPUB files.")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            snapshot = os.fstat(fd)
            if not stat.S_ISREG(snapshot.st_mode) or not 0 < snapshot.st_size <= MAX_INPUT:
                raise ExtractionError("The document is empty or exceeds the 96 MiB input limit.")
            target = f"/input{suffix}"
            _scan(fd, target)
            return _sections(_extract(fd, target, suffix))
        finally:
            os.close(fd)
    except subprocess.TimeoutExpired as error:
        raise ExtractionError("The isolated document scan or extraction timed out.") from error
    except OSError as error:
        raise ExtractionError("The isolated document worker could not be started.") from error
