#!/usr/bin/env python3
"""Read-only ESP32-CAM MJPEG probe; never stores configuration credentials."""

import argparse
import base64
import http.client
import json
import os
import statistics
import sys
import time
from urllib.parse import urlsplit


SAFE_STATUS_KEYS = (
    "rssi", "ip", "uptime", "framesize", "photoquality",
    "last_upload_status", "wifi_network_status", "sd_status",
)
MAX_HEADER_LINE = 1024
MAX_JPEG = 4 * 1024 * 1024


def request_headers():
    headers = {"User-Agent": "esp32-cam-perf-probe/1"}
    user = os.environ.get("CAMERA_USER")
    password = os.environ.get("CAMERA_PASSWORD")
    if user is not None and password is not None:
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    return headers


def connect(url, path, timeout):
    target = urlsplit(url)
    if target.scheme != "http" or not target.hostname:
        raise ValueError("--url must be an http:// camera address")
    connection = http.client.HTTPConnection(target.hostname, target.port or 80, timeout)
    connection.request("GET", path, headers=request_headers())
    response = connection.getresponse()
    if response.status != 200:
        connection.close()
        raise RuntimeError(f"{path}: HTTP {response.status}")
    return connection, response


def status(url, timeout):
    connection, response = connect(url, "/json_input", timeout)
    try:
        body = response.read(65536)
        parsed = json.loads(body)
        return {key: parsed[key] for key in SAFE_STATUS_KEYS if key in parsed}
    finally:
        connection.close()


def read_line(response):
    line = response.readline(MAX_HEADER_LINE + 1)
    if len(line) > MAX_HEADER_LINE:
        raise ValueError("oversized multipart header")
    if not line:
        raise EOFError("stream ended")
    return line.strip()


def read_exact(response, count, bytes_per_second):
    chunks = []
    remaining = count
    while remaining:
        chunk = response.read(min(remaining, 4096))
        if not chunk:
            raise EOFError("JPEG truncated")
        chunks.append(chunk)
        remaining -= len(chunk)
        if bytes_per_second:
            time.sleep(len(chunk) / bytes_per_second)
    return b"".join(chunks)


def percentile(values, percentile_rank):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int((len(ordered) - 1) * percentile_rank))]


def probe_stream(url, seconds, timeout, bytes_per_second):
    connection, response = connect(url, "/stream.mjpg", timeout)
    content_type = response.getheader("Content-Type", "")
    if "multipart/x-mixed-replace" not in content_type:
        connection.close()
        raise ValueError("response is not an MJPEG stream")
    sizes = []
    arrivals = []
    invalid = 0
    started = time.monotonic()
    try:
        while time.monotonic() - started < seconds:
            headers = {}
            while True:
                line = read_line(response)
                if not line:
                    break
                if line.startswith(b"--"):
                    continue
                if b":" not in line:
                    raise ValueError("malformed multipart header")
                name, value = line.split(b":", 1)
                headers[name.lower().decode("ascii")] = value.strip().decode("ascii")
            size = int(headers.get("content-length", "0"))
            if not 1 <= size <= MAX_JPEG:
                raise ValueError(f"invalid JPEG length: {size}")
            jpeg = read_exact(response, size, bytes_per_second)
            arrivals.append(time.monotonic())
            sizes.append(size)
            if not (jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")):
                invalid += 1
    finally:
        connection.close()
    elapsed = time.monotonic() - started
    intervals = [(b - a) * 1000 for a, b in zip(arrivals, arrivals[1:])]
    return {
        "seconds": round(elapsed, 3),
        "frames": len(sizes),
        "fps": round(len(sizes) / elapsed, 3),
        "jpeg_bytes_median": statistics.median(sizes) if sizes else None,
        "frame_interval_p95_ms": round(percentile(intervals, .95), 2) if intervals else None,
        "invalid_jpeg_count": invalid,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="http://IP of the dedicated test camera")
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--bytes-per-second", type=int, default=0,
                        help="throttle client reading; 0 disables throttling")
    parser.add_argument("--output", help="JSON file outside the repository")
    args = parser.parse_args()
    if args.seconds < 1 or args.timeout <= 0 or args.bytes_per_second < 0:
        parser.error("durations and timeout must be positive")
    result = {"url": args.url, "started_unix": int(time.time())}
    result["status_before"] = status(args.url, args.timeout)
    result["stream"] = probe_stream(args.url, args.seconds, args.timeout,
                                    args.bytes_per_second)
    result["status_after"] = status(args.url, args.timeout)
    rendered = json.dumps(result, indent=2, sort_keys=True)
    if args.output:
        with open(args.output, "x", encoding="utf-8") as handle:
            handle.write(rendered + "\n")
    print(rendered)
    return 0 if result["stream"]["invalid_jpeg_count"] == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (EOFError, OSError, ValueError, RuntimeError) as error:
        print(f"probe failed: {error}", file=sys.stderr)
        sys.exit(2)
