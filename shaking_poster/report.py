import hashlib
import json
import math
import re
from datetime import datetime
from typing import Any
from urllib.parse import quote

# These are the names used by japan_shaking's receiver API.
PREFECTURES = dict(
    zip(
        "北海道 青森県 岩手県 宮城県 秋田県 山形県 福島県 茨城県 栃木県 群馬県 埼玉県 千葉県 東京都 神奈川県 新潟県 富山県 石川県 福井県 山梨県 長野県 岐阜県 静岡県 愛知県 三重県 滋賀県 京都府 大阪府 兵庫県 奈良県 和歌山県 鳥取県 島根県 岡山県 広島県 山口県 徳島県 香川県 愛媛県 高知県 福岡県 佐賀県 長崎県 熊本県 大分県 宮崎県 鹿児島県 沖縄県".split(),
        "Hokkaido Aomori Iwate Miyagi Akita Yamagata Fukushima Ibaraki Tochigi Gunma Saitama Chiba Tokyo Kanagawa Niigata Toyama Ishikawa Fukui Yamanashi Nagano Gifu Shizuoka Aichi Mie Shiga Kyoto Osaka Hyogo Nara Wakayama Tottori Shimane Okayama Hiroshima Yamaguchi Tokushima Kagawa Ehime Kochi Fukuoka Saga Nagasaki Kumamoto Oita Miyazaki Kagoshima Okinawa".split(),
        strict=True,
    )
)
NAMES = set(PREFECTURES.values())
LABELS = {1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 7: "6", 9: "7"}


def validate_report(report: object) -> str:
    if not isinstance(report, dict) or set(report) - {"items", "latitude", "longitude"}:
        raise ValueError("Invalid report object")
    items = report.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("A report must contain observations")
    ids = set()
    names = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid observation")
        eid, name, intensity = (
            item.get("jma_eid"),
            item.get("prefecture_name"),
            item.get("prefecture_maxi"),
        )
        if not isinstance(eid, str) or not re.fullmatch(r"[0-9]{14}", eid):
            raise ValueError("Invalid JMA event ID")
        if not isinstance(name, str) or name not in NAMES or name in names:
            raise ValueError("Unknown or duplicate prefecture")
        if intensity is not None and (type(intensity) is not int or not 0 <= intensity <= 7):
            raise ValueError("Invalid prefecture intensity")
        ids.add(eid)
        names.add(name)
    if len(ids) != 1:
        raise ValueError("A report must contain exactly one event ID")
    for key, limit in (("latitude", 90), ("longitude", 180)):
        value = report.get(key)
        if value is not None and (type(value) not in (int, float) or not -limit <= value <= limit):
            raise ValueError(f"Invalid {key}")
    return next(iter(ids))


def fingerprint(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def report_signature(report: dict[str, Any]) -> str:
    # Delivery timestamps and MQTT UUIDs change on retransmission.
    fields = (
        "prefecture_name",
        "prefecture_maxi",
        "max_intensity",
        "jma_mag",
        "jma_en_anm",
        "jma_at",
    )
    items = [{field: item.get(field) for field in fields} for item in report["items"]]
    return fingerprint(
        {
            "items": sorted(items, key=lambda x: x["prefecture_name"]),
            "latitude": report.get("latitude"),
            "longitude": report.get("longitude"),
        }
    )


def verify_snapshot(snapshot: object, eid: str) -> tuple[dict[str, Any], dict[str, int]]:
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("demo") is not False
        or snapshot.get("intensity_ambiguous") is not True
    ):
        raise ValueError("Yure must provide live receiver data with approximate intensity labels")
    event = snapshot.get("event")
    if not isinstance(event, dict) or event.get("id") != eid:
        raise ValueError("Yure selected a different event")
    observations = event.get("observations")
    if not isinstance(observations, list):
        raise ValueError("Yure observations are missing")
    observed: dict[str, int] = {}
    for item in observations:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("prefecture"), str)
            or item["prefecture"] not in PREFECTURES
            or type(item.get("intensity")) is not int
            or item["intensity"] not in LABELS
        ):
            raise ValueError("Invalid Yure observation")
        name = PREFECTURES[item["prefecture"]]
        if name in observed:
            raise ValueError("Duplicate Yure observation")
        observed[name] = item["intensity"]
    occurred = event.get("occurred_at")
    if not isinstance(occurred, str):
        raise ValueError("Yure event time is missing")
    date = datetime.fromisoformat(occurred.replace("Z", "+00:00"))
    if date.tzinfo is None:
        raise ValueError("Yure event time lacks a timezone")
    magnitude_value = event.get("magnitude")
    if magnitude_value is not None and (
        type(magnitude_value) not in (int, float) or not math.isfinite(magnitude_value)
    ):
        raise ValueError("Invalid Yure magnitude")
    for key in ("location", "location_ja"):
        if event.get(key) is not None and not isinstance(event[key], str):
            raise ValueError("Invalid Yure location")
    return event, observed


def event_url(base: str, eid: str) -> str:
    return base.rstrip("/") + "/" + quote(eid, safe="")
