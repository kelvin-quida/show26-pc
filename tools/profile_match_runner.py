"""Interactive full-match profiling runner for MLB The Show 26 PC (offline 1080p).

Collects:
- AnyKyty native telemetry (lock-stats, submit-stats, hitch-log, vram-profile,
  vram-stall, pipeline-stalls, videoout flip timing, trace waits/usleep, host report)
- Windows PerfMon PDH counters (Process, GPU Engine, GPU Process Memory) at ~1 Hz
- Per-thread Win32 CPU time (user/kernel) + thread descriptions every 3 s
- Optional scene markers ([M]), 20s ETW/WPR capture ([E], Admin), and
  20s AMD uProf assess capture ([U], Admin + AMDuProfCLI)

Pass --run-dir or set SHOW26_PROFILE_RUN_DIR to the prepared run folder.
Captures default to a temporary directory outside the checkout. Use --output-dir
to select a different parent directory outside the checkout.
"""

import argparse
import csv
from contextlib import redirect_stdout
import ctypes
from ctypes import wintypes as win
import datetime
import json
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import play26

IMAGE = "app-1080.exe"
REPO_ROOT = Path(__file__).resolve().parent.parent

TH32CS_SNAPTHREAD = 0x00000004
THREAD_QUERY_LIMITED_INFORMATION = 0x0800


class THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", win.DWORD),
        ("cntUsage", win.DWORD),
        ("th32ThreadID", win.DWORD),
        ("th32OwnerProcessID", win.DWORD),
        ("tpBasePri", win.LONG),
        ("tpDeltaPri", win.LONG),
        ("dwFlags", win.DWORD),
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", win.DWORD), ("dwHighDateTime", win.DWORD)]


def ft_to_us(ft: FILETIME) -> int:
    return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) // 10


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def find_uprof() -> str | None:
    found = shutil.which("AMDuProfCLI")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\AMD\AMDuProf\bin\AMDuProfCLI.exe"),
        Path(r"C:\Program Files (x86)\AMD\AMDuProf\bin\AMDuProfCLI.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def find_wpr() -> str | None:
    return shutil.which("wpr")


def snapshot_threads(pid: int) -> dict:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = (win.DWORD, win.DWORD)
    kernel32.CreateToolhelp32Snapshot.restype = win.HANDLE
    kernel32.Thread32First.argtypes = (win.HANDLE, ctypes.POINTER(THREADENTRY32))
    kernel32.Thread32Next.argtypes = (win.HANDLE, ctypes.POINTER(THREADENTRY32))
    kernel32.OpenThread.argtypes = (win.DWORD, win.BOOL, win.DWORD)
    kernel32.OpenThread.restype = win.HANDLE
    kernel32.GetThreadTimes.argtypes = (
        win.HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    )
    kernel32.CloseHandle.argtypes = (win.HANDLE,)
    get_desc = getattr(kernel32, "GetThreadDescription", None)
    if get_desc is not None:
        get_desc.argtypes = (win.HANDLE, ctypes.POINTER(ctypes.c_wchar_p))
        get_desc.restype = ctypes.c_long
        kernel32.LocalFree.argtypes = (ctypes.c_void_p,)

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if snap == win.HANDLE(-1).value or not snap:
        return {}
    result = {}
    te = THREADENTRY32()
    te.dwSize = ctypes.sizeof(THREADENTRY32)
    try:
        ok = kernel32.Thread32First(snap, ctypes.byref(te))
        while ok:
            if te.th32OwnerProcessID == pid:
                tid = int(te.th32ThreadID)
                h = kernel32.OpenThread(THREAD_QUERY_LIMITED_INFORMATION, False, tid)
                if h:
                    try:
                        c_ft, e_ft, k_ft, u_ft = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                        user_us = 0
                        kern_us = 0
                        if kernel32.GetThreadTimes(
                            h,
                            ctypes.byref(c_ft),
                            ctypes.byref(e_ft),
                            ctypes.byref(k_ft),
                            ctypes.byref(u_ft),
                        ):
                            user_us = ft_to_us(u_ft)
                            kern_us = ft_to_us(k_ft)
                        name = ""
                        if get_desc is not None:
                            desc = ctypes.c_wchar_p()
                            hr = get_desc(h, ctypes.byref(desc))
                            if hr >= 0 and desc.value:
                                name = desc.value
                            if desc:
                                kernel32.LocalFree(desc)
                        result[tid] = {
                            "tid": tid,
                            "name": name,
                            "pri": int(te.tpBasePri),
                            "user_us": user_us,
                            "kernel_us": kern_us,
                        }
                    finally:
                        kernel32.CloseHandle(h)
            ok = kernel32.Thread32Next(snap, ctypes.byref(te))
    finally:
        kernel32.CloseHandle(snap)
    return result


def perfmon_worker(pid: int, out_dir: Path, stop_event: threading.Event, out_csv: Path, thread_jsonl: Path):
    """Run PowerShell Get-Counter sampler (1 Hz) and Win32 thread sampler (3 s)."""
    stop_flag = out_dir / ".stop_perfmon"
    csv_path = str(out_csv).replace("'", "''")
    stop_path = str(stop_flag).replace("'", "''")
    ps_script = rf"""
$ErrorActionPreference = 'SilentlyContinue'
$pidVal = {pid}
$outPath = '{csv_path}'
$stopFlag = '{stop_path}'
$proc = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
if (-not $proc) {{ exit 0 }}
$headerWritten = $false
$t0 = [DateTime]::UtcNow
while ($true) {{
    if (Test-Path $stopFlag) {{ break }}
    if (-not (Get-Process -Id $pidVal -ErrorAction SilentlyContinue)) {{ break }}
    $paths = @(
        "\Process(app-1080)\% Processor Time",
        "\Process(app-1080)\% User Time",
        "\Process(app-1080)\% Privileged Time",
        "\Process(app-1080)\Private Bytes",
        "\Process(app-1080)\Working Set",
        "\Process(app-1080)\Working Set - Private",
        "\Process(app-1080)\Page Faults/sec",
        "\Process(app-1080)\Thread Count",
        "\Process(app-1080)\Handle Count",
        "\Process(app-1080)\IO Data Bytes/sec",
        "\Process(app-1080)\IO Read Bytes/sec",
        "\Process(app-1080)\IO Write Bytes/sec",
        "\GPU Process Memory(pid_${{pidVal}}_*)\Dedicated Usage",
        "\GPU Process Memory(pid_${{pidVal}}_*)\Shared Usage",
        "\GPU Process Memory(pid_${{pidVal}}_*)\Local Usage",
        "\GPU Process Memory(pid_${{pidVal}}_*)\Non Local Usage",
        "\GPU Engine(pid_${{pidVal}}_*)\Utilization Percentage"
    )
    $s = Get-Counter -Counter $paths -SampleInterval 1 -MaxSamples 1
    $elapsed = ([DateTime]::UtcNow - $t0).TotalSeconds
    $row = [ordered]@{{
        timestamp = ([DateTime]::UtcNow.ToString('o'))
        elapsed_s = [math]::Round($elapsed, 3)
        cpu_total = 0.0; cpu_user = 0.0; cpu_priv = 0.0
        private_bytes = 0; working_set = 0; ws_private = 0
        page_faults_s = 0.0; threads = 0; handles = 0
        io_data_s = 0.0; io_read_s = 0.0; io_write_s = 0.0
        gpu_dedicated = 0; gpu_shared = 0; gpu_local = 0; gpu_nonlocal = 0
        gpu_3d = 0.0; gpu_compute = 0.0; gpu_copy = 0.0; gpu_videodec = 0.0; gpu_other = 0.0
    }}
    foreach ($c in $s.CounterSamples) {{
        $p = $c.Path.ToLowerInvariant()
        $v = [double]$c.CookedValue
        if ($p -like '*\process(app-1080)\% processor time') {{ $row.cpu_total = [math]::Round($v, 2) }}
        elseif ($p -like '*\process(app-1080)\% user time') {{ $row.cpu_user = [math]::Round($v, 2) }}
        elseif ($p -like '*\process(app-1080)\% privileged time') {{ $row.cpu_priv = [math]::Round($v, 2) }}
        elseif ($p -like '*\process(app-1080)\private bytes') {{ $row.private_bytes = [int64]$v }}
        elseif ($p -like '*\process(app-1080)\working set - private') {{ $row.ws_private = [int64]$v }}
        elseif ($p -like '*\process(app-1080)\working set') {{ $row.working_set = [int64]$v }}
        elseif ($p -like '*\process(app-1080)\page faults/sec') {{ $row.page_faults_s = [math]::Round($v, 1) }}
        elseif ($p -like '*\process(app-1080)\thread count') {{ $row.threads = [int64]$v }}
        elseif ($p -like '*\process(app-1080)\handle count') {{ $row.handles = [int64]$v }}
        elseif ($p -like '*\process(app-1080)\io data bytes/sec') {{ $row.io_data_s = [math]::Round($v, 1) }}
        elseif ($p -like '*\process(app-1080)\io read bytes/sec') {{ $row.io_read_s = [math]::Round($v, 1) }}
        elseif ($p -like '*\process(app-1080)\io write bytes/sec') {{ $row.io_write_s = [math]::Round($v, 1) }}
        elseif ($p -like '*dedicated usage') {{ $row.gpu_dedicated += [int64]$v }}
        elseif ($p -like '*shared usage') {{ $row.gpu_shared += [int64]$v }}
        elseif ($p -like '*non local usage') {{ $row.gpu_nonlocal += [int64]$v }}
        elseif ($p -like '*local usage') {{ $row.gpu_local += [int64]$v }}
        elseif ($p -like '*\gpu engine(*utilization percentage') {{
            if ($p -like '*engtype_3d*') {{ $row.gpu_3d += $v }}
            elseif ($p -like '*engtype_compute*') {{ $row.gpu_compute += $v }}
            elseif ($p -like '*engtype_copy*') {{ $row.gpu_copy += $v }}
            elseif ($p -like '*engtype_videodecode*') {{ $row.gpu_videodec += $v }}
            else {{ $row.gpu_other += $v }}
        }}
    }}
    $row.gpu_3d = [math]::Round($row.gpu_3d, 2)
    $row.gpu_compute = [math]::Round($row.gpu_compute, 2)
    $row.gpu_copy = [math]::Round($row.gpu_copy, 2)
    $row.gpu_videodec = [math]::Round($row.gpu_videodec, 2)
    $row.gpu_other = [math]::Round($row.gpu_other, 2)
    $obj = [PSCustomObject]$row
    if (-not $headerWritten) {{
        $obj | Export-Csv -Path $outPath -NoTypeInformation -Encoding UTF8
        $headerWritten = $true
    }} else {{
        $obj | Export-Csv -Path $outPath -NoTypeInformation -Encoding UTF8 -Append
    }}
}}
"""
    ps_file = out_dir / "perfmon_sampler.ps1"
    ps_file.write_text(ps_script, encoding="utf-8-sig")
    ps_proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_file)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    t_start = time.monotonic()
    with thread_jsonl.open("w", encoding="utf-8") as tf:
        while not stop_event.is_set():
            snap = snapshot_threads(pid)
            if snap:
                rec = {"elapsed_s": round(time.monotonic() - t_start, 3), "threads": snap}
                tf.write(json.dumps(rec) + "\n")
                tf.flush()
            stop_event.wait(3.0)

    stop_flag.write_text("1", encoding="utf-8")
    try:
        ps_proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        ps_proc.kill()
    stop_flag.unlink(missing_ok=True)


def run_etw_capture(wpr_exe: str, out_dir: Path, index: int, elapsed_s: float, busy_flag: dict):
    etl_path = out_dir / f"match-etw-{index}.etl"
    try:
        print(f"\n[ETW #{index}] Iniciando captura WPR de 20s (t={elapsed_s:.1f}s)...", flush=True)
        r = subprocess.run(
            [wpr_exe, "-start", "CPU", "-start", "GPU", "-start", "VirtualAllocation", "-filemode"],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            print(f"[ETW #{index}] Falha ao iniciar WPR (rc={r.returncode}): {r.stderr.strip() or r.stdout.strip()}", flush=True)
            return
        time.sleep(20.0)
        r2 = subprocess.run([wpr_exe, "-stop", str(etl_path)], capture_output=True, text=True)
        if r2.returncode == 0 and etl_path.exists():
            mb = etl_path.stat().st_size / (1024 * 1024)
            print(f"[ETW #{index}] Captura salva: {etl_path} ({mb:.1f} MiB)", flush=True)
        else:
            print(f"[ETW #{index}] Falha ao finalizar WPR (rc={r2.returncode}): {r2.stderr.strip() or r2.stdout.strip()}", flush=True)
    finally:
        busy_flag["etw"] = False


def run_uprof_capture(uprof_exe: str, pid: int, out_dir: Path, index: int, elapsed_s: float, busy_flag: dict):
    cap_dir = out_dir / f"uprof-assess-{index}"
    try:
        print(f"\n[uProf #{index}] Coletando contadores PMU (assess) por 20s no PID {pid} (t={elapsed_s:.1f}s)...", flush=True)
        r = subprocess.run(
            [uprof_exe, "collect", "--config", "assess", "--pid", str(pid), "--duration", "20", "-o", str(cap_dir)],
            capture_output=True,
            text=True,
        )
        if r.returncode == 0:
            print(f"[uProf #{index}] Coleta concluida em: {cap_dir}", flush=True)
        else:
            print(f"[uProf #{index}] Falha (rc={r.returncode}): {r.stderr.strip() or r.stdout.strip()}", flush=True)
    finally:
        busy_flag["uprof"] = False


def build_telemetry_env(videoout_dir: Path) -> dict[str, str]:
    return {
        "KYTY_DIRECT_MEMORY_PAGES": "demand",
        "KYTY_LOCK_STATS": "1",
        "KYTY_LOCK_STATS_PERIOD": "10",
        "KYTY_SUBMIT_STATS": "1",
        "KYTY_HITCH_LOG": "1",
        "KYTY_HITCH_LOG_MS": "25",
        "KYTY_VRAM_PROFILE_SECONDS": "10",
        "KYTY_VRAM_STALL_TRACE": "1",
        "KYTY_PIPELINE_STALL_LOG_MS": "0",
        "KYTY_PIPELINE_COMPILE_AUDIT": "1",
        "APS5_VIDEOOUT_TELEMETRY_DIR": str(videoout_dir),
        "APS5_VIDEOOUT_FLIP_TIMING": "1:100000",
        "APS5_TRACE_WAITS": "1",
        "APS5_TRACE_USLEEP": "1",
        "APS5_LOG_TIMESTAMPS": "1",
        "ANYPS5_HOST_REPORT": "1",
    }


def main():
    parser = argparse.ArgumentParser(description="Interactive full-match profiler for MLB The Show 26 PC")
    parser.add_argument("--run-dir", help="Prepared run folder containing app-1080.exe")
    parser.add_argument("--output-dir", type=Path, default=Path(tempfile.gettempdir()) / "show26-profiling",
                        help="Parent folder for captures, outside the repository")
    parser.add_argument("--dry-run", action="store_true", help="Validate paths and tools without launching the game")
    args = parser.parse_args()

    run_dir = args.run_dir or os.environ.get("SHOW26_PROFILE_RUN_DIR")
    if not run_dir and sys.stdin.isatty() and not args.dry_run:
        run_dir = input("Pasta run preparada (contendo app-1080.exe): ").strip().strip('"')
    if not run_dir:
        parser.error("use --run-dir or set SHOW26_PROFILE_RUN_DIR")
    root = Path(run_dir).expanduser().resolve()
    exe_path = root / IMAGE
    if not exe_path.is_file():
        parser.error(f"executavel do jogo nao encontrado: {exe_path}")

    output_parent = args.output_dir.expanduser().resolve()
    if output_parent.is_relative_to(REPO_ROOT):
        parser.error("escolha uma pasta de captura fora do repositorio")

    admin = is_admin()
    wpr_exe = find_wpr()
    uprof_exe = find_uprof()

    with redirect_stdout(sys.stderr if args.dry_run else sys.stdout):
        env = play26.game_environment(root, local=False, guarded=False, render_height=1080)
    for k in ("VK_INSTANCE_LAYERS", "VK_LAYER_PATH", "VK_ADD_LAYER_PATH", "SHOW_TRACE", "SHOW_SPV"):
        env.pop(k, None)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = output_parent / f"profile-match-{stamp}"
    videoout_dir = out_dir / "videoout"
    telemetry_env = build_telemetry_env(videoout_dir)
    env.update(telemetry_env)

    if args.dry_run:
        info = {
            "dry_run": True,
            "root": str(root),
            "exe": str(exe_path),
            "output_dir_preview": str(out_dir),
            "is_admin": admin,
            "wpr": wpr_exe,
            "uprof": uprof_exe,
            "etw_hotkey_available": bool(admin and wpr_exe),
            "uprof_hotkey_available": bool(admin and uprof_exe),
            "telemetry_env": telemetry_env,
        }
        print(json.dumps(info, indent=2))
        return

    processes = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {IMAGE}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, errors="replace",
    )
    if processes.returncode:
        parser.error("nao foi possivel consultar os processos do Windows")
    if any(row and row[0].casefold() == IMAGE.casefold() for row in csv.reader(processes.stdout.splitlines())):
        parser.error(f"{IMAGE} ja esta em execucao. Feche o jogo antes do profiling.")

    output_parent.mkdir(parents=True, exist_ok=True)
    out_dir = Path(tempfile.mkdtemp(prefix=f"profile-match-{stamp}-", dir=output_parent))
    videoout_dir = out_dir / "videoout"
    telemetry_env = build_telemetry_env(videoout_dir)
    env.update(telemetry_env)
    videoout_dir.mkdir()

    (out_dir / "session_meta.json").write_text(
        json.dumps(
            {
                "started_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "root": str(root),
                "image": IMAGE,
                "is_admin": admin,
                "wpr": wpr_exe,
                "uprof": uprof_exe,
                "telemetry_env": telemetry_env,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    old_report = root / "anyps5-report.json"
    old_report_mtime = old_report.stat().st_mtime if old_report.exists() else 0.0

    print("=" * 68)
    print("  MLB The Show 26 PC - Profiling de Partida Completa (offline 1080p)")
    print("=" * 68)
    print(f"Pasta de saida: {out_dir}")
    print(f"Administrador : {'SIM' if admin else 'NAO'}")
    print(f"WPR (ETW)     : {'DISPONIVEL ([E])' if (admin and wpr_exe) else 'indisponivel (requer Admin)'}")
    print(f"AMD uProf CLI : {'DISPONIVEL ([U])' if (admin and uprof_exe) else ('nao instalado' if not uprof_exe else 'requer Admin')}")
    print("-" * 68)
    print("Teclas durante a partida (nesta janela):")
    print("  [M] Gravar marcador de cena em markers.jsonl (ex.: inicio da partida)")
    if admin and wpr_exe:
        print("  [E] Capturar 20s de ETW/WPR (CPU + GPU + VirtualAllocation)")
    if admin and uprof_exe:
        print("  [U] Capturar 20s de AMD uProf assess (IPC, branch, L1/L2/L3, stalls)")
    print("Para encerrar: feche a janela do jogo normalmente.")
    print("-" * 68, flush=True)

    proc = play26.start_game(root, "a", "offline", IMAGE, env, out_dir, 0, False, None)
    pid = proc.pid
    (out_dir / "game.pid").write_text(str(pid), encoding="utf-8")
    print(f"[profile] Jogo iniciado: PID={pid}", flush=True)

    stop_event = threading.Event()
    sampler_thread = threading.Thread(
        target=perfmon_worker,
        args=(pid, out_dir, stop_event, out_dir / "perfmon.csv", out_dir / "threads.jsonl"),
        daemon=True,
    )
    sampler_thread.start()

    markers_path = out_dir / "markers.jsonl"
    log_path = out_dir / "a-game.log"
    t0 = time.monotonic()
    marker_count = 0
    etw_count = 0
    uprof_count = 0
    busy = {"etw": False, "uprof": False}
    last_status = 0.0

    try:
        while proc.poll() is None:
            elapsed = time.monotonic() - t0
            if msvcrt.kbhit():
                ch = msvcrt.getwch().lower()
                if ch == "m":
                    marker_count += 1
                    rec = {
                        "marker": marker_count,
                        "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "elapsed_s": round(elapsed, 3),
                    }
                    with markers_path.open("a", encoding="utf-8") as mf:
                        mf.write(json.dumps(rec) + "\n")
                    print(f"\n[MARCADOR #{marker_count}] Registrado em t={elapsed:.1f}s", flush=True)
                elif ch == "e":
                    if admin and wpr_exe and not busy["etw"]:
                        etw_count += 1
                        busy["etw"] = True
                        threading.Thread(
                            target=run_etw_capture,
                            args=(wpr_exe, out_dir, etw_count, elapsed, busy),
                        ).start()
                    elif not (admin and wpr_exe):
                        print("\n[ETW] Indisponivel (execute o .bat como Administrador).", flush=True)
                    else:
                        print("\n[ETW] Ja existe uma captura WPR em andamento.", flush=True)
                elif ch == "u":
                    if admin and uprof_exe and not busy["uprof"]:
                        uprof_count += 1
                        busy["uprof"] = True
                        threading.Thread(
                            target=run_uprof_capture,
                            args=(uprof_exe, pid, out_dir, uprof_count, elapsed, busy),
                        ).start()
                    elif not uprof_exe:
                        print("\n[uProf] AMDuProfCLI nao encontrado.", flush=True)
                    elif not admin:
                        print("\n[uProf] Requer executar o .bat como Administrador.", flush=True)
                    else:
                        print("\n[uProf] Ja existe uma coleta uProf em andamento.", flush=True)

            if elapsed - last_status >= 10.0:
                last_status = elapsed
                log_mb = (log_path.stat().st_size / (1024 * 1024)) if log_path.exists() else 0.0
                print(f"[status] t={elapsed:6.1f}s | log={log_mb:5.2f} MiB | marcadores={marker_count} | ETW={etw_count} | uProf={uprof_count}", flush=True)

            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\n[profile] Interrompido pelo usuario; aguardando encerramento dos coletores...", flush=True)
    finally:
        stop_event.set()
        sampler_thread.join(timeout=12)

    elapsed_total = time.monotonic() - t0
    report_data = None
    report_copied = False
    if old_report.exists() and old_report.stat().st_mtime > old_report_mtime:
        dest_report = out_dir / "anyps5-report.json"
        shutil.copy2(old_report, dest_report)
        report_copied = True
        try:
            report_data = json.loads(dest_report.read_text(encoding="utf-8"))
        except Exception:
            report_data = None

    def size_of(path: Path) -> int:
        return path.stat().st_size if path.exists() else 0

    summary = {
        "output_dir": str(out_dir),
        "total_elapsed_s": round(elapsed_total, 2),
        "exit_code": proc.returncode,
        "markers": marker_count,
        "etw_captures": etw_count,
        "uprof_captures": uprof_count,
        "report_copied": report_copied,
        "files_bytes": {
            "a-game.log": size_of(log_path),
            "perfmon.csv": size_of(out_dir / "perfmon.csv"),
            "threads.jsonl": size_of(out_dir / "threads.jsonl"),
            "videoout.jsonl": size_of(videoout_dir / "videoout.jsonl"),
            "markers.jsonl": size_of(markers_path),
            "anyps5-report.json": size_of(out_dir / "anyps5-report.json"),
        },
    }
    if report_data and "run" in report_data:
        r = report_data["run"]
        summary["run"] = {
            "framesPresented": r.get("framesPresented"),
            "averageFps": r.get("averageFps"),
            "fpsWindowSeconds": r.get("fpsWindowSeconds"),
            "frameMs": r.get("frameMs"),
            "exit": r.get("exit"),
        }
    (out_dir / "session_result.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("\n" + "=" * 68)
    print("  RESUMO DA SESSAO DE PROFILING")
    print("=" * 68)
    print(f"Pasta gerada  : {out_dir}")
    print(f"Duracao total : {elapsed_total:.1f} s (exit code: {proc.returncode})")
    if "run" in summary:
        r = summary["run"]
        fm = r.get("frameMs") or {}
        print(f"Frames        : {r.get('framesPresented')} | FPS medio: {r.get('averageFps')}")
        print(f"Frame times   : p50={fm.get('p50')} ms | p90={fm.get('p90')} ms | p99={fm.get('p99')} ms")
    elif not report_copied:
        print("Aviso         : anyps5-report.json nao foi atualizado nesta execucao.")
    for name, b in summary["files_bytes"].items():
        if b > 0:
            print(f"  - {name:<20} {b / (1024 * 1024):6.2f} MiB ({b:,} bytes)")
    print(f"Marcadores    : {marker_count} | ETW: {etw_count} | uProf: {uprof_count}")
    print("=" * 68)
    return proc.returncode if proc.returncode is not None else 130


if __name__ == "__main__":
    sys.exit(main())
