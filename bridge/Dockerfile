FROM python:3.12-slim

WORKDIR /app

# bluez provides bluetoothctl — bleak uses it to detect the host's BlueZ version (without it
# bleak just warns "Could not determine BlueZ version"), and it's handy for in-container debug.
RUN apt-get update \
    && apt-get install -y --no-install-recommends bluez \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# BLE runs over the host's BlueZ via the D-Bus system socket — the compose file mounts
# /var/run/dbus and needs escalated access, which is why it runs privileged.
CMD ["python", "main.py"]
