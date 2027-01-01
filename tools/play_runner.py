"""Clean offline 1080p launcher for MLB The Show 26 PC without profiling overhead.

Syncs the latest built libSceAgcDriver.prx when newer, strips profiling/telemetry
environment variables, and launches via play26.game_environment / play26.start_game.
"""

import argparse
from contextlib import redirect_stdout
import csv
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import play26

IMAGE = "app-1080.exe"
BUILT_PRX = Path(r"C:\Show26\build\core\libs\libs\libSceAgcDriver.prx")
PROFILING_VARS = (
    "VK_INSTANCE_LAYERS",
    "VK_LAYER_PATH",
    "VK_ADD_LAYER_PATH",
    "SHOW_TRACE",
    "SHOW_SPV",
    "KYTY_PROFILE",
    "KYTY_LOCK_STATS",
    "KYTY_LOCK_STATS_PERIOD",
    "KYTY_SUBMIT_STATS",
    "KYTY_HITCH_LOG",
    "KYTY_HITCH_LOG_MS",
    "KYTY_VRAM_PROFILE_SECONDS",
    "KYTY_VRAM_STALL_TRACE",
    "KYTY_PIPELINE_STALL_LOG_MS",
    "KYTY_PIPELINE_COMPILE_AUDIT",
    "APS5_VIDEOOUT_TELEMETRY_DIR",
    "APS5_VIDEOOUT_FLIP_TIMING",
    "APS5_TRACE_WAITS",
    "APS5_TRACE_USLEEP",
    "ANYPS5_HOST_REPORT",
    "APS5_LOG_TIMESTAMPS",
)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def maybe_sync_prx(prx_dst: Path, allow_sync: bool, dry_run: bool) -> bool:
    if not allow_sync or not BUILT_PRX.is_file():
        return False
    dst_stat = prx_dst.stat() if prx_dst.is_file() else None
    src_stat = BUILT_PRX.stat()
    newer = dst_stat is None or (
        src_stat.st_mtime > dst_stat.st_mtime and (
            src_stat.st_size != dst_stat.st_size or sha256_of(BUILT_PRX) != sha256_of(prx_dst)
        )
    )
    if not newer:
        return False
    if not dry_run:
        prx_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(BUILT_PRX, prx_dst)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean offline 1080p launcher for MLB The Show 26 PC")
    parser.add_argument("--run-dir", help="Prepared run folder containing app-1080.exe")
    parser.add_argument("--dry-run", action="store_true", help="Validate paths and environment without launching")
    parser.add_argument("--no-sync", action="store_true", help="Do not copy newer libSceAgcDriver.prx from build dir")
    args = parser.parse_args()

    run_dir = args.run_dir or os.environ.get("SHOW26_RUN_DIR")
    if not run_dir and sys.stdin.isatty() and not args.dry_run:
        run_dir = input("Pasta run preparada (contendo app-1080.exe): ").strip().strip('"')
    if not run_dir:
        parser.error("use --run-dir or set SHOW26_RUN_DIR")

    root = Path(run_dir).expanduser().resolve()
    exe_path = root / IMAGE
    prx_path = root / "libs" / "libSceAgcDriver.prx"
    if not exe_path.is_file():
        parser.error(f"executavel do jogo nao encontrado: {exe_path}")
    if not prx_path.is_file() and (args.no_sync or not BUILT_PRX.is_file()):
        parser.error(f"modulo nao encontrado: {prx_path}")

    synced = maybe_sync_prx(prx_path, allow_sync=not args.no_sync, dry_run=args.dry_run)
    active_prx = BUILT_PRX if (synced and args.dry_run) else prx_path
    prx_hash = sha256_of(active_prx)

    with redirect_stdout(sys.stderr if args.dry_run else sys.stdout):
        env = play26.game_environment(root, local=False, guarded=False, render_height=1080)
    for key in PROFILING_VARS:
        env.pop(key, None)
    env["KYTY_DIRECT_MEMORY_PAGES"] = "demand"

    present_prof = [k for k in PROFILING_VARS if k in env]
    if args.dry_run:
        print(json.dumps({
            "dry_run": True,
            "root": str(root),
            "exe": str(exe_path),
            "prx_path": str(prx_path),
            "prx_sha256": prx_hash,
            "prx_synced": synced,
            "profiling_vars_present": present_prof,
            "kyty_direct_memory_pages": env.get("KYTY_DIRECT_MEMORY_PAGES"),
        }, indent=2))
        return 0

    processes = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {IMAGE}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, errors="replace",
    )
    if processes.returncode:
        parser.error("nao foi possivel consultar os processos do Windows")
    if any(row and row[0].casefold() == IMAGE.casefold() for row in csv.reader(processes.stdout.splitlines())):
        parser.error(f"{IMAGE} ja esta em execucao.")

    log_dir = Path(tempfile.gettempdir()) / "show26-play"
    log_dir.mkdir(parents=True, exist_ok=True)
    sync_note = " (atualizada do build)" if synced else ""
    print("=" * 68)
    print("  MLB The Show 26 PC - Offline 1080p (Sem Profiling)")
    print("=" * 68)
    print(f"Pasta run : {root}")
    print(f"Build PRX : {prx_hash[:12]}{sync_note}")
    print(f"Logs      : {log_dir}")
    print("=" * 68, flush=True)

    proc = play26.start_game(root, "a", "offline", IMAGE, env, log_dir, 0, False, None)
    return int(proc.wait() or 0)


if __name__ == "__main__":
    sys.exit(main())
