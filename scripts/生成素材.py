#!/usr/bin/env python3
"""可选：用单条文字提示生成分镜图或视频段。"""

import argparse
from pathlib import Path
import json
import math
import os
import re
import time
import uuid
from http.client import HTTPSConnection, HTTPException
from urllib.parse import urljoin, urlsplit

ORIGIN = "https://pixelrouter.ai"


def request(key, path, payload=None, token=None):
    conn = HTTPSConnection("pixelrouter.ai", timeout=45)
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    if token:
        headers["Idempotency-Key"] = token
    try:
        conn.request(
            "POST" if payload else "GET",
            "/v1/" + path,
            json.dumps(payload) if payload else None,
            headers,
        )
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise RuntimeError(
                f"Pixel Router HTTP {response.status}. Check settings, budget and activity."
            )
        data = json.loads(response.read(262145))
        if not isinstance(data, dict) or data.get("sandbox") is not key.startswith(
            "pr_test_"
        ):
            raise ValueError
        return data
    except (ValueError, OSError, HTTPException):
        raise RuntimeError(
            "Pixel Router response unavailable. Check activity before retrying."
        ) from None
    finally:
        conn.close()


def amount(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("Invalid USD amount")
    return value


def generate(
    kind,
    prompt,
    ratio,
    model="auto",
    *,
    key=None,
    limit=None,
    seconds=None,
    pause=time.sleep,
    token=None,
):
    key = (key or os.getenv("PIXELROUTER_API_KEY", "")).strip()
    if not re.fullmatch(r"pr_(?:test_[a-f0-9]{48}|live_[a-f0-9]{64})", key):
        raise ValueError("Set a valid Pixel Router API key")
    if kind not in ("image", "video") or not prompt.strip():
        raise ValueError("Choose image or video and supply a text prompt")
    sandbox = key.startswith("pr_test_")
    if limit is None:
        limit = float(
            os.getenv(
                f"PIXELROUTER_{kind.upper()}_MAX_USD",
                "0.25" if kind == "image" else "2",
            )
        )
    if not amount(limit):
        raise ValueError("Set a positive per-output spending limit")
    body = dict(
        type=kind, prompt=prompt, aspect_ratio=ratio, model=model, max_cost=limit
    )
    if not sandbox and kind == "video" and seconds is not None:
        body["duration"] = seconds

    def verify(row):
        name = row.get("model")
        cost = amount(row.get("cost_usd"))
        if (
            row.get("type") != kind
            or not isinstance(name, str)
            or not re.fullmatch(r"[\w.-]+/[\w.-]+", name)
            or body["model"] not in ("auto", name)
            or cost > body["max_cost"]
        ):
            raise ValueError("Unexpected or over-budget Pixel Router response")
        return cost

    # Pin Auto's choice. The second quote cannot raise the first ceiling.
    for _ in range(2 if model == "auto" else 1):
        quote = request(key, "quotes", body)
        cost = verify(quote)
        body.update(
            model=quote["model"], max_cost=cost or min(0.000001, body["max_cost"])
        )
    wallet = request(key, "balance")
    remaining = wallet.get("key_remaining_usd")
    if (
        wallet.get("frozen") is not False
        or amount(wallet.get("available_usd")) < cost
        or (remaining is not None and amount(remaining) < cost)
    ):
        raise ValueError("Check Pixel Router balance and API key limit")

    # Never repeat the generation POST after a lost response.
    job = request(key, "generations", body, token or str(uuid.uuid4()))
    receipt = job.get("id")
    prefix = "gen_" if sandbox else "live_"
    if not isinstance(receipt, str) or not re.fullmatch(
        prefix + r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", receipt
    ):
        raise ValueError(
            "Invalid Pixel Router receipt. Check activity before retrying."
        )
    deadline = time.monotonic() + 900
    while True:
        cost = verify(job)
        if job.get("id") != receipt:
            raise ValueError("Pixel Router receipt changed")
        if job.get("status") == "completed":
            break
        if (
            job.get("status") not in ("pending", "unknown")
            or time.monotonic() >= deadline
        ):
            raise RuntimeError(
                f"Check Pixel Router activity for {receipt} before retrying"
            )
        pause(5)
        job = request(key, "generations/" + receipt)
    url = job.get("output")
    if sandbox and isinstance(url, str) and url.startswith("/media/"):
        url = urljoin(ORIGIN, url)
    parsed = urlsplit(url or "")
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.port not in (None, 443)
        or (
            sandbox
            and (
                parsed.netloc != "pixelrouter.ai"
                or not parsed.path.startswith("/media/")
            )
        )
    ):
        raise ValueError("Invalid Pixel Router output URL")
    return {
        "url": url,
        "model": job["model"],
        "id": receipt,
        "sandbox": sandbox,
        "cost_usd": 0 if sandbox else cost,
    }


def download(url, kind):
    """Download only public HTTPS assets, without credentials or redirects."""
    import ipaddress

    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.port not in (None, 443)
    ):
        raise ValueError("Expected an HTTPS asset")
    conn = HTTPSConnection(parsed.hostname, timeout=90)
    # Validate the actual connected peer before sending the HTTP request.
    try:
        conn.connect()
        if not ipaddress.ip_address(conn.sock.getpeername()[0]).is_global:
            raise ValueError("Non-public asset host")
        conn.request("GET", parsed.path + ("?" + parsed.query if parsed.query else ""))
        response = conn.getresponse()
        cap = (32 if kind == "image" else 256) * 1024 * 1024
        data = response.read(cap + 1) if response.status == 200 else b""
        valid = (
            data[4:8] == b"ftyp"
            if kind == "video"
            else (
                data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))
                or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
            )
        )
        if not valid or len(data) > cap:
            raise ValueError("Invalid or oversized Pixel Router result")
        return data
    except (OSError, HTTPException):
        raise RuntimeError(
            "Download failed. Check Pixel Router activity before retrying."
        ) from None
    finally:
        conn.close()


def self_test():
    from unittest.mock import patch

    for kind in ("image", "video"):
        quote = dict(type=kind, model="example/model", cost_usd=0.1)
        job = dict(quote, id="gen_00000000-0000-0000-0000-000000000000")
        pending = dict(job, status="pending")
        done = dict(job, status="completed", output="/media/file")
        with patch(
            __name__ + ".request",
            side_effect=[
                quote,
                quote,
                dict(frozen=False, available_usd=1),
                pending,
                done,
            ],
        ) as api:
            result = generate(
                kind,
                "湖边日出",
                "9:16",
                key="pr_test_" + "0" * 48,
                limit=0.2,
                pause=lambda _: None,
            )
            body = api.call_args_list[3].args[2]
            assert body == dict(
                type=kind,
                prompt="湖边日出",
                model="example/model",
                aspect_ratio="9:16",
                max_cost=0.1,
            )
            assert result["url"] == ORIGIN + "/media/file" and result["cost_usd"] == 0
            api.assert_called_with("pr_test_" + "0" * 48, "generations/" + job["id"])
    print("离线自检通过")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--type", choices=("image", "video"), default="image")
    parser.add_argument("--prompt")
    parser.add_argument("--model", default="auto")
    parser.add_argument("--aspect", choices=("9:16", "16:9", "1:1"), default="9:16")
    parser.add_argument("--output", type=Path, help="不带扩展名，按返回格式自动添加")
    parser.add_argument("--max-usd", type=float)
    parser.add_argument("--allow-live", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if (
        not args.prompt
        or not args.output
        or args.output.suffix
        or not args.output.parent.is_dir()
    ):
        parser.error("需要 --prompt 和 --output（已有目录下不带扩展名的文件路径）")
    if any(
        args.output.with_suffix(ext).exists()
        for ext in (".png", ".jpg", ".webp", ".mp4")
    ):
        parser.error("同名文件已存在")
    if os.getenv("PIXELROUTER_API_KEY", "").strip().startswith("pr_live_") and not (
        args.allow_live and args.max_usd
    ):
        parser.error("真实付费需要 --allow-live 和 --max-usd")
    job = generate(args.type, args.prompt, args.aspect, args.model, limit=args.max_usd)
    print(
        job["id"],
        job["model"],
        "样例" if job["sandbox"] else "付费",
        job["cost_usd"],
        "USD",
    )
    data = download(job["url"], args.type)
    ext = (
        ".mp4"
        if args.type == "video"
        else {b"RIFF": ".webp", b"\x89PNG": ".png"}.get(data[:4], ".jpg")
    )
    path = args.output.with_suffix(ext)
    with path.open("xb") as f:
        f.write(data)
    print(path)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as error:
        raise SystemExit(str(error)) from None
