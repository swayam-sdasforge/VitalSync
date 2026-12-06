"""
===============================================================================
Project: VitalSync - Smart Hospital Digital Twin
Component: Real-Time ECG Signal Analytics & Biomarker Pipeline
Platform: Pure Python (200 Hz AD8232 stream)
Capabilities:
  1. Signal Quality Index (SQI 0-100%) & artifact gating (clipping, EMG slew,
     baseline stability, lead-off detection)
  2. Beat-to-beat R-peak detection & clinical HRV metrics (BPM, Mean R-R,
     SDNN, RMSSD)
  3. Exact 50 Hz mains attenuation measurement (4-point 50 Hz DFT @ Fs=200 Hz)
     quantifying Raw vs Notch-Filtered noise reduction in dB
===============================================================================
"""

import math
import random
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple


class ECGAnalyticsEngine:
    """Computes SQI, R-peak HRV biomarkers, and 50 Hz attenuation on 200 Hz ECG."""

    def __init__(self, sample_rate_hz: float = 200.0, window_seconds: float = 4.0) -> None:
        self.fs = sample_rate_hz
        max_samples = int(sample_rate_hz * window_seconds)
        self.raw_window: Deque[float] = deque(maxlen=max_samples)
        self.filt_window: Deque[float] = deque(maxlen=max_samples)
        self.timestamps: Deque[float] = deque(maxlen=max_samples)

        self.rr_intervals_ms: Deque[float] = deque(maxlen=24)
        self.last_above = False
        self.last_peak_time = 0.0
        self.bpm: Optional[float] = None
        self.mean_rr_ms: Optional[float] = None
        self.sdnn_ms: Optional[float] = None
        self.rmssd_ms: Optional[float] = None
        self.total_beats = 0

        self.sqi_pct = 100
        self.sqi_label = "GOOD"
        self.notch_attenuation_db = 0.0
        self.removed_noise_rms = 0.0

    def reset(self, clear_buffers: bool = True) -> None:
        if clear_buffers:
            self.raw_window.clear()
            self.filt_window.clear()
            self.timestamps.clear()
        self.rr_intervals_ms.clear()
        self.last_above = False
        self.last_peak_time = 0.0
        self.bpm = None
        self.mean_rr_ms = None
        self.sdnn_ms = None
        self.rmssd_ms = None

    def _compute_50hz_power(self, seq: List[float]) -> float:
        """
        Exact 50 Hz DFT bin power at Fs = 200 Hz (N = 4 -> k = Fs/4 = 50 Hz).
        For each 4-sample block [x0, x1, x2, x3], |X(50Hz)|^2 ~ (x0-x2)^2 + (x1-x3)^2.
        """
        if len(seq) < 8:
            return 0.0
        total = 0.0
        count = 0
        for i in range(3, len(seq)):
            re = seq[i - 3] - seq[i - 1]
            im = seq[i - 2] - seq[i]
            total += (re * re) + (im * im)
            count += 1
        return total / max(1, count)

    def _evaluate_sqi(self, filt_recent: List[float], leads_off: bool) -> Tuple[int, str]:
        if leads_off:
            return 0, "LEAD_OFF"
        if len(filt_recent) < 40:
            return 85, "CALIBRATING"

        n = len(filt_recent)
        clipped = sum(1 for v in filt_recent if v <= 35.0 or v >= 4060.0)
        clip_ratio = clipped / n
        if clip_ratio > 0.08:
            score = max(5, int(round(45.0 * (1.0 - min(1.0, clip_ratio * 2.0)))))
            return score, "SATURATED"

        # Detect unnatural high-slew jumps (> 950 ADC units in 5 ms) typical of loose/finger contact
        slew_spikes = sum(
            1 for i in range(1, n) if abs(filt_recent[i] - filt_recent[i - 1]) > 950.0
        )
        slew_ratio = slew_spikes / max(1, n - 1)
        if slew_ratio > 0.03:
            score = max(15, int(round(60.0 - min(45.0, slew_ratio * 500.0))))
            return score, "MOTION_NOISE"

        swing = max(filt_recent) - min(filt_recent)
        if swing < 120.0:
            return 35, "LOW_SIGNAL"

        # Clean physiological signal quality
        penalty = int(round((clip_ratio * 200.0) + (slew_ratio * 300.0)))
        score = max(75, min(100, 98 - penalty))
        return score, "GOOD"

    def _update_hrv_stats(self) -> None:
        rrs = list(self.rr_intervals_ms)
        if not rrs:
            return
        recent_rrs = rrs[-8:]
        mean_rr = sum(recent_rrs) / len(recent_rrs)
        self.mean_rr_ms = round(mean_rr, 1)
        self.bpm = round(60000.0 / mean_rr, 1) if mean_rr > 0 else None

        if len(rrs) >= 2:
            full_mean = sum(rrs) / len(rrs)
            var = sum((x - full_mean) ** 2 for x in rrs) / (len(rrs) - 1)
            self.sdnn_ms = round(math.sqrt(var), 1)
            succ_sq = [(rrs[i] - rrs[i - 1]) ** 2 for i in range(1, len(rrs))]
            self.rmssd_ms = round(math.sqrt(sum(succ_sq) / len(succ_sq)), 1)

    def push_sample(self, ts_seconds: float, raw_adc: float, filt_adc: float, leads_off: bool) -> None:
        if leads_off:
            self.raw_window.append(0.0)
            self.filt_window.append(0.0)
            self.timestamps.append(ts_seconds)
            self.reset(clear_buffers=False)
            self.sqi_pct = 0
            self.sqi_label = "LEAD_OFF"
            self.notch_attenuation_db = 0.0
            self.removed_noise_rms = 0.0
            return

        self.raw_window.append(raw_adc)
        self.filt_window.append(filt_adc)
        self.timestamps.append(ts_seconds)

        recent_filt = list(self.filt_window)[-300:]  # last ~1.5 s
        recent_raw = list(self.raw_window)[-300:]

        self.sqi_pct, self.sqi_label = self._evaluate_sqi(recent_filt, leads_off=False)

        # Compute 50 Hz attenuation (dB) and RMS removed noise
        if len(recent_raw) >= 16:
            p50_raw = self._compute_50hz_power(recent_raw)
            p50_filt = self._compute_50hz_power(recent_filt)
            if p50_raw > 1.0:
                ratio = (p50_raw + 1e-3) / (p50_filt + 1e-3)
                db = 10.0 * math.log10(max(1.0, ratio))
                self.notch_attenuation_db = round(min(45.0, db), 1)
            else:
                self.notch_attenuation_db = 0.0

            diffs = [(recent_raw[i] - recent_filt[i]) ** 2 for i in range(len(recent_raw))]
            self.removed_noise_rms = round(math.sqrt(sum(diffs) / len(diffs)), 1)

        # Gate beat detection when Signal Quality Index is poor (prevents artifact false alarms)
        if self.sqi_pct < 50 or len(recent_filt) < 80:
            self.last_above = False
            return

        vmin, vmax = min(recent_filt), max(recent_filt)
        if (vmax - vmin) < 160.0:
            self.last_above = False
            return

        mean_v = sum(recent_filt) / len(recent_filt)
        threshold = mean_v + 0.55 * (vmax - mean_v)
        above = filt_adc >= threshold

        if above and not self.last_above:
            if (ts_seconds - self.last_peak_time) >= 0.30:  # 200 bpm refractory guard
                if self.last_peak_time > 0.0:
                    ibi_ms = (ts_seconds - self.last_peak_time) * 1000.0
                    if 300.0 <= ibi_ms <= 1800.0:
                        self.rr_intervals_ms.append(round(ibi_ms, 1))
                        self.total_beats += 1
                        self._update_hrv_stats()
                self.last_peak_time = ts_seconds
        self.last_above = above

    def get_metrics(self) -> Dict[str, object]:
        return {
            "bpm": self.bpm,
            "mean_rr_ms": self.mean_rr_ms,
            "sdnn_ms": self.sdnn_ms,
            "rmssd_ms": self.rmssd_ms,
            "sqi_pct": self.sqi_pct,
            "sqi_label": self.sqi_label,
            "notch_attenuation_db": self.notch_attenuation_db,
            "removed_noise_rms": self.removed_noise_rms,
            "total_beats": self.total_beats,
            "recent_rr_ms": list(self.rr_intervals_ms)[-8:],
        }


if __name__ == "__main__":
    print("=" * 68)
    print(" VitalSync: ECG Signal Quality, HRV & 50 Hz Attenuation Pipeline")
    print("=" * 68)

    # Simulate 8 seconds @ 200 Hz with natural HRV + 50 Hz mains interference on Raw
    engine = ECGAnalyticsEngine(sample_rate_hz=200.0)
    b0, b2, a2 = 0.95654323, 0.95654323, 0.91308645
    x1 = x2 = y1 = y2 = 0.0
    phase = 0.0
    random.seed(7)

    for step in range(1600):
        t_sec = step * 0.005
        # Slight physiological sinus arrhythmia (HR ~73-77 bpm) for realistic HRV
        inst_hr = 75.0 + 3.0 * math.sin(2.0 * math.pi * 0.18 * t_sec)
        phase = (phase + (inst_hr / 60.0) * 0.005) % 1.0

        p_w = 140.0 * math.exp(-((phase - 0.16) / 0.03) ** 2)
        q_w = -180.0 * math.exp(-((phase - 0.28) / 0.012) ** 2)
        r_w = 1150.0 * math.exp(-((phase - 0.31) / 0.014) ** 2)
        s_w = -310.0 * math.exp(-((phase - 0.34) / 0.014) ** 2)
        t_w = 260.0 * math.exp(-((phase - 0.52) / 0.045) ** 2)
        raw_val = 2048.0 + p_w + q_w + r_w + s_w + t_w + 220.0 * math.sin(2.0 * math.pi * 50.0 * t_sec)

        filt_val = (b0 * raw_val) + (b2 * x2) - (a2 * y2)
        x2, x1 = x1, raw_val
        y2, y1 = y1, filt_val

        engine.push_sample(t_sec, raw_val, filt_val, leads_off=False)

    metrics = engine.get_metrics()
    for k, v in metrics.items():
        print(f"  {k:<22}: {v}")
