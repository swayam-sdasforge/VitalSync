"""
VitalSync Digital Twin Backend (Flask)
Serves the ICU Digital Twin UI and connects directly to:
  - data_pipeline.feature_engineering.ICUTelemetryPipeline
  - models.root_cause_engine.RootCauseDisambiguationEngine
"""

import math
import os
import random
import sys
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Deque, Dict, Optional

from flask import Flask, jsonify, render_template, request

# Ensure repository root is importable regardless of launch directory
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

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


def compute_composite_risk(features: Dict[str, float], spo2: float, rr: float) -> float:
    """
    Deterministic clinical risk heuristic [0.0, 1.0] derived from the 18
    engineered features for live UI demonstration prior to ONNX model export.
    """
    shock_index = features["3_shock_index"]
    si_score = max(0.0, min(1.0, (shock_index - 0.65) / 0.55))
    spo2_score = max(0.0, min(1.0, (96.0 - spo2) / 9.0))
    rr_score = max(0.0, min(1.0, (rr - 20.0) / 12.0))
    risk = (0.45 * si_score) + (0.40 * spo2_score) + (0.15 * rr_score)
    return round(max(0.05, min(0.98, risk)), 3)


def generate_ecg_sample(phase: float) -> float:
    """Generates a realistic P-QRS-T waveform scaled to 12-bit ADC [0..4095] for normalized cycle phase [0, 1)."""
    t = phase % 1.0

    # Gaussian components for P, Q, R, S, T waves around baseline ~2048
    p_wave = 140.0 * math.exp(-((t - 0.16) / 0.03) ** 2)
    q_wave = -180.0 * math.exp(-((t - 0.28) / 0.012) ** 2)
    r_wave = 1150.0 * math.exp(-((t - 0.31) / 0.014) ** 2)
    s_wave = -310.0 * math.exp(-((t - 0.34) / 0.014) ** 2)
    t_wave = 260.0 * math.exp(-((t - 0.52) / 0.045) ** 2)
    noise = random.uniform(-16.0, 16.0)

    val = 2048.0 + p_wave + q_wave + r_wave + s_wave + t_wave + noise
    return max(0.0, min(4095.0, round(val, 1)))


class DigitalTwinState:
    """Thread-safe simulator & live hardware ingest store for VitalSync."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pipeline = ICUTelemetryPipeline(window_size=15)
        self.engine = RootCauseDisambiguationEngine(
            pressure_threshold=2.0, risk_threshold=0.60
        )
        self.scenario = "nominal"
        self.manual_overrides: Dict[str, float] = {}
        self.live_hw_frame: Optional[Dict[str, Any]] = None
        self.live_hw_timestamp: float = 0.0

        self.start_time = time.time()
        self.last_tick_time = self.start_time
        self.ecg_phase = 0.0
        self.dispatch_log: Deque[Dict[str, Any]] = deque(maxlen=15)
        self.last_logged_state: Optional[SystemState] = None
        self.suppressed_false_alarms = 0
        self.total_cycles = 0

        # Pre-warm sliding feature buffers with nominal baseline
        for _ in range(15):
            self.pipeline.process_telemetry_point(
                hr=74.0, sbp=120.0, dbp=80.0, spo2=98.4, rr=16.0, u_in=45.0, airway_pressure=18.5
            )
        self._append_log(
            SystemState.NOMINAL,
            "None",
            False,
            "Gateway initialized. Dual-track telemetry nominal.",
        )

    def _append_log(
        self, state: SystemState, target: str, audible: bool, message: str
    ) -> None:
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
                self.live_hw_frame = None
                # Reset feature buffers quickly toward the selected regime so transitions show cleanly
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

    def ingest_hardware_packet(self, payload: Dict[str, Any]) -> None:
        with self.lock:
            self.live_hw_frame = payload
            self.live_hw_timestamp = time.time()

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            now = time.time()
            elapsed = now - self.start_time
            dt = max(0.02, min(0.30, now - self.last_tick_time))
            self.last_tick_time = now
            prof = SCENARIO_PROFILES[self.scenario]

            # Check if live hardware data arrived within the last 5 seconds
            using_live_hw = (
                self.live_hw_frame is not None and (now - self.live_hw_timestamp) < 5.0
            )

            # Ventilator breath cycle (~15-25 breaths/min)
            rr = float(self.manual_overrides.get("rr", prof["rr"]))
            breath_hz = rr / 60.0
            breath_phase = (elapsed * breath_hz) % 1.0
            # Inspiratory valve open first 40% of breath cycle
            u_in = 75.0 * math.sin(math.pi * (breath_phase / 0.40)) if breath_phase < 0.40 else 0.0
            u_out = 0 if breath_phase < 0.40 else 1

            # Baseline predicted airway pressure curve (PEEP = 5 cmH2O + peak inspiratory rise)
            predicted_pressure = 5.0 + (u_in * 0.24) + (2.0 if u_out == 0 else 0.0)

            hr = float(self.manual_overrides.get("hr", prof["hr"] + random.uniform(-1.5, 1.5)))
            sbp = float(self.manual_overrides.get("sbp", prof["sbp"] + random.uniform(-1.5, 1.5)))
            dbp = float(self.manual_overrides.get("dbp", prof["dbp"] + random.uniform(-1.0, 1.0)))
            spo2 = float(self.manual_overrides.get("spo2", prof["spo2"] + random.uniform(-0.2, 0.2)))
            spo2 = max(70.0, min(100.0, spo2))

            pressure_offset = float(
                self.manual_overrides.get("pressure_offset", prof["pressure_offset"])
            )
            actual_pressure = max(1.0, predicted_pressure + pressure_offset + random.uniform(-0.2, 0.2))
            motor_current = prof["motor_current_ma"] + random.uniform(-6.0, 6.0)
            leads_off = False

            # Advance continuous ECG cycle phase smoothly without jumps on HR change
            n_samples = max(4, min(60, int(round(dt / 0.005))))
            phase_step = (hr / 60.0) * 0.005
            ecg_burst = []
            for _ in range(n_samples):
                self.ecg_phase = (self.ecg_phase + phase_step) % 1.0
                ecg_burst.append(generate_ecg_sample(self.ecg_phase))
            ecg_adc = ecg_burst[-1]

            if using_live_hw and self.live_hw_frame:
                pt = self.live_hw_frame.get("patient", {})
                mc = self.live_hw_frame.get("machine", {})
                hr = float(pt.get("hr", hr))
                spo2 = float(pt.get("spo2", spo2))
                ecg_adc = float(pt.get("ecg_filtered", pt.get("ecg_raw", ecg_adc)))
                ecg_burst = [ecg_adc]
                leads_off = bool(pt.get("leads_off", False))
                actual_pressure = float(mc.get("airway_pressure_cmH2O", mc.get("airway_pressure", actual_pressure)))
                motor_current = float(mc.get("motor_current_mA", motor_current))

            features = self.pipeline.process_telemetry_point(
                hr=hr,
                sbp=sbp,
                dbp=dbp,
                spo2=spo2,
                rr=rr,
                u_in=max(1.0, u_in),
                airway_pressure=actual_pressure,
            )

            patient_risk = compute_composite_risk(features, spo2=spo2, rr=rr)
            if "risk_override" in self.manual_overrides:
                patient_risk = float(self.manual_overrides["risk_override"])

            dispatch = self.engine.evaluate(
                actual_pressure=actual_pressure,
                predicted_pressure=predicted_pressure,
                patient_risk_score=patient_risk,
            )

            self.total_cycles += 1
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

            beds = [
                {
                    "bed_id": "ICU-01",
                    "patient_label": "Bed 01 (Active Twin)",
                    "state": dispatch.state.value,
                    "hr": round(hr, 1),
                    "spo2": round(spo2, 1),
                    "pressure": round(actual_pressure, 1),
                    "audible": dispatch.audible_in_icu,
                },
                {
                    "bed_id": "ICU-02",
                    "patient_label": "Bed 02 (Post-Op)",
                    "state": "GREEN_NOMINAL",
                    "hr": round(71.0 + math.sin(elapsed) * 1.5, 1),
                    "spo2": 98.8,
                    "pressure": 16.4,
                    "audible": False,
                },
                {
                    "bed_id": "ICU-03",
                    "patient_label": "Bed 03 (Ventilated)",
                    "state": "GREEN_NOMINAL",
                    "hr": round(78.0 + math.cos(elapsed) * 2.0, 1),
                    "spo2": 97.6,
                    "pressure": 19.1,
                    "audible": False,
                },
                {
                    "bed_id": "ICU-04",
                    "patient_label": "Bed 04 (Standby)",
                    "state": "GREEN_NOMINAL",
                    "hr": 68.0,
                    "spo2": 99.1,
                    "pressure": 14.0,
                    "audible": False,
                },
            ]

            return {
                "timestamp": datetime.now().strftime("%H:%M:%S"),
                "source_mode": "LIVE_ESP32_HW" if using_live_hw else "SIMULATION_BENCH",
                "active_scenario": self.scenario,
                "scenario_label": prof["label"],
                "patient": {
                    "hr": round(hr, 1),
                    "sbp": round(sbp, 1),
                    "dbp": round(dbp, 1),
                    "spo2": round(spo2, 1),
                    "rr": round(rr, 1),
                    "ecg_adc": ecg_adc,
                    "ecg_burst": ecg_burst,
                    "leads_off": leads_off,
                    "risk_score": patient_risk,
                },
                "machine": {
                    "actual_pressure": round(actual_pressure, 2),
                    "predicted_pressure": round(predicted_pressure, 2),
                    "pressure_residual": round(abs(actual_pressure - predicted_pressure), 2),
                    "motor_current_mA": round(motor_current, 1),
                    "valve_u_in": round(u_in, 1),
                    "valve_u_out": u_out,
                },
                "features": features,
                "arbitration": {
                    "state": dispatch.state.value,
                    "target_responder": dispatch.target_responder,
                    "urgency_level": dispatch.urgency_level,
                    "audible_in_icu": dispatch.audible_in_icu,
                    "explanation": dispatch.explanation,
                    "pressure_threshold": self.engine.pressure_threshold,
                    "risk_threshold": self.engine.risk_threshold,
                },
                "metrics": {
                    "suppressed_false_alarms": self.suppressed_false_alarms,
                    "total_cycles": self.total_cycles,
                },
                "beds": beds,
                "dispatch_log": list(self.dispatch_log),
            }


twin_state = DigitalTwinState()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/state", methods=["GET"])
def get_state():
    return jsonify(twin_state.snapshot())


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
    if not payload or "patient" not in payload or "machine" not in payload:
        return jsonify({"ok": False, "error": "Expected patient and machine JSON objects"}), 400
    twin_state.ingest_hardware_packet(payload)
    return jsonify({"ok": True})


if __name__ == "__main__":
    print("=" * 65)
    print(" VitalSync ICU Digital Twin Dashboard")
    print(" Open in browser: http://127.0.0.1:5000")
    print("=" * 65)
    app.run(host="127.0.0.1", port=5000, debug=False)
