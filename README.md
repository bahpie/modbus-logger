# Modbus logger till SQLite (Raspberry Pi 5)

Detta projekt läser Modbus-register och loggar värden till en lokal SQLite-databas.

## 1) Installera

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 2) Konfiguration

Kopiera exempelkonfig:

```bash
cp config.example.json config.json
```

Redigera `config.json`:
- `connection.type`: `tcp` eller `serial`
- `registers`: en lista med register att läsa
- `interval_seconds`: individuell läsfrekvens per register
- `scale` (valfritt): multipliceras på numeriskt registervärde
- `value_offset` (valfritt): adderas efter skalning

### Exempel för seriell RTU

Byt `connection` till:

```json
{
  "type": "serial",
  "port": "/dev/ttyUSB0",
  "baudrate": 9600,
  "bytesize": 8,
  "parity": "N",
  "stopbits": 1,
  "timeout_seconds": 1.0
}
```

## 3) Kör

```bash
python3 modbus_logger.py --config config.json --db modbus_data.sqlite3
```

## 4) Web-UI för setpoint-test

Web-appen har följande funktioner:
- input för effekt-setpoint (positiv = till elnätet, negativ = från elnätet)
- knapp för att skriva `PowerSetPoint`
- input för IP och port (förifyllt från config)
- 90%-test: skriver setpoint, läser `TotalActivePower` i 10 Hz, mäter tid till 90%
- återställer setpoint till `0` efter test
- läser `PowerSetPoint` i 1 Hz och visar live-info

Starta UI:

```bash
python3 web_ui.py --config config.json --bind-host 127.0.0.1 --bind-port 8080
```

Öppna sedan:

```text
http://127.0.0.1:8080
```

## Databas

Tabellen `readings` innehåller:
- `ts_utc`: timestamp (UTC)
- `register_name`
- `slave_id`
- `address`
- `function_code`
- `value_num`: numeriskt värde om tillämpligt
- `value_text`: text/bitlista om tillämpligt
- `raw_json`: rå registerdata
- `status`: `ok` eller `error`
- `error_message`: feltext vid misslyckad läsning
