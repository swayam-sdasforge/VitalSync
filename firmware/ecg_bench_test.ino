/**
 * ============================================================================
 * Project: VitalSync - Smart Hospital Digital Twin
 * Component: Standalone AD8232 ECG Bench Verification Sketch (Arduino IDE 2.3.10)
 * Platform: ESP32-S2 (Native USB CDC)
 * Wiring:
 *   - AD8232 OUTPUT -> GPIO 4 (ADC1_CH3)
 *   - AD8232 LO+    -> GPIO 8
 *   - AD8232 LO-    -> GPIO 9
 *   - AD8232 3.3V   -> 3V3, GND -> GND
 * Purpose:
 *   - Zero external library dependencies (plug-and-play in Arduino IDE)
 *   - Samples at 200 Hz (5 ms interval) to capture QRS complexes without aliasing
 *   - Outputs Raw vs 50 Hz Notch-Filtered ECG for Arduino Serial Plotter
 * ============================================================================
 */

const int ECG_PIN  = 4;
const int LO_PLUS  = 8;
const int LO_MINUS = 9;

// 200 Hz sampling interval (5 ms) -> Fs/4 = 50 Hz notch frequency
const unsigned long SAMPLE_INTERVAL_MS = 5;
unsigned long lastSampleMs = 0;

// 2nd-order IIR 50 Hz Notch Filter coefficients (Fs = 200 Hz, f0 = 50 Hz)
const float NOTCH_B0 = 0.95654323f;
const float NOTCH_B2 = 0.95654323f;
const float NOTCH_A2 = 0.91308645f;

float notch_x1 = 0.0f, notch_x2 = 0.0f;
float notch_y1 = 0.0f, notch_y2 = 0.0f;

void resetFilter() {
  notch_x1 = notch_x2 = notch_y1 = notch_y2 = 0.0f;
}

float applyNotch50Hz(float raw) {
  float filtered = (NOTCH_B0 * raw) + (NOTCH_B2 * notch_x2) - (NOTCH_A2 * notch_y2);
  notch_x2 = notch_x1;
  notch_x1 = raw;
  notch_y2 = notch_y1;
  notch_y1 = filtered;
  return filtered;
}

void setup() {
  Serial.begin(115200);
  delay(4000); // Allow ESP32-S2 native USB to initialize

  pinMode(LO_PLUS, INPUT);
  pinMode(LO_MINUS, INPUT);
  analogReadResolution(12); // 0 - 4095

  Serial.println("ECG Monitor Ready (200 Hz + 50 Hz Notch)");
}

void loop() {
  unsigned long now = millis();
  if (now - lastSampleMs < SAMPLE_INTERVAL_MS) {
    return;
  }
  lastSampleMs = now;

  if (digitalRead(LO_PLUS) == HIGH || digitalRead(LO_MINUS) == HIGH) {
    resetFilter();
    Serial.println("Raw_ECG:0,Filtered_ECG:0");
    return;
  }

  int rawEcg = analogRead(ECG_PIN);
  float filteredEcg = applyNotch50Hz((float)rawEcg);

  // Format compatible with Arduino IDE 2.3.10 Serial Plotter
  Serial.print("Raw_ECG:");
  Serial.print(rawEcg);
  Serial.print(",Filtered_ECG:");
  Serial.println(filteredEcg, 1);
}
