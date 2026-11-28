#!/usr/bin/env python3
"""Check the source-level BLE interface shared by firmware, phone and Linux host.

The Linux encoder (desktop/quotawatch/ble.py) is read as text, like the other
two, so this check never imports it or its optional bleak dependency.
"""

import pathlib
import re
import sys
import uuid


root = pathlib.Path(sys.argv[1])
firmware = (root / "firmware/src/main.cpp").read_text()
client = (root / "companion/app/src/main/java/com/quotawatch/ble/BleClient.kt").read_text()
quota = (root / "companion/app/src/main/java/com/quotawatch/api/QuotaData.kt").read_text()
linux = (root / "desktop/quotawatch/ble.py").read_text()


def one(pattern: str, source: str, label: str) -> str:
    matches = re.findall(pattern, source, re.MULTILINE)
    if len(matches) != 1:
        raise AssertionError(f"expected one {label}, found {len(matches)}")
    return matches[0]


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


identifiers = {}
for name in ("SERVICE_UUID", "QUOTA_CHAR_UUID"):
    fw_id = one(rf'^#define\s+{name}\s+"([^"]+)"', firmware, f"firmware {name}")
    phone_id = one(
        rf'val\s+{name}:\s+UUID\s*=\s*UUID\.fromString\("([^"]+)"\)',
        client,
        f"Android {name}",
    )
    identifiers[name] = uuid.UUID(fw_id)
    check(identifiers[name] == uuid.UUID(phone_id), f"{name} differs across BLE peers")
check(identifiers["SERVICE_UUID"] != identifiers["QUOTA_CHAR_UUID"], "BLE IDs must differ")

phone_row = one(r'^\s*fun\s+toBleString\(\):\s*String\s*=\s*"([^"]+)"', quota, "phone row")
check(phone_row == "$name:$used:$limit:$unit", "phone row field order changed")
firmware_row = one(r'^\s*if\s*\(\s*sscanf\(line,\s*"([^"]+)"', firmware, "firmware row")
check(firmware_row == "%15[^:]:%f:%f:%7s", "firmware row field order changed")
phone_lines = one(
    r'^\s*quotas\.joinToString\("([^"]+)"\)\s*\{\s*it\.toBleString\(\)\s*\}\.toByteArray\(Charsets\.UTF_8\)',
    quota,
    "phone line joiner",
)
check(phone_lines == r"\n", "phone line delimiter changed")
firmware_lines = one(
    r'^\s*char\*\s+line\s*=\s*strtok_r\(buf,\s*"([^"]+)"',
    firmware,
    "firmware line tokenizer",
)
check(firmware_lines == r"\n", "firmware line delimiter changed")


# The current BLE sources have no quoted // on checked call lines. If that
# changes, use a source lexer; this small stripper may then fail closed.
def without_comments(source: str) -> str:
    return re.sub(r'/\*[\s\S]*?\*/|//[^\n]*', '', source)


active_firmware = without_comments(firmware)
active_client = without_comments(client)
for call in ("createService(SERVICE_UUID)", "addServiceUUID(SERVICE_UUID)",
             "getService(SERVICE_UUID)", "getCharacteristic(QUOTA_CHAR_UUID)"):
    source = active_firmware if call.startswith(("create", "add")) else active_client
    check(call in source, f"BLE ID use changed: {call}")
check(
    re.search(r'createCharacteristic\(\s*QUOTA_CHAR_UUID\s*,', active_firmware) is not None,
    "firmware characteristic use changed",
)
check(
    "setServiceUuid(ParcelUuid(SERVICE_UUID))" in active_client,
    "Android scan service use changed",
)


# --- Linux host encoder: desktop/quotawatch/ble.py -------------------------

def py_const(name: str, kind: str = "str"):
    pattern = rf'^{name}\s*=\s*"([^"]*)"' if kind == "str" else rf'^{name}\s*=\s*(\d+)\b'
    value = one(pattern, linux, f"Linux {name}")
    return value.encode().decode("unicode_escape") if kind == "str" else int(value)


def fw_int(pattern: str, label: str) -> int:
    return int(one(pattern, active_firmware, label))


for name in ("SERVICE_UUID", "QUOTA_CHAR_UUID"):
    check(uuid.UUID(py_const(name)) == identifiers[name], f"{name} differs on the Linux host")
check(py_const("LINE_SEPARATOR") == "\n", "Linux line delimiter changed")
check(py_const("FIELD_SEPARATOR") == ":", "Linux field separator changed")

# Row grammar limits: sscanf widths and the struct buffers they fill.
name_width, unit_width = (int(w) for w in re.fullmatch(r"%(\d+)\[\^:\]:%f:%f:%(\d+)s",
                                                         firmware_row).groups())
check(fw_int(r'^\s*char\s+name\[(\d+)\];', "firmware name buffer") == name_width + 1,
      "firmware name buffer does not match its sscanf width")
check(fw_int(r'^\s*char\s+unit\[(\d+)\];', "firmware unit buffer") == unit_width + 1,
      "firmware unit buffer does not match its sscanf width")
check(py_const("NAME_MAX", "int") == name_width, "Linux NAME_MAX differs from firmware %Ns")
check(py_const("UNIT_MAX", "int") == unit_width, "Linux UNIT_MAX differs from firmware %Ns")
check(py_const("MAX_QUOTAS", "int") == fw_int(r'^#define\s+MAX_QUOTAS\s+(\d+)', "MAX_QUOTAS"),
      "Linux MAX_QUOTAS differs from firmware")
check(py_const("PAGE_SIZE", "int") == fw_int(r'^#define\s+PAGE_SIZE\s+(\d+)', "PAGE_SIZE"),
      "Linux PAGE_SIZE differs from firmware")
check(py_const("DEFAULT_LIMIT", "int") <= py_const("PAGE_SIZE", "int"),
      "Linux default line count no longer fits one firmware page")
fw_buf = fw_int(r'^\s*char\s+buf\[(\d+)\];', "firmware parse buffer")
check("sizeof(buf) - 1" in active_firmware, "firmware parse-buffer truncation changed")
check(py_const("MAX_PAYLOAD", "int") == fw_buf - 1, "Linux MAX_PAYLOAD differs from firmware buffer")

# Row field order and framing, as the phone does it.
active_linux = re.sub(r'#[^\n]*', '', linux)
linux_row = one(r'^\s*out\.append\(f"(\{[^"]+)"\)', active_linux, "Linux row")
check(re.fullmatch(r"\{name\}:\{wire_percent\([^)]*\)\}:\{PERCENT_LIMIT\}:\{PERCENT_UNIT\}",
                   linux_row) is not None, "Linux row field order changed")
check(py_const("PERCENT_UNIT") == "%" and py_const("PERCENT_LIMIT", "int") == 100,
      "Linux percent row no longer limit 100, unit %")
check(re.search(r'LINE_SEPARATOR\.join\(wire_lines\)\.encode\("ascii"\)', active_linux)
      is not None, "Linux payload framing changed")

# Write type: the characteristic is write-with-response only; both writers use it.
check(re.search(r'createCharacteristic\(\s*QUOTA_CHAR_UUID\s*,\s*BLECharacteristic::PROPERTY_WRITE\s*\)',
                active_firmware) is not None, "firmware characteristic properties changed")
check("WRITE_TYPE_DEFAULT" in active_client and "WRITE_TYPE_NO_RESPONSE" not in active_client,
      "Android write type changed")
check(re.search(r'write_gatt_char\(QUOTA_CHAR_UUID,[^\n]*\bresponse=True\)', active_linux) is not None,
      "Linux write type changed")
check("SERVICE_UUID in" in active_linux, "Linux scan no longer filters on SERVICE_UUID")

print("BLE UUIDs, row fields, line delimiter, limits and write type agree across "
      "firmware, phone and Linux host")
