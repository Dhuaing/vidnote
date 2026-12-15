"""Measure two prewarmed local faster-whisper workers on WAV fixtures.

Run from the repository root:
    .venv/Scripts/python scripts/benchmark_asr_workers.py

The benchmark is local-only. It never calls a cloud provider or reads credentials.
"""

from __future__ import annotations

import ctypes
import multiprocessing as mp
import sys
import time
import wave
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

WARMUP_WAV = ROOT / "data/media/7593256179241979539.wav"
BENCH_WAV = ROOT / "data/media/7617145332837867263.wav"
MODEL_CACHE = ROOT / "data/cache/models"
ROUNDS = 2


def _working_set_mb() -> float:
    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ProcessMemoryCounters),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(
        kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.WorkingSetSize / (1024 * 1024)


def _duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wav:
        return wav.getnframes() / wav.getframerate()


def _worker(ready_queue, start_barrier, results_queue) -> None:
    import threading

    from faster_whisper import WhisperModel

    from vidnote.extract.asr import _decode_wav

    peak = [_working_set_mb()]
    stopping = threading.Event()

    def sample_memory() -> None:
        while not stopping.is_set():
            peak[0] = max(peak[0], _working_set_mb())
            stopping.wait(0.1)

    sampler = threading.Thread(target=sample_memory, daemon=True)
    sampler.start()
    started = time.perf_counter()
    try:
        model = WhisperModel(
            "small",
            device="cpu",
            compute_type="int8",
            cpu_threads=1,
            num_workers=1,
            download_root=str(MODEL_CACHE),
        )
        warm_audio = _decode_wav(WARMUP_WAV)
        warm_segments, _ = model.transcribe(warm_audio, language="zh", vad_filter=True)
        list(warm_segments)
        ready_queue.put(("ready", time.perf_counter() - started, _working_set_mb()))

        audio = _decode_wav(BENCH_WAV)
        for round_index in range(ROUNDS):
            start_barrier.wait(timeout=600)
            wall_start = time.perf_counter()
            cpu_start = time.process_time()
            segments, _ = model.transcribe(audio, language="zh", vad_filter=True)
            text = "".join(segment.text for segment in segments)
            results_queue.put(
                {
                    "round": round_index + 1,
                    "pid": mp.current_process().pid,
                    "wall_seconds": time.perf_counter() - wall_start,
                    "cpu_seconds": time.process_time() - cpu_start,
                    "transcript_chars": len(text),
                    "working_set_mb": _working_set_mb(),
                    "peak_working_set_mb": peak[0],
                }
            )
    except BaseException as exc:
        ready_queue.put(("error", type(exc).__name__, str(exc)))
        raise
    finally:
        stopping.set()
        sampler.join(timeout=1)


def main() -> int:
    if sys.platform != "win32":
        raise SystemExit("This script measures Windows worker working sets.")
    for path in (WARMUP_WAV, BENCH_WAV):
        if not path.is_file():
            raise SystemExit(f"Missing local WAV sample: {path}")

    context = mp.get_context("spawn")
    ready_queue = context.Queue()
    results_queue = context.Queue()
    start_barrier = context.Barrier(3)
    processes = [
        context.Process(target=_worker, args=(ready_queue, start_barrier, results_queue))
        for _ in range(2)
    ]

    try:
        for process in processes:
            process.start()
            status = ready_queue.get(timeout=600)
            print("WORKER", status, flush=True)
            if status[0] != "ready":
                return 1

        duration = _duration(BENCH_WAV)
        for round_index in range(ROUNDS):
            wall_start = time.perf_counter()
            start_barrier.wait(timeout=600)
            batch = [results_queue.get(timeout=600) for _ in processes]
            print(
                {
                    "round": round_index + 1,
                    "audio_seconds_per_worker": duration,
                    "wall_seconds": time.perf_counter() - wall_start,
                    "workers": batch,
                },
                flush=True,
            )
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)
        for channel in (ready_queue, results_queue):
            channel.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
