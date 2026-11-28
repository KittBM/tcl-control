FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# BLE runs over the host's BlueZ via the D-Bus system socket — the compose file mounts
# /var/run/dbus and needs escalated access, which is why it runs privileged.
CMD ["python", "main.py"]
