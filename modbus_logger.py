#!/usr/bin/env python3
import argparse
import json
import logging
import signal
import sqlite3
import struct
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pymodbus.client import ModbusSerialClient, ModbusTcpClient


DEFAULT_DB_PATH = "modbus_data.sqlite3"


@dataclass
class RegisterJob:
    name: str
    slave_id: int
    address: int
    function_code: int
    count: int
    data_type: str
    byteorder: str
    wordorder: str
    scale: float
    value_offset: float
    interval_seconds: float
    next_run: float


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read Modbus registers and log into SQLite."
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Path to JSON config file (default: config.json).",
    )
    parser.add_argument(
        "--db",
        default=DEFAULT_DB_PATH,
        help=f"Path to SQLite database (default: {DEFAULT_DB_PATH}).",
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


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as f:
        config = json.load(f)
    validate_config(config)
    return config


def validate_config(config: dict[str, Any]) -> None:
    if "connection" not in config or "registers" not in config:
        raise ValueError("Config must contain 'connection' and 'registers'.")
    if not isinstance(config["registers"], list) or not config["registers"]:
        raise ValueError("'registers' must be a non-empty list.")

    conn = config["connection"]
    if conn.get("type") not in {"tcp", "serial"}:
        raise ValueError("connection.type must be 'tcp' or 'serial'.")

    for idx, reg in enumerate(config["registers"]):
        prefix = f"registers[{idx}]"
        required = [
            "name",
            "slave_id",
            "address",
            "function_code",
            "count",
            "interval_seconds",
        ]
        for key in required:
            if key not in reg:
                raise ValueError(f"{prefix} missing required key '{key}'")
        if reg["function_code"] not in {1, 2, 3, 4}:
            raise ValueError(f"{prefix}.function_code must be one of 1, 2, 3, 4")
        if float(reg["interval_seconds"]) <= 0:
            raise ValueError(f"{prefix}.interval_seconds must be > 0")
        if int(reg["count"]) <= 0:
            raise ValueError(f"{prefix}.count must be > 0")


def create_client(connection_cfg: dict[str, Any]) -> Any:
    conn_type = connection_cfg["type"]
    timeout = float(connection_cfg.get("timeout_seconds", 1.0))

    if conn_type == "tcp":
        host = connection_cfg["host"]
        port = int(connection_cfg.get("port", 502))
        return ModbusTcpClient(host=host, port=port, timeout=timeout)

    return ModbusSerialClient(
        port=connection_cfg["port"],
        baudrate=int(connection_cfg.get("baudrate", 9600)),
        bytesize=int(connection_cfg.get("bytesize", 8)),
        parity=connection_cfg.get("parity", "N"),
        stopbits=int(connection_cfg.get("stopbits", 1)),
        timeout=timeout,
    )


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc TEXT NOT NULL,
            register_name TEXT NOT NULL,
            slave_id INTEGER NOT NULL,
            address INTEGER NOT NULL,
            function_code INTEGER NOT NULL,
            value_num REAL,
            value_text TEXT,
            raw_json TEXT,
            status TEXT NOT NULL,
            error_message TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_readings_name_ts
        ON readings(register_name, ts_utc)
        """
    )
    conn.commit()
    return conn


def normalize_endian(value: str, fallback: str = "big") -> str:
    normalized = value.lower().strip()
    if normalized in {"big", "little"}:
        return normalized
    return fallback


def registers_to_bytes(regs: list[int], byteorder: str, wordorder: str) -> bytes:
    ordered_regs = list(regs)
    if normalize_endian(wordorder) == "little":
        ordered_regs.reverse()

    parts: list[bytes] = []
    for reg in ordered_regs:
        parts.append(int(reg).to_bytes(2, byteorder="big", signed=False))
    data = b"".join(parts)

    if normalize_endian(byteorder) == "little":
        data = b"".join(data[i : i + 2][::-1] for i in range(0, len(data), 2))
    return data


def decode_registers(regs: list[int], data_type: str, byteorder: str, wordorder: str) -> Any:
    dtype = data_type.lower()
    if dtype == "uint16":
        return regs[0]
    if dtype == "int16":
        value = regs[0]
        return value - 65536 if value > 32767 else value
    if dtype in {"uint32", "int32", "float32"}:
        data = registers_to_bytes(regs, byteorder=byteorder, wordorder=wordorder)
        if dtype == "uint32":
            return int.from_bytes(data[:4], byteorder="big", signed=False)
        if dtype == "int32":
            return int.from_bytes(data[:4], byteorder="big", signed=True)
        return struct.unpack(">f", data[:4])[0]
    return regs


def call_modbus_read(
    client: Any,
    method_name: str,
    address: int,
    count: int,
    slave_id: int,
) -> Any:
    method = getattr(client, method_name)

    # pymodbus API differs between versions (slave/unit/device_id).
    keyword_variants = [
        {"address": address, "count": count, "slave": slave_id},
        {"address": address, "count": count, "unit": slave_id},
        {"address": address, "count": count, "device_id": slave_id},
    ]
    for kwargs in keyword_variants:
        try:
            return method(**kwargs)
        except TypeError as exc:
            if "unexpected keyword argument" not in str(exc):
                raise

    # Positional fallback for older/newer signatures.
    try:
        return method(address, count, slave_id)
    except TypeError:
        return method(address, count)


def read_modbus_value(client: Any, job: RegisterJob) -> tuple[str, float | None, str | None, str | None]:
    if job.function_code == 3:
        result = call_modbus_read(
            client=client,
            method_name="read_holding_registers",
            address=job.address,
            count=job.count,
            slave_id=job.slave_id,
        )
    elif job.function_code == 4:
        result = call_modbus_read(
            client=client,
            method_name="read_input_registers",
            address=job.address,
            count=job.count,
            slave_id=job.slave_id,
        )
    elif job.function_code == 1:
        result = call_modbus_read(
            client=client,
            method_name="read_coils",
            address=job.address,
            count=job.count,
            slave_id=job.slave_id,
        )
    else:
        result = call_modbus_read(
            client=client,
            method_name="read_discrete_inputs",
            address=job.address,
            count=job.count,
            slave_id=job.slave_id,
        )

    if result.isError():
        return "error", None, None, str(result)

    if job.function_code in {3, 4}:
        regs = list(result.registers)
        decoded = decode_registers(regs, job.data_type, job.byteorder, job.wordorder)
        if isinstance(decoded, (int, float)):
            scaled_value = float(decoded) * job.scale + job.value_offset
            return "ok", scaled_value, None, json.dumps(regs)
        return "ok", None, json.dumps(decoded), json.dumps(regs)

    bits = list(result.bits[: job.count])
    text_value = json.dumps([int(b) for b in bits])
    return "ok", None, text_value, text_value


def insert_reading(
    conn: sqlite3.Connection,
    ts_utc: str,
    job: RegisterJob,
    status: str,
    value_num: float | None,
    value_text: str | None,
    raw_json: str | None,
    error_message: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO readings (
            ts_utc,
            register_name,
            slave_id,
            address,
            function_code,
            value_num,
            value_text,
            raw_json,
            status,
            error_message
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ts_utc,
            job.name,
            job.slave_id,
            job.address,
            job.function_code,
            value_num,
            value_text,
            raw_json,
            status,
            error_message,
        ),
    )
    conn.commit()


def build_jobs(config: dict[str, Any]) -> list[RegisterJob]:
    jobs: list[RegisterJob] = []
    now = time.monotonic()
    for reg in config["registers"]:
        jobs.append(
            RegisterJob(
                name=str(reg["name"]),
                slave_id=int(reg["slave_id"]),
                address=int(reg["address"]),
                function_code=int(reg["function_code"]),
                count=int(reg["count"]),
                data_type=str(reg.get("data_type", "uint16")),
                byteorder=str(reg.get("byteorder", "big")),
                wordorder=str(reg.get("wordorder", "big")),
                scale=float(reg.get("scale", 1.0)),
                value_offset=float(reg.get("value_offset", 0.0)),
                interval_seconds=float(reg["interval_seconds"]),
                next_run=now,
            )
        )
    return jobs


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def main() -> int:
    args = parse_args()
    setup_logging(args.log_level)

    config = load_config(Path(args.config))
    db_conn = init_db(Path(args.db))
    jobs = build_jobs(config)

    client = create_client(config["connection"])
    if not client.connect():
        logging.warning("Could not connect on startup, will retry in loop.")

    stop_requested = False

    def handle_signal(signum: int, frame: Any) -> None:
        del frame
        nonlocal stop_requested
        logging.info("Received signal %s, shutting down...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        while not stop_requested:
            now = time.monotonic()
            for job in jobs:
                if now < job.next_run:
                    continue

                # Keep time-based schedule stable even if a read takes time.
                while job.next_run <= now:
                    job.next_run += job.interval_seconds

                if not client.connect():
                    err_msg = "connect failed"
                    logging.error("%s (%s)", err_msg, job.name)
                    insert_reading(
                        db_conn,
                        utc_now_iso(),
                        job,
                        "error",
                        None,
                        None,
                        None,
                        err_msg,
                    )
                    continue

                try:
                    status, value_num, value_text, raw_json = read_modbus_value(client, job)
                    error_message = None if status == "ok" else raw_json
                    if status == "ok":
                        logging.info(
                            "Read %-20s slave=%s addr=%s value_num=%s value_text=%s",
                            job.name,
                            job.slave_id,
                            job.address,
                            value_num,
                            value_text,
                        )
                    else:
                        logging.warning(
                            "Read failed %-20s slave=%s addr=%s error=%s",
                            job.name,
                            job.slave_id,
                            job.address,
                            error_message,
                        )
                        raw_json = None

                    insert_reading(
                        db_conn,
                        utc_now_iso(),
                        job,
                        status,
                        value_num,
                        value_text,
                        raw_json,
                        error_message,
                    )
                except Exception as exc:
                    logging.exception("Unexpected error while reading %s", job.name)
                    insert_reading(
                        db_conn,
                        utc_now_iso(),
                        job,
                        "error",
                        None,
                        None,
                        None,
                        str(exc),
                    )

            next_due = min(job.next_run for job in jobs)
            sleep_seconds = max(0.01, next_due - time.monotonic())
            time.sleep(min(0.5, sleep_seconds))
    finally:
        try:
            client.close()
        except Exception:
            pass
        db_conn.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
