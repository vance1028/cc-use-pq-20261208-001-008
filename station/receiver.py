"""接收方核验移交正文和用于值班登记的要素。"""

import argparse
from hashlib import sha256
import hmac
from pathlib import Path

from .contracts import RuleError, decode, encode, key, nonempty_mapping, timestamp
from .dispatch import parse_digest


MAX_PACKET_BYTES = 24_000_000


def inspect(envelope, expected_destination):
    envelope = nonempty_mapping(envelope, "移交件")
    expected_destination = key(expected_destination, "本方目的地")
    if not {"body", "digest"} <= envelope.keys():
        raise RuleError("missing-envelope", "请提供带正文与摘要的移交记录")
    body = nonempty_mapping(envelope["body"], "移交正文")
    digest = parse_digest(envelope["digest"])
    try:
        canonical = encode(body)
    except (TypeError, ValueError) as exc:
        raise RuleError("invalid-body", "移交正文不能编码") from exc
    if not hmac.compare_digest(sha256(canonical.encode("utf-8")).hexdigest(), digest):
        raise RuleError("body-changed", "移交正文与摘要不符")
    if body.get("format") != 1:
        raise RuleError("unknown-report-format", "接收方暂不识别该移交版本")
    if body.get("destination") != expected_destination:
        raise RuleError("wrong-destination", "该正文属于另一目的地")
    identifier = key(body.get("station_record"), "移交件号")
    issued = timestamp(body.get("issued"), "发出时刻")
    review = nonempty_mapping(body.get("review"), "判读")
    return {
        "id": identifier, "digest": digest, "destination": expected_destination,
        "issued": issued, "review": key(review.get("id"), "判读号"),
    }


def build_receipt(envelope, destination, receipt, at):
    validated = inspect(envelope, destination)
    identifier = key(receipt, "实收凭据")
    now = timestamp(at, "实收时刻")
    if now < validated["issued"]:
        raise RuleError("receipt-before-issue", "实收时刻早于发出时刻")
    payload = {"destination": destination, "digest": validated["digest"], "receipt": identifier, "at": now}
    return {"report": validated["id"], "receipt": payload}


def load_envelope(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_PACKET_BYTES + 1)
    if len(raw) > MAX_PACKET_BYTES:
        raise RuleError("file-too-large", "移交文件超过本地核验上限")
    try:
        return decode(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise RuleError("invalid-file", "移交文件须为 UTF-8 JSON") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file")
    parser.add_argument("destination")
    parser.add_argument("receipt")
    parser.add_argument("at", type=int)
    args = parser.parse_args()
    try:
        result = build_receipt(load_envelope(args.file), args.destination, args.receipt, args.at)
    except (OSError, RuleError) as exc:
        parser.exit(2, f"{exc}\n")
    print(encode(result))


if __name__ == "__main__":
    main()
