# 90-Second Demo — Oracle / PostgreSQL → MongoDB (embedding)

**Goal:** show, in one take, that DBMigrateAIPro turns a relational schema into a *real*
MongoDB document model — typed values + FK-driven embedding — with proof nothing was lost.
**Format:** screen capture, 1080p, no voice required (on-screen captions), cut to ~90s.
**Reuse:** full cut for YouTube/LinkedIn; a 30s vertical slice (Beat 3→5) for Shorts/Reels.

**Pre-roll setup (off camera):** a small source schema — `customers`, `orders` (FK→customers),
`order_items` (FK→orders), `enrollments` (junction: FK→students, FK→courses) — seeded with a
few rows. A live MongoDB on 27017. Terminal + a Mongo shell/Compass window ready.

---

| # | Time | On screen | Caption |
|---|------|-----------|---------|
| 1 | 0:00–0:08 | Title card: "Oracle / Postgres → MongoDB. As real documents." | *Everyone migrates TO Postgres. Watch the harder direction.* |
| 2 | 0:08–0:22 | The relational source: 4 tables, FKs highlighted (customers ← orders ← order_items; enrollments = junction). | *A normal relational schema. 1:N and M:N relationships.* |
| 3 | 0:22–0:40 | Run the flat migration. Log streams: collections created, typed docs loaded, indexes built, "Count validation: MATCH". | *Each table → a collection. Each row → a TYPED document.* |
| 4 | 0:40–0:52 | Mongo shell: `db.orders.findOne()` — show `total` as `Decimal128`, a real datetime, `_id` int. | *Money stays Decimal128. Not a float. Not a string.* |
| 5 | 0:52–1:10 | Flip the "Embed related tables (1:N)" toggle / run `mongo-embed`. Log: "Embedded order_items → orders", "enrollments kept standalone (junction)". | *Foreign keys → embedded arrays. Automatically.* |
| 6 | 1:10–1:24 | Mongo shell: `db.customers.findOne()` → nested `orders: [ { order_items: [...] } ]`. Then show `db.order_items` is gone, `db.enrollments` still standalone. | *One document, shaped for how MongoDB reads. Junctions stay standalone.* |
| 7 | 1:24–1:32 | Count line: "5,000 in → 5,000 embedded · 0 lost". End card: medaxai.com + "Free. Local. Zero external APIs." | *You don't just move the data — you can prove nothing went missing.* |

---

## Shot notes
- **Beat 4 and 6 are the money shots.** Hold on the `Decimal128` value and the nested-array
  document for a full 2–3 seconds each — that's what people screenshot.
- Keep the terminal font large (18–20pt); viewers watch on phones.
- Show the **count-match line** twice (Beat 3 and Beat 7) — proof is the differentiator.
- No Oracle cost/licensing framing anywhere. The story is technical: types + shape + proof.

## Distribution
- YouTube (full 90s) — title: "Migrate Oracle/Postgres into MongoDB as real documents (FK embedding)"
- LinkedIn native video (full) — pair with Launch Post #1
- Shorts/Reels (vertical, Beat 3→6, ~30s) — hook caption: "Tables → collections isn't a document model. This is."
- Embed on the `/features/oracle-to-mongodb` page once cut
