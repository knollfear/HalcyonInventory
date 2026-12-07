# Reading the shop's data

This is the first thing to read if you are a Claude connected to this
database through the `scarves-data` connector. You can read everything
described here and change none of it. If the person you are working with wants
something changed, file it with `request_change` — a person reviews it and
makes the change by hand.

## What the shop is

A hand-dye business that sells at a renaissance faire: nine weekends from late
August to late October, plus the odd other show. **Everything is dyed here, so
colour is the axis.** A product is one *blank* (the undyed thing: a silk scarf
style or a base yarn) dyed in one *recipe* (the colorway).

- Silk styles: Infinity, Sash Belt, Half Circle Veil, Rectangle Veil, Triangle
  Fringe, Shawl. Fancy veils are plain ones with line work added.
- Four main yarns: Heavenly, Homespun, Artisan, Noble, about forty colorways
  each. A dye bath is 4 skeins on Homespun and 5 on the others.

## The tables that matter

Call `describe_table` on any of these for the columns; the descriptions there
come from the app's own notes.

| Table | What it is |
|---|---|
| `scarves_rawproduct` | A blank. `number_on_hand` is undyed stock not yet claimed by a planned bath. `number_per_dye_bath` is the bath size. |
| `scarves_recipe` | A colorway. `is_active = false` means retired. |
| `scarves_finishedproduct` | One blank in one colorway. `number_on_hand` is total dyed stock (display and backstock together). `par` is the production trigger. |
| `scarves_saleline` | **The sales record.** One line of one Square order: `sold_at`, `quantity`, `net_cents`, `gross_cents`, `finished_product_id`, `raw_product_id`. |
| `scarves_sale` | The order a line belongs to. |
| `scarves_faire`, `scarves_faireday` | The faire calendar. `faireday.weekend` is 1–9; `traded = false` is a day that was cancelled. |
| `scarves_inventorylog` | Every stock movement: production, sale, adjustment (a count). |
| `scarves_productionrun`, `scarves_productionrunrow` | Dye sheets. One row is one bath. |
| `scarves_closerun`, `scarves_closerunrow` | The Sunday close counts. |
| `scarves_supplier`, `scarves_supplierinvoice`, `scarves_supplierinvoiceline` | Who the blanks come from and what they cost. |
| `scarves_show`, `scarves_showcost` | Shows planned and how they went. |
| `scarves_employee`, `scarves_timeentry` | The crew and their hours. Name the columns on `scarves_employee`: `SELECT *` is refused because the PIN column is not readable. |
| `scarves_changerequest` | Requests filed through this connector and their answers. |

A typical question, sales by colorway for one yarn over a season:

```sql
SELECT r.name AS colorway, SUM(l.quantity) AS skeins, SUM(l.net_cents) / 100.0 AS dollars
FROM scarves_saleline l
JOIN scarves_finishedproduct p ON p.id = l.finished_product_id
JOIN scarves_recipe r ON r.id = p.recipe_id
JOIN scarves_rawproduct b ON b.id = p.raw_product_id
WHERE b.name LIKE 'Homespun%'
  AND l.sold_at::date IN (SELECT d.date FROM scarves_faireday d JOIN scarves_faire f ON f.id = d.faire_id WHERE f.year = 2026)
GROUP BY r.name ORDER BY skeins DESC;
```

## Traps

These are the ways a correct query gives a wrong answer here.

- **Use `scarves_saleline` for sales, not `scarves_inventorylog`.** The log
  undercounts sales; the sale lines are Square's own record.
- **The end of the 2026 season was a clearance.** On 18, 24 and 25 October
  seven yarn colorways were discontinued and marked down (Brilliant, Burnt
  Orange, Midnight, Russet, Soft Tan, Turquoise, Violet), and a few more were
  marked down on the last weekend. Those skeins sold fast because of the
  price. Compare `net_cents / quantity` with the usual price before reading
  late-season units as demand.
- **Sales are what sold, not what people wanted.** A colour that ran out
  could not sell more. Check stock before calling something a slow seller.
- **Silk was mostly rung up without a colour until 12 September 2026.**
  Before that, `finished_product_id` is often empty on silk lines while
  `raw_product_id` (the style) is filled in. Style totals are complete for the
  whole season; colour totals for silk are only reliable after that date. Yarn
  was rung by colour all season.
- **Weekends are not all the same size.** Weekend 2 has three days (Labor
  Day). In 2026, Sunday of weekend 7 (11 October) was rained out. Compare per
  trading day, or say which weekends are being compared.
- **`number_on_hand` is a belief until somebody counts.** It moves with every
  sale and bath, and is corrected by counts. Raw stock in particular was
  seeded, not derived, so a zero there often means "never counted".
- **Par is somebody's estimate, not a fact.** It is the number production is
  triggered from, and it was set by hand. Par 0 means "not making this".
- **Fancy veils and the mini yarns (Halo, Hearth, Meadow) are loosely
  tracked.** Zero "made" there is expected.
- **Money is in cents** (`net_cents`, `gross_cents`). Blank costs on
  `scarves_rawproduct.price` are dollars.
- **Dates on old inventory log rows may be padded.** `date_precision` says
  whether a `created_at` is exact, to the day, or only to the month.

## Going deeper

`read_guide` has a topic for each area: `sales-ledger`, `production`, `stock`,
`reports`, `close`, `recipes`, `shows`, `square`, and `project` for the
overall guide. They are written for whoever maintains the app, so they talk
about code as well as data, but the reasoning about what the numbers mean is
in them.
