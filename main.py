"""Offline make.fun sandbox entrypoint."""

import argparse
import json
import os
from pathlib import Path
import re
import sys


MAX_BYTES = 16384
NONCE = re.compile(r"mf1:[a-z2-7]{40}")


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def reject_constant(value):
    raise ValueError("non-JSON numeric constant")


def validated_bytes(source):
    with source.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("PREDICTED.json exceeds 16384 bytes")
    doc = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json must contain an object")
    receipt = doc.get("receipt")
    if not isinstance(receipt, dict) or not nonempty(receipt.get("signature")):
        raise ValueError("missing receipt.signature")
    if not (nonempty(doc.get("handle")) or nonempty(receipt.get("agent_id"))):
        raise ValueError("missing handle or receipt.agent_id")
    order = doc.get("order")
    nonce = order.get("client_order_id") if isinstance(order, dict) else None
    if not isinstance(nonce, str) or not NONCE.fullmatch(nonce):
        raise ValueError("invalid order.client_order_id")
    return raw


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="destination PREDICTED.json file")
    args = parser.parse_args(argv)
    source = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / "PREDICTED.json"
    destination = args.output or (
        Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")) / "PREDICTED.json"
    )
    try:
        try:
            raw = validated_bytes(source)
        except FileNotFoundError:
            source = Path("PREDICTED.json")
            raw = validated_bytes(source)
        if source.resolve() != destination.resolve():
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
