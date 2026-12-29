# Yure event page contract

The poster depends on this contract. No LLM is required.

1. `GET /<jma_eid>` (for example `/20261226164428`) returns the Yure app and selects **exactly that** earthquake. Unknown IDs return a non-success status or an explicit error and must not present another event as selected. IDs are the 14-digit JMA `eid`, not database row IDs.
2. Load the live receiver archive, not demo data. Show the selected event's own prefecture observations and enable motion, regardless of a browser's reduced-motion preference. The normal home page's appearance and behavior need not change.
3. After the map geometry and selected event are fully rendered, the `.map-stage` element must have:
   - class `is-previewing`, not `motion-off`;
   - at least 47 `path.prefecture` elements, with the `shaking` class on each observed prefecture, and no `.map-error`;
   - `data-event-id` equal to the selected JMA ID;
   - `data-event-snapshot` containing JSON with this shape:

```json
{
  "demo": false,
  "intensity_ambiguous": true,
  "event": {
    "id": "20261226164428",
    "occurred_at": "2026-12-26T16:44:00+09:00",
    "location": "Kaetsu, Niigata Prefecture",
    "location_ja": "",
    "latitude": 37.8,
    "longitude": 139.3,
    "depth_km": null,
    "magnitude": 2.3,
    "max_intensity": 1,
    "observations": [{"prefecture": "新潟県", "intensity": 1}]
  }
}
```

The `event` object is the selected event from the existing `/api/earthquakes` response, not an independently reconstructed estimate. Its observations use Yure's Japanese prefecture names and ordinal ranks; for the receiver archive, 5 and 6 have ambiguous sublevels. Missing observations must not be inferred. Time must include a UTC offset; missing numerical values are `null`.

4. The snapshot must describe the **same data actually displayed by the map**, including all observations, throughout capture. Remove both attributes immediately when the selection or data changes, loading starts, or rendering fails; set them again only after the new map is rendered. The poster checks that the snapshot stays unchanged during capture. Do not refresh or navigate the event page mid-capture.
5. The event route must work for current reports as soon as the archive has ingested them. The sender and Yure can ingest at different times: the poster matches the report to the event by ID only. Time, magnitude and observations are not compared with the report; posts use Yure's data. Deploy and test with a real event before enabling X posting.

The map must visibly animate during capture. The poster intentionally fails closed if this contract is absent or mismatched. Updates may be coalesced if reports arrive faster than they can be rendered.
