"""
VitalSync Digital Twin Backend (Flask)
Supports:
  1. Live ESP32-S2 + AD8232 ECG acquisition over USB Serial (Windows .NET SerialPort
     or optional pyserial) and HTTP /api/ingest.
  2. Real-time R-peak BPM extraction & 50 Hz notch noise comparison on the 200 Hz stream.
  3. Dual-AI Root-Cause Disambiguation Simulator using:
       - data_pipeline.feature_engineering.ICUTelemetryPipeline
       - models.root_cause_engine.RootCauseDisambiguationEngine
"""

import csv
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Deque, Dict, List, Optional, Tuple

from flask import Flask, jsonify, render_template, request, send_from_directory

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from data_pipeline.ecg_analytics import ECGAnalyticsEngine
from data_pipeline.feature_engineering import ICUTelemetryPipeline
from models.root_cause_engine import RootCauseDisambiguationEngine, SystemState

app = Flask(__name__, template_folder="templates", static_folder="static")

SCENARIO_PROFILES: Dict[str, Dict[str, Any]] = {
    "nominal": {
        "label": "Nominal Operation",
        "hr": 74.0,
        "sbp": 120.0,
        "dbp": 80.0,
        "spo2": 98.4,
        "rr": 16.0,
        "pressure_offset": 0.1,
        "motor_current_ma": 340.0,
    },
    "equipment_fault": {
        "label": "Loose Breathing Tube / Valve Leak",
        "hr": 76.0,
        "sbp": 118.0,
        "dbp": 79.0,
        "spo2": 97.9,
        "rr": 16.5,
        "pressure_offset": -6.5,
        "motor_current_ma": 495.0,
    },
    "clinical_crisis": {
        "label": "Acute Clinical Deterioration (Shock/Hypoxia)",
        "hr": 124.0,
        "sbp": 86.0,
        "dbp": 56.0,
        "spo2": 87.5,
        "rr": 27.0,
        "pressure_offset": 0.2,
        "motor_current_ma": 344.0,
    },
    "asynchrony": {
        "label": "Patient-Ventilator Asynchrony",
        "hr": 116.0,
        "sbp": 94.0,
        "dbp": 62.0,
        "spo2": 89.5,
        "rr": 29.0,
        "pressure_offset": 8.2,
        "motor_current_ma": 465.0,
    },
}


def list_serial_ports() -> List[str]:
    """Lists available COM ports using pyserial if installed, else Windows .NET SerialPort."""
    try:
        import serial.tools.list_ports  # type: ignore

        return sorted(p.device for p in serial.tools.list_ports.comports())
    except Exception:
        pass

    if os.name == "nt":
        try:
            out = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "[System.IO.Ports.SerialPort]::GetPortNames()",
                ],
                text=True,
                timeout=3,
            )
            ports = [line.strip() for line in out.splitlines() if line.strip()]
            return sorted(set(ports))
        except Exception:
            return []
    return []


def compute_composite_risk(features: Dict[str, float], spo2: float, rr: float) -> float:
    """Deterministic clinical risk heuristic [0.0, 1.0] for pre-ONNX UI demonstration."""
    shock_index = features["3_shock_index"]
    si_score = max(0.0, min(1.0, (shock_index - 0.65) / 0.55))
    spo2_score = max(0.0, min(1.0, (96.0 - spo2) / 9.0))
    rr_score = max(0.0, min(1.0, (rr - 20.0) / 12.0))
    risk = (0.45 * si_score) + (0.40 * spo2_score) + (0.15 * rr_score)
    return round(max(0.05, min(0.98, risk)), 3)


def generate_ecg_pair(phase: float, elapsed_s: float) -> Tuple[float, float]:
    """
    Generates (raw_with_50hz_hum, clean_filtered) P-QRS-T samples scaled to 12-bit ADC [0..4095].
    """
    t = phase % 1.0
    p_wave = 140.0 * math.exp(-((t - 0.16) / 0.03) ** 2)
    q_wave = -180.0 * math.exp(-((t - 0.28) / 0.012) ** 2)
    r_wave = 1150.0 * math.exp(-((t - 0.31) / 0.014) ** 2)
    s_wave = -310.0 * math.exp(-((t - 0.34) / 0.014) ** 2)
    t_wave = 260.0 * math.exp(-((t - 0.52) / 0.045) ** 2)

    clean = 2048.0 + p_wave + q_wave + r_wave + s_wave + t_wave + random.uniform(-12.0, 12.0)
    mains_50hz = 210.0 * math.sin(2.0 * math.pi * 50.0 * elapsed_s)
    raw = clean + mains_50hz + random.uniform(-15.0, 15.0)

    clean_clamped = max(0.0, min(4095.0, round(clean, 1)))
    raw_clamped = max(0.0, min(4095.0, round(raw, 1)))
    return raw_clamped, clean_clamped


class DigitalTwinState:
    """Thread-safe hardware ECG + dual-AI simulation state store."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pipeline = ICUTelemetryPipeline(window_size=15)
        self.engine = RootCauseDisambiguationEngine(pressure_threshold=2.0, risk_threshold=0.60)

        # Simulator state (Tab 2)
        self.scenario = "nominal"
        self.manual_overrides: Dict[str, float] = {}
        self.dispatch_log: Deque[Dict[str, Any]] = deque(maxlen=15)
        self.last_logged_state: Optional[SystemState] = None
        self.suppressed_false_alarms = 0

        # Hardware ECG state (Tab 1)
        self.demo_lead_off = False
        self.demo_artifact = False
        self.hw_ecg_raw_queue: Deque[float] = deque(maxlen=400)
        self.hw_ecg_filt_queue: Deque[float] = deque(maxlen=400)
        self.hw_leads_off = False
        self.hw_last_packet_ts = 0.0
        self.hw_sample_count = 0
        self.hw_source_label = "DEMO_ECG_PREVIEW"
        self.hw_analytics = ECGAnalyticsEngine(sample_rate_hz=200.0)
        self.demo_analytics = ECGAnalyticsEngine(sample_rate_hz=200.0)

        # CSV session recording state
        self.recordings_dir = os.path.join(REPO_ROOT, "data", "ecg_recordings")
        self.recording_active = False
        self.recording_filename: Optional[str] = None
        self.recording_file: Any = None
        self.recording_writer: Any = None
        self.recording_rows = 0

        # Serial reader worker state
        self.serial_port: Optional[str] = None
        self.serial_baud = 115200
        self.serial_status = "DISCONNECTED"
        self.serial_error: Optional[str] = None
        self.serial_stop_event = threading.Event()
        self.serial_thread: Optional[threading.Thread] = None
        self.serial_proc: Optional[subprocess.Popen] = None

        self.start_time = time.time()
        self.last_tick_time = self.start_time
        self.ecg_phase = 0.0
        self.demo_sample_clock = 0.0

        # Pre-warm Demo ECG analytics with 4 seconds (800 samples @ 200 Hz) for realistic initial HRV/SQI
        for _ in range(800):
            self.demo_sample_clock += 0.005
            prewarm_hr = 74.0 + 2.5 * math.sin(2.0 * math.pi * 0.2 * self.demo_sample_clock)
            self.ecg_phase = (self.ecg_phase + (prewarm_hr / 60.0) * 0.005) % 1.0
            r_v, f_v = generate_ecg_pair(self.ecg_phase, self.demo_sample_clock)
            self.demo_analytics.push_sample(self.demo_sample_clock, r_v, f_v, False)

        for _ in range(15):
            self.pipeline.process_telemetry_point(
                hr=74.0, sbp=120.0, dbp=80.0, spo2=98.4, rr=16.0, u_in=45.0, airway_pressure=18.5
            )
        self._append_log(
            SystemState.NOMINAL,
            "None",
            False,
            "Simulation engine initialized. Dual-track telemetry nominal.",
        )

    def _append_log(self, state: SystemState, target: str, audible: bool, message: str) -> None:
        self.dispatch_log.appendleft(
            {
                "timestamp": datetime.now().strftime("%H:%M:%S"),
                "state": state.value,
                "target": target,
                "audible": audible,
                "message": message,
            }
        )

    def set_scenario(self, scenario_name: str, overrides: Optional[Dict[str, float]] = None) -> None:
        with self.lock:
            if scenario_name in SCENARIO_PROFILES:
                self.scenario = scenario_name
                self.manual_overrides = {}
                prof = SCENARIO_PROFILES[scenario_name]
                for _ in range(10):
                    self.pipeline.process_telemetry_point(
                        hr=prof["hr"],
                        sbp=prof["sbp"],
                        dbp=prof["dbp"],
                        spo2=prof["spo2"],
                        rr=prof["rr"],
                        u_in=45.0,
                        airway_pressure=max(4.0, 18.5 + prof["pressure_offset"]),
                    )
            if overrides:
                self.manual_overrides.update(overrides)

    def set_demo_lead_off(self, lead_off: bool) -> None:
        with self.lock:
            self.demo_lead_off = bool(lead_off)

    def set_demo_artifact(self, artifact: bool) -> None:
        with self.lock:
            self.demo_artifact = bool(artifact)

    def _write_csv_row(
        self,
        source: str,
        leads_off: bool,
        raw_val: float,
        filt_val: float,
        metrics: Dict[str, Any],
    ) -> None:
        if not self.recording_active or self.recording_writer is None:
            return
        self.recording_writer.writerow(
            [
                datetime.now().isoformat(timespec="milliseconds"),
                source,
                leads_off,
                round(raw_val, 2),
                round(filt_val, 2),
                metrics.get("bpm") or "",
                metrics.get("sdnn_ms") or "",
                metrics.get("rmssd_ms") or "",
                metrics.get("sqi_pct"),
                metrics.get("sqi_label"),
                metrics.get("notch_attenuation_db"),
            ]
        )
        self.recording_rows += 1

    def start_recording(self) -> Dict[str, Any]:
        with self.lock:
            if self.recording_active:
                return {"filename": self.recording_filename, "rows": self.recording_rows}
            os.makedirs(self.recordings_dir, exist_ok=True)
            fname = f"ecg_session_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            fpath = os.path.join(self.recordings_dir, fname)
            self.recording_file = open(fpath, "w", newline="", encoding="utf-8")
            self.recording_writer = csv.writer(self.recording_file)
            self.recording_writer.writerow(
                [
                    "timestamp_iso",
                    "source",
                    "leads_off",
                    "raw_ecg",
                    "filtered_ecg",
                    "bpm",
                    "sdnn_ms",
                    "rmssd_ms",
                    "sqi_pct",
                    "sqi_label",
                    "notch_attenuation_db",
                ]
            )
            self.recording_filename = fname
            self.recording_rows = 0
            self.recording_active = True
            return {"filename": fname, "rows": 0}

    def stop_recording(self) -> Dict[str, Any]:
        with self.lock:
            fname = self.recording_filename
            rows = self.recording_rows
            self.recording_active = False
            if self.recording_file is not None:
                try:
                    self.recording_file.flush()
                    self.recording_file.close()
                except Exception:
                    pass
            self.recording_file = None
            self.recording_writer = None
            return {"filename": fname, "rows": rows}

    def push_ecg_sample(self, raw_val: float, filt_val: float, leads_off: bool, source: str) -> None:
        now = time.time()
        with self.lock:
            self.hw_last_packet_ts = now
            self.hw_leads_off = leads_off
            self.hw_source_label = source
            self.hw_sample_count += 1
            self.hw_analytics.push_sample(now, raw_val, filt_val, leads_off)
            if leads_off:
                self.hw_ecg_raw_queue.append(0.0)
                self.hw_ecg_filt_queue.append(0.0)
            else:
                self.hw_ecg_raw_queue.append(raw_val)
                self.hw_ecg_filt_queue.append(filt_val)
            self._write_csv_row(source, leads_off, raw_val, filt_val, self.hw_analytics.get_metrics())

    def ingest_http_packet(self, payload: Dict[str, Any]) -> None:
        pt = payload.get("patient", {})
        raw = float(pt.get("ecg_raw", 2048.0))
        filt = float(pt.get("ecg_filtered", raw))
        leads_off = bool(pt.get("leads_off", False))
        self.push_ecg_sample(raw, filt, leads_off, "LIVE_HTTP_INGEST")

    def parse_serial_line(self, line: str) -> None:
        text = line.strip()
        if not text:
            return
        if "lead off" in text.lower():
            self.push_ecg_sample(0.0, 0.0, True, f"LIVE_USB ({self.serial_port})")
            return

        # Format from firmware/ecg_bench_test.ino: Raw_ECG:2048,Filtered_ECG:2045.2
        m = re.search(r"Raw_ECG:\s*([-+]?\d+(?:\.\d+)?)\s*,\s*Filtered_ECG:\s*([-+]?\d+(?:\.\d+)?)", text)
        if m:
            raw_v = float(m.group(1))
            filt_v = float(m.group(2))
            leads_off = (raw_v == 0.0 and filt_v == 0.0)
            self.push_ecg_sample(raw_v, filt_v, leads_off, f"LIVE_USB ({self.serial_port})")
            return

        # Format from JSON telemetry line
        if text.startswith("{"):
            try:
                obj = json.loads(text)
                pt = obj.get("patient", {})
                if "ecg_raw" in pt or "ecg_filtered" in pt:
                    raw_v = float(pt.get("ecg_raw", pt.get("ecg_filtered", 0.0)))
                    filt_v = float(pt.get("ecg_filtered", raw_v))
                    self.push_ecg_sample(
                        raw_v,
                        filt_v,
                        bool(pt.get("leads_off", False)),
                        f"LIVE_USB ({self.serial_port})",
                    )
                    return
            except Exception:
                return

        # Format from bare ADC integer sketch (e.g. "2048")
        if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text):
            val = float(text)
            self.push_ecg_sample(val, val, False, f"LIVE_USB ({self.serial_port})")

    def _serial_worker_powershell(self, port: str, baud: int) -> None:
        ps_script = f"""
$port = New-Object System.IO.Ports.SerialPort "{port}", {baud}, "None", 8, "One"
$port.DtrEnable = $true
$port.RtsEnable = $true
$port.ReadTimeout = 500
try {{
    $port.Open()
    [Console]::Out.WriteLine("__SERIAL_OPENED__")
    [Console]::Out.Flush()
    while ($port.IsOpen) {{
        try {{
            $line = $port.ReadLine()
            if ($null -ne $line) {{
                [Console]::Out.WriteLine($line)
                [Console]::Out.Flush()
            }}
        }} catch [System.TimeoutException] {{
        }}
    }}
}} catch {{
    [Console]::Error.WriteLine($_.Exception.Message)
}} finally {{
    if ($port.IsOpen) {{ $port.Close() }}
}}
"""
        try:
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", ps_script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            with self.lock:
                self.serial_proc = proc

            assert proc.stdout is not None
            for line in proc.stdout:
                if self.serial_stop_event.is_set():
                    break
                if line.strip() == "__SERIAL_OPENED__":
                    with self.lock:
                        self.serial_status = f"CONNECTED ({port})"
                        self.serial_error = None
                    continue
                self.parse_serial_line(line)

            if proc.stderr is not None and not self.serial_stop_event.is_set():
                err = proc.stderr.read().strip()
                if err:
                    with self.lock:
                        self.serial_status = "ERROR"
                        self.serial_error = err
        except Exception as exc:
            with self.lock:
                self.serial_status = "ERROR"
                self.serial_error = str(exc)
        finally:
            self._terminate_serial_proc()
            with self.lock:
                if self.serial_status.startswith("CONNECTED") or self.serial_status == "CONNECTING":
                    self.serial_status = "DISCONNECTED"

    def _terminate_serial_proc(self) -> None:
        with self.lock:
            proc = self.serial_proc
            self.serial_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def connect_serial(self, port: str, baud: int = 115200) -> Tuple[bool, str]:
        if not re.fullmatch(r"COM\d+|/dev/tty\w+", port):
            return False, "Invalid serial port format"
        self.disconnect_serial()
        with self.lock:
            self.serial_port = port
            self.serial_baud = int(baud)
            self.serial_status = "CONNECTING"
            self.serial_error = None
            self.hw_ecg_raw_queue.clear()
            self.hw_ecg_filt_queue.clear()
            self.hw_analytics.reset()
            self.serial_stop_event.clear()

        t = threading.Thread(
            target=self._serial_worker_powershell,
            args=(port, int(baud)),
            daemon=True,
        )
        self.serial_thread = t
        t.start()
        return True, f"Connecting to {port} @ {baud} baud..."

    def disconnect_serial(self) -> None:
        self.serial_stop_event.set()
        self._terminate_serial_proc()
        with self.lock:
            self.serial_status = "DISCONNECTED"
            self.serial_port = None
            self.hw_last_packet_ts = 0.0
            self.hw_source_label = "DEMO_ECG_PREVIEW"

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            now = time.time()
            elapsed = now - self.start_time
            dt = max(0.02, min(0.30, now - self.last_tick_time))
            self.last_tick_time = now
            prof = SCENARIO_PROFILES[self.scenario]

            # -----------------------------------------------------------------
            # 1. Hardware ECG Feed (Live USB COM/HTTP if fresh, else Preview)
            # -----------------------------------------------------------------
            hw_live = (now - self.hw_last_packet_ts) < 2.5 and self.hw_sample_count > 0
            n_samples = max(4, min(60, int(round(dt / 0.005))))

            if hw_live:
                raw_burst = list(self.hw_ecg_raw_queue)
                filt_burst = list(self.hw_ecg_filt_queue)
                self.hw_ecg_raw_queue.clear()
                self.hw_ecg_filt_queue.clear()
                if not filt_burst:
                    filt_burst = [0.0 if self.hw_leads_off else 2048.0]
                    raw_burst = filt_burst[:]
                hw_leads_off = self.hw_leads_off
                hw_metrics = self.hw_analytics.get_metrics()
                hw_source = self.hw_source_label
            else:
                hw_leads_off = self.demo_lead_off
                raw_burst = []
                filt_burst = []
                # Slight natural breathing HRV modulation around 74 bpm
                demo_hr = 74.0 + 2.5 * math.sin(2.0 * math.pi * 0.2 * elapsed)
                phase_step = (demo_hr / 60.0) * 0.005
                for _ in range(n_samples):
                    self.ecg_phase = (self.ecg_phase + phase_step) % 1.0
                    self.demo_sample_clock += 0.005
                    if hw_leads_off:
                        r_val, f_val = 0.0, 0.0
                    elif self.demo_artifact:
                        # Simulate bare fingertip / motion artifact swings hitting rails
                        r_val = random.choice([10.0, 4085.0, random.uniform(200.0, 3900.0)])
                        f_val = max(0.0, min(4095.0, r_val + random.uniform(-450.0, 450.0)))
                    else:
                        r_val, f_val = generate_ecg_pair(self.ecg_phase, self.demo_sample_clock)

                    raw_burst.append(round(r_val, 1))
                    filt_burst.append(round(f_val, 1))
                    self.demo_analytics.push_sample(self.demo_sample_clock, r_val, f_val, hw_leads_off)

                hw_metrics = self.demo_analytics.get_metrics()
                if self.recording_active and filt_burst:
                    self._write_csv_row(
                        "DEMO_ECG_PREVIEW", hw_leads_off, raw_burst[-1], filt_burst[-1], hw_metrics
                    )
                hw_source = "DEMO_ECG_PREVIEW"

            ecg_adc_latest = filt_burst[-1]
            ecg_raw_latest = raw_burst[-1]
            raw_spread = round(max(raw_burst) - min(raw_burst), 1) if raw_burst else 0.0
            filt_spread = round(max(filt_burst) - min(filt_burst), 1) if filt_burst else 0.0

            # -----------------------------------------------------------------
            # 2. Dual-AI Disambiguation Simulator (Software Preview)
            # -----------------------------------------------------------------
            rr = float(self.manual_overrides.get("rr", prof["rr"]))
            breath_hz = rr / 60.0
            breath_phase = (elapsed * breath_hz) % 1.0
            u_in = 75.0 * math.sin(math.pi * (breath_phase / 0.40)) if breath_phase < 0.40 else 0.0
            u_out = 0 if breath_phase < 0.40 else 1

            predicted_pressure = 5.0 + (u_in * 0.24) + (2.0 if u_out == 0 else 0.0)
            sim_hr = float(self.manual_overrides.get("hr", prof["hr"] + random.uniform(-1.5, 1.5)))
            sbp = float(self.manual_overrides.get("sbp", prof["sbp"] + random.uniform(-1.5, 1.5)))
            dbp = float(self.manual_overrides.get("dbp", prof["dbp"] + random.uniform(-1.0, 1.0)))
            spo2 = max(
                70.0,
                min(100.0, float(self.manual_overrides.get("spo2", prof["spo2"] + random.uniform(-0.2, 0.2)))),
            )
            pressure_offset = float(self.manual_overrides.get("pressure_offset", prof["pressure_offset"]))
            actual_pressure = max(1.0, predicted_pressure + pressure_offset + random.uniform(-0.2, 0.2))
            motor_current = prof["motor_current_ma"] + random.uniform(-6.0, 6.0)

            features = self.pipeline.process_telemetry_point(
                hr=sim_hr,
                sbp=sbp,
                dbp=dbp,
                spo2=spo2,
                rr=rr,
                u_in=max(1.0, u_in),
                airway_pressure=actual_pressure,
            )
            patient_risk = compute_composite_risk(features, spo2=spo2, rr=rr)
            dispatch = self.engine.evaluate(
                actual_pressure=actual_pressure,
                predicted_pressure=predicted_pressure,
                patient_risk_score=patient_risk,
            )

            if dispatch.state == SystemState.EQUIPMENT_FAULT:
                self.suppressed_false_alarms += 1

            if dispatch.state != self.last_logged_state:
                self._append_log(
                    dispatch.state,
                    dispatch.target_responder,
                    dispatch.audible_in_icu,
                    dispatch.explanation,
                )
                self.last_logged_state = dispatch.state

            return {
                "timestamp": datetime.now().strftime("%H:%M:%S"),
                "hardware_ecg": {
                    "is_live": hw_live,
                    "source": hw_source,
                    "serial_port": self.serial_port,
                    "serial_status": self.serial_status,
                    "serial_error": self.serial_error,
                    "leads_off": hw_leads_off,
                    "demo_lead_off": self.demo_lead_off,
                    "demo_artifact": self.demo_artifact,
                    "bpm": hw_metrics["bpm"],
                    "mean_rr_ms": hw_metrics["mean_rr_ms"],
                    "sdnn_ms": hw_metrics["sdnn_ms"],
                    "rmssd_ms": hw_metrics["rmssd_ms"],
                    "sqi_pct": hw_metrics["sqi_pct"],
                    "sqi_label": hw_metrics["sqi_label"],
                    "notch_attenuation_db": hw_metrics["notch_attenuation_db"],
                    "removed_noise_rms": hw_metrics["removed_noise_rms"],
                    "recent_rr_ms": hw_metrics["recent_rr_ms"],
                    "adc_raw": round(ecg_raw_latest, 1),
                    "adc_filtered": round(ecg_adc_latest, 1),
                    "raw_burst": raw_burst,
                    "filtered_burst": filt_burst,
                    "raw_spread": raw_spread,
                    "filt_spread": filt_spread,
                    "samples_received": self.hw_sample_count,
                    "recording_active": self.recording_active,
                    "recording_filename": self.recording_filename,
                    "recording_rows": self.recording_rows,
                },
                "simulator": {
                    "active_scenario": self.scenario,
                    "scenario_label": prof["label"],
                    "patient": {
                        "hr": round(sim_hr, 1),
                        "sbp": round(sbp, 1),
                        "dbp": round(dbp, 1),
                        "spo2": round(spo2, 1),
                        "rr": round(rr, 1),
                        "risk_score": patient_risk,
                    },
                    "machine": {
                        "actual_pressure": round(actual_pressure, 2),
                        "predicted_pressure": round(predicted_pressure, 2),
                        "pressure_residual": round(abs(actual_pressure - predicted_pressure), 2),
                        "motor_current_mA": round(motor_current, 1),
                    },
                    "features": features,
                    "arbitration": {
                        "state": dispatch.state.value,
                        "target_responder": dispatch.target_responder,
                        "urgency_level": dispatch.urgency_level,
                        "audible_in_icu": dispatch.audible_in_icu,
                        "explanation": dispatch.explanation,
                    },
                    "suppressed_false_alarms": self.suppressed_false_alarms,
                    "dispatch_log": list(self.dispatch_log),
                },
            }


twin_state = DigitalTwinState()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/state", methods=["GET"])
def get_state():
    return jsonify(twin_state.snapshot())


@app.route("/api/serial/ports", methods=["GET"])
def api_serial_ports():
    return jsonify({"ports": list_serial_ports()})


@app.route("/api/serial/connect", methods=["POST"])
def api_serial_connect():
    data = request.get_json(silent=True) or {}
    port = str(data.get("port", "")).strip()
    baud = int(data.get("baud", 115200))
    ok, msg = twin_state.connect_serial(port, baud)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/serial/disconnect", methods=["POST"])
def api_serial_disconnect():
    twin_state.disconnect_serial()
    return jsonify({"ok": True})


@app.route("/api/hardware/demo_leadoff", methods=["POST"])
def api_demo_leadoff():
    data = request.get_json(silent=True) or {}
    twin_state.set_demo_lead_off(bool(data.get("leads_off", False)))
    return jsonify({"ok": True, "state": twin_state.snapshot()})


@app.route("/api/hardware/demo_artifact", methods=["POST"])
def api_demo_artifact():
    data = request.get_json(silent=True) or {}
    twin_state.set_demo_artifact(bool(data.get("artifact", False)))
    return jsonify({"ok": True, "state": twin_state.snapshot()})


@app.route("/api/ecg/record/start", methods=["POST"])
def api_record_start():
    info = twin_state.start_recording()
    return jsonify({"ok": True, **info})


@app.route("/api/ecg/record/stop", methods=["POST"])
def api_record_stop():
    info = twin_state.stop_recording()
    return jsonify({"ok": True, **info})


@app.route("/api/ecg/record/download/<filename>", methods=["GET"])
def api_record_download(filename: str):
    if not re.fullmatch(r"ecg_session_\d{8}_\d{6}\.csv", filename):
        return jsonify({"ok": False, "error": "Invalid filename"}), 400
    return send_from_directory(twin_state.recordings_dir, filename, as_attachment=True)


@app.route("/api/scenario", methods=["POST"])
def set_scenario():
    data = request.get_json(silent=True) or {}
    scenario = data.get("scenario", twin_state.scenario)
    overrides = data.get("overrides")
    twin_state.set_scenario(scenario, overrides)
    return jsonify({"ok": True, "state": twin_state.snapshot()})


@app.route("/api/ingest", methods=["POST"])
def ingest_packet():
    payload = request.get_json(silent=True)
    if not payload or "patient" not in payload:
        return jsonify({"ok": False, "error": "Expected patient JSON object"}), 400
    twin_state.ingest_http_packet(payload)
    return jsonify({"ok": True})


if __name__ == "__main__":
    print("=" * 65)
    print(" VitalSync ICU Digital Twin Dashboard")
    print(" Open in browser: http://127.0.0.1:5000")
    print("=" * 65)
    app.run(host="127.0.0.1", port=5000, debug=False)
