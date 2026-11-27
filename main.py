#!/usr/bin/env python3
"""Gateway Raspberry Pi — entrypoint utama.

Orkestrasi:
  1. Hubungkan ke MQTT broker (background thread, reconnect otomatis)
  2. Konfigurasi modul LoRa E220 via GPIO + UART
  3. Loop: terima frame dari STM32 → proses → publish ke MQTT

Struktur proyek:
  config.py              → semua konstanta konfigurasi
  lora/e220.py           → driver GPIO + UART modul E220
  mqtt_client/publisher.py → koneksi & publish ke MQTT broker
  sensor/processor.py    → parsing frame & kalkulasi payload

Persiapan sekali saja di Raspberry Pi:
  sudo raspi-config -> Interface Options -> Serial Port
      "login shell over serial?" -> No,  "serial port hardware?" -> Yes  -> reboot
  pip install pyserial gpiozero paho-mqtt
"""

from datetime import datetime, timezone
import time
import threading

import serial

from config import (
    BACKEND_API_URL,
    GATEWAY_CODE,
    GATEWAY_SYNC_KEY,
    TANK_HEIGHT_CM,
)
from lora.e220 import E220
from mqtt_client.publisher import MQTTPublisher
from sensor.processor import hitung_payload, parse_frame
from sensor.syncer import GatewaySyncer

# Batas waktu (detik) sebelum node STM32 dianggap offline/inactive
NODE_TIMEOUT_SEC = 15.0


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_node(syncer: GatewaySyncer, device_code: str) -> dict | None:
    """Cari konfigurasi node di syncer (termasuk alias ID numerik STM32)."""
    node_info = syncer.get_node(device_code)
    if node_info:
        return node_info

    # Alias otomatis untuk Node ID numerik dari firmware STM32 (1, 2, 3, dst.)
    if device_code in ("1", "NODE_1", "N1"):
        node_info = syncer.get_node("STM32-ATA")
    elif device_code in ("2", "NODE_2", "N2"):
        node_info = syncer.get_node("STM32-GED") or syncer.get_node("STM32-ATB")
    elif device_code in ("3", "NODE_3", "N3"):
        node_info = (
            syncer.get_node("STM32-DLIKES")
            or syncer.get_node("STM32-ATC")
            or syncer.get_node("STM32-BED")
            or syncer.get_node("STM32-C01")
        )
        # Jika nama tangki ke-3 di backend berbeda, ambil mapping lain selain node 1 & 2
        if not node_info:
            for code, info in syncer.mappings.items():
                if code not in ("STM32-ATA", "STM32-GED", "STM32-ATB"):
                    node_info = info
                    break
    elif device_code.isdigit():
        # Untuk node ke-4 ke atas (misal "4", "5"), ambil berdasarkan urutan mapping jika belum exact match
        idx = int(device_code) - 1
        daftar = list(syncer.mappings.values())
        if 0 <= idx < len(daftar):
            node_info = daftar[idx]

    # Alias otomatis jika STM32-ATB belum terdaftar tapi STM32-GED ada di database
    if not node_info and device_code == "STM32-ATB" and "STM32-GED" in syncer.mappings:
        node_info = syncer.mappings["STM32-GED"]

    # Fallback jika STM32 masih mengirim format lama (DEFAULT)
    if not node_info and device_code == "DEFAULT" and syncer.mappings:
        kode_fallback = next(iter(syncer.mappings))
        node_info = syncer.mappings[kode_fallback]

    return node_info


def main() -> None:
    # ------------------------------------------------------------------
    # 1. Sync Konfigurasi Tangki dari Backend
    # ------------------------------------------------------------------
    syncer = GatewaySyncer(
        api_base_url=BACKEND_API_URL,
        gateway_code=GATEWAY_CODE,
        sync_key=GATEWAY_SYNC_KEY,
    )
    # Lakukan sinkronisasi (jika gagal, akan otomatis membaca cache lokal)
    syncer.fetch_sync()

    # ------------------------------------------------------------------
    # 2. MQTT Publisher (dengan Store-and-Forward SQLite buffer)
    # ------------------------------------------------------------------
    mqtt = MQTTPublisher()
    mqtt.connect()

    # Pelacakan status aktif/offline setiap node STM32
    boot_time = time.monotonic()
    node_states_lock = threading.Lock()
    node_states: dict[str, dict] = {}
    for info in syncer.mappings.values():
        sid = info.get("sensorNodeId")
        tid = info.get("tankId")
        if sid and tid:
            node_states[sid] = {
                "tank_id": tid,
                "sensor_node_id": sid,
                "device_code": info.get("deviceCode", sid),
                "status": "unknown",
                "last_seen": boot_time,
            }

    def publish_node_status(state: dict, new_status: str) -> bool:
        """Kirim perubahan status node STM32 ke topik hospital/{tank_id}/status."""
        if not mqtt.is_connected:
            return False
        status_payload = {
            "tank_id": state["tank_id"],
            "sensor_node_id": state["sensor_node_id"],
            "status": new_status,
            "timestamp": _iso_now(),
        }
        topic = f"hospital/{state['tank_id']}/status"
        mqtt.publish(status_payload, topic=topic)
        print(f"[Status] Node '{state['device_code']}' -> {new_status.upper()}")
        return True

    # Heartbeat periodik gateway ke backend via MQTT (setiap 30 detik)
    def heartbeat_loop():
        while True:
            time.sleep(30)
            if mqtt.is_connected:
                hb_payload = {
                    "device_code": GATEWAY_CODE,
                    "type": "gateway",
                    "timestamp": _iso_now(),
                }
                mqtt.publish(hb_payload, topic="hospital/gateway/heartbeat")

    # Watchdog status node STM32 (cek timeout setiap 5 detik)
    def node_watchdog_loop():
        while True:
            time.sleep(5)
            now = time.monotonic()
            with node_states_lock:
                for state in node_states.values():
                    if state["status"] != "offline" and (now - state["last_seen"]) > NODE_TIMEOUT_SEC:
                        if publish_node_status(state, "offline"):
                            state["status"] = "offline"

    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=node_watchdog_loop, daemon=True).start()

    # ------------------------------------------------------------------
    # 3. LoRa E220 — konfigurasi & loop terima data
    # ------------------------------------------------------------------
    with E220() as lora:
        print("[LoRa] Mengkonfigurasi modul E220...")
        if not lora.konfigurasi():
            print("[LoRa] Modul tidak merespons. Periksa kabel dan pengaturan serial.")
            mqtt.disconnect()
            return

        print("[LoRa] Siap. Menunggu data dari node STM32...\n")

        while True:
            try:
                baris = lora.baca_baris()
                if baris is None:
                    continue

                print(f"[DEBUG UART] Diterima mentah: {baris!r}")

                hasil = parse_frame(baris)
                if hasil is None:
                    print(f"[LoRa] Data tidak dikenal: {baris!r}")
                    continue

                device_code, jarak_cm, nomor_urut, rssi = hasil

                teks_jarak = (
                    "tidak ada pantulan" if jarak_cm == 0
                    else f"{jarak_cm:.1f} cm"
                )
                teks_rssi = f" | RSSI: {rssi} dBm" if rssi is not None else ""
                print(f"[{time.strftime('%H:%M:%S')}] [{device_code}] Ukur #{nomor_urut}: {teks_jarak}{teks_rssi}")

                node_info = _resolve_node(syncer, device_code)
                if not node_info:
                    print(f"[Gateway] Peringatan: Node '{device_code}' tidak terdaftar di mapping! Abaikan.")
                    continue

                tank_id        = node_info["tankId"]
                sensor_node_id = node_info["sensorNodeId"]

                # Tandai node STM32 aktif (termasuk saat jarak 0 karena STM32 tetap hidup & memancar)
                with node_states_lock:
                    state = node_states.get(sensor_node_id)
                    if state is None:
                        state = {
                            "tank_id": tank_id,
                            "sensor_node_id": sensor_node_id,
                            "device_code": node_info.get("deviceCode", device_code),
                            "status": "unknown",
                            "last_seen": time.monotonic(),
                        }
                        node_states[sensor_node_id] = state
                    else:
                        state["last_seen"] = time.monotonic()

                    if state["status"] != "active":
                        if publish_node_status(state, "active"):
                            state["status"] = "active"

                # Kirim level air ke MQTT hanya jika jarak valid (> 0)
                if jarak_cm > 0:
                    capacity = node_info.get("capacityLiters", 200.0)
                    min_dist = node_info.get("minDistanceCm", 30.0)
                    max_dist = node_info.get("maxDistanceCm", TANK_HEIGHT_CM)

                    payload = hitung_payload(
                        jarak_cm=jarak_cm,
                        nomor_urut=nomor_urut,
                        tank_id=tank_id,
                        sensor_node_id=sensor_node_id,
                        tank_capacity_liters=capacity,
                        tank_height_cm=TANK_HEIGHT_CM,
                        rssi=rssi,
                        min_distance_cm=min_dist,
                        max_distance_cm=max_dist,
                    )

                    topic = f"hospital/{tank_id}/level"
                    mqtt.publish(payload, topic=topic)

            except KeyboardInterrupt:
                print("\n[Gateway] Dihentikan oleh pengguna.")
                break
            except serial.SerialException as e:
                print(f"[Serial] Error: {e}. Menunggu 3 detik...")
                time.sleep(3)

    # ------------------------------------------------------------------
    # 4. Cleanup
    # ------------------------------------------------------------------
    mqtt.disconnect()
    print("[Gateway] Selesai.")


if __name__ == "__main__":
    main()
