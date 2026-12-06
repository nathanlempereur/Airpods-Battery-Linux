#!/usr/bin/env python3
"""
debug-airpods.py — affiche les trames Bluetooth brutes des AirPods
pour comprendre un niveau de batterie bizarre ou autres.

Usage (SANS sudo) :  python3 debug-airpods.py [secondes]     (20 par défaut)
Ouvrir le boîtier à côté du PC pendant le scan.
"""
import asyncio
import sys
import time

from bleak import BleakScanner

APPLE_ID = 0x004C
RSSI_MIN = -75
seen = set()


def get_rssi(device, adv):
    for obj in (adv, device):
        v = getattr(obj, "rssi", None)
        if isinstance(v, int):
            return v
    try:
        for item in adv.platform_data:
            if isinstance(item, dict) and "RSSI" in item:
                v = item["RSSI"]
                return int(getattr(v, "value", v))
    except Exception:
        pass
    return None


def on_detect(device, adv):
    raw = adv.manufacturer_data.get(APPLE_ID)
    if not raw:
        return
    rssi = get_rssi(device, adv)
    if rssi is not None and rssi < RSSI_MIN:
        return
    data = bytes(raw)
    i = 0
    while i + 1 < len(data):
        t, ln = data[i], data[i + 1]
        payload = data[i + 2 : i + 2 + ln]
        if t == 0x07 and len(payload) >= 6:
            key = (device.address, data)
            if key not in seen:
                seen.add(key)
                status, pods, extra = payload[3], payload[4], payload[5]
                print(f"[{time.strftime('%H:%M:%S')}] adresse={device.address} rssi={rssi}")
                print(f"  trame      : {data.hex(' ')}")
                print(f"  modèle     : {payload[1]:02x}{payload[2]:02x}")
                print(f"  statut     : {status:08b}")
                print(f"  écouteurs  : octet={pods:02x}  quartet haut={pods >> 4}  quartet bas={pods & 0x0F}")
                print(f"  boîtier    : octet={extra:02x}  flags={extra >> 4:04b}  boîtier={extra & 0x0F}")
                print()
        i += 2 + ln


async def main(seconds):
    print(f"Scan de {seconds} s... (rssi >= {RSSI_MIN})\n")
    async with BleakScanner(detection_callback=on_detect):
        await asyncio.sleep(seconds)
    if not seen:
        print("Aucune trame AirPods reçue : ouvre le boîtier, rapproche-les, relance.")


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 20))
