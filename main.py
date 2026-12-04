from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, HTTPException, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import database
import models
import crud
from mqtt_client import start_mqtt_client
import discord_notifier
import hmac
import hashlib
import base64
import json
import asyncio
import datetime
import os
import time
from typing import Optional
from sqlalchemy import text
from thresholds import get_thresholds, sensor_status

JWT_SECRET = "liquidglass_secret_token_2026"


# ── JWT Verification ─────────────────────────────────────────────

def _b64url_decode(s: str) -> bytes:
    pad = 4 - len(s) % 4
    if pad != 4:
        s += '=' * pad
    return base64.urlsafe_b64decode(s)


def create_jwt(payload: dict) -> str:
    # 24h expiration
    payload_copy = payload.copy()
    payload_copy['exp'] = int(datetime.datetime.utcnow().timestamp()) + (24 * 3600)
    
    header = {"alg": "HS256", "typ": "JWT"}
    header_b64 = base64.urlsafe_b64encode(json.dumps(header).encode('utf-8')).decode('utf-8').rstrip('=')
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload_copy).encode('utf-8')).decode('utf-8').rstrip('=')
    
    message = f"{header_b64}.{payload_b64}".encode('utf-8')
    sig = hmac.new(JWT_SECRET.encode('utf-8'), message, hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode('utf-8').rstrip('=')
    
    return f"{header_b64}.{payload_b64}.{sig_b64}"

def verify_jwt(token: str):
    try:
        parts = token.split('.')
        if len(parts) != 3:
            return None
        header_b64, payload_b64, sig_b64 = parts
        message = f"{header_b64}.{payload_b64}".encode('utf-8')
        expected_sig = hmac.new(JWT_SECRET.encode('utf-8'), message, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload_json = _b64url_decode(payload_b64).decode('utf-8')
        payload = json.loads(payload_json)
        if 'exp' in payload and payload['exp'] < datetime.datetime.utcnow().timestamp():
            return None
        return payload
    except Exception as e:
        print(f"JWT error: {e}")
        return None


# ── RBAC ─────────────────────────────────────────────────────────

def get_accessible_gateways(company_id: str, features: list):
    if 'view_all_nodes' in features or company_id == 'comp_fmipa_ugm':
        return None  # None = all gateways
        
    db = database.SessionLocal()
    try:
        # We find gateways that belong to this company
        gateways = db.query(models.Gateway).filter(models.Gateway.company_id == company_id).all()
        claimed_devices = [gw.id for gw in gateways]
        
        # Fallback to hardcoded just in case they haven't been provisioned yet
        COMPANY_GATEWAYS = {
            "comp_ikea_id": ["IIOT-GATEWAY"],
            "comp_indogrosir": ["IIOT-GATEWAY"],
        }
        legacy_gateways = COMPANY_GATEWAYS.get(company_id, [])
        
        return list(set(claimed_devices + legacy_gateways))
    finally:
        db.close()

# ── Data Formatting ──────────────────────────────────────────────

def format_env_node(node, env_config, latest_data, hourly_data, online_override=None, last_update_override=None,
                    field_seen=None, now=None):
    """Format an environmental node with its sensor data.

    field_seen: {sensor id: epoch seconds it last arrived} from the live MQTT state. Each sensor then
    gets "updatedAt" (one per packet, for the card history) and "stale" (late, "tertunda").
    """
    field_seen = field_seen or {}
    now = now or time.time()
    threshold_config = get_thresholds()
    hourly_trend = []
    sensors = []
    ispu_info = {"value": 0, "label": "Offline", "color": "#6b7280", "status": "baik"}

    sensor_definitions = [
        ("temperature", "Suhu", "BME688"),
        ("humidity", "Kelembapan", "BME688"),
        ("pressure", "Tekanan Udara", "BME688"),
        ("co2", "CO2", "CO2"),
        ("co", "CO", "CO"),
        ("pm25", "PM 2.5", "PMS7003T"),
        ("pm10", "PM 10", "PMS7003T"),
        ("h2s", "H2S", "H2S"),
        ("ch4", "Gas Metana", "Metana"),
        ("lpg", "Gas LPG", "LPG"),
        ("current_ma", "Arus", "INA226"),
        ("battery_voltage", "Tegangan Baterai", "INA226"),
    ]

    if latest_data and (online_override is not False):
        # Calculate ISPU if not provided directly by Prometheus
        if not latest_data.ispu:
            latest_data.ispu = crud.calculate_ispu(
                pm10=getattr(latest_data, "pm10", 0) or 0,
                pm25=getattr(latest_data, "pm25", 0) or 0,
                co=getattr(latest_data, "co", 0) or 0,
            )
            
        ispu_info = crud.get_ispu_level(latest_data.ispu)
        ispu_info["value"] = latest_data.ispu

        for sid, label, hw_sensor in sensor_definitions:
            cfg = threshold_config.get(sid, {})
            val = getattr(latest_data, sid, None)
            thresh = cfg.get("threshold", 100)
            unit = cfg.get("unit", "")
            direction = cfg.get("direction", "high")
            seen_at = field_seen.get(sid)
            sensors.append({
                "id": sid,
                "label": label,
                "sensor": hw_sensor,
                "value": val,
                "unit": unit,
                "threshold": thresh,
                "min": cfg.get("min", 0),
                "max": cfg.get("max", thresh * 1.5 if thresh else 100),
                "status": sensor_status(val, thresh, direction),
                "updatedAt": (
                    datetime.datetime.fromtimestamp(seen_at, tz=datetime.timezone.utc).isoformat()
                    if seen_at and val is not None else None
                ),
                "stale": bool(seen_at and val is not None and now - seen_at > STALE_AFTER_SECONDS),
            })
    else:
        ispu_info = {"value": 0, "label": "Offline", "color": "#6b7280", "status": "offline"}
        for sid, label, hw_sensor in sensor_definitions:
            cfg = threshold_config.get(sid, {})
            thresh = cfg.get("threshold", 100)
            sensors.append({
                "id": sid,
                "label": label,
                "sensor": hw_sensor,
                "value": None,
                "unit": cfg.get("unit", ""),
                "threshold": thresh,
                "min": cfg.get("min", 0),
                "max": cfg.get("max", thresh * 1.5 if thresh else 100),
                "status": "offline",
            })

    if hourly_data:
        for h in hourly_data:
            hourly_trend.append({
                "time": h.timestamp.isoformat(),
                "temperature": h.temperature,
                "humidity": h.humidity,
                "pressure": getattr(h, "pressure", None),
                "co2": getattr(h, "co2", None),
                "co": getattr(h, "co", None),
                "pm25": h.pm25,
                "pm10": getattr(h, "pm10", None),
                "h2s": getattr(h, "h2s", None),
                "ch4": getattr(h, "ch4", None),
                "lpg": getattr(h, "lpg", None),
                "current_ma": getattr(h, "current_ma", None),
                "battery_voltage": getattr(h, "battery_voltage", None),
                "ispu": h.ispu,
            })
        hourly_trend.reverse()

    return {
        "id": node.id,
        "name": node.name,
        "type": node.type,
        "zone": node.zone,
        "online": online_override if online_override is not None else node.online,
        "lastUpdate": last_update_override if last_update_override is not None else (node.last_update.isoformat() if node.last_update else ""),
        "sensors": sensors,
        "ispu": ispu_info,
        "hourlyTrend": hourly_trend,
        "envConfig": {
            "tempThreshold": threshold_config["temperature"]["threshold"],
            "humThreshold": threshold_config["humidity"]["threshold"],
            "pressureThreshold": threshold_config["pressure"]["threshold"],
            "co2Threshold": threshold_config["co2"]["threshold"],
            "coThreshold": threshold_config["co"]["threshold"],
            "pm25Threshold": threshold_config["pm25"]["threshold"],
            "pm10Threshold": threshold_config["pm10"]["threshold"],
            "h2sThreshold": threshold_config["h2s"]["threshold"],
            "ch4Threshold": threshold_config["ch4"]["threshold"],
            "lpgThreshold": threshold_config["lpg"]["threshold"],
            "currentThreshold": threshold_config["current_ma"]["threshold"],
            "voltageThreshold": threshold_config.get("battery_voltage", {}).get("threshold"),
        },
        "telemetry": {
            "sequence": getattr(latest_data, "sequence", None) if latest_data else None,
            "source": getattr(latest_data, "source", {}) if latest_data else {},
        },
    }


def format_vision_node(node, config, latest_snapshot, online_override=None, last_update_override=None):
    """Format an AI Vision node with its config and latest detection."""
    vision_config = None
    last_detection = None

    if config:
        vision_config = {
            "streamUrl": config.stream_url or "",
            "roomArea": config.room_area,
            "confidenceThreshold": config.confidence_threshold,
            "densityWarning": config.density_warning,
            "densityAlert": config.density_alert,
        }

    if latest_snapshot:
        last_detection = {
            "personCount": latest_snapshot.person_count,
            "density": latest_snapshot.density,
            "densityLevel": latest_snapshot.density_level,
            "timestamp": latest_snapshot.timestamp.isoformat(),
        }

    return {
        "id": node.id,
        "name": node.name,
        "type": node.type,
        "zone": node.zone,
        "online": online_override if online_override is not None else node.online,
        "lastUpdate": last_update_override if last_update_override is not None else (node.last_update.isoformat() if node.last_update else ""),
        "visionConfig": vision_config,
        "lastDetection": last_detection,
    }


def format_gateway_data(db, gateway, accessible_gateways=None):
    """Format a gateway with all its nodes."""
    if accessible_gateways is not None and gateway.id not in accessible_gateways:
        return None

    nodes = crud.get_nodes_by_gateway(db, gateway.id)
    formatted_nodes = []

    for node in nodes:
        if node.type == "environmental":
            env_config = crud.get_env_config(db, node.id)
            hourly_data = crud.get_node_sensor_trend(db, node.id, limit=24)
            latest = hourly_data[0] if hourly_data else None
            formatted_nodes.append(format_env_node(node, env_config, latest, hourly_data))
        elif node.type == "ai_vision":
            config = crud.get_vision_config(db, node.id)
            snapshots = crud.get_vision_snapshots(db, node.id, limit=1)
            latest_snap = snapshots[0] if snapshots else None
            formatted_nodes.append(format_vision_node(node, config, latest_snap))

    return {
        "id": gateway.id,
        "name": gateway.name,
        "location": gateway.location,
        "lat": gateway.lat,
        "lon": gateway.lon,
        "online": gateway.online,
        "lastUpdate": gateway.last_update.isoformat() if gateway.last_update else "",
        "nodes": formatted_nodes,
    }


def format_gateway_data_prometheus(db, gateway, prom_state, accessible_gateways=None):
    """Format a gateway with all its nodes, using Prometheus data for latest values."""
    if accessible_gateways is not None and gateway.id not in accessible_gateways:
        return None

    nodes = crud.get_nodes_by_gateway(db, gateway.id)
    formatted_nodes = []
    
    any_node_online = False
    latest_gateway_update = gateway.last_update.isoformat() if gateway.last_update else ""

    for node in nodes:
        node_prom_data = prom_state.get(node.id, {})
        
        # online / tertunda / offline from the time of the node's last data (see freshness()).
        # "tertunda" still counts as online: the last values stay on the dashboard, marked late.
        ts = node_prom_data.get('timestamp', 0)
        now = time.time()
        node_status = freshness(now - ts, NODE_TTL_SECONDS) if ts else "offline"
        is_online = node_status != "offline"
        last_update_str = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat() if ts else (node.last_update.isoformat() if node.last_update else "")
        
        if is_online:
            any_node_online = True
            
        if ts and (not latest_gateway_update or last_update_str > latest_gateway_update):
            latest_gateway_update = last_update_str
        
        if node.type == "environmental":
            env_config = crud.get_env_config(db, node.id)
            
            # Reconstruct latest_data object from Prometheus values
            class MockLatestData:
                def __init__(self, data):
                    self.temperature = data.get('temperature')
                    self.humidity = data.get('humidity')
                    self.pressure = data.get('pressure')
                    self.co2 = data.get('co2')
                    self.co = data.get('co')
                    self.pm25 = data.get('pm25')
                    self.pm10 = data.get('pm10')
                    self.h2s = data.get('h2s')
                    self.ch4 = data.get('ch4') if data.get('ch4') is not None else data.get('metana')
                    self.lpg = data.get('lpg')
                    self.current_ma = data.get('current_ma')
                    self.battery_voltage = data.get('battery_voltage')
                    self.sequence = data.get('sequence')
                    self.source = data.get('source') or {}
                    self.ispu = data.get('ispu')
            
            latest = MockLatestData(node_prom_data) if (node_prom_data and is_online) else None
            
            formatted = format_env_node(
                node, env_config, latest, [], online_override=is_online, last_update_override=last_update_str,
                field_seen=node_prom_data.get('field_seen') if is_online else None, now=now,
            )
            formatted["status"] = node_status
            formatted_nodes.append(formatted)
            
        elif node.type == "ai_vision":
            config = crud.get_vision_config(db, node.id)
            
            # Reconstruct latest_snapshot object from Prometheus values
            class MockLatestSnapshot:
                def __init__(self, data):
                    self.person_count = int(data.get('person_count', 0))
                    self.density = data.get('density', 0)
                    # Simple logic to reconstruct density_level
                    warn = config.density_warning if config else 0.05
                    alert = config.density_alert if config else 0.1
                    if self.density >= alert:
                        self.density_level = "danger"
                    elif self.density >= warn:
                        self.density_level = "warning"
                    else:
                        self.density_level = "normal"
                    
                    # Convert timestamp back to datetime if available
                    ts_data = data.get('timestamp')
                    self.timestamp = datetime.datetime.fromtimestamp(ts_data, tz=datetime.timezone.utc) if ts_data else datetime.datetime.utcnow()

            latest_snap = MockLatestSnapshot(node_prom_data) if (node_prom_data and is_online) else None
            formatted_nodes.append(format_vision_node(node, config, latest_snap, online_override=is_online, last_update_override=last_update_str))

    return {
        "id": gateway.id,
        "name": gateway.name,
        "location": gateway.location,
        "lat": gateway.lat,
        "lon": gateway.lon,
        "online": any_node_online if nodes else gateway.online,
        "lastUpdate": latest_gateway_update,
        "nodes": formatted_nodes,
    }


# ── WebSocket Manager ────────────────────────────────────────────

# Timing of the LoRaWAN nodes (firmware APP_TX_DUTYCYCLE = 60 s, one uplink per minute).
# A node or parameter goes through three states as time passes since its last data:
#   0 .. SEND_INTERVAL + DELAY_GRACE   -> "online"   (data on schedule)
#   .. FIELD_TTL / NODE_TTL            -> "tertunda" (late: last value still shown, marked late)
#   after that                         -> parameter hidden / node "offline", until data arrives again
SEND_INTERVAL_SECONDS = int(os.getenv("SEND_INTERVAL_SECONDS", "60"))
DELAY_GRACE_SECONDS = int(os.getenv("DELAY_GRACE_SECONDS", "15"))
STALE_AFTER_SECONDS = SEND_INTERVAL_SECONDS + DELAY_GRACE_SECONDS
# A parameter not received for this long is hidden ("no data").
FIELD_TTL_SECONDS = int(os.getenv("FIELD_TTL_SECONDS", "90"))
# The node counts as offline after this long without any message.
NODE_TTL_SECONDS = int(os.getenv("NODE_TTL_SECONDS", "90"))


def freshness(age: float, ttl: float) -> str:
    """online / tertunda / offline for something last seen `age` seconds ago."""
    if age <= STALE_AFTER_SECONDS:
        return "online"
    if age <= ttl:
        return "tertunda"
    return "offline"


class ConnectionManager:
    def __init__(self):
        self.active_connections: list[dict] = []
        self.latest_realtime_state: dict[str, dict] = {}
        self.node_last_seen: dict[str, float] = {}
        # When each parameter of each node was last received, so a sensor that was
        # unplugged (or left out of the payload) disappears instead of showing its old value.
        self.field_last_seen: dict[str, dict[str, float]] = {}
        # Last state pushed per node (see signature()), so the watchdog only pushes changes.
        self.last_signature: dict[str, tuple] = {}

    def remember(self, node_id: str, data: dict, now: float) -> None:
        """Store the fields of one MQTT message and stamp each with the arrival time."""
        self.node_last_seen[node_id] = now
        state = self.latest_realtime_state.setdefault(node_id, {})
        seen = self.field_last_seen.setdefault(node_id, {})
        for key, value in self._realtime_state(data).items():
            if key == "timestamp":
                continue
            state[key] = value
            seen[key] = now
        state["timestamp"] = now

    def fresh_state(self, node_id: str, now: float) -> dict:
        """Live state of a node with only the fields received in the last FIELD_TTL_SECONDS.

        Expired fields are dropped from memory too. Returns {} when the node is not live.
        """
        if now - self.node_last_seen.get(node_id, 0) > NODE_TTL_SECONDS:
            return {}
        state = self.latest_realtime_state.get(node_id, {})
        seen = self.field_last_seen.get(node_id, {})
        for key in [k for k in state if k != "timestamp" and now - seen.get(k, 0) > FIELD_TTL_SECONDS]:
            state.pop(key, None)
            seen.pop(key, None)
        fresh = dict(state)
        # When each remaining parameter last arrived (epoch seconds), for "tertunda" and per-packet history.
        fresh["field_seen"] = dict(seen)
        return fresh

    def signature(self, node_id: str, now: float) -> tuple:
        """What the dashboard shows for a node: its state and which parameters are present/late.
        The watchdog pushes an update whenever this changes, even when no new message arrives."""
        last = self.node_last_seen.get(node_id, 0)
        if not last:
            return ("offline",)
        seen = self.field_last_seen.get(node_id, {})
        fields = tuple(sorted(
            (key, freshness(now - ts, FIELD_TTL_SECONDS)) for key, ts in seen.items()
            if now - ts <= FIELD_TTL_SECONDS
        ))
        return (freshness(now - last, NODE_TTL_SECONDS), fields)

    def forget(self, node_id: str) -> None:
        self.latest_realtime_state.pop(node_id, None)
        self.field_last_seen.pop(node_id, None)
        self.last_signature.pop(node_id, None)

    def apply_live_state(self, prom_state: dict, node_ids: list[str], now: float) -> None:
        """For nodes that are live over MQTT, the fresh MQTT state replaces the Prometheus values.

        Prometheus keeps returning a metric for a few minutes after it stops, which made unplugged
        sensors look "stuck". Nodes that are not live keep their Prometheus values (e.g. right
        after a backend restart).
        """
        for node_id in node_ids:
            fresh = self.fresh_state(node_id, now)
            if fresh:
                prom_state[node_id] = fresh
            else:
                self.forget(node_id)

    @staticmethod
    def _realtime_state(data: dict) -> dict:
        state = {key: data[key] for key in (
            "temperature", "humidity", "pressure", "co2", "co", "pm25", "pm10", "h2s", "ch4", "lpg", "current_ma",
            "battery_voltage", "person_count", "density", "ispu", "sequence", "source"
        ) if key in data and data[key] is not None}
        timestamp = data.get("timestamp")
        if timestamp:
            try:
                state["timestamp"] = datetime.datetime.fromisoformat(timestamp).timestamp()
            except (TypeError, ValueError):
                pass
        return state

    async def connect(self, websocket: WebSocket, token: str):
        await websocket.accept()
        try:
            payload = verify_jwt(token)
            if not payload:
                raise Exception("Invalid JWT")
            
            features = payload.get("features", [])
            company_id = payload.get("company_id")
            accessible_gateways = get_accessible_gateways(company_id, features)

            # Send initial full state
            db = database.SessionLocal()
            try:
                gateways = crud.get_gateways(db)
                db_gw_ids = set([gw.id for gw in gateways])
                results = []
                
                # Fetch Prometheus state for all nodes in these gateways
                authorized_node_ids = []
                for gw in gateways:
                    if accessible_gateways is None or gw.id in accessible_gateways:
                        nodes = crud.get_nodes_by_gateway(db, gw.id)
                        authorized_node_ids.extend([n.id for n in nodes])
                
                prom_state = crud.get_prometheus_latest_state(authorized_node_ids)
                now = time.time()
                self.apply_live_state(prom_state, authorized_node_ids, now)
                for node_id in authorized_node_ids:
                    if not self.fresh_state(node_id, now):
                        if node_id in prom_state:
                            prom_ts = prom_state[node_id].get("timestamp", 0)
                            if (now - prom_ts) > NODE_TTL_SECONDS:
                                prom_state[node_id]["timestamp"] = 0
                
                for gw in gateways:
                    formatted = format_gateway_data_prometheus(db, gw, prom_state, accessible_gateways)
                    if formatted:
                        results.append(formatted)

                # Inject claimed but non-existent gateways as offline/empty
                if accessible_gateways is not None:
                    for gw_id in accessible_gateways:
                        if gw_id not in db_gw_ids:
                            results.append({
                                "id": gw_id,
                                "name": f"Gateway {gw_id[-4:]}",
                                "location": "Pending Setup",
                                "lat": -6.200000,
                                "lon": 106.816666,
                                "online": False,
                                "lastUpdate": "",
                                "nodes": []
                            })

                await websocket.send_json({
                    "type": "INITIAL_STATE",
                    "gateways": results,
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
                })
            finally:
                db.close()

            self.active_connections.append({
                "ws": websocket,
                "accessible_gateways": accessible_gateways,
            })
            return True

        except Exception as e:
            import traceback
            traceback.print_exc()
            await websocket.send_json({"error": f"Unauthorized: {str(e)}"})
            await websocket.close(code=1008)
            return False

    def disconnect(self, websocket: WebSocket):
        self.active_connections = [c for c in self.active_connections if c["ws"] != websocket]

    async def broadcast_gateway_update(self, gateway_id: str, realtime_node_id: str | None = None, realtime_data: dict | None = None):
        """Broadcast updated gateway data to all authorized clients."""
        db = database.SessionLocal()
        try:
            gw = db.query(models.Gateway).filter(models.Gateway.id == gateway_id).first()
            if not gw:
                return

            # Auto-register node if it does not exist in database
            if realtime_node_id:
                existing_node = db.query(models.Node).filter(models.Node.id == realtime_node_id).first()
                if not existing_node:
                    new_node = models.Node(
                        id=realtime_node_id,
                        gateway_id=gateway_id,
                        name=realtime_node_id,
                        type="environmental",
                        zone="Area Monitoring",
                        online=True,
                        last_update=datetime.datetime.utcnow()
                    )
                    db.add(new_node)
                    try:
                        db.commit()
                    except Exception:
                        db.rollback()

            nodes = crud.get_nodes_by_gateway(db, gateway_id)
            node_ids = [n.id for n in nodes]
            prom_state = crud.get_prometheus_latest_state(node_ids)

            # Use the MQTT payload immediately for the changed node.
            now = time.time()
            if realtime_node_id and realtime_data:
                self.remember(realtime_node_id, realtime_data, now)
                self.last_signature[realtime_node_id] = self.signature(realtime_node_id, now)
            self.apply_live_state(prom_state, node_ids, now)

            formatted = format_gateway_data_prometheus(db, gw, prom_state)
            if not formatted:
                return

            payload = {
                "type": "GATEWAY_UPDATE",
                "gateway": formatted,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }

            for conn in self.active_connections:
                acc = conn["accessible_gateways"]
                if acc is None or gateway_id in acc:
                    try:
                        await conn["ws"].send_json(payload)
                    except Exception:
                        pass
        finally:
            db.close()

    async def broadcast_system_alert(self, alert_payload: dict):
        """Broadcast system alert to all connected clients."""
        payload = {
            "type": "SYSTEM_ALERT",
            "alert": alert_payload,
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        for conn in self.active_connections:
            try:
                await conn["ws"].send_json(payload)
            except Exception:
                pass


manager = ConnectionManager()

# Create DB tables
models.Base.metadata.create_all(bind=database.engine)

# Seed database with users and roles if empty
try:
    from migrate_auth import migrate_auth
    migrate_auth()
except Exception as e:
    print(f"Warning: Failed to run migrate_auth: {e}")

# Ensure badge_color and new sensor columns exist
try:
    with database.engine.connect() as conn:
        for stmt in (
            "ALTER TABLE roles ADD COLUMN IF NOT EXISTS badge_color VARCHAR DEFAULT '#6b7280'",
            "ALTER TABLE sensor_data ADD COLUMN IF NOT EXISTS pressure FLOAT DEFAULT 0",
            "ALTER TABLE sensor_data ADD COLUMN IF NOT EXISTS co2 FLOAT DEFAULT 0",
            "ALTER TABLE sensor_data ADD COLUMN IF NOT EXISTS h2s FLOAT DEFAULT 0",
            "ALTER TABLE sensor_data ADD COLUMN IF NOT EXISTS ch4 FLOAT DEFAULT 0",
            "ALTER TABLE sensor_data ADD COLUMN IF NOT EXISTS lpg FLOAT DEFAULT 0",
            "ALTER TABLE sensor_data ADD COLUMN IF NOT EXISTS current_ma FLOAT DEFAULT 0",
            "ALTER TABLE env_node_config ADD COLUMN IF NOT EXISTS pressure_threshold FLOAT DEFAULT 1013.0",
            "ALTER TABLE env_node_config ADD COLUMN IF NOT EXISTS co2_threshold FLOAT DEFAULT 1000.0",
            "ALTER TABLE env_node_config ADD COLUMN IF NOT EXISTS h2s_threshold FLOAT DEFAULT 10.0",
            "ALTER TABLE env_node_config ADD COLUMN IF NOT EXISTS ch4_threshold FLOAT DEFAULT 1000.0",
            "ALTER TABLE env_node_config ADD COLUMN IF NOT EXISTS lpg_threshold FLOAT DEFAULT 1000.0",
            "ALTER TABLE env_node_config ADD COLUMN IF NOT EXISTS current_threshold FLOAT DEFAULT 500.0",
        ):
            try:
                conn.execute(text(stmt))
                conn.commit()
            except Exception:
                conn.rollback()
except Exception as e:
    print(f"Warning: Failed to ensure schema columns: {e}")

# Node IDs follow ChirpStack and the MQTT topics: node1, node2, node3, node4.
# Older versions stored "node-1", "node-3" and node 2 under its DevEUI, so the same device
# showed up twice (node1 + node-1). Merge those rows into the new IDs. Safe to run every start.
LEGACY_NODE_IDS = [
    ("node-1", "node1"),
    ("node-2", "node2"),
    ("e02d6ee6c5f39cfd", "node2"),
    ("node-3", "node3"),
    ("node-4", "node4"),
]
try:
    with database.engine.begin() as conn:
        for old, new in LEGACY_NODE_IDS:
            ids = {"old": old, "new": new}
            # Rename when the new ID is still free, otherwise drop the duplicate old row.
            conn.execute(text(
                "UPDATE nodes SET id = :new WHERE id = :old "
                "AND NOT EXISTS (SELECT 1 FROM nodes WHERE id = :new)"
            ), ids)
            conn.execute(text("DELETE FROM nodes WHERE id = :old"), ids)
            conn.execute(text(
                "UPDATE env_node_config SET node_id = :new WHERE node_id = :old "
                "AND NOT EXISTS (SELECT 1 FROM env_node_config WHERE node_id = :new)"
            ), ids)
            conn.execute(text("DELETE FROM env_node_config WHERE node_id = :old"), ids)
            conn.execute(text("UPDATE sensor_data SET node_id = :new WHERE node_id = :old"), ids)
        # Display name = node ID for the hardware nodes (was "node-2", "Node node1", ...).
        conn.execute(text("UPDATE nodes SET name = id WHERE id ~ '^node[0-9]+$' AND name <> id"))
except Exception as e:
    print(f"Warning: Failed to migrate node IDs: {e}")

# Seed warehouse data
db = database.SessionLocal()
try:
    crud.seed_warehouse_data(db)
finally:
    db.close()

tags_metadata = [
    {
        "name": "Authentication & Profile",
        "description": "Registrasi akun pengguna, autentikasi login JWT, manajemen profil, dan preferensi dashboard.",
    },
    {
        "name": "Access Control (RBAC)",
        "description": "Manajemen hak akses berbasis peran (Role-Based Access Control). Buat dan kelola peran kustom, tetapkan izin fitur, dan atur hak akses pengguna.",
    },
    {
        "name": "Telemetry & Monitoring",
        "description": "Status telemetri sensor realtime langsung dari database deret waktu Prometheus serta data tren historis.",
    },
    {
        "name": "Devices & Gateways",
        "description": "Manajemen gateway gudang, pembaruan koordinat GPS (Latitude/Longitude), dan pengaturan node IoT.",
    },
    {
        "name": "Node Configuration",
        "description": "Pengaturan batas ambang batas (threshold) sensor lingkungan serta parameter kamera deteksi AI Vision.",
    },
    # {
    # "name": "Device Provisioning",
    # "description": "Manajemen siklus hidup hardware: pembuatan massal Serial Number & PIN serta klaim perangkat oleh perusahaan.",
    # },
    {
        "name": "Activity Logs & Alerts",
        "description": "Pencatatan riwayat audit keamanan sistem, log aktivitas pengguna, dan integrasi webhook Prometheus Alertmanager.",
    },
    {
        "name": "Simulator & Ingestion",
        "description": "Endpoint ingesti data telemetri langsung untuk simulator sensor IoT dan pengujian sistem.",
    },
]

app = FastAPI(
    title="API Backend SINERGI Industrial IoT",
    description="Backend services untuk proyek Hilirisasi Riset Industrial IoT Departemen IKE UGM yang menangani integrasi MQTT EMQX dan Prometheus Telemetry.",
    version="1.0.0",
    openapi_tags=tags_metadata
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

async def liveness_watchdog():
    """Background task to detect node disconnection in real time and broadcast updates."""
    while True:
        try:
            await asyncio.sleep(5)
            now = time.time()
            changed_nodes = []
            for node_id, last_seen in list(manager.node_last_seen.items()):
                if last_seen > 0 and (now - last_seen) > NODE_TTL_SECONDS:
                    # Transition node to offline
                    print(f"[WATCHDOG] Node {node_id} offline (>{NODE_TTL_SECONDS}s without MQTT message). Updating clients...")
                    manager.node_last_seen[node_id] = 0
                    manager.forget(node_id)
                    manager.last_signature.pop(node_id, None)
                    changed_nodes.append(node_id)
                    continue
                # Node or one of its parameters became "tertunda" or expired with no new message:
                # push it so the dashboard does not wait for the next packet to show it.
                sig = manager.signature(node_id, now)
                if last_seen > 0 and sig != manager.last_signature.get(node_id):
                    manager.last_signature[node_id] = sig
                    changed_nodes.append(node_id)

            changed_gateways = set()
            if changed_nodes:
                db = database.SessionLocal()
                try:
                    for n in db.query(models.Node).filter(models.Node.id.in_(changed_nodes)).all():
                        changed_gateways.add(n.gateway_id)
                finally:
                    db.close()
            
            for gw_id in changed_gateways:
                await manager.broadcast_gateway_update(gw_id)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[WATCHDOG ERROR] {e}")

# Start MQTT Client
mqtt_client = None

@app.on_event("startup")
async def startup_event():
    global mqtt_client
    mqtt_client = start_mqtt_client(manager)
    asyncio.create_task(liveness_watchdog())


# ── WebSocket Endpoint ───────────────────────────────────────────

@app.websocket("/api/v1/ws/stations")
async def websocket_endpoint(websocket: WebSocket, token: str = Query(...)):
    connected = await manager.connect(websocket, token)
    if not connected:
        return
    try:
        while True:
            data = await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)


# ── REST Endpoints ───────────────────────────────────────────────

import uuid

class RegisterRequest(BaseModel):
    username: str
    password: str
    name: str
    company: str

class LoginRequest(BaseModel):
    username: str
    password: str

@app.post("/api/v1/auth/register", tags=["Authentication & Profile"], summary="Registrasi akun pengguna baru")
def register(req: RegisterRequest):
    db = database.SessionLocal()
    try:
        existing = db.query(models.User).filter(models.User.username == req.username).first()
        if existing:
            raise HTTPException(status_code=400, detail="Username already exists")
        
        password_hash = hashlib.sha256(req.password.encode()).hexdigest()
        user_id = "user_" + str(uuid.uuid4()).replace("-", "")[:8]
        company_id = "comp_" + req.company.lower().replace(" ", "_")
        
        new_user = models.User(
            user_id=user_id,
            username=req.username,
            password_hash=password_hash,
            role_id="role_guest",
            name=req.name,
            company=req.company,
            company_id=company_id
        )
        db.add(new_user)
        db.commit()
        return {"success": True, "message": "User registered successfully", "user_id": user_id}
    finally:
        db.close()

class UserProfileUpdate(BaseModel):
    name: str
    company: str
    password: Optional[str] = None

@app.put("/api/v1/auth/me", tags=["Authentication & Profile"], summary="Perbarui profil pengguna")
def update_profile(req: UserProfileUpdate, token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
        
    db = database.SessionLocal()
    try:
        user_id = payload.get("sub")
        user = db.query(models.User).filter(models.User.user_id == user_id).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
            
        user.name = req.name
        user.company = req.company
        
        if req.password:
            user.password_hash = hashlib.sha256(req.password.encode()).hexdigest()
            
        db.commit()
        return {"success": True, "message": "Profile updated successfully"}
    finally:
        db.close()

@app.post("/api/v1/auth/login", tags=["Authentication & Profile"], summary="Login akun dan dapatkan token JWT")
def login(req: LoginRequest):
    db = database.SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.username == req.username).first()
        if not user:
            raise HTTPException(status_code=401, detail="Invalid username or password")
            
        password_hash = hashlib.sha256(req.password.encode()).hexdigest()
        if user.password_hash != password_hash:
            raise HTTPException(status_code=401, detail="Invalid username or password")
            
        role = db.query(models.Role).filter(models.Role.id == user.role_id).first()
        features = json.loads(role.features) if role else []
        custom_features = json.loads(user.custom_features) if user.custom_features else []
        combined_features = list(set(features + custom_features))
        
        is_plus = any(f not in features for f in custom_features)
        roleDisplay = f"{role.name} plus" if (role and is_plus) else (role.name if role else user.role_id)
        badgeColor = role.badge_color if role else "#6b7280"
        
        payload = {
            "sub": user.user_id,
            "username": user.username,
            "role": user.role_id,
            "name": user.name,
            "company": user.company,
            "company_id": user.company_id,
            "features": combined_features,
            "roleDisplay": roleDisplay,
            "badgeColor": badgeColor
        }
        token = create_jwt(payload)
        
        return {
            "token": token,
            "user": {
                "id": user.user_id,
                "username": user.username,
                "name": user.name,
                "role": user.role_id,
                "company": user.company,
                "companyId": user.company_id,
                "features": combined_features,
                "roleDisplay": roleDisplay,
                "badgeColor": badgeColor
            }
        }
    finally:
        db.close()

@app.get("/api/v1/auth/me", tags=["Authentication & Profile"], summary="Ambil data profil & izin hak akses saat ini")
def get_me(token: str):
    payload = verify_jwt(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
        
    db = database.SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.user_id == payload['sub']).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
            
        role = db.query(models.Role).filter(models.Role.id == user.role_id).first()
        features = json.loads(role.features) if role else []
        custom_features = json.loads(user.custom_features) if user.custom_features else []
        combined_features = list(set(features + custom_features))
        
        return {
            "user": {
                "id": user.user_id,
                "username": user.username,
                "name": user.name,
                "role": user.role_id,
                "company": user.company,
                "companyId": user.company_id,
                "features": combined_features,
                "preferences": json.loads(user.preferences) if user.preferences else {}
            }
        }
    finally:
        db.close()


class PreferencesUpdate(BaseModel):
    preferences: dict

@app.put("/api/v1/auth/me/preferences", tags=["Authentication & Profile"], summary="Perbarui preferensi tampilan dashboard pengguna")
def update_preferences(req: PreferencesUpdate, token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
        
    db = database.SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.user_id == payload['sub']).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
            
        user.preferences = json.dumps(req.preferences)
        db.commit()
        return {"success": True, "message": "Preferences updated"}
    finally:
        db.close()


class RoleCreate(BaseModel):
    name: str
    badgeColor: str
    features: list[str]

class RoleUpdate(BaseModel):
    name: Optional[str] = None
    badgeColor: Optional[str] = None
    features: Optional[list[str]] = None

class UserUpdate(BaseModel):
    role_id: Optional[str] = None
    customFeatures: Optional[list[str]] = None

# ── Users RBAC ──
@app.get("/api/v1/auth/users", tags=["Access Control (RBAC)"], summary="Daftar semua pengguna dan peran yang ditetapkan")
def get_all_users(token: str):
    payload = verify_jwt(token)
    if not payload or 'manage_users' not in payload.get('features', []):
        raise HTTPException(status_code=403, detail="Unauthorized")
        
    db = database.SessionLocal()
    try:
        users = db.query(models.User).all()
        roles = db.query(models.Role).all()
        roles_dict = {r.id: r for r in roles}
        
        result = []
        for u in users:
            role = roles_dict.get(u.role_id)
            c_feats = json.loads(u.custom_features) if u.custom_features else []
            r_feats = json.loads(role.features) if role else []
            
            is_plus = any(f not in r_feats for f in c_feats)
            roleDisplay = f"{role.name} plus" if (role and is_plus) else (role.name if role else u.role_id)
            
            result.append({
                "user_id": u.user_id,
                "username": u.username,
                "name": u.name,
                "company": u.company,
                "company_id": u.company_id,
                "role_id": u.role_id,
                "customFeatures": c_feats,
                "roleDisplay": roleDisplay,
                "badgeColor": role.badge_color if role else "#6b7280"
            })
        return {"users": result}
    finally:
        db.close()

@app.put("/api/v1/auth/users/{user_id}", tags=["Access Control (RBAC)"], summary="Perbarui peran dan izin kustom pengguna")
def update_user_rbac(user_id: str, req: UserUpdate, token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload or 'manage_users' not in payload.get('features', []):
        raise HTTPException(status_code=403, detail="Unauthorized")
        
    db = database.SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.user_id == user_id).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
            
        if req.role_id is not None:
            user.role_id = req.role_id
        if req.customFeatures is not None:
            user.custom_features = json.dumps(req.customFeatures)
            
        db.commit()
        return {"success": True}
    finally:
        db.close()

@app.delete("/api/v1/auth/users/{user_id}", tags=["Access Control (RBAC)"], summary="Hapus akun pengguna")
def delete_user_rbac(user_id: str, token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload or 'manage_users' not in payload.get('features', []):
        raise HTTPException(status_code=403, detail="Unauthorized")
        
    if user_id == payload['sub']:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
        
    db = database.SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.user_id == user_id).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
            
        db.delete(user)
        db.commit()
        return {"success": True}
    finally:
        db.close()

# ── Roles RBAC ──
@app.get("/api/v1/auth/roles", tags=["Access Control (RBAC)"], summary="Daftar semua peran sistem dan hak aksesnya")
def get_all_roles(token: str):
    payload = verify_jwt(token)
    if not payload or 'manage_roles' not in payload.get('features', []):
        raise HTTPException(status_code=403, detail="Unauthorized")
        
    db = database.SessionLocal()
    try:
        roles = db.query(models.Role).all()
        result = []
        for r in roles:
            result.append({
                "id": r.id,
                "name": r.name,
                "badgeColor": r.badge_color,
                "features": json.loads(r.features) if r.features else []
            })
        return {"roles": result}
    finally:
        db.close()

@app.post("/api/v1/auth/roles", tags=["Access Control (RBAC)"], summary="Buat peran (role) kustom baru")
def create_role(req: RoleCreate, token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload or 'manage_roles' not in payload.get('features', []):
        raise HTTPException(status_code=403, detail="Unauthorized")
        
    db = database.SessionLocal()
    try:
        new_role_id = "role_" + str(uuid.uuid4()).replace("-", "")[:8]
        role = models.Role(
            id=new_role_id,
            name=req.name,
            badge_color=req.badgeColor,
            features=json.dumps(req.features)
        )
        db.add(role)
        db.commit()
        return {"success": True, "role": {
            "id": role.id,
            "name": role.name,
            "badgeColor": role.badge_color,
            "features": req.features
        }}
    finally:
        db.close()

@app.put("/api/v1/auth/roles/{role_id}", tags=["Access Control (RBAC)"], summary="Perbarui izin hak akses peran kustom")
def update_role(role_id: str, req: RoleUpdate, token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload or 'manage_roles' not in payload.get('features', []):
        raise HTTPException(status_code=403, detail="Unauthorized")
        
    db = database.SessionLocal()
    try:
        role = db.query(models.Role).filter(models.Role.id == role_id).first()
        if not role:
            raise HTTPException(status_code=404, detail="Role not found")
            
        if req.name is not None:
            role.name = req.name
        if req.badgeColor is not None:
            role.badge_color = req.badgeColor
        if req.features is not None:
            role.features = json.dumps(req.features)
            
        db.commit()
        return {"success": True, "role": {
            "id": role.id,
            "name": role.name,
            "badgeColor": role.badge_color,
            "features": json.loads(role.features) if role.features else []
        }}
    finally:
        db.close()

@app.delete("/api/v1/auth/roles/{role_id}", tags=["Access Control (RBAC)"], summary="Hapus peran kustom")
def delete_role(role_id: str, token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload or 'manage_roles' not in payload.get('features', []):
        raise HTTPException(status_code=403, detail="Unauthorized")
        
    db = database.SessionLocal()
    try:
        role = db.query(models.Role).filter(models.Role.id == role_id).first()
        if not role:
            raise HTTPException(status_code=404, detail="Role not found")
            
        db.delete(role)
        db.commit()
        return {"success": True}
    finally:
        db.close()


class EnvConfigUpdate(BaseModel):
    temp_threshold: Optional[float] = None
    hum_threshold: Optional[float] = None
    pressure_threshold: Optional[float] = None
    co2_threshold: Optional[float] = None
    co_threshold: Optional[float] = None
    pm25_threshold: Optional[float] = None
    pm10_threshold: Optional[float] = None
    h2s_threshold: Optional[float] = None
    ch4_threshold: Optional[float] = None
    lpg_threshold: Optional[float] = None
    current_threshold: Optional[float] = None

class VisionConfigUpdate(BaseModel):
    stream_url: Optional[str] = None
    room_area: Optional[float] = None
    confidence_threshold: Optional[float] = None
    density_warning: Optional[float] = None
    density_alert: Optional[float] = None


class NodeUpdate(BaseModel):
    name: Optional[str] = None
    zone: Optional[str] = None


class GatewayUpdate(BaseModel):
    name: Optional[str] = None
    location: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None


@app.post("/api/v1/env/config/{node_id}", tags=["Node Configuration"], summary="Perbarui ambang batas (threshold) alarm sensor lingkungan")
def update_env_config(node_id: str, body: EnvConfigUpdate, background_tasks: BackgroundTasks):
    db = database.SessionLocal()
    try:
        config = crud.upsert_env_config(db, node_id, body.model_dump(exclude_none=True))
        
        # Find gateway_id to broadcast the update to all connected WebSocket clients
        node = db.query(models.Node).filter(models.Node.id == node_id).first()
        if node and mqtt_client is not None:
            background_tasks.add_task(manager.broadcast_gateway_update, node.gateway_id)

        return {"status": "success", "node_id": config.node_id}
    finally:
        db.close()


@app.get("/api/v1/telemetry/monitoring/state", tags=["Telemetry & Monitoring"], summary="Ambil state telemetri terkini langsung dari Prometheus")
def get_monitoring_state(token: str):
    """Endpoint for monitoring page to get the latest state directly from Prometheus."""
    payload = verify_jwt(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
        
    features = payload.get("features", [])
    company_id = payload.get("company_id")
    accessible_gateways = get_accessible_gateways(company_id, features)

    db = database.SessionLocal()
    try:
        gateways = crud.get_gateways(db)
        
        # Collect all node IDs that the user has access to
        authorized_node_ids = []
        authorized_gateways = []
        for gw in gateways:
            if accessible_gateways is None or gw.id in accessible_gateways:
                authorized_gateways.append(gw)
                nodes = crud.get_nodes_by_gateway(db, gw.id)
                for n in nodes:
                    authorized_node_ids.append(n.id)
                    
        # Fetch the latest state of all these nodes from Prometheus
        prom_state = crud.get_prometheus_latest_state(authorized_node_ids)
        now = time.time()
        manager.apply_live_state(prom_state, authorized_node_ids, now)
        
        results = []
        db_gw_ids = set([gw.id for gw in gateways])
        
        for gw in authorized_gateways:
            formatted = format_gateway_data_prometheus(db, gw, prom_state, accessible_gateways)
            if formatted:
                results.append(formatted)

        # Inject claimed but non-existent gateways as offline/empty
        if accessible_gateways is not None:
            for gw_id in accessible_gateways:
                if gw_id not in db_gw_ids:
                    results.append({
                        "id": gw_id,
                        "name": f"Gateway {gw_id[-4:]}",
                        "location": "Pending Setup",
                        "lat": -6.200000,
                        "lon": 106.816666,
                        "online": False,
                        "lastUpdate": "",
                        "nodes": []
                    })

        return {
            "type": "PROMETHEUS_STATE",
            "gateways": results,
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
        }
    finally:
        db.close()

@app.put("/api/v1/gateways/{gateway_id}", tags=["Devices & Gateways"], summary="Perbarui informasi gateway gudang dan koordinat GPS")
def update_gateway_info(gateway_id: str, body: GatewayUpdate, background_tasks: BackgroundTasks):
    db = database.SessionLocal()
    try:
        gw = crud.update_gateway_info(db, gateway_id, body.model_dump(exclude_none=True))
        if not gw:
            raise HTTPException(status_code=404, detail="Gateway not found")
        
        # Broadcast gateway update to websocket clients
        if mqtt_client is not None:
            background_tasks.add_task(manager.broadcast_gateway_update, gw.id)
            
        return {"status": "success", "gateway_id": gw.id, "name": gw.name, "lat": gw.lat, "lon": gw.lon}
    finally:
        db.close()


@app.post("/api/v1/nodes/{node_id}", tags=["Devices & Gateways"], summary="Perbarui nama node dan penempatan zona")
def update_node_info(node_id: str, body: NodeUpdate, background_tasks: BackgroundTasks):
    db = database.SessionLocal()
    try:
        node = crud.update_node_info(db, node_id, body.model_dump(exclude_none=True))
        if not node:
            raise HTTPException(status_code=404, detail="Node not found")
        
        # Broadcast gateway update
        if mqtt_client is not None:
            background_tasks.add_task(manager.broadcast_gateway_update, node.gateway_id)
            
        return {"status": "success", "node_id": node.id, "name": node.name, "zone": node.zone}
    finally:
        db.close()


from typing import Dict, Any

@app.post("/api/v1/simulator/ingest/{gateway_id}/{node_id}", tags=["Simulator & Ingestion"], summary="Ingesti payload data telemetri simulasi")
def simulator_ingest(gateway_id: str, node_id: str, payload: Dict[str, Any], background_tasks: BackgroundTasks):
    db = database.SessionLocal()
    try:
        data_type = payload.get("type", "environmental")
        if data_type == "environmental":
            crud.save_env_sensor_data(db, gateway_id, node_id, payload)
        elif data_type == "ai_vision":
            crud.save_vision_snapshot(db, gateway_id, node_id, payload)
        
        # Broadcast gateway update
        background_tasks.add_task(manager.broadcast_gateway_update, gateway_id)
            
        return {"status": "success"}
    finally:
        db.close()

@app.get("/api/v1/telemetry/thresholds", tags=["Telemetry & Monitoring"], summary="Ambil konfigurasi threshold terpusat")
def get_telemetry_thresholds():
    return get_thresholds()


@app.get("/api/v1/telemetry/historical", tags=["Telemetry & Monitoring"], summary="Ambil data deret waktu telemetri historis dari Prometheus")
def get_historical_telemetry_endpoint(node_ids: str = Query(...), metric: str = Query("temperature"), time_range: str = Query("24h")):
    db = database.SessionLocal()
    try:
        node_id_list = [n.strip() for n in node_ids.split(",") if n.strip()]
        result = crud.get_historical_telemetry(db, node_id_list, metric, time_range)
        if "error" in result:
            raise HTTPException(status_code=500, detail=result["error"])
        return result
    finally:
        db.close()

@app.get("/", tags=["Telemetry & Monitoring"], summary="Pemeriksaan status server backend (Health Check)")
def read_root():
    return {"status": "ok", "message": "SINERGI Industrial IoT Backend is running"}


@app.get("/api/v1/vision/config/{node_id}", tags=["Node Configuration"], summary="Ambil konfigurasi kamera deteksi AI Vision")
def get_vision_config(node_id: str):
    db = database.SessionLocal()
    try:
        config = crud.get_vision_config(db, node_id)
        if not config:
            raise HTTPException(status_code=404, detail="Vision config not found")
        return {
            "node_id": config.node_id,
            "stream_url": config.stream_url,
            "room_area": config.room_area,
            "confidence_threshold": config.confidence_threshold,
            "density_warning": config.density_warning,
            "density_alert": config.density_alert,
        }
    finally:
        db.close()


@app.post("/api/v1/vision/config/{node_id}", tags=["Node Configuration"], summary="Perbarui konfigurasi kamera AI Vision")
def update_vision_config(node_id: str, body: VisionConfigUpdate, background_tasks: BackgroundTasks):
    db = database.SessionLocal()
    try:
        config = crud.upsert_vision_config(db, node_id, body.model_dump(exclude_none=True))
        
        # Find gateway_id to broadcast the update to all connected WebSocket clients
        node = db.query(models.Node).filter(models.Node.id == node_id).first()
        if node and mqtt_client is not None:
            background_tasks.add_task(manager.broadcast_gateway_update, node.gateway_id)

        return {
            "node_id": config.node_id,
            "stream_url": config.stream_url,
            "room_area": config.room_area,
            "confidence_threshold": config.confidence_threshold,
            "density_warning": config.density_warning,
            "density_alert": config.density_alert,
        }
    finally:
        db.close()

# ── Provisioning & Device Registry (DINONAKTIFKAN) ─────────────────
# Fitur provisioning sementara dimatikan. Hapus tanda '# ' di bawah untuk mengaktifkan lagi.
#
# class DeviceGenerateRequest(BaseModel):
#     count: int = 1
#
# class DeviceClaimRequest(BaseModel):
#     sn: str
#     pin: str
#
# @app.get("/api/v1/provisioning/devices", tags=["Device Provisioning"], summary="Daftar semua perangkat gateway yang terdaftar di sistem")
# def get_all_devices():
#     db = database.SessionLocal()
#     try:
#         devices = db.query(models.DeviceRegistry).all()
#         return {
#             "success": True,
#             "devices": [
#                 {
#                     "sn": d.sn,
#                     "pin": d.pin,
#                     "status": d.status,
#                     "company_id": d.company_id,
#                     "created_at": d.created_at.isoformat() if d.created_at else None
#                 } for d in devices
#             ]
#         }
#     finally:
#         db.close()
#
# @app.post("/api/v1/provisioning/devices/generate", tags=["Device Provisioning"], summary="Pembuatan massal Serial Number dan PIN perangkat baru")
# def generate_devices(req: DeviceGenerateRequest):
#     import random
#
#     if req.count < 1 or req.count > 100:
#         raise HTTPException(status_code=400, detail="Count must be between 1 and 100")
#
#     db = database.SessionLocal()
#     try:
#         new_devices = []
#         for _ in range(req.count):
#             random_suffix = ''.join(random.choices("0123456789ABCDEF", k=4))
#             sn = f"SN-GW-2026-{random_suffix}"
#             pin = str(random.randint(10000000, 99999999))
#
#             device = models.DeviceRegistry(
#                 sn=sn,
#                 pin=pin,
#                 status="unclaimed",
#                 company_id=None
#             )
#             db.add(device)
#             new_devices.append({
#                 "sn": sn,
#                 "pin": pin,
#                 "status": "unclaimed",
#                 "company_id": None,
#                 "created_at": datetime.datetime.utcnow().isoformat()
#             })
#
#         db.commit()
#         return {"success": True, "generated": new_devices}
#     finally:
#         db.close()
#
# @app.post("/api/v1/provisioning/devices/claim", tags=["Device Provisioning"], summary="Klaim perangkat gateway oleh perusahaan pengguna")
# def claim_device(req: DeviceClaimRequest, token: str = Query(...)):
#     payload = verify_jwt(token)
#     if not payload:
#         raise HTTPException(status_code=401, detail="Invalid or expired token")
#
#     db = database.SessionLocal()
#     try:
#         device = db.query(models.DeviceRegistry).filter(models.DeviceRegistry.sn == req.sn).first()
#         if not device:
#             raise HTTPException(status_code=404, detail="Serial Number tidak ditemukan dalam sistem.")
#
#         if device.pin != req.pin:
#             raise HTTPException(status_code=401, detail="PIN Keamanan salah.")
#
#         if device.status != "unclaimed":
#             raise HTTPException(status_code=400, detail="Perangkat ini sudah diklaim oleh perusahaan lain.")
#
#         device.status = "active"
#         device.company_id = payload.get("company_id")
#         db.commit()
#
#         return {
#             "success": True,
#             "message": "Perangkat berhasil diklaim dan dihubungkan ke dashboard Anda."
#         }
#     finally:
#         db.close()


class LogCreate(BaseModel):
    action: str
    detail: str

@app.get("/api/v1/logs", tags=["Activity Logs & Alerts"], summary="Ambil riwayat log aktivitas dan audit keamanan sistem")
def get_logs(token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
        
    db = database.SessionLocal()
    try:
        features = payload.get("features", [])
        company_id = payload.get("company_id")
        filter_company = None if crud.can_view_all_activity_logs(features, company_id) else company_id

        logs = crud.get_activity_logs(db, company_id=filter_company)
        
        result = []
        for log in logs:
            result.append({
                "id": log.id,
                "timestamp": log.timestamp.isoformat(),
                "action": log.action,
                "detail": log.detail,
                "username": log.username
            })
            
        return {"logs": result}
    finally:
        db.close()

@app.post("/api/v1/logs", tags=["Activity Logs & Alerts"], summary="Buat entri log aktivitas baru")
def create_log(req: LogCreate, token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
        
    db = database.SessionLocal()
    try:
        crud.create_activity_log(
            db=db,
            action=req.action,
            detail=req.detail,
            user_id=payload.get("sub"),
            username=payload.get("username"),
            company_id=payload.get("company_id")
        )
        return {"success": True}
    finally:
        db.close()

@app.delete("/api/v1/logs", tags=["Activity Logs & Alerts"], summary="Hapus riwayat log aktivitas (Khusus Super Admin)")
def clear_logs(token: str = Query(...)):
    payload = verify_jwt(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
        
    features = payload.get("features", [])
    
    # As requested by the user, only the highest role or those with a specific feature
    # like 'manage_roles' or 'manage_users' or 'clear_logs' can delete.
    if 'manage_roles' not in features and 'manage_users' not in features:
        raise HTTPException(status_code=403, detail="Forbidden: You do not have permission to clear logs.")
        
    db = database.SessionLocal()
    try:
        company_id = payload.get("company_id")
        filter_company = None if crud.can_view_all_activity_logs(features, company_id) else company_id

        deleted_count = crud.clear_activity_logs(db, company_id=filter_company)
        return {"success": True, "deleted": deleted_count}
    finally:
        db.close()

@app.post("/webhook/alert", tags=["Activity Logs & Alerts"], summary="Webhook Alertmanager dari Docker")
@app.post("/api/v1/alerts/webhook", tags=["Activity Logs & Alerts"], summary="Webhook penerima notifikasi alarm dari Prometheus Alertmanager")
async def alertmanager_webhook(request: Request):
    payload = await request.json()
    db = database.SessionLocal()
    try:
        print(f"[ALERT WEBHOOK RECEIVED] Alerts count: {len(payload.get('alerts', []))}")
        for alert in payload.get('alerts', []):
            if alert.get('status') == 'firing':
                alert_name = alert['labels'].get('alertname', 'Alert')
                gateway_id = alert['labels'].get('gateway_id', 'Unknown')
                node_id = alert['labels'].get('node_id', 'Unknown')
                summary = alert['annotations'].get('summary', 'System Alert')
                description = alert['annotations'].get('description', '')
                
                try:
                    crud.create_activity_log(
                        db=db,
                        action="alert",
                        detail=f"[{alert_name}] [{gateway_id}/{node_id}] {summary} - {description}",
                        user_id="system",
                        username="Prometheus Alertmanager",
                        company_id="system"
                    )
                except Exception as log_err:
                    print(f"[WARN] Failed to write activity log: {log_err}")
                
                # Broadcast the alert to WebSocket clients
                alert_payload = {
                    "alertname": alert_name,
                    "gateway_id": gateway_id,
                    "node_id": node_id,
                    "summary": summary,
                    "description": description
                }
                import asyncio
                asyncio.create_task(manager.broadcast_system_alert(alert_payload))

                # Dispatch notification to Discord (mock lokal atau live webhook)
                asyncio.create_task(discord_notifier.notify_from_alertmanager(alert))
        return {"status": "success"}
    except Exception as e:
        print(f"Webhook error: {e}")
        return {"status": "error", "detail": str(e)}
    finally:
        db.close()


class TestDiscordAlertRequest(BaseModel):
    title: Optional[str] = "High Temperature Alert (Simulation)"
    description: Optional[str] = "Node e02d6ee6c5f39cfd reported temperature 49.2 °C (threshold > 40.0 °C)."
    severity: Optional[str] = "critical"
    gateway_id: Optional[str] = "IIOT-GATEWAY"
    node_id: Optional[str] = "e02d6ee6c5f39cfd"
    status: Optional[str] = "firing"


@app.post("/api/v1/alerts/test-discord", tags=["Activity Logs & Alerts"], summary="Uji coba notifikasi Discord (Mode Lokal Mock / Live)")
async def test_discord_alert(req: TestDiscordAlertRequest):
    fields = [
        {"name": "Gateway", "value": f"`{req.gateway_id}`", "inline": True},
        {"name": "Node ID", "value": f"`{req.node_id}`", "inline": True},
        {"name": "Severity", "value": req.severity.upper(), "inline": True},
        {"name": "Detail", "value": req.description, "inline": False},
    ]
    result = await discord_notifier.send_discord_notification(
        title=req.title,
        description=req.description,
        severity=req.severity,
        status=req.status,
        fields=fields
    )
    return {
        "message": "Uji coba notifikasi Discord berhasil diproses",
        "mode": "mock" if discord_notifier.is_mock_mode() else "production",
        "result": result
    }


@app.get("/api/v1/alerts/mock-history", tags=["Activity Logs & Alerts"], summary="Lihat riwayat notifikasi Discord mode lokal (mock)")
def get_mock_discord_history():
    history = discord_notifier.get_mock_history()
    return {
        "mode": "mock" if discord_notifier.is_mock_mode() else "production",
        "total": len(history),
        "alerts": history
    }

