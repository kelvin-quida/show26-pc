"""Interactive full-match profiling runner for MLB The Show 26 PC (offline 1080p).

Collects:
- AnyKyty native telemetry (lock-stats, submit-stats, hitch-log, vram-profile,
  vram-stall, pipeline-stalls, videoout flip timing, trace waits/usleep, host report)
- Windows PerfMon PDH counters (Process, GPU Engine, GPU Process Memory) at ~1 Hz
- Per-thread Win32 CPU time (user/kernel) + thread descriptions every 3 s
- Optional scene markers ([M]), 20s ETW/WPR capture ([E], Admin),
  20s AMD uProf capture ([U], auto TBP 1ms + callstack when WSL2/Hyper-V or non-Admin),
  and AMD Radeon Developer Tool Suite RGP/RMV capture ([G] / [S], no Admin required)

Pass --run-dir or set SHOW26_PROFILE_RUN_DIR to override the adjacent test run.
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


def probe_uprof(uprof_exe: str | None) -> dict:
    info = {
        "exe": uprof_exe,
        "available": False,
        "version": None,
        "tbp_supported": False,
        "ebp_supported": False,
        "hypervisor_enabled": False,
        "hypervisor_vendor": None,
        "default_config": "tbp",
    }
    if not uprof_exe:
        return info
    admin = is_admin()
    try:
        r = subprocess.run(
            [uprof_exe, "info", "--system"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = (r.stdout or "") + "\n" + (r.stderr or "")
    except Exception:
        info["available"] = True
        info["tbp_supported"] = True
        return info

    for raw in output.splitlines():
        if ":" not in raw:
            continue
        k, v = raw.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if key == "version":
            info["version"] = val
        elif key == "tbp supported":
            info["tbp_supported"] = val.lower() == "yes"
        elif key == "ebp supported":
            info["ebp_supported"] = val.lower() == "yes"
        elif key == "hypervisor enabled":
            info["hypervisor_enabled"] = val.lower() == "yes"
        elif key == "hypervisor vendor":
            info["hypervisor_vendor"] = val

    if not info["tbp_supported"] and not info["ebp_supported"] and r.returncode != 0:
        # Still allow attempting TBP if CLI exists but info probe failed unexpectedly.
        info["available"] = True
        info["tbp_supported"] = True
    else:
        info["available"] = bool(info["tbp_supported"] or info["ebp_supported"])

    if admin and info["ebp_supported"] and not info["hypervisor_enabled"]:
        info["default_config"] = "assess"
    else:
        info["default_config"] = "tbp"
    return info


def find_rdts() -> dict:
    candidates: list[Path] = []
    env_dir = os.environ.get("SHOW26_RDTS_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    which_cli = shutil.which("RadeonDeveloperPanelCLI")
    if which_cli:
        candidates.append(Path(which_cli).resolve().parent)
    for base in (Path(r"C:\Program Files\AMD"), Path.home() / "Downloads"):
        if not base.is_dir():
            continue
        found = sorted(
            (p for p in base.glob("RadeonDeveloperToolSuite*") if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for p in found:
            candidates.append(p)
            try:
                for sub in p.iterdir():
                    if sub.is_dir() and sub.name.startswith("RadeonDeveloperToolSuite"):
                        candidates.append(sub)
            except OSError:
                pass

    seen: set[str] = set()
    rdts_dir: Path | None = None
    for cand in candidates:
        key = str(cand).lower()
        if key in seen:
            continue
        seen.add(key)
        if (cand / "RadeonDeveloperPanelCLI.exe").is_file():
            rdts_dir = cand.resolve()
            break

    if rdts_dir is None:
        return {
            "dir": None,
            "rdp_cli": None,
            "rgp_gui": None,
            "rmv_gui": None,
            "rga_cli": None,
            "available": False,
        }

    def pick(name: str) -> str | None:
        p = rdts_dir / name
        return str(p) if p.is_file() else None

    rdp_cli = pick("RadeonDeveloperPanelCLI.exe")
    return {
        "dir": str(rdts_dir),
        "rdp_cli": rdp_cli,
        "rgp_gui": pick("RadeonGPUProfiler.exe"),
        "rmv_gui": pick("RadeonMemoryVisualizer.exe"),
        "rga_cli": pick("rga.exe"),
        "available": bool(rdp_cli),
    }


def _running_process_names() -> set[str]:
    try:
        r = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
        )
        if r.returncode != 0:
            return set()
        return {row[0].casefold() for row in csv.reader(r.stdout.splitlines()) if row and row[0]}
    except Exception:
        return set()


class RdpSession:
    def __init__(
        self,
        rdp_cli: str,
        mode: str,
        out_dir: Path,
        *,
        process_filter: str = IMAGE,
        counter_collection: bool = True,
        sqtt_size: str = "high",
        instruction_tracing: bool = False,
    ):
        self.rdp_cli = rdp_cli
        self.mode = mode
        self.out_dir = out_dir
        self.process_filter = process_filter
        self.counter_collection = counter_collection
        self.sqtt_size = sqtt_size
        self.instruction_tracing = instruction_tracing
        self.rdp_dir = out_dir / "rdp"
        self.log_path = out_dir / "rdp.log"
        self.jsonl_path = out_dir / "rdp.jsonl"
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._ready_event = threading.Event()
        self._failed_event = threading.Event()
        self.active = False
        self.error: str | None = None
        self.capture_requests = 0
        self.snapshot_requests = 0
        self._last_capture_time = 0.0

    def _log_event(self, payload: dict) -> None:
        try:
            with self._lock:
                with self.jsonl_path.open("a", encoding="utf-8") as jf:
                    jf.write(json.dumps(payload) + "\n")
        except Exception:
            pass

    def _reader(self, stream) -> None:
        interesting = ("connected", "capture", "saved", ".rgp", ".rmv", "error", "failed")
        try:
            with self.log_path.open("a", encoding="utf-8") as lf:
                for raw in stream:
                    line = raw.rstrip("\r\n")
                    lf.write(line + "\n")
                    lf.flush()
                    low = line.lower()
                    if "capture api initialized successfully" in low:
                        self._ready_event.set()
                    elif "failed to initialize" in low or "failed to create router" in low:
                        self.error = line
                        self._failed_event.set()
                    if any(tok in low for tok in interesting) and "directx 9" not in low:
                        print(f"[RDP] {line}", flush=True)
        except Exception:
            pass

    def start(self, timeout_s: float = 6.0) -> bool:
        procs = _running_process_names()
        for conflict in ("radeondeveloperpanel.exe", "radeondeveloperpanelcli.exe"):
            if conflict in procs:
                self.error = f"{conflict} ja esta em execucao (feche o Radeon Developer Panel antes)"
                return False

        self.rdp_dir.mkdir(parents=True, exist_ok=True)
        cmd = [self.rdp_cli, "-m", self.mode, "-p", self.process_filter]
        if self.mode == "profiling":
            if self.counter_collection:
                cmd.append("--rgp-counter-collection")
            if self.instruction_tracing:
                cmd.append("--rgp-instruction-tracing")
            cmd.extend(["--rgp-sqtt-buffer-size", self.sqtt_size])

        try:
            self.proc = subprocess.Popen(
                cmd,
                cwd=str(self.rdp_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception as exc:
            self.error = str(exc)
            return False

        self._reader_thread = threading.Thread(target=self._reader, args=(self.proc.stdout,), daemon=True)
        self._reader_thread.start()

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._ready_event.is_set():
                self.active = True
                return True
            if self._failed_event.is_set() or self.proc.poll() is not None:
                if not self.error:
                    self.error = f"RadeonDeveloperPanelCLI encerrou prematuramente (rc={self.proc.returncode})"
                self.stop()
                return False
            time.sleep(0.1)

        if self.proc.poll() is None:
            self.error = f"timeout ({timeout_s:.1f}s) aguardando Capture API do RadeonDeveloperPanelCLI"
        self.stop()
        return False

    def trigger_capture(self, elapsed_s: float, trigger: str = "hotkey") -> bool:
        if not self.active or self.proc is None or self.proc.poll() is not None or self.proc.stdin is None:
            return False
        try:
            with self._lock:
                self.proc.stdin.write("c\n")
                self.proc.stdin.flush()
                self.capture_requests += 1
                self._last_capture_time = time.monotonic()
                n = self.capture_requests
            label = "RGP" if self.mode == "profiling" else "RMV"
            print(f"\n[{label} #{n}] Captura disparada em t={elapsed_s:.1f}s (gatilho={trigger})", flush=True)
            self._log_event(
                {
                    "event": "capture",
                    "index": n,
                    "mode": self.mode,
                    "trigger": trigger,
                    "elapsed_s": round(elapsed_s, 3),
                    "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
            )
            return True
        except Exception as exc:
            print(f"\n[RDP] Falha ao disparar captura: {exc}", flush=True)
            return False

    def trigger_snapshot(self, elapsed_s: float, name: str = "") -> bool:
        if not self.active or self.proc is None or self.proc.poll() is not None or self.proc.stdin is None:
            return False
        cmd_line = f"s {name}\n" if name else "s\n"
        try:
            with self._lock:
                self.proc.stdin.write(cmd_line)
                self.proc.stdin.flush()
                self.snapshot_requests += 1
                n = self.snapshot_requests
            print(f"\n[RMV snapshot #{n}] '{name or 'default'}' em t={elapsed_s:.1f}s", flush=True)
            self._log_event(
                {
                    "event": "snapshot",
                    "index": n,
                    "name": name,
                    "elapsed_s": round(elapsed_s, 3),
                    "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
            )
            return True
        except Exception as exc:
            print(f"\n[RDP] Falha ao gravar snapshot RMV: {exc}", flush=True)
            return False

    def artifacts(self) -> list[dict]:
        if not self.rdp_dir.is_dir():
            return []
        found = []
        for p in sorted(self.rdp_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in (".rgp", ".rmv"):
                found.append({"name": p.name, "path": str(p), "bytes": p.stat().st_size})
        return found

    def stop(self) -> None:
        if self.proc is None:
            return
        since_cap = time.monotonic() - self._last_capture_time
        if self.active and self.capture_requests > 0 and since_cap < 2.0:
            time.sleep(max(0.0, 2.0 - since_cap))
        self.active = False
        try:
            if self.proc.poll() is None and self.proc.stdin is not None:
                try:
                    self.proc.stdin.write("q\n")
                    self.proc.stdin.flush()
                except Exception:
                    pass
                try:
                    self.proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
        finally:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except Exception:
                pass
            if self._reader_thread is not None:
                self._reader_thread.join(timeout=2.0)
            self.proc = None


def parse_uprof_top_hotspots(report_csv: Path, limit: int = 8) -> dict:
    result = {"functions": [], "modules": [], "threads": []}
    if not report_csv.is_file():
        return result
    try:
        text = report_csv.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return result

    section = None
    skip_header = False
    for row in csv.reader(text.splitlines()):
        if not row:
            section = None
            skip_header = False
            continue
        first = row[0].strip()
        upper = first.upper()
        if upper.startswith("10 HOTTEST FUNCTIONS"):
            section = "functions"
            skip_header = True
            continue
        if upper.startswith("10 HOTTEST MODULES"):
            section = "modules"
            skip_header = True
            continue
        if upper.startswith("10 HOTTEST THREADS"):
            section = "threads"
            skip_header = True
            continue
        if section is None:
            continue
        if skip_header:
            skip_header = False
            continue
        if upper.startswith("ALL PROCESSES") or upper.startswith("10 HOTTEST "):
            section = None
            continue
        if len(result[section]) >= limit:
            continue
        if section == "functions" and len(row) >= 3:
            result["functions"].append({"function": first, "cpu_time": row[1].strip(), "module": row[2].strip()})
        elif section == "modules" and len(row) >= 2:
            result["modules"].append({"module": first, "cpu_time": row[1].strip()})
        elif section == "threads" and len(row) >= 3:
            result["threads"].append({"thread": first, "cpu_time": row[1].strip(), "tid": row[2].strip()})
    return result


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


def run_uprof_capture(
    uprof_exe: str,
    pid: int,
    out_dir: Path,
    root: Path,
    index: int,
    elapsed_s: float,
    busy_flag: dict,
    *,
    config: str = "tbp",
    duration_s: int = 20,
    interval_ms: int = 1,
    callstack: bool = True,
    trigger: str = "hotkey",
    sessions_out: list | None = None,
) -> dict:
    def build_collect_cmd(cfg: str, cap_path: Path) -> list[str]:
        cmd = [uprof_exe, "collect", "--config", cfg]
        if callstack and cfg in ("tbp", "hotspots"):
            cmd.append("-g")
        if cfg == "tbp" and interval_ms >= 1:
            cmd.extend(["-t", str(interval_ms)])
        cmd.extend(["--pid", str(pid), "--duration", str(duration_s), "-o", str(cap_path)])
        return cmd

    record = {
        "index": index,
        "trigger": trigger,
        "started_elapsed_s": round(elapsed_s, 3),
        "requested_config": config,
        "config": config,
        "duration_s": duration_s,
        "interval_ms": interval_ms if config == "tbp" else None,
        "callstack": bool(callstack and config in ("tbp", "hotspots")),
        "cap_dir": None,
        "collect_rc": None,
        "report_rc": None,
        "report_csv": None,
        "fallback_used": False,
        "error": None,
        "top_hotspots": {"functions": [], "modules": [], "threads": []},
    }
    try:
        cfg = config
        cap_dir = out_dir / f"uprof-{cfg}-{index}"
        record["cap_dir"] = str(cap_dir)
        cs_label = "on" if (callstack and cfg in ("tbp", "hotspots")) else "off"
        iv_label = f"{interval_ms}ms, " if cfg == "tbp" else ""
        print(
            f"\n[uProf #{index}] Coletando {cfg} ({iv_label}callstack={cs_label}) "
            f"por {duration_s}s no PID {pid} (t={elapsed_s:.1f}s, gatilho={trigger})...",
            flush=True,
        )
        r = subprocess.run(
            build_collect_cmd(cfg, cap_dir),
            capture_output=True,
            text=True,
            timeout=duration_s + 45,
        )
        combined = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()
        if r.returncode != 0 and cfg != "tbp" and any(
            tok in combined.lower() for tok in ("wsl2", "tbp", "access denied", "hypervisor", "administrator")
        ):
            print(
                f"[uProf #{index}] '{cfg}' indisponivel ({combined.splitlines()[0] if combined else f'rc={r.returncode}'}); "
                f"usando fallback automatico 'tbp' ({interval_ms}ms, callstack={'on' if callstack else 'off'})...",
                flush=True,
            )
            cfg = "tbp"
            cap_dir = out_dir / f"uprof-tbp-{index}"
            record["config"] = cfg
            record["interval_ms"] = interval_ms
            record["callstack"] = bool(callstack)
            record["cap_dir"] = str(cap_dir)
            record["fallback_used"] = True
            r = subprocess.run(
                build_collect_cmd(cfg, cap_dir),
                capture_output=True,
                text=True,
                timeout=duration_s + 45,
            )
            combined = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()

        record["collect_rc"] = r.returncode
        if r.returncode != 0:
            record["error"] = combined[:500]
            print(f"[uProf #{index}] Falha na coleta (rc={r.returncode}): {combined[:300]}", flush=True)
            return record

        print(f"[uProf #{index}] Coleta concluida; gerando relatorio CSV...", flush=True)
        libs_dir = root / "libs"
        report_cmd = [uprof_exe, "report", "-i", str(cap_dir), "--detail", "--show-percentage"]
        r_rep = None
        if libs_dir.is_dir():
            r_rep = subprocess.run(
                [*report_cmd, "--symbol-path", str(libs_dir)],
                capture_output=True,
                text=True,
                timeout=120,
            )
        if r_rep is None or r_rep.returncode != 0:
            r_rep = subprocess.run(
                report_cmd,
                capture_output=True,
                text=True,
                timeout=120,
            )
        record["report_rc"] = r_rep.returncode
        report_csv = cap_dir / "report.csv"
        if r_rep.returncode == 0 and report_csv.is_file():
            record["report_csv"] = str(report_csv)
            top = parse_uprof_top_hotspots(report_csv, limit=8)
            record["top_hotspots"] = top
            print(f"[uProf #{index}] Relatorio salvo: {report_csv}", flush=True)
            if top["modules"]:
                mods = ", ".join(f"{Path(m['module']).name or m['module']} ({m['cpu_time']})" for m in top["modules"][:5])
                print(f"[uProf #{index}] Top modulos : {mods}", flush=True)
            if top["functions"]:
                funcs = ", ".join(f"{f['function']} ({f['cpu_time']})" for f in top["functions"][:5])
                print(f"[uProf #{index}] Top funcoes : {funcs}", flush=True)
        else:
            err = ((r_rep.stderr or "") + "\n" + (r_rep.stdout or "")).strip()
            record["error"] = err[:500]
            print(f"[uProf #{index}] Coleta salva em {cap_dir}, mas report falhou (rc={r_rep.returncode}): {err[:250]}", flush=True)
        return record
    except Exception as exc:
        record["error"] = str(exc)
        print(f"[uProf #{index}] Erro inesperado: {exc}", flush=True)
        return record
    finally:
        uprof_log = out_dir / "uprof.jsonl"
        try:
            with uprof_log.open("a", encoding="utf-8") as uf:
                uf.write(json.dumps(record) + "\n")
        except Exception:
            pass
        if sessions_out is not None:
            sessions_out.append(record)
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
    test_root = REPO_ROOT.parent / "test"
    local_run = test_root / "show26" / "run"
    local_setup = (local_run / IMAGE).is_file()
    default_output = Path(tempfile.gettempdir()) / "show26-profiling"
    if local_setup:
        default_output = test_root / "profiling"
    parser = argparse.ArgumentParser(description="Interactive full-match profiler for MLB The Show 26 PC")
    parser.add_argument("--run-dir", help="Prepared run folder containing app-1080.exe")
    parser.add_argument("--output-dir", type=Path, default=default_output,
                        help="Parent folder for captures, outside the repository")
    parser.add_argument("--dry-run", action="store_true", help="Validate paths and tools without launching the game")
    parser.add_argument(
        "--uprof-config",
        choices=["auto", "tbp", "hotspots", "assess", "assess_ext", "cpi", "branch", "data_access", "inst_access"],
        default=os.environ.get("SHOW26_UPROF_CONFIG", "auto"),
        help="AMD uProf collect profile (default: auto -> tbp on WSL2/non-Admin)",
    )
    parser.add_argument(
        "--uprof-duration",
        type=int,
        default=int(os.environ.get("SHOW26_UPROF_DURATION", "20")),
        help="AMD uProf capture duration in seconds (default: 20)",
    )
    parser.add_argument(
        "--uprof-interval",
        type=int,
        default=int(os.environ.get("SHOW26_UPROF_INTERVAL", "1")),
        help="AMD uProf TBP sampling interval in ms (default: 1)",
    )
    parser.add_argument(
        "--uprof-no-callstack",
        action="store_true",
        help="Disable AMD uProf call stack sampling (-g)",
    )
    parser.add_argument(
        "--uprof-auto",
        nargs="?",
        const=120,
        type=int,
        default=None,
        help="Automatically trigger one AMD uProf capture after N seconds (default 120 if flag passed without value)",
    )
    parser.add_argument(
        "--rdp",
        choices=["auto", "off", "profiling", "memory"],
        default=os.environ.get("SHOW26_RDP_MODE", "off"),
        help="AMD Radeon Developer Panel CLI mode (default: off; use Show26-Profile-RGP.bat or --rdp profiling for .rgp)",
    )
    parser.add_argument(
        "--rgp-sqtt-size",
        choices=["minimum", "low", "default", "high", "maximum"],
        default="high",
        help="RGP SQTT buffer size (default: high)",
    )
    parser.add_argument(
        "--rgp-no-counters",
        action="store_true",
        help="Disable RGP hardware counter collection",
    )
    parser.add_argument(
        "--rgp-instruction-tracing",
        action="store_true",
        help="Enable RGP instruction-level shader tracing",
    )
    parser.add_argument(
        "--rgp-auto",
        nargs="?",
        const=150,
        type=int,
        default=None,
        help="Automatically trigger one RGP/RMV capture after N seconds (default 150 if flag passed without value)",
    )
    args = parser.parse_args()

    run_dir = args.run_dir or os.environ.get("SHOW26_PROFILE_RUN_DIR")
    if not run_dir and local_setup:
        run_dir = local_run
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
    uprof_info = probe_uprof(uprof_exe)
    uprof_available = bool(uprof_info.get("available"))
    uprof_config = uprof_info["default_config"] if args.uprof_config == "auto" else args.uprof_config
    uprof_callstack = not args.uprof_no_callstack
    uprof_auto_delay = args.uprof_auto
    if uprof_auto_delay is None:
        env_auto = os.environ.get("SHOW26_UPROF_AUTO", "").strip()
        if env_auto.isdigit():
            uprof_auto_delay = int(env_auto)
    rdts = find_rdts()
    rdp_mode = ("profiling" if rdts["available"] else "off") if args.rdp == "auto" else args.rdp
    rdp_enabled = bool(rdp_mode != "off" and rdts["available"])
    rgp_counters = not args.rgp_no_counters
    rgp_auto_delay = args.rgp_auto
    if rgp_auto_delay is None:
        env_rgp_auto = os.environ.get("SHOW26_RGP_AUTO", "").strip()
        if env_rgp_auto.isdigit():
            rgp_auto_delay = int(env_rgp_auto)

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
            "uprof_hotkey_available": uprof_available,
            "uprof_config": uprof_config,
            "uprof_duration_s": args.uprof_duration,
            "uprof_interval_ms": args.uprof_interval,
            "uprof_callstack": uprof_callstack,
            "uprof_auto_delay_s": uprof_auto_delay,
            "uprof_info": uprof_info,
            "rdts": rdts,
            "rdp_mode": rdp_mode,
            "rdp_hotkey_available": rdp_enabled,
            "rgp_sqtt_size": args.rgp_sqtt_size,
            "rgp_counters": rgp_counters,
            "rgp_instruction_tracing": args.rgp_instruction_tracing,
            "rgp_auto_delay_s": rgp_auto_delay,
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
                "uprof_info": uprof_info,
                "uprof_config": uprof_config,
                "uprof_duration_s": args.uprof_duration,
                "uprof_interval_ms": args.uprof_interval,
                "uprof_callstack": uprof_callstack,
                "uprof_auto_delay_s": uprof_auto_delay,
                "rdts": rdts,
                "rdp_mode": rdp_mode,
                "rgp_sqtt_size": args.rgp_sqtt_size,
                "rgp_counters": rgp_counters,
                "rgp_instruction_tracing": args.rgp_instruction_tracing,
                "rgp_auto_delay_s": rgp_auto_delay,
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
    uprof_desc = (
        f"DISPONIVEL ([U] - {uprof_config}"
        f"{f' {args.uprof_interval}ms' if uprof_config == 'tbp' else ''}"
        f"{' + callstack' if (uprof_callstack and uprof_config in ('tbp', 'hotspots')) else ''}"
        f", {args.uprof_duration}s, relatorio CSV automatico)"
        if uprof_available
        else "nao instalado"
    )
    if rdp_enabled:
        if rdp_mode == "profiling":
            rdp_desc = (
                f"DISPONIVEL ([G] - RGP profiling, SQTT={args.rgp_sqtt_size}, "
                f"counters={'on' if rgp_counters else 'off'}"
                f"{', inst-trace=on' if args.rgp_instruction_tracing else ''})"
            )
        else:
            rdp_desc = "DISPONIVEL ([G] captura / [S] snapshot - RMV memory)"
    elif rdp_mode == "off":
        if rdts["available"]:
            rdp_desc = "desativado por padrao (use Show26-Profile-RGP.bat ou --rdp profiling)"
        else:
            rdp_desc = "desativado (--rdp off)"
    else:
        rdp_desc = "nao encontrado"
    print(f"WPR (ETW)     : {'DISPONIVEL ([E])' if (admin and wpr_exe) else 'indisponivel (requer Admin)'}")
    print(f"AMD uProf CLI : {uprof_desc}")
    print(f"Radeon DevTool: {rdp_desc}")
    print("-" * 68)
    print("Teclas durante a partida (nesta janela):")
    print("  [M] Gravar marcador de cena em markers.jsonl (ex.: inicio da partida)")
    if admin and wpr_exe:
        print("  [E] Capturar 20s de ETW/WPR (CPU + GPU + VirtualAllocation)")
    if uprof_available:
        print(f"  [U] Capturar {args.uprof_duration}s de AMD uProf ({uprof_config}) + relatorio CSV")
        if uprof_auto_delay is not None:
            print(f"  [auto] Captura AMD uProf sera disparada automaticamente em t={uprof_auto_delay}s")
    if rdp_enabled:
        print(f"  [G] Capturar frame GPU via Radeon Developer Panel ({'.rgp' if rdp_mode == 'profiling' else '.rmv'})")
        if rdp_mode == "memory":
            print("  [S] Gravar snapshot RMV de memoria VRAM")
        if rgp_auto_delay is not None:
            print(f"  [auto] Captura {'RGP' if rdp_mode == 'profiling' else 'RMV'} sera disparada automaticamente em t={rgp_auto_delay}s")
    print("Para encerrar: feche a janela do jogo normalmente.")
    print("-" * 68, flush=True)

    rdp_session: RdpSession | None = None
    if rdp_enabled:
        rdp_session = RdpSession(
            rdts["rdp_cli"],
            rdp_mode,
            out_dir,
            process_filter=IMAGE,
            counter_collection=rgp_counters,
            sqtt_size=args.rgp_sqtt_size,
            instruction_tracing=args.rgp_instruction_tracing,
        )
        if rdp_session.start():
            print(f"[RDP] RadeonDeveloperPanelCLI pronto (modo={rdp_mode}, saida={rdp_session.rdp_dir})", flush=True)
        else:
            print(f"[RDP] Aviso: nao foi possivel iniciar RadeonDeveloperPanelCLI ({rdp_session.error}); seguindo sem RGP/RMV.", flush=True)
            rdp_session = None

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
    rdp_count = 0
    uprof_auto_fired = False
    rgp_auto_fired = False
    uprof_threads: list[threading.Thread] = []
    uprof_sessions: list[dict] = []
    busy = {"etw": False, "uprof": False}
    last_status = 0.0

    def launch_uprof(trigger: str):
        nonlocal uprof_count
        uprof_count += 1
        busy["uprof"] = True
        t = threading.Thread(
            target=run_uprof_capture,
            args=(uprof_exe, pid, out_dir, root, uprof_count, elapsed, busy),
            kwargs={
                "config": uprof_config,
                "duration_s": args.uprof_duration,
                "interval_ms": args.uprof_interval,
                "callstack": uprof_callstack,
                "trigger": trigger,
                "sessions_out": uprof_sessions,
            },
        )
        uprof_threads.append(t)
        t.start()

    try:
        while proc.poll() is None:
            elapsed = time.monotonic() - t0
            if (
                uprof_auto_delay is not None
                and not uprof_auto_fired
                and elapsed >= uprof_auto_delay
                and uprof_available
                and not busy["uprof"]
            ):
                uprof_auto_fired = True
                launch_uprof("auto")
            if (
                rgp_auto_delay is not None
                and not rgp_auto_fired
                and elapsed >= rgp_auto_delay
                and rdp_session is not None
                and rdp_session.active
            ):
                rgp_auto_fired = True
                if rdp_session.trigger_capture(elapsed, trigger="auto"):
                    rdp_count += 1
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
                    if uprof_available and not busy["uprof"]:
                        launch_uprof("hotkey")
                    elif not uprof_available:
                        print("\n[uProf] AMDuProfCLI nao encontrado.", flush=True)
                    else:
                        print("\n[uProf] Ja existe uma coleta uProf em andamento.", flush=True)
                elif ch == "g":
                    if rdp_session is not None and rdp_session.active:
                        if rdp_session.trigger_capture(elapsed, trigger="hotkey"):
                            rdp_count += 1
                    else:
                        print("\n[RDP] RadeonDeveloperPanelCLI nao esta ativo nesta sessao.", flush=True)
                elif ch == "s" and rdp_mode == "memory":
                    if rdp_session is not None and rdp_session.active:
                        rdp_session.trigger_snapshot(elapsed, name=f"t{int(elapsed)}s")
                    else:
                        print("\n[RDP] RadeonDeveloperPanelCLI nao esta ativo nesta sessao.", flush=True)

            if elapsed - last_status >= 10.0:
                last_status = elapsed
                log_mb = (log_path.stat().st_size / (1024 * 1024)) if log_path.exists() else 0.0
                print(
                    f"[status] t={elapsed:6.1f}s | log={log_mb:5.2f} MiB | "
                    f"marcadores={marker_count} | ETW={etw_count} | uProf={uprof_count} | RGP/RMV={rdp_count}",
                    flush=True,
                )

            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\n[profile] Interrompido pelo usuario; aguardando encerramento dos coletores...", flush=True)
    finally:
        stop_event.set()
        sampler_thread.join(timeout=12)
        alive_uprof = [t for t in uprof_threads if t.is_alive()]
        if alive_uprof:
            print("[profile] Aguardando finalizacao do relatorio AMD uProf...", flush=True)
            for t in alive_uprof:
                t.join(timeout=60)
        rdp_artifacts: list[dict] = []
        if rdp_session is not None:
            rdp_session.stop()
            rdp_artifacts = rdp_session.artifacts()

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
        "uprof_config": uprof_config,
        "uprof_sessions": uprof_sessions,
        "rdp_mode": rdp_mode,
        "rdp_captures": rdp_count,
        "rdp_artifacts": rdp_artifacts,
        "report_copied": report_copied,
        "files_bytes": {
            "a-game.log": size_of(log_path),
            "perfmon.csv": size_of(out_dir / "perfmon.csv"),
            "threads.jsonl": size_of(out_dir / "threads.jsonl"),
            "videoout.jsonl": size_of(videoout_dir / "videoout.jsonl"),
            "markers.jsonl": size_of(markers_path),
            "uprof.jsonl": size_of(out_dir / "uprof.jsonl"),
            "rdp.log": size_of(out_dir / "rdp.log"),
            "rdp.jsonl": size_of(out_dir / "rdp.jsonl"),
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
    print(f"Marcadores    : {marker_count} | ETW: {etw_count} | uProf: {uprof_count} | RGP/RMV: {rdp_count}")
    for art in rdp_artifacts:
        print(f"  - {art['name']:<32} {art['bytes'] / (1024 * 1024):6.2f} MiB -> {art['path']}")
        viewer = rdts["rgp_gui"] if art["name"].lower().endswith(".rgp") else rdts["rmv_gui"]
        if viewer:
            print(f"    Abrir: \"{viewer}\" \"{art['path']}\"")
    print("=" * 68)
    return proc.returncode if proc.returncode is not None else 130


if __name__ == "__main__":
    sys.exit(main())
