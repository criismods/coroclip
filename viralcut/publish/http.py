from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path


class ApiError(RuntimeError):
    pass


def _decode(raw: bytes) -> dict:
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return {"raw": raw.decode("utf-8", "replace")}


def request_json(url: str, *, method: str = "POST", data=None, headers=None, timeout: int = 120) -> dict:
    body = None
    headers = dict(headers or {})
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers.setdefault("Content-Type", "application/json; charset=UTF-8")
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return _decode(response.read())
    except urllib.error.HTTPError as exc:
        payload = _decode(exc.read() or b"{}")
        raise ApiError(f"HTTP {exc.code} en {url}: {json.dumps(payload, ensure_ascii=False)[:1200]}") from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"No pude conectar con {url}: {exc.reason}") from exc


def put_bytes(url: str, data: bytes, headers=None, timeout: int = 900) -> dict:
    headers = dict(headers or {})
    headers.setdefault("Content-Type", "application/octet-stream")
    request = urllib.request.Request(url, data=data, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return _decode(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        payload = _decode(exc.read() or b"{}")
        raise ApiError(f"HTTP {exc.code} subiendo archivo: {json.dumps(payload, ensure_ascii=False)[:1200]}") from exc


def put_file(url: str, path: Path, headers=None, timeout: int = 900) -> dict:
    headers = dict(headers or {})
    headers.setdefault("Content-Type", "application/octet-stream")
    path = Path(path)
    with open(path, "rb") as fh:
        request = urllib.request.Request(url, data=fh.read(), headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return _decode(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        payload = _decode(exc.read() or b"{}")
        raise ApiError(f"HTTP {exc.code} subiendo archivo: {json.dumps(payload, ensure_ascii=False)[:1200]}") from exc


def get_json(url: str, headers=None, timeout: int = 120) -> dict:
    return request_json(url, method="GET", headers=headers, timeout=timeout)
