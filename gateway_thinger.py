#!/usr/bin/env python3
# BleuIO → FINDSCANDATA → HibouAir decode → Thinger.io (HTTP Device Callback)
# pip install pyserial requests

import time, re, datetime
import serial
import requests

from secrets import SERIAL_PORT, THINGER_CALLBACK_URL, THINGER_BEARER_TOKEN

# ---------- CONFIG ----------
BAUD = 115200

# Scan 3 seconds for HibouAir board id 220069
SCAN_CMD = "AT+FINDSCANDATA=220069=3"

# Marker used to pick HibouAir frames from the scan output
NEEDLE_LAST = "5B070504"

# How often to run the 3-second scan cycle
LOOP_SEC = 5

READ_TIMEOUT = 0.2
SCAN_HARD_TIMEOUT = 15.0

# Matches:
# [D1:79:29:DB:CB:CC] Device Data [ADV]: 0201061BFF...
ADV_LINE_RE = re.compile(
    r'^\[([0-9A-F:]{17})\]\s+Device Data \[ADV\]:\s+([0-9A-F]+)$',
    re.I
)

# ---------- SERIAL HELPERS ----------
def open_serial():
    return serial.Serial(SERIAL_PORT, BAUD, timeout=READ_TIMEOUT)

def send(ser, cmd):
    if not cmd.endswith("\r\n"):
        cmd += "\r\n"
    ser.write(cmd.encode("utf-8"))

def read_lines_until(ser, stop_fn, hard_timeout=SCAN_HARD_TIMEOUT):
    start = time.time()
    buf = b""
    lines = []
    while time.time() - start < hard_timeout:
        chunk = ser.read(4096)
        if chunk:
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                s = line.decode("utf-8", "ignore").strip()
                if s:
                    lines.append(s)
                    if stop_fn(s):
                        return lines
        else:
            time.sleep(0.02)
    return lines

def ensure_dual_simple(ser):
    send(ser, "AT"); time.sleep(0.2)
    send(ser, "ATV0"); time.sleep(0.3)
    send(ser, "AT+DUAL"); time.sleep(0.6)
    _ = read_lines_until(ser, lambda s: False, hard_timeout=0.4)

def run_findscandata(ser):
    send(ser, SCAN_CMD)
    raw = read_lines_until(ser, lambda s: s.strip().upper() == "SCAN COMPLETE")
    pairs = []
    for s in raw:
        m = ADV_LINE_RE.match(s)
        if m:
            pairs.append((m.group(1).upper(), m.group(2).upper()))
    return pairs

def pick_last_hibouair(pairs):
    for mac, adv in reversed(pairs):
        if NEEDLE_LAST in adv:
            return mac, adv
    return None

# ---------- DECODER ----------
def _swap16_hex(h4):
    return h4[2:4] + h4[0:2]

def decode_hibouair_adv(adv_hex: str):
    adv = adv_hex.upper()
    pos = adv.find("5B0705")
    if pos == -1:
        return None

    def parse_val(offset, reverse=True, scale=1.0, signed=False):
        raw = adv[pos + offset : pos + offset + 4]
        if len(raw) != 4:
            return None
        if reverse:
            raw = _swap16_hex(raw)
        val = int(raw, 16)
        if signed and val > 0x7FFF:
            val -= 0x10000
        return val / scale

    temp_raw = parse_val(22, scale=1, signed=True)
    if temp_raw is None:
        return None
    temperature = round((temp_raw / 10.0), 1)

    humidity = parse_val(26, scale=10)
    if humidity is None:
        return None
    humidity = round(humidity, 1)

    co2_hex = adv[pos + 46 : pos + 50]
    if len(co2_hex) != 4:
        return None
    co2 = int(co2_hex, 16)

    if not (-40 <= temperature <= 85 and 0 <= humidity <= 100 and 250 <= co2 <= 10000):
        return None

    return {"CO2": co2, "temperature": temperature, "humidity": humidity}

def iso_utc_now():
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

# ---------- THINGER PUSH ----------
def push_to_thinger(payload: dict):
    # Thinger expects JSON POST + Authorization: Bearer <token> :contentReference[oaicite:5]{index=5}
    headers = {
        "Authorization": f"Bearer {THINGER_BEARER_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    r = requests.post(THINGER_CALLBACK_URL, json=payload, headers=headers, timeout=10)
    return r.status_code, (r.text[:300] if r.text else "")

def main():
    try:
        ser = open_serial()
    except Exception as e:
        raise SystemExit(f"Could not open serial {SERIAL_PORT}: {e}")

    with ser:
        ensure_dual_simple(ser)

        print("Running… Ctrl+C to stop.")
        print("Serial  :", SERIAL_PORT)
        print("Scan cmd:", SCAN_CMD)
        print("Needle :", NEEDLE_LAST)
        print("Thinger :", THINGER_CALLBACK_URL)

        while True:
            try:
                pairs = run_findscandata(ser)
                pick = pick_last_hibouair(pairs)

                if not pick:
                    print("\n[warn] No HibouAir frame found in this scan window.")
                else:
                    mac, adv_hex = pick
                    decoded = decode_hibouair_adv(adv_hex)

                    print("\n==============================")
                    print("time:", iso_utc_now())
                    print("mac :", mac)

                    if not decoded:
                        print("[warn] decode failed")
                    else:
                        payload = {
                            # helpful metadata for dashboards/buckets
                            "ts": iso_utc_now(),
                            "mac": mac,

                            # measurements
                            "co2_ppm": int(decoded["CO2"]),
                            "temperature_c": float(decoded["temperature"]),
                            "humidity_rh": float(decoded["humidity"]),
                        }

                        print("decoded:", decoded)
                        print("thinger payload:", payload)

                        status, text = push_to_thinger(payload)
                        if 200 <= status < 300:
                            print(f"[ok] pushed to Thinger.io (HTTP {status})")
                        else:
                            print(f"[error] Thinger.io push failed (HTTP {status}) {text}")

                time.sleep(LOOP_SEC)

            except KeyboardInterrupt:
                print("\nBye!")
                break
            except Exception as e:
                print("[error] cycle:", e)
                time.sleep(1.0)

if __name__ == "__main__":
    main()
