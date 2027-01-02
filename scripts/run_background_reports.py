#!/usr/bin/env python3
"""One-command background HeatLoss pipeline (settings -> model -> reports).

Two host modes:
  * nice3point (default) - background Revit via Nice3point test host
    (DirectShapeSnapshot.Tests.exe --treenode-filter ...): no fullscreen Revit
    window, no modal dialogs, Revit is started and closed by the test host.
  * bridge - the heatloss.run_background_reports command inside a running
    Revit through RevitBridge (requires the bridge addin + opened document).

Both modes write the same JSON status file and the same four DOCX reports.
Exit code: 0 on status=succeeded, 1 on failed/timeout.

Examples:
  python scripts/run_background_reports.py ^
      --mode nice3point ^
      --rvt "D:\\Projects\\_testdata\\ТестыОВ\\tags\\case.rvt" ^
      --export-dir "D:\\Projects\\_testdata\\ТестыОВ\\tags\\reports" ^
      --settings "{\"climateCity\":\"Алейск\",\"tin\":19.1,\"buildingPurpose\":\"Living\"}"

  python scripts/run_background_reports.py --mode bridge --rvt ... --open-if-needed
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

BRIDGE_URL = os.environ.get("REVIT_BRIDGE_URL", "ws://127.0.0.1:17871/bridge")
BRIDGE_TOKEN = os.environ.get("REVIT_BRIDGE_TOKEN", "")
REVIT_CANDIDATES = [
    os.environ.get("REVIT_EXE", ""),
    r"C:\Program Files\Autodesk\Revit 2024\Revit.exe",
    r"C:\Program Files\Autodesk\Revit 2025\Revit.exe",
]
DEFAULT_TESTS_EXE = os.path.join(
    os.environ.get("HL_REPO", r"D:\Projects\03-heating\HeatLossRevit4"),
    "DirectShapeSnapshot", "Tests", "bin", "Debug.R24", "DirectShapeSnapshot.Tests.exe")
NICE3POINT_FILTER = "/*/*/BackgroundReportsRevitTests/*"


def _ws(msg_type, payload=None, timeout=30):
    import websocket

    ws = websocket.create_connection(BRIDGE_URL, timeout=min(int(timeout), 10))
    try:
        ws.settimeout(timeout)
        ws.send(json.dumps({"v": 1, "id": "hello", "type": "hello",
                            "payload": {"token": BRIDGE_TOKEN}}))
        ready = json.loads(ws.recv())
        if ready.get("type") != "ready":
            raise RuntimeError("bridge hello failed: %r" % (ready,))
        ws.send(json.dumps({"v": 1, "id": "1", "type": msg_type,
                            "payload": payload or {}}))
        return json.loads(ws.recv())
    finally:
        ws.close()


def _call(command, args=None, timeout=60):
    resp = _ws("call", {"command": command, "args": args or {}}, timeout=timeout)
    if resp.get("type") == "call.error":
        err = resp.get("payload") or {}
        raise RuntimeError("bridge error [%s]: %s" % (err.get("code"), err.get("message")))
    return resp.get("payload") or {}


def _ping(timeout=5):
    try:
        return _ws("ping", {}, timeout=timeout).get("type") == "pong"
    except Exception:
        return False


def _wait_bridge(seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _ping(5):
            return True
        time.sleep(2)
    return False


def _launch_revit():
    exe = next((c for c in REVIT_CANDIDATES if c and os.path.isfile(c)), None)
    if not exe:
        raise RuntimeError("Revit.exe not found (checked REVIT_EXE / Program Files)")
    subprocess.Popen([exe])


def _same_path(a, b):
    if not a or not b:
        return False
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _load_settings(text):
    if not text:
        return None
    if os.path.isfile(text):
        with open(text, "r", encoding="utf-8") as handle:
            return json.load(handle)
    return json.loads(text)


def _read_status(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return None


def _print_final(status):
    reports = status.get("reports") or {}
    for key, info in reports.items():
        if isinstance(info, dict) and info.get("ok"):
            path = info.get("path") or info.get("form") or ""
            print("  %s: %s" % (key, path), flush=True)
    print("SUCCEEDED: status=succeeded", flush=True)


def _run_nice3point(args, export_dir, status_path, call_args):
    """Background Revit through the Nice3point test host (no GUI window)."""
    tests_exe = args.tests_exe or DEFAULT_TESTS_EXE
    if not os.path.isfile(tests_exe):
        print("Tests exe not found: %s (build Debug.R24 or pass --tests-exe)" % tests_exe,
              file=sys.stderr)
        return 1
    env = os.environ.copy()
    env["HL_TEST_SAVE_RVT"] = "0"
    env["HL_BG_RVT"] = os.path.abspath(args.rvt)
    env["HL_BG_EXPORT_DIR"] = export_dir
    env["HL_BG_STATUS_FILE"] = status_path
    env["HL_BG_PHASES"] = ",".join(call_args["phases"])
    if call_args.get("reports"):
        env["HL_BG_REPORTS"] = ",".join(call_args["reports"])
    if call_args.get("snapshotPath"):
        env["HL_BG_SNAPSHOT"] = call_args["snapshotPath"]
    if call_args.get("arRvtPath"):
        env["HL_BG_AR_RVT"] = call_args["arRvtPath"]
    if call_args.get("settings"):
        env["HL_BG_SETTINGS_JSON"] = json.dumps(call_args["settings"], ensure_ascii=False)
    if args.work_dir:
        env["HL_BG_WORK_DIR"] = os.path.abspath(args.work_dir)
    if args.keep_work:
        env["HL_BG_KEEP_WORK"] = "1"
    if args.require_background:
        env["HL_REQUIRE_BG_RVT"] = "1"

    print("Starting background Revit (Nice3point host): phases=%s status=%s" % (
        ",".join(call_args["phases"]), status_path), flush=True)
    proc = subprocess.Popen(
        [tests_exe, "--treenode-filter", NICE3POINT_FILTER],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        universal_newlines=True, encoding="utf-8", errors="replace")
    output_tail = []
    deadline = time.time() + args.timeout
    last_stage = None
    status = None
    while proc.poll() is None and time.time() < deadline:
        status = _read_status(status_path)
        if status:
            stage = status.get("stage")
            if stage != last_stage:
                last_stage = stage
                print("  stage: %s" % stage, flush=True)
        time.sleep(1)
    if proc.poll() is None:
        proc.kill()
        print("Timeout waiting for %s" % status_path, file=sys.stderr)
        return 1
    out = proc.stdout.read() if proc.stdout else ""
    if args.verbose:
        print(out, flush=True)
    else:
        output_tail = [l for l in out.splitlines() if l.strip()][-12:]
    status = _read_status(status_path)
    if status and status.get("status") == "succeeded" and proc.returncode == 0:
        _print_final(status)
        return 0
    state = status.get("status") if status else "no-status"
    print("FAILED: host exit=%s status=%s error=%s" % (
        proc.returncode, state, (status or {}).get("error")), file=sys.stderr)
    if status:
        for line in (status.get("diagnostics") or [])[-20:]:
            print("  " + str(line), file=sys.stderr)
    for line in output_tail:
        print("  " + line, file=sys.stderr)
    return 1


def _run_bridge(args, rvt, export_dir, status_path, call_args):
    try:
        import websocket  # noqa: F401
    except Exception as exc:  # pragma: no cover
        print("websocket-client is required: %s" % exc, file=sys.stderr)
        return 2
    if not _ping(5):
        if not args.launch_revit:
            print("RevitBridge is unreachable at %s. Start Revit with the bridge addin "
                  "(or add --launch-revit), or use --mode nice3point." % BRIDGE_URL,
                  file=sys.stderr)
            return 1
        _launch_revit()
        if not _wait_bridge(args.launch_wait):
            print("RevitBridge did not start within %d s" % args.launch_wait, file=sys.stderr)
            return 1

    if rvt:
        if not os.path.isfile(rvt):
            print("Model file not found: %s" % rvt, file=sys.stderr)
            return 1
        info = _call("revit.doc_info", {}, timeout=60).get("result") or {}
        current = info.get("path") or ""
        if not info.get("open") or not _same_path(current, rvt):
            if not args.open_if_needed:
                print("Active document is not the requested .rvt. "
                      "Open it first or pass --open-if-needed.", file=sys.stderr)
                return 1
            print("Opening %s ..." % rvt, flush=True)
            _call("revit.open_document", {"path": rvt, "detach": False, "audit": False}, timeout=600)

    print("Starting heatloss.run_background_reports: phases=%s status=%s" % (
        ",".join(call_args["phases"]), status_path), flush=True)
    result = _call("heatloss.run_background_reports", call_args, timeout=60)
    command_result = result.get("result")
    status_value = command_result.get("result") if isinstance(command_result, dict) else command_result
    if status_value != "Succeeded":
        print("Command did not start: %s" % json.dumps(result, ensure_ascii=False), file=sys.stderr)
        return 1

    deadline = time.time() + args.timeout
    last_stage = None
    while time.time() < deadline:
        status = _read_status(status_path)
        if status:
            stage = status.get("stage")
            if stage != last_stage:
                last_stage = stage
                print("  stage: %s" % stage, flush=True)
            state = status.get("status")
            if state in ("succeeded", "failed"):
                if state == "succeeded":
                    _print_final(status)
                    print("SUCCEEDED: %s" % status_path, flush=True)
                    return 0
                print("FAILED: %s" % status.get("error"), file=sys.stderr)
                for line in (status.get("diagnostics") or [])[-20:]:
                    print("  " + str(line), file=sys.stderr)
                return 1
        time.sleep(1)

    print("Timeout waiting for %s" % status_path, file=sys.stderr)
    return 1


def main():
    parser = argparse.ArgumentParser(description="Run HeatLoss background pipeline")
    parser.add_argument("--mode", choices=["nice3point", "bridge"], default="nice3point",
                        help="Host: nice3point (background Revit test host, default) or bridge")
    parser.add_argument("--rvt", help="Source .rvt model path")
    parser.add_argument("--export-dir", help="Reports output directory")
    parser.add_argument("--status-file", help="JSON status path (default %%TEMP%%/hl_background_reports_status.json)")
    parser.add_argument("--phases", default="settings,model,reports",
                        help="Comma separated phases: settings,model,reports (default all)")
    parser.add_argument("--reports", default="",
                        help="Comma separated reports: heatloss,infiltration,passport (default all)")
    parser.add_argument("--snapshot", help="Explicit AR snapshot JSON")
    parser.add_argument("--ar-rvt", help="Source AR .rvt to scan when project has no snapshot")
    parser.add_argument("--settings", help="JSON string or file with settings patch")
    parser.add_argument("--tests-exe", help="nice3point: DirectShapeSnapshot.Tests.exe path")
    parser.add_argument("--work-dir", help="nice3point: directory for the working copy")
    parser.add_argument("--keep-work", action="store_true",
                        help="nice3point: keep the working copy after the run")
    parser.add_argument("--require-background", action="store_true",
                        help="nice3point: fail when the test host does not run the pipeline")
    parser.add_argument("--open-if-needed", action="store_true",
                        help="bridge: open --rvt through bridge if another document is active")
    parser.add_argument("--launch-revit", action="store_true",
                        help="bridge: launch Revit 2024/2025 when bridge is unreachable")
    parser.add_argument("--launch-wait", type=int, default=180)
    parser.add_argument("--timeout", type=int, default=1800, help="Seconds to wait for completion")
    parser.add_argument("--verbose", action="store_true", help="nice3point: print full host output")
    args = parser.parse_args()

    rvt = os.path.abspath(args.rvt) if args.rvt else None
    if args.mode == "nice3point" and not rvt:
        print("--rvt is required for --mode nice3point", file=sys.stderr)
        return 1
    if args.mode == "bridge" and rvt and not os.path.isfile(rvt):
        print("Model file not found: %s" % rvt, file=sys.stderr)
        return 1

    export_dir = args.export_dir
    if not export_dir:
        base = os.path.dirname(rvt) if rvt else os.getcwd()
        export_dir = os.path.join(base, "reports")
    status_path = args.status_file or os.path.join(tempfile.gettempdir(),
                                                   "hl_background_reports_status.json")
    status_path = os.path.abspath(status_path)
    if os.path.exists(status_path):
        try:
            os.remove(status_path)
        except OSError:
            pass

    phases = [p.strip() for p in args.phases.split(",") if p.strip()]
    call_args = {
        "exportDir": os.path.abspath(export_dir),
        "statusPath": status_path,
        "phases": phases,
    }
    if args.reports:
        call_args["reports"] = [r.strip() for r in args.reports.split(",") if r.strip()]
    if args.snapshot:
        call_args["snapshotPath"] = os.path.abspath(args.snapshot)
    if args.ar_rvt:
        call_args["arRvtPath"] = os.path.abspath(args.ar_rvt)
    patch = _load_settings(args.settings)
    if patch:
        call_args["settings"] = patch

    if args.mode == "nice3point":
        return _run_nice3point(args, os.path.abspath(export_dir), status_path, call_args)
    return _run_bridge(args, rvt, os.path.abspath(export_dir), status_path, call_args)


if __name__ == "__main__":
    sys.exit(main())
