#!/usr/bin/env python3
import argparse
import json
import logging
import struct
import threading
import time
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request

from modbus_logger import RegisterJob, build_jobs, create_client, load_config, read_modbus_value


INDEX_HTML = """<!doctype html>
<html lang="sv">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Modbus Test UI</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 2rem; max-width: 760px; }
    h1 { margin-top: 0; }
    .row { display: flex; gap: 1rem; margin-bottom: 1rem; }
    .field { display: flex; flex-direction: column; flex: 1; }
    input { padding: .55rem; font-size: 1rem; }
    button { padding: .65rem 1rem; font-size: 1rem; cursor: pointer; }
    .panel { border: 1px solid #ddd; border-radius: 8px; padding: 1rem; margin-top: 1rem; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap; }
    .ok { color: #0a7e2d; }
    .warn { color: #9f5a00; }
    .err { color: #b00020; }
  </style>
</head>
<body>
  <h1>Modbus Test UI</h1>

  <div class="panel">
    <div class="row">
      <div class="field">
        <label for="setpoint">Effekt-setpoint (kW)</label>
        <input id="setpoint" type="number" step="0.1" value="0" />
      </div>
      <div class="field">
        <label for="host">IP</label>
        <input id="host" type="text" />
      </div>
      <div class="field">
        <label for="port">Port</label>
        <input id="port" type="number" />
      </div>
    </div>
    <div class="row">
      <button id="btn-send">Skicka PowerSetPoint</button>
      <button id="btn-test">Kör 90%-test</button>
    </div>
    <div id="action-result" class="mono"></div>
  </div>

  <div class="panel">
    <h3>Live-info (1 Hz)</h3>
    <div id="setpoint-status" class="mono">Laddar...</div>
  </div>

  <div class="panel">
    <h3>Teststatus</h3>
    <div id="test-status" class="mono">Inget test startat.</div>
  </div>

  <script>
    const setpointInput = document.getElementById("setpoint");
    const hostInput = document.getElementById("host");
    const portInput = document.getElementById("port");
    const actionResult = document.getElementById("action-result");
    const setpointStatus = document.getElementById("setpoint-status");
    const testStatus = document.getElementById("test-status");
    const btnSend = document.getElementById("btn-send");
    const btnTest = document.getElementById("btn-test");

    function payloadFromInputs() {
      return {
        value: Number(setpointInput.value),
        host: hostInput.value.trim(),
        port: Number(portInput.value)
      };
    }

    function fmt(obj) {
      return JSON.stringify(obj, null, 2);
    }

    async function loadConfig() {
      const res = await fetch("/api/config");
      const data = await res.json();
      hostInput.value = data.host || "";
      portInput.value = data.port || 502;
      actionResult.textContent = "Klar.";
    }

    async function sendSetpoint() {
      btnSend.disabled = true;
      actionResult.textContent = "Skickar...";
      try {
        const res = await fetch("/api/setpoint", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payloadFromInputs())
        });
        const data = await res.json();
        actionResult.textContent = fmt(data);
      } catch (err) {
        actionResult.textContent = String(err);
      } finally {
        btnSend.disabled = false;
      }
    }

    async function startTest() {
      btnTest.disabled = true;
      actionResult.textContent = "Startar test...";
      try {
        const res = await fetch("/api/test/start", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payloadFromInputs())
        });
        const data = await res.json();
        actionResult.textContent = fmt(data);
      } catch (err) {
        actionResult.textContent = String(err);
      } finally {
        btnTest.disabled = false;
      }
    }

    async function refreshLive() {
      try {
        const res = await fetch("/api/live");
        const data = await res.json();
        setpointStatus.textContent = fmt(data.setpoint);
        testStatus.textContent = fmt(data.test);
      } catch (err) {
        setpointStatus.textContent = "Fel vid hämtning: " + String(err);
      }
    }

    btnSend.addEventListener("click", sendSetpoint);
    btnTest.addEventListener("click", startTest);

    loadConfig();
    refreshLive();
    setInterval(refreshLive, 1000);
  </script>
</body>
</html>
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Web UI for Modbus setpoint testing.")
    parser.add_argument(
        "--config",
        default="config.json",
        help="Path to JSON config file (default: config.json).",
    )
    parser.add_argument(
        "--bind-host",
        default="127.0.0.1",
        help="Host/IP to bind web server to (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--bind-port",
        type=int,
        default=8080,
        help="Port for web server (default: 8080).",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: INFO).",
    )
    return parser.parse_args()


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s %(levelname)s %(message)s",
    )


def call_modbus_write(
    client: Any,
    method_name: str,
    address: int,
    payload: int | list[int],
    slave_id: int,
) -> Any:
    method = getattr(client, method_name)
    payload_key = "value" if isinstance(payload, int) else "values"

    keyword_variants = [
        {"address": address, payload_key: payload, "slave": slave_id},
        {"address": address, payload_key: payload, "unit": slave_id},
        {"address": address, payload_key: payload, "device_id": slave_id},
    ]
    for kwargs in keyword_variants:
        try:
            return method(**kwargs)
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise

    try:
        return method(address, payload, slave_id)
    except TypeError:
        return method(address, payload)


def bytes_to_registers(data: bytes, byteorder: str, wordorder: str) -> list[int]:
    if len(data) % 2 != 0:
        raise ValueError("Payload must have an even number of bytes.")

    if byteorder.lower().strip() == "little":
        data = b"".join(data[i : i + 2][::-1] for i in range(0, len(data), 2))

    regs = [int.from_bytes(data[i : i + 2], byteorder="big", signed=False) for i in range(0, len(data), 2)]
    if wordorder.lower().strip() == "little":
        regs.reverse()
    return regs


def encode_register_payload(job: RegisterJob, engineering_value: float) -> int | list[int]:
    if job.scale == 0:
        raise ValueError(f"Scale cannot be 0 for {job.name}")

    raw_value = (engineering_value - job.value_offset) / job.scale
    dtype = job.data_type.lower()

    if dtype == "int16":
        n = int(round(raw_value))
        if not (-32768 <= n <= 32767):
            raise ValueError(f"Value out of int16 range: {n}")
        return n & 0xFFFF

    if dtype == "uint16":
        n = int(round(raw_value))
        if not (0 <= n <= 65535):
            raise ValueError(f"Value out of uint16 range: {n}")
        return n

    if dtype == "int32":
        n = int(round(raw_value))
        if not (-2147483648 <= n <= 2147483647):
            raise ValueError(f"Value out of int32 range: {n}")
        data = int(n).to_bytes(4, byteorder="big", signed=True)
        return bytes_to_registers(data, job.byteorder, job.wordorder)

    if dtype == "uint32":
        n = int(round(raw_value))
        if not (0 <= n <= 4294967295):
            raise ValueError(f"Value out of uint32 range: {n}")
        data = int(n).to_bytes(4, byteorder="big", signed=False)
        return bytes_to_registers(data, job.byteorder, job.wordorder)

    if dtype == "float32":
        data = struct.pack(">f", float(raw_value))
        return bytes_to_registers(data, job.byteorder, job.wordorder)

    raise ValueError(f"Unsupported write data_type for setpoint: {job.data_type}")


class ModbusUiService:
    def __init__(self, config_path: Path):
        self.config = load_config(config_path)
        self.connection_cfg = dict(self.config["connection"])
        self.jobs_by_name = {job.name: job for job in build_jobs(self.config)}

        if "PowerSetPoint" not in self.jobs_by_name:
            raise ValueError("Missing register named 'PowerSetPoint' in config.")
        if "TotalActivePower" not in self.jobs_by_name:
            raise ValueError("Missing register named 'TotalActivePower' in config.")

        self.lock = threading.Lock()
        self.client: Any | None = None
        self.stop_event = threading.Event()
        self.latest_setpoint: dict[str, Any] = {
            "status": "unknown",
            "value_num": None,
            "value_text": None,
            "updated_utc_epoch": None,
            "error_message": None,
        }
        self.test_state: dict[str, Any] = {
            "running": False,
            "status": "idle",
            "target_setpoint": None,
            "threshold": None,
            "elapsed_seconds": None,
            "message": "Inget test startat.",
            "samples": 0,
            "latest_total_active_power": None,
            "started_utc_epoch": None,
            "ended_utc_epoch": None,
        }
        self.poll_thread = threading.Thread(target=self._poll_setpoint_loop, daemon=True)
        self.poll_thread.start()

    def _replace_client_locked(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = create_client(self.connection_cfg)

    def _ensure_connected_locked(self) -> None:
        if self.client is None:
            self._replace_client_locked()
        if not self.client.connect():
            raise RuntimeError("Modbus connect failed")

    def set_target_connection(self, host: str | None, port: int | None) -> None:
        if self.connection_cfg.get("type") != "tcp":
            return
        changed = False
        if host:
            self.connection_cfg["host"] = host
            changed = True
        if port:
            self.connection_cfg["port"] = int(port)
            changed = True
        if changed:
            with self.lock:
                self._replace_client_locked()

    def _read_register_locked(self, job: RegisterJob) -> tuple[str, float | None, str | None, str | None]:
        self._ensure_connected_locked()
        return read_modbus_value(self.client, job)

    def write_power_setpoint(self, engineering_value: float) -> dict[str, Any]:
        job = self.jobs_by_name["PowerSetPoint"]
        payload = encode_register_payload(job, engineering_value)
        method_name = "write_register" if isinstance(payload, int) else "write_registers"

        with self.lock:
            self._ensure_connected_locked()
            result = call_modbus_write(
                client=self.client,
                method_name=method_name,
                address=job.address,
                payload=payload,
                slave_id=job.slave_id,
            )

        if result.isError():
            raise RuntimeError(str(result))
        return {
            "ok": True,
            "register": job.name,
            "setpoint_value": engineering_value,
            "payload": payload,
        }

    def _poll_setpoint_loop(self) -> None:
        job = self.jobs_by_name["PowerSetPoint"]
        while not self.stop_event.is_set():
            snapshot: dict[str, Any]
            try:
                with self.lock:
                    status, value_num, value_text, raw_or_error = self._read_register_locked(job)
                if status == "ok":
                    snapshot = {
                        "status": "ok",
                        "value_num": value_num,
                        "value_text": value_text,
                        "updated_utc_epoch": time.time(),
                        "error_message": None,
                    }
                else:
                    snapshot = {
                        "status": "error",
                        "value_num": None,
                        "value_text": None,
                        "updated_utc_epoch": time.time(),
                        "error_message": raw_or_error,
                    }
            except Exception as exc:
                snapshot = {
                    "status": "error",
                    "value_num": None,
                    "value_text": None,
                    "updated_utc_epoch": time.time(),
                    "error_message": str(exc),
                }
            self.latest_setpoint = snapshot
            time.sleep(1.0)

    def start_test(self, setpoint: float, timeout_seconds: float = 60.0) -> dict[str, Any]:
        if self.test_state["running"]:
            raise RuntimeError("A test is already running.")

        self.test_state = {
            "running": True,
            "status": "running",
            "target_setpoint": setpoint,
            "threshold": 0.9 * setpoint,
            "elapsed_seconds": None,
            "message": "Test running...",
            "samples": 0,
            "latest_total_active_power": None,
            "started_utc_epoch": time.time(),
            "ended_utc_epoch": None,
        }
        thread = threading.Thread(
            target=self._run_test,
            args=(setpoint, timeout_seconds),
            daemon=True,
        )
        thread.start()
        return dict(self.test_state)

    def _threshold_reached(self, value: float, setpoint: float) -> bool:
        threshold = 0.9 * setpoint
        if setpoint >= 0:
            return value >= threshold
        return value <= threshold

    def _run_test(self, setpoint: float, timeout_seconds: float) -> None:
        power_job = self.jobs_by_name["TotalActivePower"]
        start_mono = time.monotonic()
        reached = False
        final_message = ""
        final_status = "timeout"

        try:
            self.write_power_setpoint(setpoint)
            while time.monotonic() - start_mono <= timeout_seconds:
                with self.lock:
                    status, value_num, _, raw_or_error = self._read_register_locked(power_job)
                self.test_state["samples"] += 1
                self.test_state["latest_total_active_power"] = value_num

                if status == "ok" and value_num is not None and self._threshold_reached(value_num, setpoint):
                    elapsed = time.monotonic() - start_mono
                    self.test_state["elapsed_seconds"] = round(elapsed, 3)
                    reached = True
                    final_status = "ok"
                    final_message = f"Reached 90% in {elapsed:.3f}s"
                    break

                if status != "ok":
                    self.test_state["message"] = f"Read warning: {raw_or_error}"

                time.sleep(0.1)

            if not reached:
                final_message = f"Did not reach 90% within {timeout_seconds:.1f}s"
        except Exception as exc:
            final_status = "error"
            final_message = str(exc)
        finally:
            reset_error: str | None = None
            try:
                self.write_power_setpoint(0.0)
            except Exception as exc:
                reset_error = str(exc)

            self.test_state["running"] = False
            self.test_state["status"] = final_status
            self.test_state["message"] = final_message
            self.test_state["ended_utc_epoch"] = time.time()
            if reset_error:
                self.test_state["message"] = f"{final_message}. Reset to 0 failed: {reset_error}"

    def close(self) -> None:
        self.stop_event.set()
        with self.lock:
            if self.client is not None:
                try:
                    self.client.close()
                except Exception:
                    pass


def create_app(service: ModbusUiService) -> Flask:
    app = Flask(__name__)

    def error_response(message: str, status_code: int) -> tuple[Any, int]:
        return jsonify({"ok": False, "error": message}), status_code

    @app.get("/")
    def index() -> str:
        return INDEX_HTML

    @app.get("/api/config")
    def get_config() -> Any:
        return jsonify(
            {
                "host": service.connection_cfg.get("host"),
                "port": service.connection_cfg.get("port"),
                "connection_type": service.connection_cfg.get("type"),
            }
        )

    @app.post("/api/setpoint")
    def setpoint() -> Any:
        try:
            data = request.get_json(silent=True) or {}
            value = float(data.get("value", 0.0))
            host = data.get("host")
            port = int(data["port"]) if data.get("port") is not None else None
            service.set_target_connection(host=host, port=port)
            result = service.write_power_setpoint(value)
            return jsonify(result)
        except ValueError as exc:
            return error_response(str(exc), 400)
        except RuntimeError as exc:
            return error_response(str(exc), 503)
        except Exception as exc:
            logging.exception("Unhandled error in /api/setpoint")
            return error_response(f"Unexpected server error: {exc}", 500)

    @app.post("/api/test/start")
    def test_start() -> Any:
        try:
            data = request.get_json(silent=True) or {}
            value = float(data.get("value", 0.0))
            host = data.get("host")
            port = int(data["port"]) if data.get("port") is not None else None
            timeout_seconds = float(data.get("timeout_seconds", 60.0))
            service.set_target_connection(host=host, port=port)
            state = service.start_test(setpoint=value, timeout_seconds=timeout_seconds)
            return jsonify(state)
        except ValueError as exc:
            return error_response(str(exc), 400)
        except RuntimeError as exc:
            return error_response(str(exc), 409)
        except Exception as exc:
            logging.exception("Unhandled error in /api/test/start")
            return error_response(f"Unexpected server error: {exc}", 500)

    @app.get("/api/live")
    def live() -> Any:
        return jsonify({"setpoint": service.latest_setpoint, "test": service.test_state})

    return app


def main() -> int:
    args = parse_args()
    setup_logging(args.log_level)
    service = ModbusUiService(Path(args.config))
    app = create_app(service)
    try:
        app.run(host=args.bind_host, port=args.bind_port, debug=False, threaded=True)
    finally:
        service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
