"""Run one function in an isolated 'spawn' worker process with a time limit.

The worker installs the network guard (appending to logs/network_guard_workers.log) before doing anything.
On timeout the process is terminated, so a hostile input cannot hang the pipeline.
Any entry script that reaches this code MUST use an `if __name__ == "__main__":` guard (Windows spawn).
"""
from __future__ import annotations

import multiprocessing as mp
from pathlib import Path
from typing import Any, Callable


def _init(cfg: dict) -> None:
    from stage1 import netguard
    from stage1.logging_setup import setup_logging

    if cfg["ocr"].get("network_guard", True):
        netguard.install(Path(cfg["paths"]["log_dir"]) / "network_guard_workers.log", reset=False)
    setup_logging(cfg["logging"]["level"], cfg["logging"]["third_party_level"])


class WorkerTimeout(Exception):
    pass


def run_isolated(fn: Callable, args: tuple, timeout_s: float, cfg: dict, use_worker: bool = True) -> Any:
    """fn(*args) in a fresh worker process; raises WorkerTimeout if it exceeds timeout_s."""
    if not use_worker:
        return fn(*args)
    pool = mp.get_context("spawn").Pool(1, initializer=_init, initargs=(cfg,))
    try:
        pool.apply_async(int, (0,)).get(timeout=120)          # start-up is not counted
        try:
            return pool.apply_async(fn, args).get(timeout=timeout_s)
        except mp.TimeoutError as e:
            raise WorkerTimeout() from e
    finally:
        pool.terminate()
        pool.join()
