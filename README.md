# VitalSync: Smart Hospital Digital Twin

**Dual-Stream Edge Telemetry & Real-Time Root-Cause ICU Disambiguation Engine**

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![Firmware](https://img.shields.io/badge/ESP32--S2-Arduino%20%2F%20C%2B%2B-red.svg)](https://www.espressif.com/)
[![Docker](https://img.shields.io/badge/Docker-Mosquitto%20%7C%20InfluxDB-2496ED.svg)](https://www.docker.com/)
[![Protocol](https://img.shields.io/badge/Telemetry-MQTT%20%2F%20WebSockets-orange.svg)](https://mqtt.org/)

---

## Why VitalSync?

Intensive Care Units (ICUs) suffer from severe **alarm fatigue**: clinical studies report that **72% to 99% of bedside monitor alarms are false or clinically non-actionable**. Constant non-actionable sirens desensitize clinical staff, disrupt patient recovery, and increase the risk of delayed intervention during genuine life-threatening events.

A major root cause is that **patient physiological monitors and life-support machines operate as disconnected silos**:
- Traditional monitors raise threshold alerts on single-instant spikes (e.g., coughing, motion artifacts, or electrode shifts).
- When a ventilator airway pressure alarm triggers, clinicians cannot immediately tell whether the **patient is deteriorating** (e.g., bronchospasm, pulmonary edema) or the **equipment has a mechanical fault** (e.g., loose breathing circuit, condensation trap blockage, or valve leak).

**VitalSync** bridges both streams at the hospital edge. By pairing real-time patient vital trends with expected ventilator mechanics inside an on-premise digital twin, the system isolates the true root cause of an anomaly and routes alerts only to the team equipped to act on it.

---

## System Architecture & Working Principle

![VitalSync System Architecture](docs/system_architecture.png)

```text
+-----------------------------------------------------------------------------+
| 1. EDGE SENSING & CONDITIONING (ESP32-S2 @ 200 Hz)                          |
|   • Patient Stream  : AD8232 ECG (ADC1 GPIO 4, LO+/LO- GPIO 8/9)            |
|                       MAX30100 SpO2 & HR (I2C 0x57)                         |
|   • Machine Stream  : BMP280 Airway Pressure (I2C 0x76)                     |
|                       INA219 Motor Current & Voltage (I2C 0x40)             |
|   • Signal Filtering: 2nd-order 50 Hz IIR Notch Filter (Fs/4 = 50 Hz)       |
+--------------------------------------+--------------------------------------+
                                       | JSON Frames via Wi-Fi (MQTT)
                                       v
+-----------------------------------------------------------------------------+
| 2. ON-PREMISE EDGE GATEWAY (Raspberry Pi 5 / Docker Stack)                  |
|   • Eclipse Mosquitto (Port 1883 MQTT / Port 9001 WebSockets)               |
|   • InfluxDB v2 Time-Series Database (Port 8086, 7-day retention)           |
+--------------------------------------+--------------------------------------+
                                       |
             +-------------------------+-------------------------+
             v                                                   v
+-----------------------------+                   +-----------------------------+
| 3A. MACHINE HEALTH TRACK    |                   | 3B. PATIENT HEALTH TRACK    |
| • Airway pressure residual  |                   | • 18 sliding-window trends  |
|   ΔP = |P_actual - P_pred|  |                   |   (Shock Index, MAP, ROX,   |
| • Targets BiLSTM ventilator |                   |   rolling mean/std, d/dt)   |
|   physics modeling          |                   | • Targets clinical risk     |
+--------------+--------------+                   +--------------+--------------+
               |                                                 |
               +------------------------+------------------------+
                                        v
+-----------------------------------------------------------------------------+
| 4. ROOT-CAUSE DISAMBIGUATION MATRIX (models/root_cause_engine.py)           |
|   Cross-references ΔP >= 2.0 cmH2O vs. clinical risk >= 0.60                |
+-----------------------------------------------------------------------------+
```

### How the 4-State Decision Matrix Works

Instead of triggering the same bedside siren for every threshold violation, `RootCauseDisambiguationEngine` evaluates the joint condition of machine deviation and patient risk:

| State | Machine Fault (`ΔP >= 2.0 cmH2O`) | Patient Risk (`>= 0.60`) | Routed Target | Audible Bedside Alarm | Meaning |
| :--- | :---: | :---: | :--- | :---: | :--- |
| **`GREEN_NOMINAL`** | No | No | None (Background log) | No | Both patient and ventilator are stable. |
| **`BLUE_CLINICAL_CRISIS`** | No | Yes | `ICU_Doctor_and_Nurses` | **Yes** | Patient deterioration with verified healthy ventilator mechanics. |
| **`AMBER_EQUIPMENT_FAULT`** | Yes | No | `Biomedical_Engineering` | **No (Silent)** | Tube leak, occlusion, or valve anomaly while patient remains stable. |
| **`RED_PATIENT_VENTILATOR_ASYNCHRONY`** | Yes | Yes | `Pulmonologist_and_Respiratory_Therapist` | **Yes** | Breathing distress coupled with airway pressure conflict. |

### Why On-Premise Edge Execution?
Cloud-based medical digital twins introduce WAN round-trip latency and expose sensitive patient waveforms to external networks. VitalSync is designed to run its broker, time-series storage, and inference pipeline locally on an edge gateway (e.g., Raspberry Pi 5), ensuring deterministic response and continued operation even during hospital internet outages.

---

## Live Dashboard Preview

### Tab 1 — Live ECG Hardware (`ESP32-S2 + AD8232`)
Streams 200 Hz `Raw_ECG` vs. 50 Hz notch-filtered ECG over USB Serial (`COM` port) or preview mode, extracting live `BPM`, `SQI` artifact gating, `HRV (SDNN / RMSSD)`, `50 Hz` attenuation (`dB`), and CSV session recordings:

![VitalSync Live ECG Hardware Dashboard](docs/dashboard_ecg_hardware.png)

### Tab 2 — Dual-AI Disambiguation Simulator (`[SIMULATED]`)
Demonstrates `ICUTelemetryPipeline` (18 features) and `RootCauseDisambiguationEngine` across fault-injection scenarios—such as an `AMBER_EQUIPMENT_FAULT` where airway pressure diverges from baseline while patient vitals remain stable, dispatching a silent maintenance ticket without triggering a bedside siren:

![VitalSync Dual-AI Disambiguation Simulator](docs/dashboard_disambiguation_sim.png)

---

## Repository Structure

```text
VitalSync/
├── dashboard/
│   ├── app.py                        # Flask Digital Twin server & telemetry API
│   └── templates/index.html          # HTML5 Canvas ICU oscilloscopes & fault-injection UI
├── docs/
│   ├── dashboard_ecg_hardware.png    # Tab 1: Live ECG Hardware & Data Science Biomarkers UI
│   ├── dashboard_disambiguation_sim.png # Tab 2: Dual-AI Root-Cause Disambiguation Simulator UI
│   └── system_architecture.png       # System architecture diagram
├── firmware/
│   ├── ecg_bench_test.ino            # Standalone 200 Hz AD8232 + 50 Hz notch sketch (Arduino IDE)
│   └── esp32_sensor_node.ino         # ESP32-S2 multi-sensor telemetry node + MQTT JSON publisher
├── data_pipeline/
│   ├── ecg_analytics.py              # Real-time ECG SQI, R-peak HRV (SDNN/RMSSD) & 50 Hz dB attenuation
│   └── feature_engineering.py        # Sliding-window extractor for 18 hemodynamic & rolling features
├── gateway/
│   ├── docker-compose.yml            # Container stack for Eclipse Mosquitto & InfluxDB v2
│   ├── mosquitto.conf                # MQTT TCP (1883) & WebSocket (9001) listener config
│   └── test_mqtt_stream.py           # JSON telemetry packet generator & schema validator
├── models/
│   └── root_cause_engine.py          # 4-State Root-Cause Disambiguation Engine & scenario runner
└── README.md
```

---

## ESP32-S2 Hardware Pin Mapping

Configured in [`firmware/esp32_sensor_node.ino`](firmware/esp32_sensor_node.ino) and [`firmware/ecg_bench_test.ino`](firmware/ecg_bench_test.ino):

| Peripheral | Signal | ESP32-S2 GPIO | Notes |
| :--- | :--- | :--- | :--- |
| **AD8232 ECG** | Analog Out (`OUTPUT`) | `GPIO 4` (`ADC1_CH3`) | 12-bit ADC (`0–4095`), 200 Hz sampling, powered at `3.3V` |
| **AD8232 ECG** | Leads-Off (`LO+` / `LO-`) | `GPIO 8` / `GPIO 9` | Resets notch filter state on lead detachment |
| **I2C Sensors** | `SDA` / `SCL` | `GPIO 10` / `GPIO 11` | Shared bus for `MAX30100` (`0x57`), `BMP280` (`0x76`), `INA219` (`0x40`) |

> **Why 200 Hz sampling?** The 2nd-order IIR notch filter uses coefficients centered at $F_s / 4$, cancelling **50 Hz** AC mains hum cleanly when sampled every `5 ms` (`200 Hz`) while preserving QRS complexes.

---

## Quickstart & Local Verification

### 1. Launch the ICU Hardware Bench & Digital Twin Dashboard
Starts the interactive web dashboard (`http://127.0.0.1:5000`) with two separated modes:
```bash
python dashboard/app.py
```
- **Tab 1 — Live ECG Hardware (`ESP32-S2 + AD8232`):** Connects directly to your ESP32-S2 USB `COM` port at `115200` baud (zero extra serial packages needed on Windows), displays **Raw vs. 50 Hz Notch-Filtered ECG** at `200 Hz`, computes **Signal Quality Index (`SQI`)**, **HRV (`SDNN`/`RMSSD`)**, **50 Hz attenuation (`dB`)**, detects Lead-Off (`LO+`/`LO-`), and supports **CSV session recording**.
- **Tab 2 — Dual-AI Disambiguation Simulator (`[SIMULATED]`):** Runs `ICUTelemetryPipeline` and `RootCauseDisambiguationEngine` across 4 clinical/mechanical fault scenarios.

### 2. Run the Feature Engineering Pipeline
Computes 18 features per cycle (MAP, Pulse Pressure, Shock Index, Modified Shock Index, ROX Index, compliance proxy, rolling means, rolling standard deviations, and temporal rates of change) using pure Python:
```bash
python data_pipeline/feature_engineering.py
```

### 3. Run the Root-Cause Disambiguation Engine
Simulates all 4 clinical/mechanical states and verifies responder routing:
```bash
python models/root_cause_engine.py
```

### 4. Validate the Telemetry JSON Schema
Generates sample edge packets and verifies structural keys expected by the gateway:
```bash
python gateway/test_mqtt_stream.py
```

### 5. Start the Edge Gateway Stack (Docker)
Starts the local Mosquitto MQTT broker (`1883` / `9001`) and InfluxDB v2 (`8086`):
```bash
cd gateway
docker compose up -d
```

### 6. Bench-Test ECG Acquisition (Arduino IDE)
1. Open [`firmware/ecg_bench_test.ino`](firmware/ecg_bench_test.ino) in Arduino IDE (tested with ESP32-S2 native USB).
2. Power the AD8232 from `3V3` and connect `OUTPUT -> GPIO 4`, `LO+ -> GPIO 8`, `LO- -> GPIO 9`.
3. Open **Tools → Serial Plotter** at `115200` baud to compare `Raw_ECG` and `Filtered_ECG`.

---

## Current Implementation Scope & Roadmap

**Currently Implemented in Repository:**
- Standalone and MQTT-enabled ESP32-S2 ECG acquisition with non-blocking 200 Hz timing, leads-off handling, and 50 Hz IIR notch filtering.
- Pure-Python ECG signal analytics (`ECGAnalyticsEngine`: SQI artifact gating, R-peak HRV `SDNN`/`RMSSD`, 50 Hz DFT attenuation in dB) and 18-feature rolling telemetry extractor (`ICUTelemetryPipeline`).
- Docker Compose configuration for local Mosquitto MQTT + InfluxDB v2 ingestion and JSON payload schema validation.
- 4-state `RootCauseDisambiguationEngine` decision arbitrator.
- Interactive Flask + HTML5 Canvas ICU Digital Twin dashboard (`dashboard/app.py`) for real-time waveform visualization and fault-injection demos.

**Planned Next Steps:**
- Replace simulated I2C sensor stubs in `esp32_sensor_node.ino` with live `MAX30100`, `BMP280`, and `INA219` driver reads.
- Train BiLSTM (ventilator dynamics) and XGBoost (clinical deterioration) models and export to ONNX for edge inference.
- Connect the live MQTT/InfluxDB gateway consumer and ONNX inference worker directly to the dashboard stream.
