import paho.mqtt.client as mqtt
import json
import re
import datetime as dt
from database import SessionLocal
import crud
import asyncio

import os
from dotenv import load_dotenv

load_dotenv()

MQTT_BROKER = os.getenv("MQTT_BROKER", "127.0.0.1")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_CLIENT_ID = os.getenv("MQTT_CLIENT_ID", "backend-client-mqtt")
MQTT_TOPIC_PATTERN = "/iiot/+"
HARDWARE_GATEWAY_ID = os.getenv("HARDWARE_GATEWAY_ID", "IIOT-GATEWAY")
HARDWARE_NODE_ID = os.getenv("HARDWARE_NODE_ID", "e02d6ee6c5f39cfd")


_NODE_NAME = re.compile(r"node[\s_-]*(\d+)")
_NODE_ID = re.compile(r"node\d+")

# ChirpStack DevEUI -> node name. Same mapping as NODE_TOPIC_MAP in the hardware team's
# chirpstack_forwarder.py (each device is forwarded to /iiot/<node>).
DEV_EUI_NODE = {
    "737fa3925c5c2bba": "node1",
    "e02d6ee6c5f39cfd": "node2",
    "b5770a367b5cba7d": "node3",
}


def canonical_node_id(raw) -> str:
    """One ID per device, named like ChirpStack and the MQTT topics: node1, node2, node3, node4.

    node1 / node-1 / node_1 / "NODE 1" -> "node1"; a known DevEUI -> its node name.
    Anything else is returned unchanged.
    """
    text = str(raw).strip()
    if text.lower() in DEV_EUI_NODE:
        return DEV_EUI_NODE[text.lower()]
    match = _NODE_NAME.fullmatch(text.lower())
    if match:
        return f"node{int(match.group(1))}"
    return text


def resolve_node_id(data: dict, topic_dev_eui: str) -> str:
    """Pick the node from the topic first (/iiot/node1), then the payload.

    The forwarder routes by DevEUI to a fixed topic, while device_name is whatever the device
    is called in ChirpStack ("node-1" on 27 Nov, "node1" on 1 Dec), so the topic is the stable one.
    """
    candidates = [topic_dev_eui, data.get("dev_eui"), data.get("node_id"), data.get("device_name")]
    for candidate in candidates:
        if candidate and _NODE_ID.fullmatch(canonical_node_id(candidate)):
            return canonical_node_id(candidate)
    first = next((c for c in candidates if c), HARDWARE_NODE_ID)
    return canonical_node_id(first)


def _flatten(sensor: dict) -> dict:
    """Flatten one level of nesting so {"ina226": {"current": 1}} also reads as "ina226_current".

    The original keys are kept, so flat payloads behave exactly as before.
    """
    flat = dict(sensor)
    for group, inner in sensor.items():
        if isinstance(inner, dict):
            for key, value in inner.items():
                flat.setdefault(f"{group}_{key}", value)
                flat.setdefault(key, value)
    return flat


def normalize_hardware_payload(data: dict, topic_dev_eui: str = "") -> dict:
    """Map any ChirpStack or raw hardware MQTT envelope to the dashboard shape."""
    if isinstance(data.get("data"), dict):
        inner = data.get("data")
    elif isinstance(data.get("val"), dict):
        inner = data.get("val")
    else:
        inner = {}
    # Firmware sends the sensor reading in "val" and the INA226 reading in a sibling
    # "power" group ({"val": {"co_ppm": 1.6}, "power": {"voltage_v": 3.84, "current_ma": 47.8}}),
    # so read the whole envelope, not only "val". Keys inside "val"/"data" win on conflicts.
    sensor = _flatten({**data, **inner})
    raw_dev_eui = data.get("dev_eui") or data.get("node_id") or data.get("device_name") or topic_dev_eui or HARDWARE_NODE_ID

    node_id = resolve_node_id(data, topic_dev_eui)

    # Helper function for safe float parsing
    def get_num(*keys):
        for k in keys:
            v = sensor.get(k)
            if v is not None:
                try:
                    return float(v)
                except (ValueError, TypeError):
                    continue
        return None

    temp = get_num("temperature", "temp", "suhu", "bme688_temp")
    hum = get_num("humidity", "hum", "kelembapan", "bme688_hum")
    press = get_num("pressure", "press", "tekanan", "tekanan_udara", "barometer", "bme688_press")
    co2 = get_num("co2", "co2_ppm")
    co = get_num("co", "co_ppm", "carbon_monoxide")
    pm25 = get_num("pm25", "pm2_5", "pm2.5", "pms7003t_pm25")
    pm10 = get_num("pm10", "pm_10", "pms7003t_pm10")
    h2s = get_num("h2s", "h2s_ppm", "hydrogen_sulfide")
    ch4 = get_num("ch4", "metana", "gas_metana", "methane", "ch4_ppm", "methane_ppm")
    lpg = get_num("lpg", "gas_lpg", "lpg_ppm")
    # The INA226 reading in the firmware's "power" group comes first: the H2S sensor also sends
    # a "voltage" (its analog output) inside "val", which must not be read as the battery voltage.
    power = data.get("power") if isinstance(data.get("power"), dict) else {}

    def power_num(key):
        try:
            return float(power[key]) if power.get(key) is not None else None
        except (ValueError, TypeError):
            return None

    # INA226 battery current (mA). Values sent in amperes are converted to mA.
    current = power_num("current_ma")
    if current is None:
        current = get_num(
            "current_ma", "current_mA", "current", "arus", "arus_ma", "arus_baterai",
            "battery_current", "battery_current_ma", "bat_current", "bus_current",
            "ina226_current", "ina226_current_ma", "i_ma", "ima",
        )
    if current is None:
        current_a = get_num("current_a", "current_A", "battery_current_a", "ina226_current_a", "arus_a")
        if current_a is not None:
            current = round(current_a * 1000, 3)
    # INA226 battery / bus voltage (V). Values sent in millivolts are converted to V.
    voltage = power_num("voltage_v")
    if voltage is None:
        voltage = get_num(
            "battery_voltage", "voltage", "tegangan", "tegangan_baterai", "bus_voltage",
            "battery_v", "bat_voltage", "vbat", "v_bat", "vbus", "bus_v", "load_voltage",
            "ina226_voltage", "ina226_bus_voltage", "voltage_v",
        )
    if voltage is None:
        voltage_mv = get_num("voltage_mv", "voltage_mV", "battery_voltage_mv", "bus_voltage_mv", "vbat_mv", "ina226_voltage_mv")
        if voltage_mv is not None:
            voltage = round(voltage_mv / 1000, 3)

    return {
        "type": "environmental",
        "gateway_id": data.get("gateway_id") or HARDWARE_GATEWAY_ID,
        "node_id": node_id,
        "source_dev_eui": raw_dev_eui,
        "event_id": f"{raw_dev_eui}-{data.get('f_cnt', 0)}",
        "sequence": data.get("f_cnt"),
        "timestamp": data.get("received_at") or data.get("timestamp") or dt.datetime.now(dt.timezone.utc).isoformat(),
        "temperature": temp,
        "humidity": hum,
        "pressure": press,
        "co2": co2,
        "co": co,
        "pm25": pm25,
        "pm10": pm10,
        "h2s": h2s,
        "ch4": ch4,
        "lpg": lpg,
        "current_ma": current,
        "battery_voltage": voltage,
        "source": data.get("source"),
    }


def on_connect(client, userdata, flags, rc, properties=None):
    print(f"[OK] Connected to MQTT broker (rc={rc})")
    client.subscribe([("/iiot/+", 1), ("iiot/+", 1), ("/iiot/#", 1), ("iiot/#", 1)])
    print("[WIFI] Subscribed to IIoT topics (/iiot/+, iiot/+, /iiot/#, iiot/#)")


def on_message(client, userdata, msg):
    manager, loop = userdata
    payload_str = msg.payload.decode(errors="replace")

    parts = [p for p in msg.topic.split("/") if p]
    topic_dev_eui = parts[-1] if parts else HARDWARE_NODE_ID

    print(f"[MQTT RECV] topic={msg.topic} payload={payload_str[:200]}")

    try:
        data = json.loads(payload_str)
        normalized_data = normalize_hardware_payload(data, topic_dev_eui)
        gateway_id = normalized_data["gateway_id"]
        node_id = normalized_data["node_id"]

        print(f"[MQTT BROADCAST] gw={gateway_id} node={node_id} T={normalized_data['temperature']} H={normalized_data['humidity']} I={normalized_data['current_ma']} V={normalized_data['battery_voltage']} P={normalized_data['pressure']} PM25={normalized_data['pm25']}")

        # Broadcast update to WebSocket clients
        if manager and loop:
            asyncio.run_coroutine_threadsafe(
                manager.broadcast_gateway_update(gateway_id, node_id, normalized_data), loop
            )

    except Exception as e:
        print(f"[ERROR] Error processing MQTT message: {e}")
        import traceback
        traceback.print_exc()


def start_mqtt_client(manager=None):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    try:
        if hasattr(mqtt, 'CallbackAPIVersion'):
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=MQTT_CLIENT_ID, userdata=(manager, loop))
        else:
            client = mqtt.Client(client_id=MQTT_CLIENT_ID, userdata=(manager, loop))
    except AttributeError:
        client = mqtt.Client(client_id=MQTT_CLIENT_ID, userdata=(manager, loop))
    client.on_connect = on_connect
    client.on_message = on_message

    try:
        print(f"Connecting to MQTT Broker {MQTT_BROKER}:{MQTT_PORT}...")
        client.connect(MQTT_BROKER, MQTT_PORT, 2)
        client.loop_start()
    except Exception as e:
        print(f"[WARN] Failed to connect to MQTT broker: {e}. Running in HTTP-only mode.")
        return None
    return client
