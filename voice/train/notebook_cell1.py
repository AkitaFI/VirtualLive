#@title ▶ Train my Mimicore voice — enhanced
#@markdown Start a cloud training job in Mimicore, then run this cell in a **GPU** runtime.
#@markdown Keep the tab open. If interrupted, rerun to restore the latest verified backup.
#@markdown Drive mounting grants broad Drive access. This wrapper uses `Mimicore Cloud Training`; downloaded training code also runs in this session.

import collections
import contextlib
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.request
import uuid

os.environ["MPLBACKEND"] = "Agg"  # Force headless matplotlib backend (prevents Colab inline backend ValueError)

# Defaults retain the original model/quality choices. These improve reliability,
# not the acoustic model. Training time depends on the audio, GPU and epoch count.
ROOT_NAME = "Mimicore Cloud Training"
APPLIO_COMMIT = "821af89b8716a27c612b1b107db65e1cf56033c2"
MIMICORE_COMMIT = "2.9.6"
REPO_RAW = "https://raw.githubusercontent.com/ribanixlabs/mimicore-app/main/colab"
# The TITAN base is a PyTorch checkpoint (a pickle): it is pinned to one commit of the Hugging Face repo and verified by exact size + SHA-256
# before it is ever loaded (fail closed). `main` is never fetched.
TITAN_COMMIT = "cb72bb5bb05a85f07b17a33b014b694eaa9525f7"
TITAN_URL = "https://huggingface.co/blaise-tk/TITAN/resolve/" + TITAN_COMMIT + "/models/medium/48k/pretrained/{}-f048k-TITAN-Medium.pth"
TITAN_FILES = {
    "G": (452338845, "51a6dc93687f7e1a6051be3dec958289958c9c738d5c520e4fa956e7886ee153"),
    "D": (857126469, "4999a5b66aec0a9ab7e845063eeb242e47a611ab0e6260fb0b5ca44a7c5bbc44"),
}
HOME = Path("/content/mimicore-enhanced")
APPLIO, TOOLS = HOME / "applio", HOME / "tools"
WORK = Path("/content/mimicore-work")
PYTHON = HOME / "venv/bin/python"
BACKUP_SECONDS = 300
MAX_OOM_RETRIES = 2
REMOVE_RECORDINGS_AFTER_SUCCESS = False
RELEASE_GPU_AFTER_SUCCESS = True
# The pinned trainer's preprocess lists only these and reads them with soundfile; every other recording (M4A, AAC, Opus, WebM, WMA...)
# is decoded to WAV with ffmpeg in `prepare`, or the trainer would skip it without a word.
TRAINER_EXTENSIONS = {".wav", ".flac", ".mp3", ".ogg"}
# Google Drive space for the checkpoint backups, checked before training (estimates) and before each backup (real sizes).
# A generation is the G_/D_ pair with optimizer state, about the size of the base model pair; two are kept so a damaged newest
# one never leaves the job without a backup. Each saved epoch weight is stored once.
BACKUP_PAIR_BYTES = 1400 * 1024**2
BACKUP_WEIGHT_BYTES = 60 * 1024**2
BACKUP_MARGIN_BYTES = 300 * 1024**2
TERMINAL = {"cancelled", "installed", "done"}
# Mimicore creates voice.tar empty and reads anything under this size as "not arrived yet" (cloud.rs fetch_voice).
PLACEHOLDER_BYTES = 1024
# A job marked done whose voice.tar is still the app's placeholder this long after its last status write lost its copy: notebooks
# before 19 Nov 2026 marked a job done before Colab's Drive mount had uploaded the voice, and a runtime that ended first never sent it
# (four PCs stuck at "has not arrived in Drive yet" for hours, 15-18 Nov). A rerun copies the voice again.
UNDELIVERED_AFTER_S = 1800
OOM_TEXT = ("out of memory", "out of graphics memory", "bad allocation", "memory allocation failure")


class Cancelled(Exception):
    pass


class NotReady(RuntimeError):
    """The job's recordings are still uploading: the job goes back to waiting, never to failed (Mimicore creates status.json and
    voice.tar before it uploads the recordings, so a run can find a job that is still uploading)."""


# An upload that has added nothing for this long has died: Mimicore trashes the folder after an upload error, but when that trash
# fails too (the same network drop) the half-uploaded job would stay 'waiting' forever and block every new cloud job in the app.
UPLOAD_STALL_S = 3 * 3600


def upload_stalled(job, recordings):
    """True when job.json (written once by Mimicore before the upload) and every arrived recording are older than UPLOAD_STALL_S."""
    try:
        newest = max([(job.folder / "job.json").stat().st_mtime] + [p.stat().st_mtime for p in recordings])
    except OSError:
        return False
    return time.time() - newest > UPLOAD_STALL_S


def banner(message, color="#7c6cf0"):
    from IPython.display import HTML, display
    display(HTML(f'<div style="padding:12px;border-radius:10px;background:{color};color:white;font:600 15px system-ui">{html.escape(str(message))}</div>'))


def read_json(path, attempts=4):
    # Drive files can be observed during an in-place write. Never turn a failed
    # read into an empty status and overwrite a cancellation/installation.
    for attempt in range(attempts):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError(f"{path.name} must contain a JSON object")
            return value
        except (OSError, ValueError):
            if attempt == attempts - 1:
                raise
            time.sleep(0.25 * (attempt + 1))


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(8 << 20), b""):
            h.update(block)
    return h.hexdigest()


def integer(value, name, low, high):
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]+", str(value)):
        raise ValueError(f"{name} must be a whole number")
    result = int(value)
    if not low <= result <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return result


def job_name(folder, spec):
    raw = str(spec.get("id") or "voice")
    slug = re.sub(r"[^a-z0-9_-]+", "_", raw.lower()).strip("_")[:48] or "voice"
    # Folder identity prevents collisions between sanitized IDs and jobs.
    suffix = hashlib.sha256((Path(folder).name + "\0" + raw).encode()).hexdigest()[:12]
    return f"{slug}_{suffix}"


class Job:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.spec = read_json(self.folder / "job.json")
        self.status_file = self.folder / "status.json"
        self.status = read_json(self.status_file)
        self.lock = threading.RLock()
        self.dirty = {}
        self.last_check = 0.0
        self.epochs = integer(self.spec.get("epochs", 250), "epochs", 1, 10000)
        self.name = job_name(self.folder, self.spec)
        self.base = self.spec.get("base") or self.spec.get("basis") or "titan"
        if self.base not in ("titan", "rvcv2"):
            raise ValueError("Unknown base model; expected titan or rvcv2")
        self.batch = self.spec.get("batch")
        if self.batch:
            self.batch = integer(self.batch, "batch", 1, 128)

    def check(self, every=0):
        # A Drive read that fails is NOT a stop request: only a successful read showing cancel/terminal stops the job
        # (a transient FUSE error must never kill hours of training).
        now = time.monotonic()
        if every and now - self.last_check < every:
            return
        self.last_check = now
        try:
            spec = read_json(self.folder / "job.json")
            state = read_json(self.status_file).get("state")
        except (OSError, ValueError):
            return
        if spec.get("cancel") or state in TERMINAL:
            raise Cancelled(f"Job stopped ({state or 'cancel requested'}).")

    def update(self, **fields):
        with self.lock:
            self.dirty.update(fields)
            self.status.update(fields)

    def write(self, **fields):
        # Keep existing Drive file IDs. This lock protects notebook threads only;
        # Drive mount read/merge/write is NOT a cross-client transaction.
        with self.lock:
            disk = read_json(self.status_file)
            if disk.get("state") in TERMINAL:
                self.status = disk
                self.dirty.clear()
                return False
            self.dirty.update(fields)
            if {**disk, **self.dirty}.get("state") not in TERMINAL:
                # A stop asked for in job.json: the app may already have written "cancelled", and this read-merge-write through
                # the Drive mount is not atomic, so a heartbeat must not put "training" back over it. Terminal states still go out.
                try:
                    if read_json(self.folder / "job.json").get("cancel"):
                        return False
                except (OSError, ValueError):
                    pass
            disk.update(self.dirty)
            self._put(disk)
            return True

    def _put(self, disk):
        disk["updated"] = int(time.time())
        data = json.dumps(disk, ensure_ascii=False).encode("utf-8")
        with self.status_file.open("r+b") as f:
            f.seek(0)
            f.write(data)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
        self.status = disk
        self.dirty.clear()

    def reopen(self):
        """Back to waiting from "done", for a job whose voice never reached Drive (`undelivered`). The one way out of a
        terminal state: "installed" and "cancelled" stay final."""
        with self.lock:
            disk = read_json(self.status_file)
            if disk.get("state") != "done":
                return False
            disk.update(state="waiting", label="Copying the voice to Google Drive again", error=None, eta_s=None)
            self._put(disk)
            return True

    def try_write(self, **fields):
        # Progress updates must never kill a long training run because Drive hiccuped: keep the values for the next
        # heartbeat instead. (Not for the final done/uploading writes: those must succeed or raise.)
        try:
            return self.write(**fields)
        except (OSError, ValueError) as exc:
            self.update(**fields)
            print(f"Drive status update delayed: {exc}")
            return False


def heartbeat(job, stop):
    while not stop.wait(45):
        try:
            job.write()
        except Exception as exc:
            print(f"Drive heartbeat unavailable: {exc}")


def placeholder(path):
    """True while voice.tar on Drive is still the empty file Mimicore created (or missing)."""
    try:
        return path.stat().st_size < PLACEHOLDER_BYTES
    except OSError:
        return True


def delivered(job):
    """The voice in Drive is exactly the one this notebook exported (size and SHA-256 recorded in status.json)."""
    path = job.folder / "voice.tar"
    size, sha = job.status.get("voice_bytes"), job.status.get("voice_sha256")
    if not isinstance(size, int) or not isinstance(sha, str) or placeholder(path):
        return False
    try:
        return path.stat().st_size == size and digest(path) == sha
    except OSError:
        return False


def undelivered(job):
    """Marked done by an older notebook, but the voice never reached Drive (see UNDELIVERED_AFTER_S)."""
    updated = job.status.get("updated")
    if not isinstance(updated, (int, float)) or isinstance(updated, bool):
        return False  # every notebook status write stamps it; without one there is no evidence the copy was lost
    return job.status.get("state") == "done" and placeholder(job.folder / "voice.tar") and time.time() - updated > UNDELIVERED_AFTER_S


def find_job():
    from google.colab import drive
    if not Path("/content/drive/MyDrive").is_dir():
        drive.mount("/content/drive")
    root = Path("/content/drive/MyDrive") / ROOT_NAME
    jobs = []
    for path in root.glob("*/job.json"):
        try:
            job = Job(path.parent)
            if not job.spec.get("cancel") and (job.folder / "voice.tar").is_file() and undelivered(job):
                print(f"{job.folder.name}: marked done, but its voice never reached Google Drive; copying it again")
                job.reopen()
            if job.status.get("state") not in TERMINAL and not job.spec.get("cancel"):
                if not (job.folder / "voice.tar").is_file():
                    # the website publishes status.json and voice.tar after the last recording: without them the upload is still
                    # running, or it was interrupted. Mimicore creates both before its upload and lists "recording_sizes"
                    # instead: prepare waits for those (NotReady)
                    raise ValueError("its recordings are still uploading; wait for the upload to finish (if it was interrupted, "
                                     "create the job again in Mimicore)")
                created = float(job.spec.get("created") or 0)
                jobs.append((created, job.folder.name, job))
        except (OSError, ValueError, TypeError) as exc:
            print(f"Skipping incomplete job {path.parent.name}: {exc}")
    if not jobs:
        with contextlib.suppress(Exception):
            sweep_resume(root=root)
        raise RuntimeError("No valid waiting job found. Start cloud training in Mimicore, wait for its upload to finish, then rerun.")
    job = max(jobs, key=lambda item: item[:2])[2]
    # Here and not only once training starts: a rerun that fails earlier (setup, missing recordings) still tidies the user's Drive.
    with contextlib.suppress(Exception):
        sweep_resume(job)
    return job


def kill_tree(proc):
    # Process groups are Linux/Colab specific; descendants share this group.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)


def command(args, job=None, cwd=None, timeout=1800):
    # Spool output to disk, avoiding unlimited RAM use during installation.
    with tempfile.TemporaryFile(mode="w+b") as log:
        env = dict(os.environ, MPLBACKEND="Agg")
        proc = subprocess.Popen(list(map(str, args)), cwd=cwd, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True, env=env)
        start = time.monotonic()
        try:
            while proc.poll() is None:
                if job:
                    job.check(every=5)
                if time.monotonic() - start > timeout:
                    raise TimeoutError(f"Command timed out: {args[0]}")
                time.sleep(1)
            log.seek(0, 2)
            log.seek(max(0, log.tell() - 16000))
            output = log.read().decode("utf-8", "replace")
            if proc.returncode:
                raise RuntimeError(f"Command failed ({proc.returncode}): {args[0]}\n{output}")
            return output
        finally:
            if proc.poll() is None:
                kill_tree(proc)


class IntegrityError(RuntimeError):
    """A pinned download did not match its size or SHA-256: never retried, never used."""


def download(url, destination, job, size=None, sha256=None):
    """Fetch `url` to `destination`. With `size`/`sha256` the file must match exactly or nothing is kept (fail closed)."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    for attempt in range(3):
        job.check()
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mimicore-Colab"})
            hasher = hashlib.sha256()
            with urllib.request.urlopen(request, timeout=45) as response, part.open("wb") as f:
                total = int(response.headers.get("Content-Length") or 0)
                got = 0
                checked = time.monotonic()
                while True:
                    block = response.read(4 << 20)
                    if not block:
                        break
                    f.write(block)
                    hasher.update(block)
                    got += len(block)
                    if time.monotonic() - checked > 5:
                        job.check()
                        checked = time.monotonic()
            if not got or (total and got != total):
                raise IOError("Incomplete download")
            if size is not None and got != size:
                raise IntegrityError(f"{destination.name} has the wrong size ({got} bytes, expected {size})")
            if sha256 is not None and hasher.hexdigest() != sha256:
                raise IntegrityError(f"{destination.name} failed its SHA-256 check: the download was not the expected file")
            if destination.suffix == ".py":
                compile(part.read_bytes(), str(destination), "exec")
            os.replace(part, destination)
            return
        except (Cancelled, IntegrityError):
            part.unlink(missing_ok=True)
            raise
        except Exception:
            part.unlink(missing_ok=True)
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def setup(job):
    job.write(state="setup", label="Preparing the cloud GPU", error=None, eta_s=None, log=[])
    if not shutil.which("nvidia-smi"):
        raise RuntimeError("Select Runtime > Change runtime type > GPU, then rerun.")
    gpu = command(["nvidia-smi", "--query-gpu=name,memory.free", "--format=csv,noheader,nounits"], job)
    name, memory = gpu.strip().splitlines()[0].rsplit(",", 1)
    available = float(memory) / 1024
    print(f"GPU: {name.strip()} — {available:.1f} GB currently free")
    if shutil.disk_usage("/content").free < 20 * 1024**3:
        raise RuntimeError("Less than 20 GB free on the Colab disk. Free space or start a fresh runtime.")
    HOME.mkdir(parents=True, exist_ok=True)
    if not (APPLIO / ".git").is_dir():
        if APPLIO.exists():
            raise RuntimeError(f"Incomplete engine checkout at {APPLIO}; use a fresh runtime.")
        command(["git", "clone", "--quiet", "https://github.com/IAHispano/Applio", APPLIO], job)
        command(["git", "checkout", "--quiet", APPLIO_COMMIT], job, APPLIO)
    actual = command(["git", "rev-parse", "HEAD"], job, APPLIO).strip()
    if actual != APPLIO_COMMIT:
        raise RuntimeError("Engine version does not match the tested pin; use a fresh runtime.")
    TOOLS.mkdir(parents=True, exist_ok=True)
    for filename in ("mimicore_train.py", "onnx_export.py", "applio_patches.py"):
        download(f"{REPO_RAW}/{filename}", TOOLS / filename, job)
    command([sys.executable, TOOLS / "applio_patches.py", APPLIO], job)
    config = APPLIO / "assets/config.json"
    if not config.exists():
        shutil.copy2(APPLIO / "assets/config_template.json", config)
    marker = HOME / "installed.json"
    version = {"applio": APPLIO_COMMIT, "tools": MIMICORE_COMMIT, "python": sys.version.split()[0]}
    installed = marker.exists() and read_json(marker) == version and PYTHON.exists()
    if not installed:
        print("Installing training dependencies in a separate Python environment...")
        shutil.rmtree(HOME / "venv", ignore_errors=True)
        command([sys.executable, "-m", "pip", "install", "--quiet", "uv"], job)
        try:
            command([sys.executable, "-m", "uv", "venv", HOME / "venv"], job)
        except Exception:
            command([sys.executable, "-m", "venv", "--without-pip", HOME / "venv"], job)
        command([sys.executable, "-m", "uv", "pip", "install", "--python", PYTHON, "--quiet",
                 "-r", "requirements.txt", "onnx", "--extra-index-url",
                 "https://download.pytorch.org/whl/cu128", "--index-strategy", "unsafe-best-match"], job, APPLIO)
        command([PYTHON, "core.py", "prerequisites", "--no-pretraineds-hifigan", "--models", "--no-exe"], job, APPLIO)
    command([PYTHON, "-c", "import torch,onnx; assert torch.cuda.is_available(), 'PyTorch cannot use this GPU'; print(torch.cuda.get_device_name(0))"], job)
    if job.base == "titan":
        target = APPLIO / "rvc/models/pretraineds/custom/TITAN_Medium_recommended_for_speech"
        for kind in ("G", "D"):
            path = target / f"{kind}-f048k-TITAN-Medium.pth"
            want_size, want_sha = TITAN_FILES[kind]
            if not (path.is_file() and path.stat().st_size == want_size and digest(path) == want_sha):
                print(f"Downloading base voice model ({kind})...")
                download(TITAN_URL.format(kind), path, job, size=want_size, sha256=want_sha)
    marker.write_text(json.dumps(version), encoding="utf-8")
    return available


def sweep_resume(job=None, root=None):
    """Remove checkpoint backups of jobs deleted or cancelled in Mimicore: nothing can resume them, Mimicore cannot see them
    (they are not in the job's folder), and they take 1-3 GB of the user's Drive. Refuses when any job.json is unreadable
    (mid-write). Without a current job (`root` only) just the backups of jobs read as cancelled go: a job that a flaky Drive
    listing left out is not known to be deleted."""
    root = job.folder.parent if job else Path(root)
    live = {job.name} if job else set()  # a flaky Drive listing must never make the job being trained look deleted
    cancelled = set()
    for jf in root.glob("*/job.json"):
        try:
            other = Job(jf.parent)
        except (OSError, ValueError, TypeError):
            # only an unreadable job.json (mid-write) stops the sweep; a readable one without a usable status.json (a website
            # upload that was interrupted) is not known to be deleted, so it counts as live
            try:
                live.add(job_name(jf.parent, read_json(jf)))
            except (OSError, ValueError, TypeError):
                return
            continue
        if other.spec.get("cancel") or other.status.get("state") == "cancelled":
            cancelled.add(other.name)
        else:
            live.add(other.name)
    cancelled -= live
    for old in (root / "_resume").glob("*"):
        if old.is_dir() and (old.name in cancelled or (job is not None and old.name not in live)):
            discard(old)


def drop_cancelled_backups(job):
    """After a stop: remove this job's checkpoint backups when Drive confirms the job was cancelled (a cancelled job is never
    trained again). A job that only failed or was interrupted keeps them for a rerun."""
    try:
        confirmed = read_json(job.folder / "job.json").get("cancel") or read_json(job.status_file).get("state") == "cancelled"
    except (OSError, ValueError):
        return
    if confirmed:
        discard(job.folder.parent / "_resume" / job.name)


def prepare(job):
    local = WORK / job.name
    dataset, runs, out = local / "dataset", local / "runs", local / "out"
    dataset.mkdir(parents=True, exist_ok=True)
    # Only the job's own recordings, ever. Other Drive folders (MyDrive/Recordings...) used to be tried when this one was empty:
    # a run started before the upload had finished then trained the voice on whatever audio was there.
    folder = job.folder / "recordings"
    # job.json may list the size in bytes of every recording being uploaded ("recording_sizes"): training waits for all of them.
    expected = job.spec.get("recording_sizes")
    uploading = isinstance(expected, list) and bool(expected)
    stalled = ("The Mimicore upload of this job stopped before it finished and has added nothing for "
               f"{UPLOAD_STALL_S // 3600} hours. Start the training again in Mimicore.")
    if not folder.is_dir():
        if uploading and upload_stalled(job, []):
            raise RuntimeError(stalled)
        raise (NotReady if uploading else RuntimeError)(
            "This job has no recordings folder yet. Wait for the Mimicore upload to finish, then rerun.")
    recordings = sorted(p for p in folder.iterdir()
                        if p.is_file() and not p.is_symlink() and not p.name.startswith("."))
    if uploading:
        wanted = collections.Counter(integer(size, "recording size", 0, 1 << 40) for size in expected)
        missing = sum((wanted - collections.Counter(p.stat().st_size for p in recordings)).values())
        if missing and upload_stalled(job, recordings):
            raise RuntimeError(f"{missing} of {len(expected)} recordings never arrived. {stalled}")  # failed: Mimicore accepts new jobs again
        if missing:
            raise NotReady(f"{missing} of {len(expected)} recordings have not arrived in Google Drive yet. "
                           "Wait for the Mimicore upload to finish, then rerun.")
    if not recordings:
        raise RuntimeError("This job has no recordings yet. Wait for the Mimicore upload to finish, then rerun.")
    foreign = [p for p in recordings if p.suffix.lower() not in TRAINER_EXTENSIONS]
    if foreign:
        print(f"Converting {len(foreign)} recording(s) to WAV for training: {', '.join(p.name for p in foreign[:5])}"
              + ("..." if len(foreign) > 5 else ""))
    # compressed speech grows about tenfold as 48 kHz WAV
    required = sum(p.stat().st_size * (1 if p.suffix.lower() in TRAINER_EXTENSIONS else 12) for p in recordings)
    if shutil.disk_usage("/content").free < required * 4 + 10 * 1024**3:
        raise RuntimeError("Not enough local disk space for this dataset and checkpoints.")
    shutil.rmtree(dataset)
    dataset.mkdir()
    fingerprint = hashlib.sha256(f"{job.base}:{APPLIO_COMMIT}:{MIMICORE_COMMIT}".encode())
    print(f"Copying and fingerprinting {len(recordings)} recording(s)...")
    for i, source in enumerate(recordings):
        job.check()
        if not source.stat().st_size:
            raise ValueError(f"Empty recording: {source.name}")
        native = source.suffix.lower() in TRAINER_EXTENSIONS
        destination = dataset / f"{i:05}{source.suffix.lower()}"
        # a recording to convert is copied next to the dataset first, so ffmpeg never reads a file Drive is still writing
        copy = destination if native else local / f"convert-{i:05}{source.suffix.lower()}"
        try:
            before = signature(source)
            shutil.copy2(source, copy)
            if signature(source) != before or copy.stat().st_size != before[0]:
                raise IOError("A recording changed while copying. Wait for the app upload to finish.")
            # the identity follows the recording as uploaded, not ffmpeg's output: a resume must not depend on the ffmpeg build
            fingerprint.update(json.dumps([source.name, digest(copy)]).encode())
            if not native:
                transcode(copy, dataset / f"{i:05}.wav", source.name, job)
        finally:
            if not native:
                copy.unlink(missing_ok=True)
    # Every recording must be in the dataset in a form the trainer reads: never train on a subset without saying so.
    ready = [p for p in dataset.iterdir() if p.suffix in TRAINER_EXTENSIONS and p.stat().st_size]
    if len(ready) != len(recordings):
        raise RuntimeError(f"Only {len(ready)} of {len(recordings)} recordings could be prepared for training.")
    identity = fingerprint.hexdigest()
    resume = job.folder.parent / "_resume" / job.name / identity
    runs.mkdir(exist_ok=True)
    return local, dataset, runs, out, resume, identity


def transcode(source, destination, name, job=None):
    """Decode a recording the trainer cannot read (M4A, AAC, Opus, WebM, WMA...) to 48 kHz mono WAV with ffmpeg.
    Raises with the recording's own name when it cannot be decoded: such a file is never left out silently."""
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", source,
            "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", "-f", "wav", destination]
    try:
        command(args, job, timeout=1800)
    except Cancelled:
        raise
    except FileNotFoundError:
        raise RuntimeError(f"ffmpeg is missing in this Colab runtime, so “{name}” cannot be converted. "
                           "Upload WAV, FLAC, MP3 or OGG recordings instead.") from None
    except Exception as exc:
        destination.unlink(missing_ok=True)
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        reason = lines[-1][:200] if len(lines) > 1 else "ffmpeg could not decode it"
        raise RuntimeError(f"The recording “{name}” could not be read as audio ({reason}). "
                           "Remove it or replace it with a WAV, FLAC or MP3 file, then start the training again.") from None
    # 44 bytes is a WAV header with no samples
    if not destination.is_file() or destination.stat().st_size <= 44:
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"The recording “{name}” contains no audio. "
                           "Remove it or replace it with a WAV, FLAC or MP3 file, then start the training again.")


def signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def gigabytes(count):
    return f"{count / 1024**3:.1f} GB"


def drive_free(path):
    """Free bytes of the Google Drive holding `path` (its nearest existing folder), or None when the mount does not say."""
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return usage.free if usage.total > 0 else None


def tree_bytes(folder):
    total = 0
    with contextlib.suppress(OSError):
        for p in Path(folder).rglob("*"):
            if p.is_file():
                total += p.stat().st_size
    return total


def discard(path):
    """Delete a checkpoint file or folder from Google Drive so that its space comes back. Colab's Drive mount moves a deleted
    file to Drive's trash, where it still counts against the quota: each file is emptied first, so what lands in the trash
    weighs nothing. A generation's commit record goes first, so a half-removed one is never taken for a backup.
    For checkpoints only: a recording is never removed this way."""
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        files = [path]
    else:
        files = [Path(folder) / name for folder, _, names in os.walk(path) for name in names]
        files.sort(key=lambda p: p.name != "complete.json")
    for file in files:
        if file.name == "complete.json":
            with contextlib.suppress(OSError):
                file.unlink()
            if file.exists():
                return  # still committed: leave its files whole (the rmtree below too)
            continue
        with contextlib.suppress(OSError):
            if file.is_file() and not file.is_symlink():  # never empty what a link points at
                open(file, "wb").close()
        with contextlib.suppress(OSError):
            file.unlink()
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)


def check_drive_space(job, resume):
    """Stop before training when Google Drive cannot hold the checkpoint backups, rather than hours into the run."""
    saves = job.epochs // max(5, job.epochs // 20)  # mimicore_train.py's save_every
    need = 2 * BACKUP_PAIR_BYTES + saves * BACKUP_WEIGHT_BYTES + BACKUP_MARGIN_BYTES
    need -= min(need, tree_bytes(resume))  # a rerun already has part of it in Drive
    free = drive_free(resume)
    if free is not None and free < need:
        raise RuntimeError(f"Not enough free space in Google Drive: training needs about {gigabytes(need)} for its checkpoint "
                           f"backups while it runs, and {gigabytes(free)} is free. The backups are removed when the voice is "
                           "done. Free up space in Google Drive (empty its trash too), then run this cell again.")


def validate_pair(folder):
    # Run in the training environment, load one state at a time on CPU, and
    # require matching epochs plus optimizer state before accepting a backup.
    script = """
import json, pathlib, sys, torch
root = pathlib.Path(sys.argv[1])
epochs = []
for prefix in ('G_', 'D_'):
    files = list(root.glob(prefix + '*.pth'))
    assert len(files) == 1, 'Expected one generator/discriminator checkpoint'
    state = torch.load(files[0], map_location='cpu', weights_only=True)
    assert isinstance(state.get('model'), dict) and isinstance(state.get('optimizer'), dict)
    epochs.append(int(state['iteration']))
    del state
assert epochs[0] == epochs[1] and epochs[0] > 0, 'Mismatched checkpoint epochs'
print(json.dumps({'epoch': epochs[0]}))
"""
    return json.loads(command([PYTHON, "-c", script, folder], timeout=180).strip())["epoch"]


class Backups:
    """Publish complete, hashed generations; incomplete copies are never restored.

    Layout in Drive, under `resume`: `snapshot-*/` holds one generation (the G_/D_ pair, the small run files and
    `complete.json`, written last); `weights/<sha256>.pth` holds each saved epoch weight once, and every generation's manifest
    names the ones it needs. A generation used to carry its own copy of every weight, which took several GB late in a run."""
    def __init__(self, run_dir, resume, identity):
        self.run_dir, self.resume, self.identity = run_dir, resume, identity
        self.lock = threading.Lock()
        self.last_signature = None
        self.hashed = {}  # local weight file name -> (signature, sha256)
        self.stored = set()  # sha256 of weights verified in Drive by this session
        # The generation this session knows is good: the one it restored from, then each one it commits. Never removed to make
        # room. A complete.json alone proves nothing: the newest generation may be the one restore() had to skip.
        self.good = None

    def committed(self):
        return sorted(p.parent for p in self.resume.glob("snapshot-*/complete.json"))

    def drop_failed(self, keep=None):
        # A copy torn by a crash or a failed verification never gets a complete.json and is never restored: it only fills the
        # user's Drive. Half-copied weights (.part) are the same.
        for torn in self.resume.glob("snapshot-*"):
            if torn.is_dir() and not (torn / "complete.json").exists() and torn != keep:
                discard(torn)
        for part in (self.resume / "weights").glob("*.part"):
            discard(part)

    def drop_unused_weights(self):
        """Remove stored weights that no committed generation names. Refuses when any manifest is unreadable."""
        used = set()
        for generation in self.committed():
            try:
                used.update(read_json(generation / "complete.json").get("weights", {}).values())
            except (OSError, ValueError, AttributeError):
                return
        for path in (self.resume / "weights").glob("*.pth"):
            if path.stem not in used:
                discard(path)
                self.stored.discard(path.stem)

    def readable(self, generation):
        """Whether a generation's commit record parses and belongs to this dataset (restore() skips any other)."""
        try:
            return read_json(generation / "complete.json").get("identity") == self.identity
        except (OSError, ValueError, AttributeError):
            return False

    def make_room(self, need):
        """Make sure Drive can take `need` more bytes. The generation this session knows is good is never removed for it;
        before there is one, the newest generation with a readable commit record is kept instead."""
        free = drive_free(self.resume)
        if free is None or free >= need:
            return
        good = self.good if self.good is not None and (self.good / "complete.json").is_file() else None
        committed = self.committed()
        usable = [g for g in committed if g == good or self.readable(g)]
        keep = good or (usable[-1] if usable else None)
        # Generations no restore could use go first, then the older good ones.
        for removable in ([g for g in committed if g not in usable], [g for g in usable if g != keep]):
            if not removable:
                continue
            for old in removable:
                discard(old)
            self.drop_unused_weights()
            free = drive_free(self.resume)
            if free is None or free >= need:
                return
        kept = ("the previous backup is kept" if good else "a backup from an earlier session is kept" if keep
                else "there is no backup yet, so a disconnect would start over")
        raise IOError(f"Google Drive is almost full: this checkpoint backup needs about {gigabytes(need)} and "
                      f"{gigabytes(free)} is free. Free up space in Google Drive (empty its trash too). "
                      f"Training continues; {kept}.")

    def store_weight(self, src, sha):
        """Copy one epoch weight to Drive under its hash, once. Never overwrites: an older generation may name a file of the
        same name with other content (epochs are trained again after an out-of-memory retry)."""
        dest = self.resume / "weights" / f"{sha}.pth"
        if sha in self.stored and dest.is_file():
            return
        if dest.is_file():
            if digest(dest) == sha:
                self.stored.add(sha)
                return
            discard(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        try:
            shutil.copy2(src, part)
            if digest(part) != sha:
                raise IOError("Drive checkpoint verification failed")
            os.replace(part, dest)
        except BaseException:
            discard(part)
            raise
        self.stored.add(sha)

    def save(self):
        with self.lock:
            generators = list(self.run_dir.glob("G_*.pth"))
            discriminators = list(self.run_dir.glob("D_*.pth"))
            if not generators or not discriminators:
                return
            # The pinned trainer saves only its latest G/D pair.
            pair = [max(generators, key=lambda p: p.stat().st_mtime_ns),
                    max(discriminators, key=lambda p: p.stat().st_mtime_ns)]
            before = [signature(p) for p in pair]
            if before == self.last_signature:
                return
            with tempfile.TemporaryDirectory(dir=self.run_dir.parent) as tmp:
                stage = Path(tmp)
                paths = pair + [self.run_dir / n for n in ("config.json", "model_info.json", "training_data.json")
                                if (self.run_dir / n).is_file()]
                for src in paths:
                    original = signature(src)
                    shutil.copy2(src, stage / src.name)
                    if signature(src) != original:
                        raise IOError("Checkpoint changed during backup; will retry")
                if [signature(p) for p in pair] != before:
                    raise IOError("Checkpoint pair changed during backup; will retry")
                epoch = validate_pair(stage)
                # TensorBoard logs support the trainer's existing checkpoint selection.
                if (self.run_dir / "eval").is_dir():
                    shutil.copytree(self.run_dir / "eval", stage / "eval")
                files = {str(p.relative_to(stage).as_posix()): digest(p)
                         for p in stage.rglob("*") if p.is_file()}
                # Saved epoch weights are finished files (the trainer writes each once): hash each once per session.
                weights, sources = {}, {}
                for src in sorted(self.run_dir.glob("*_*e_*s.pth")):
                    mark = signature(src)
                    if self.hashed.get(src.name, (None,))[0] != mark:
                        sha = digest(src)
                        if signature(src) != mark:
                            raise IOError("Checkpoint changed during backup; will retry")
                        self.hashed[src.name] = (mark, sha)
                    weights[src.name] = self.hashed[src.name][1]
                    sources[weights[src.name]] = src
                manifest = {"identity": self.identity, "epoch": epoch, "files": files, "weights": weights}
                self.resume.mkdir(parents=True, exist_ok=True)
                self.drop_failed()
                new = [sha for sha in sources if not (sha in self.stored and (self.resume / "weights" / f"{sha}.pth").is_file())]
                need = sum(p.stat().st_size for p in stage.rglob("*") if p.is_file())
                need += sum(sources[sha].stat().st_size for sha in new)
                self.make_room(need + BACKUP_MARGIN_BYTES)
                generation = self.resume / f"snapshot-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
                try:
                    for sha, src in sources.items():
                        self.store_weight(src, sha)
                    shutil.copytree(stage, generation)
                    for name, expected in files.items():
                        if digest(generation / name) != expected:
                            raise IOError("Drive checkpoint verification failed")
                    # Commit record written last. A torn JSON record is ignored on restore.
                    (generation / "complete.json").write_text(json.dumps(manifest), encoding="utf-8")
                except BaseException:
                    # A failed generation is removed at once: a full Drive is the usual cause, and it would stay full.
                    discard(generation)
                    raise
                self.last_signature = before
                # Two generations stay: the new one and the one this session knew was good before it (else the newest other).
                others = [g for g in self.committed() if g != generation]
                previous = self.good if self.good in others else (others[-1] if others else None)
                self.good = generation
                for old in others:
                    if old != previous:
                        discard(old)
                self.drop_failed(keep=generation)
                self.drop_unused_weights()
                print(f"Checkpoint backed up: epoch {epoch}")

    def restore(self):
        # Start from verified backups, not potentially torn local files after Ctrl-C.
        shutil.rmtree(self.run_dir, ignore_errors=True)
        self.good = None
        for record in sorted(self.resume.glob("snapshot-*/complete.json"), reverse=True):
            try:
                manifest = read_json(record)
                if manifest.get("identity") != self.identity:
                    continue
                with tempfile.TemporaryDirectory(dir=self.run_dir.parent) as tmp:
                    stage = Path(tmp)
                    for name, expected in manifest["files"].items():
                        rel = Path(name)
                        if rel.is_absolute() or ".." in rel.parts or "\\" in name:
                            raise ValueError("Unsafe backup path")
                        dest = stage / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(record.parent / rel, dest)
                        if digest(dest) != expected:
                            raise ValueError("Backup checksum mismatch")
                    # Generations written before 7 Dec 2026 carry their weights in "files" and have no "weights".
                    weights = manifest.get("weights", {})
                    for name, sha in weights.items():
                        if not re.fullmatch(r"[A-Za-z0-9_.-]+[.]pth", name) or (stage / name).exists():
                            raise ValueError("Unsafe backup path")
                        if not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
                            raise ValueError("Unsafe backup checksum")
                        shutil.copy2(self.resume / "weights" / f"{sha}.pth", stage / name)
                        if digest(stage / name) != sha:
                            raise ValueError("Backup checksum mismatch")
                    validate_pair(stage)
                    shutil.copytree(stage, self.run_dir)
                self.hashed = {name: (signature(self.run_dir / name), sha) for name, sha in weights.items()}
                self.stored.update(weights.values())
                self.good = record.parent
                print(f"Restored verified backup at epoch {manifest['epoch']}")
                self.last_signature = None
                return True
            except Exception as exc:
                shutil.rmtree(self.run_dir, ignore_errors=True)
                print(f"Skipping unusable backup: {exc}")
        print("No verified resume checkpoint; starting from the base model.")
        return False

    def loop(self, stop):
        while not stop.wait(BACKUP_SECONDS):
            try:
                self.save()
            except Exception as exc:
                print(f"Backup deferred: {exc}")


def train_once(job, dataset, runs, out, batch, backups, gpu_cache=True):
    job.check()
    shutil.rmtree(out, ignore_errors=True)
    job.try_write(state="training", step=1, steps=5, label="Cleaning & slicing audio",
                  epoch=0, epochs=job.epochs, batch_used=batch, eta_s=None, error=None)
    # "--name=": an id that starts with "-" must not be read as an option
    args = [PYTHON, "-u", TOOLS / "mimicore_train.py", f"--name={job.name}",
            "--dataset", dataset, "--runs", runs, "--out", out,
            "--epochs", job.epochs, "--batch", batch, "--basis", job.base, "--tools", TOOLS]
    if not gpu_cache:
        args.append("--no-gpu-cache")
    proc = subprocess.Popen(list(map(str, args)), cwd=APPLIO, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace", bufsize=1, start_new_session=True,
                            env={**os.environ, "PYTHONUNBUFFERED": "1", "MPLBACKEND": "Agg"})
    stop = threading.Event()
    monitor_errors = []

    def monitor():
        while not stop.wait(5):
            try:
                job.check()
            except Cancelled as exc:
                monitor_errors.append(exc)
                kill_tree(proc)
                return

    watcher = threading.Thread(target=monitor, daemon=True)
    backup_thread = threading.Thread(target=backups.loop, args=(stop,), daemon=True)
    watcher.start()
    backup_thread.start()
    tail = collections.deque(maxlen=60)
    oom = False
    start_epoch = start_time = None
    last_write = 0
    last_printed_epoch = -1
    try:
        for raw in proc.stdout:
            line = raw.rstrip()
            tail.append(line)
            oom = oom or any(token in line.lower() for token in OOM_TEXT)
            if line.startswith("@@"):
                try:
                    event = json.loads(line[2:])
                    if not isinstance(event, dict):
                        raise ValueError("Invalid progress event")
                    if "label" in event:
                        job.update(label=str(event["label"])[:300])
                    if "step" in event:
                        job.update(step=int(event["step"]), steps=int(event.get("of", 5)), eta_s=None)
                        print(f"Step {event['step']}/5: {event.get('label', '')}")
                    if "epoch" in event:
                        epoch = integer(event["epoch"], "progress epoch", 0, job.epochs)
                        now = time.monotonic()
                        if start_time is None:
                            start_epoch, start_time = epoch, now
                        elif epoch > start_epoch:
                            job.update(eta_s=max(0, int((now - start_time) * (job.epochs - epoch) / (epoch - start_epoch))))
                        job.update(epoch=epoch)
                        if epoch % 10 == 0 and epoch != last_printed_epoch:
                            print(f"Epoch {epoch}/{job.epochs}")
                            last_printed_epoch = epoch
                    if time.monotonic() - last_write > 20 or "step" in event:
                        job.try_write()
                        last_write = time.monotonic()
                except (ValueError, TypeError, KeyError) as exc:
                    print(f"Ignored malformed progress event: {exc}")
            elif "error" in line.lower() or "traceback" in line.lower():
                print(line)
        proc.wait()
    finally:
        stop.set()
        # Always kill descendants too, including after the wrapper exits.
        kill_tree(proc)
        proc.stdout.close()
        watcher.join()
        backup_thread.join()
        try:
            backups.save()
        except Exception as exc:
            print(f"Final backup unavailable; previous verified backup retained: {exc}")
    if monitor_errors:
        raise monitor_errors[0]
    job.check()
    if proc.returncode:
        job.update(log=list(tail)[-30:])
        return False, oom, "\n".join(tail)
    return True, False, ""


def train(job, vram):
    local, dataset, runs, out, resume, identity = prepare(job)
    sweep_resume(job)
    check_drive_space(job, resume)
    backups = Backups(runs / job.name, resume, identity)
    backups.restore()
    automatic = 16 if vram >= 14 else 12 if vram >= 11 else 8 if vram >= 7 else 4
    batch = job.batch or automatic
    saved = job.status.get("retry_batch")
    if saved is not None:
        batch = min(batch, integer(saved, "retry batch", 1, 128))
    # After an out-of-memory failure (in this run or an earlier one) the dataset also stays off the GPU: the trainer's GPU cache
    # takes the same memory at any batch size.
    gpu_cache = saved is None
    for attempt in range(MAX_OOM_RETRIES + 1):
        ok, oom, log = train_once(job, dataset, runs, out, batch, backups, gpu_cache)
        if ok:
            return out, resume
        if not oom or batch == 1:
            raise RuntimeError(log or "Training failed without diagnostic output")
        batch = max(1, batch // 2)
        gpu_cache = False
        job.write(retry_batch=batch, eta_s=None, label=f"GPU memory exhausted; reducing batch to {batch}")
        if attempt == MAX_OOM_RETRIES:
            raise RuntimeError(f"GPU memory remained insufficient after automatic retries. Rerun to try batch {batch}.\n{log}")
        print(f"GPU memory exhausted. Retrying with batch {batch}.")
        backups.restore()


def deliver(job, out):
    job.check()
    for name in ("voice.onnx", "index.npy", "meta.json"):
        path = out / name
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f"Export is incomplete: missing or empty {name}")
    read_json(out / "meta.json")
    validation = "import sys,onnx,numpy as np; from pathlib import Path; p=Path(sys.argv[1]); onnx.checker.check_model(str(p/'voice.onnx')); a=np.load(p/'index.npy',mmap_mode='r',allow_pickle=False); assert a.ndim==2 and a.size>0, 'Invalid voice index'"
    command([PYTHON, "-c", validation, out], job, timeout=300)
    job.write(state="uploading", label="Verifying and copying your voice to Drive", eta_s=None)
    archive = out.parent / "voice.tar"
    with tarfile.open(archive, "w") as tar:
        for path in sorted(out.rglob("*")):
            if path.is_symlink():
                raise RuntimeError("Unexpected symbolic link in voice export")
            if path.is_file():
                tar.add(path, arcname=path.relative_to(out).as_posix(), recursive=False)
    expected = digest(archive)
    destination = job.folder / "voice.tar"
    # Do not replace this app-created file: Mimicore depends on its Drive file ID.
    with archive.open("rb") as src, destination.open("r+b") as dst:
        dst.seek(0)
        while True:
            job.check()
            block = src.read(8 << 20)
            if not block:
                break
            dst.write(block)
        dst.truncate()
        dst.flush()
        os.fsync(dst.fileno())
    if destination.stat().st_size != archive.stat().st_size or digest(destination) != expected:
        raise IOError("Uploaded voice verification failed; recordings and backups were kept")
    job.check()
    # Not "done" yet: Colab's Drive mount uploads in the background, and Mimicore installs a done job at once. The voice is only
    # in this runtime's Drive cache until `finish` has flushed it; until then the checkpoints stay, so a rerun can copy it again.
    if not job.write(state="uploading", label="Copying your voice to Google Drive. Keep this tab open.", error=None, eta_s=None,
                     voice_bytes=archive.stat().st_size, voice_sha256=expected):
        raise Cancelled("Job was stopped before completion could be published.")


def finish(job):
    """Publish a delivered voice: wait until Google Drive really has it, then mark the job done (Mimicore installs it) and remove
    the checkpoints, which would otherwise fill the user's Drive. Raises when Drive cannot be reached again; the job then stays
    "uploading" and a rerun finishes it without training (main)."""
    from google.colab import drive
    drive.flush_and_unmount()  # returns once every pending write, the voice included, is in Drive
    drive.mount("/content/drive", force_remount=True, timeout_ms=120000)
    if not delivered(job):
        raise IOError("the voice in Google Drive does not match the one this notebook exported")
    job.check()
    if not job.write(state="done", label="Done", error=None, eta_s=0):
        raise Cancelled("Job was stopped before completion could be published.")
    discard(job.folder.parent / "_resume" / job.name)
    # No cleanup of unrelated jobs or recordings by default.
    if REMOVE_RECORDINGS_AFTER_SUCCESS and not job.spec.get("keep_files"):
        shutil.rmtree(job.folder / "recordings", ignore_errors=True)
    drive.flush_and_unmount()


def main():
    job = None
    stop = threading.Event()
    hb = None
    success = False
    try:
        job = find_job()
        job.check()
        hb = threading.Thread(target=heartbeat, args=(job, stop), daemon=True)
        hb.start()
        who = str(job.spec.get("name") or "your voice")
        if job.status.get("state") == "uploading" and delivered(job):
            # trained and copied by an earlier run that could not mark it done: only the last step is left
            banner(f"“{who}” is already trained. Finishing the copy to Google Drive. Keep this tab open.")
        else:
            banner(f"Training “{who}”. Keep this tab open.")
            vram = setup(job)
            out, _ = train(job, vram)
            deliver(job, out)
        success = True
    except Cancelled as exc:
        if job:
            with contextlib.suppress(Exception):
                job.write(state="cancelled", label="Cancelled", eta_s=None)
            with contextlib.suppress(Exception):
                drop_cancelled_backups(job)
        banner(str(exc), "#b45309")
    except KeyboardInterrupt:
        if job:
            with contextlib.suppress(Exception):
                job.write(state="failed", label="Interrupted; rerun to restore backup", error="Stopped from Colab", eta_s=None)
        banner("Interrupted. Rerun to restore the latest verified backup, if available.", "#b45309")
    except NotReady as exc:
        # not a failure: Mimicore would treat a failed job as finished while its upload carries on
        if job:
            with contextlib.suppress(Exception):
                job.write(state="waiting", label="Waiting for Colab", error=None, eta_s=None, log=[])
        banner(str(exc), "#b45309")
    except Exception as exc:
        traceback.print_exc()
        lines = [line for line in str(exc).splitlines() if line.strip()]
        message = lines[-1] if lines else type(exc).__name__
        if job:
            with contextlib.suppress(Exception):
                job.write(state="failed", label="Stopped", error=message[:500], log=lines[-30:], eta_s=None)
        banner(f"Training stopped: {message}. Fix the reported problem, then rerun. Verified backups are retained.", "#b91c1c")
    finally:
        stop.set()
        if hb:
            hb.join()
        with contextlib.suppress(Exception):
            import gc
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            gc.collect()
    if success:
        # Drive failures here must not change a trained job to failed, and must not release the runtime before Drive has the voice.
        try:
            finish(job)
        except Cancelled as exc:
            banner(str(exc), "#b45309")
            return
        except Exception as exc:
            banner(f"“{who}” is trained, but Colab could not finish copying it to Google Drive ({exc}). Keep this tab open and run this cell again: it finishes the copy without training again.", "#b45309")
            return
        banner(f"Done! “{who}” is ready for Mimicore to install.", "#059669")
        if RELEASE_GPU_AFTER_SUCCESS:
            try:
                from google.colab import runtime
                runtime.unassign()
            except Exception as exc:
                print(f"Voice is complete. Disconnect the runtime manually to release the GPU: {exc}")


def run_notebook():
    # Prevent two cells in this runtime from modifying the same training engine.
    # This does not lock another Colab runtime; run only one session per job.
    import fcntl
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / "session.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            banner("A training cell is already running in this runtime. Stop it before starting another.", "#b45309")
            return
        try:
            main()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__":
    run_notebook()
