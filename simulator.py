"""Simulate the SINERGI LoRaWAN nodes as they reach EMQX.

Real path: node (STM32WL/E77) -> LoRaWAN uplink (9 bytes) -> ChirpStack -> chirpstack_forwarder.py
-> EMQX topic /iiot/<node>. This script publishes exactly what the hardware team's forwarder
publishes (repo ChristianRiovaldo/iiot-predictive-maintenance, node2/tools/chirpstack_forwarder.py):

    {
      "device_name": "node1",
      "packet_id": 35,                 <- ChirpStack fCnt
      "sensor_type": "ID_PMS7003T",
      "val": {"pm2_5": 20, "pm10": 25},
      "unit": "ug/m3",
      "power": {"voltage_v": 3.25, "current_ma": 9.8},   <- INA226
      "fPort": 2
    }

One uplink carries one sensor. The current firmware is in dummy mode and rotates the sensor
ID 1..5 on every uplink; that is the default here too (--sensor rotate).

Examples:
    python simulator.py                                   # node1, rotating sensors, every 15 s
    python simulator.py --nodes node1 node2 node3 node4   # all four nodes
    python simulator.py --sensor pms                      # node1 always sends PMS7003T
    python simulator.py --sensor co --scenario swap       # CO, then BME688 after 60 s
    python simulator.py --sensor pms --scenario unplug    # PMS, then no sensor (ID_NONE)
    python simulator.py --scenario offline                # stops sending -> node offline
    python simulator.py --interval 2 --dry-run            # fast, print only
"""

import argparse
import json
import os
import random
import time
from pathlib import Path

import paho.mqtt.client as mqtt
from dotenv import load_dotenv

load_dotenv()

MQTT_BROKER = os.getenv("MQTT_BROKER", "127.0.0.1")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
STATE_FILE = Path(os.getenv("SIMULATOR_STATE_FILE", "state.json"))
DEFAULT_INTERVAL = 15.0  # seconds between uplinks, confirmed by the hardware team
F_PORT = 2

# Same IDs and names as ENV_SENSOR_MAP in the forwarder / the firmware.
ENV_SENSOR_MAP = {
    0: "ID_NONE",
    1: "ID_BME688",
    2: "ID_CO_I2C",
    3: "ID_PMS7003T",
    4: "ID_CO2_UART",
    5: "ID_H2S_SEN0568",
}
SENSOR_IDS = {"none": 0, "bme688": 1, "co": 2, "pms": 3, "co2": 4, "h2s": 5}


# ── 9-byte payload values (what the node puts in val1 / val2) ────────────────

def sensor_raw(sensor_id: int) -> tuple[int, int]:
    """val1 (int16) and val2 (uint16) as the firmware encodes them for each sensor."""
    if sensor_id == 1:  # BME688: temperature x10, humidity x10
        return round(random.uniform(24.0, 34.0) * 10), round(random.uniform(45.0, 80.0) * 10)
    if sensor_id == 2:  # CO: ppm x10
        return round(random.uniform(0.5, 15.0) * 10), 0
    if sensor_id == 3:  # PMS7003T: PM2.5, PM10 in ug/m3
        pm25 = random.randint(8, 60)
        return pm25, pm25 + random.randint(3, 20)
    if sensor_id == 4:  # CO2: ppm
        return random.randint(420, 1200), 0
    if sensor_id == 5:  # H2S SEN0568: ADC raw, output voltage x100
        adc = random.randint(200, 900)
        return adc, round(adc * 3.3 / 4095 * 100)
    return 0, 0


def parse_env_sensor(sensor_id: int, val1: int, val2: int) -> tuple[dict, str]:
    """Copied from the forwarder: turn val1/val2 into the "val" object and its unit."""
    if sensor_id == 1:
        return {"temperature": round(val1 / 10.0, 2), "humidity": round(val2 / 10.0, 2)}, "°C, %"
    if sensor_id == 2:
        return {"co_ppm": round(val1 / 10.0, 2)}, "PPM"
    if sensor_id == 3:
        return {"pm2_5": val1, "pm10": val2}, "ug/m3"
    if sensor_id == 4:
        return {"co2": val1}, "PPM"
    if sensor_id == 5:
        return {"adc_raw": val1, "voltage": round(val2 / 100.0, 2)}, "V"
    return {"status": "no_env_sensor"}, "-"


def make_uplink(node: str, f_cnt: int, sensor_id: int) -> dict:
    """The JSON the forwarder publishes for one uplink."""
    val1, val2 = sensor_raw(sensor_id)
    val, unit = parse_env_sensor(sensor_id, val1, val2)
    return {
        "device_name": node,
        "packet_id": f_cnt,
        "sensor_type": ENV_SENSOR_MAP[sensor_id],
        "val": val,
        "unit": unit,
        "power": {
            # Same dummy ranges as the firmware: v_bus 3.20..3.39 V, i_bus 8.0..19.9 mA.
            "voltage_v": round(random.uniform(3.20, 3.39), 2),
            "current_ma": round(random.uniform(8.0, 19.9), 1),
        },
        "fPort": F_PORT,
    }


# ── Packet counters survive restarts, like ChirpStack's fCnt ─────────────────

def load_counters() -> dict:
    try:
        values = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {k: int(v) for k, v in values.items()} if isinstance(values, dict) else {}
    except (FileNotFoundError, ValueError, TypeError, json.JSONDecodeError):
        return {}


def save_counters(counters: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(counters), encoding="utf-8")


# ── Main loop ─────────────────────────────────────────────────────────────

def sensor_for(args, node_index: int, tick: int, after_event: bool) -> int | None:
    """Sensor ID to send this uplink, or None to send nothing (node offline)."""
    if after_event:
        if args.scenario == "swap":
            return SENSOR_IDS["bme688"]
        if args.scenario == "unplug":
            return SENSOR_IDS["none"]
        if args.scenario == "offline":
            return None
    if args.sensor == "rotate":
        # Firmware dummy mode: 1,2,3,4,5,1,... Nodes start at different sensors.
        return (tick + node_index) % 5 + 1
    return SENSOR_IDS[args.sensor]


def main() -> None:
    parser = argparse.ArgumentParser(description="SINERGI LoRaWAN node simulator (forwarder payload format)")
    parser.add_argument("--nodes", nargs="+", default=["node1"], help="nodes to simulate, e.g. node1 node2 node3 node4")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL, help="seconds between uplinks (default 15)")
    parser.add_argument(
        "--sensor",
        choices=["rotate", *SENSOR_IDS],
        default="rotate",
        help="rotate: sensor ID 1..5 per uplink like the dummy firmware; or a fixed sensor",
    )
    parser.add_argument(
        "--scenario",
        choices=["normal", "swap", "unplug", "offline"],
        default="normal",
        help="what happens after --event-after: swap = switch to BME688, unplug = ID_NONE, offline = stop sending",
    )
    parser.add_argument("--event-after", type=float, default=60.0, help="seconds before the scenario event (default 60)")
    parser.add_argument("--loss", type=float, default=0.0, help="chance 0..1 that an uplink is lost, like a weak LoRa link")
    parser.add_argument("--dry-run", action="store_true", help="print only, do not publish")
    args = parser.parse_args()

    client = None
    if not args.dry_run:
        client = mqtt.Client()
        client.connect(MQTT_BROKER, MQTT_PORT, 60)
        client.loop_start()

    counters = load_counters()
    print(f"[SIM] broker {MQTT_BROKER}:{MQTT_PORT} | nodes {', '.join(args.nodes)} | every {args.interval}s")
    print(f"[SIM] sensor {args.sensor} | scenario {args.scenario} (after {args.event_after}s) | loss {args.loss} | dry-run {args.dry_run}")

    started = time.monotonic()
    announced = False
    tick = 0
    try:
        while True:
            after_event = args.scenario != "normal" and time.monotonic() - started >= args.event_after
            if after_event and not announced:
                what = {"swap": "sensor diganti ke BME688", "unplug": "sensor dicabut (ID_NONE)", "offline": "node berhenti mengirim"}
                print(f"[SIM] --- {args.scenario}: {what[args.scenario]} ---")
                announced = True

            for index, node in enumerate(args.nodes):
                sensor_id = sensor_for(args, index, tick, after_event)
                if sensor_id is None:
                    continue
                counters[node] = counters.get(node, 0) + 1
                uplink = make_uplink(node, counters[node], sensor_id)
                topic = f"/iiot/{node}"
                if random.random() < args.loss:
                    print(f"[LOST] {topic} packet_id={uplink['packet_id']} {uplink['sensor_type']}")
                    continue
                if client is not None:
                    # The forwarder publishes pretty-printed JSON with QoS 1.
                    client.publish(topic, json.dumps(uplink, indent=2), qos=1).wait_for_publish()
                print(f"[SEND] {topic} packet_id={uplink['packet_id']} {uplink['sensor_type']} val={uplink['val']} power={uplink['power']}")

            save_counters(counters)
            tick += 1
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[STOP] Simulator stopped.")
    finally:
        if client is not None:
            client.loop_stop()
            client.disconnect()


if __name__ == "__main__":
    main()
