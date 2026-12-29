import io
import json
import logging
import time
from typing import Any

from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

from .report import event_url, verify_snapshot

log = logging.getLogger("shaking_poster")


def create_gif(frames: list[Image.Image]) -> bytes:
    if not frames:
        raise ValueError("No map frames were captured")
    if any(frame.size != frames[0].size for frame in frames):
        raise ValueError("Map frame dimensions changed during capture")
    result = [frame.quantize(colors=128, method=Image.Quantize.MEDIANCUT) for frame in frames]
    output = io.BytesIO()
    result[0].save(
        output,
        format="GIF",
        save_all=True,
        append_images=result[1:],
        duration=150,
        loop=0,
        optimize=True,
        disposal=2,
    )
    data = output.getvalue()
    if len(data) > 15_000_000:
        raise ValueError("GIF exceeds X's 15 MB limit")
    return data


def render(base: str, eid: str) -> tuple[bytes, dict[str, Any], dict[str, int]]:
    url = event_url(base, eid)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(
                viewport={"width": 1500, "height": 1000},
                device_scale_factor=1,
                reduced_motion="no-preference",
            )
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if response is None or not response.ok:
                raise ValueError(
                    f"Yure event page returned {response.status if response else 'no response'}"
                )
            stage = page.locator(".map-stage")
            stage.wait_for(state="visible", timeout=30000)
            log.info("capture_waiting_for_verified_map event_id=%s", eid)
            page.wait_for_function(
                """eid => {
                    const map = document.querySelector('.map-stage');
                    return map && map.dataset.eventId === eid && map.dataset.eventSnapshot &&
                        map.classList.contains('is-previewing') &&
                        !map.classList.contains('motion-off') &&
                        map.querySelectorAll('path.prefecture').length >= 47 &&
                        !map.querySelector('.map-error');
                }""",
                arg=eid,
                timeout=30000,
            )
            raw = stage.get_attribute("data-event-snapshot")
            if raw is None:
                raise ValueError("Yure event snapshot is missing")
            snapshot = json.loads(raw)
            event, observed = verify_snapshot(snapshot, eid)
            if stage.locator("path.prefecture.shaking").count() != len(observed):
                raise ValueError("Yure map does not show the snapshot's observed prefectures")
            log.info("capture_verified_map event_id=%s prefectures=%d", eid, len(observed))
            # Hide overlays, but keep the SVG's wrappers: visibility is inherited.
            page.add_style_tag(
                content="body *:not(:has(path.prefecture)):not(svg:has(path.prefecture) *) "
                "{ visibility: hidden !important; }"
            )
            map_svg = stage.locator("svg").filter(has=page.locator("path.prefecture")).first
            frames = []
            for _ in range(24):
                if (
                    stage.get_attribute("data-event-id") != eid
                    or stage.get_attribute("data-event-snapshot") != raw
                ):
                    raise ValueError("Yure event changed during capture")
                png = map_svg.screenshot(animations="allow", timeout=30000)
                frames.append(Image.open(io.BytesIO(png)).convert("RGB"))
                time.sleep(0.15)
            if (
                stage.get_attribute("data-event-id") != eid
                or stage.get_attribute("data-event-snapshot") != raw
            ):
                raise ValueError("Yure event changed during capture")
            if not any(ImageChops.difference(frames[0], frame).getbbox() for frame in frames[1:]):
                raise ValueError("Yure map did not animate during capture")
            return create_gif(frames), event, observed
        finally:
            browser.close()
