"""Tell Square what a stock movement left behind, once the movement commits.

Square keeps its own count of every variation, and the only thing that ever
moved it was a sale at the till. Production, the Sunday close, a restock
check, a bulk recount — all of those moved `number_on_hand` here and reached
Square only when somebody remembered to run `sync_to_square --inventory-only`.
On the last Saturday of the 2026 faire nobody had for a while: 226 variations
read below zero at Square (Cabernet at -44 against 10 on the shelf) and the
terminal showed most of the stall as sold out. The app was right; Square had
been counting a season of sales down from whatever it was last told.

That is a step that had to be remembered to be correct, so it is no longer a
step. `ledger.move` and `ledger.count` schedule a push for every movement,
and the push sends what the app now holds — a `PHYSICAL_COUNT`, absolute, the
same shape `sync_to_square` sends — never a delta:

- **An absolute count heals.** Whatever Square missed before, the next
  movement of that product puts it right. A delta only works if every one
  before it arrived, and the whole problem was that most of them never did.
- **So it is safe to send twice, or late.** That is what lets the pending set
  below survive a rolled-back transaction without harm: a product pushed
  again just gets its current number again.

**Sales that Square itself rang are not pushed back** (`SQUARE_AUTHORED`).
Square already took them off. Echoing a count back after every webhook would
add nothing, and in a rush it would do harm: two sales of one colourway a few
seconds apart, and the count written after the first webhook lands *after*
the second sale and wipes it from Square until that webhook catches up. An
unidentified sale resolved by hand *is* pushed — Square rang it as a custom
line and never took it off any variation.

**A failed push never refuses the movement.** The bath came out of the pot
whether or not Square answered, and a dye room shouldn't be told otherwise
because Square was slow. The failure is logged (Railway keeps it), the next
movement of the same product resends its whole count, and
`sync_to_square --inventory-only` remains the repair for everything at once.

It runs `on_commit`, never inside the transaction: a count Square heard about
from a transaction that then rolled back would put Square ahead of the shop.
Many movements in one transaction — a production sheet of thirty baths, a
whole close — become one call, because every callback flushes everything
pending and the rest find nothing left to do.

`SQUARE_PUSH_STOCK` turns it off, and is off by default under `DEBUG`: a
local database pushing its counts to the live till is the one way this could
make Square worse.
"""
import logging
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from django.conf import settings
from django.db import transaction

from .models import FinishedProduct, InventoryLog

logger = logging.getLogger(__name__)

# Movements Square made itself, so already reflected in its own count.
SQUARE_AUTHORED = frozenset({
    InventoryLog.SOURCE_SQUARE_WEBHOOK,
    InventoryLog.SOURCE_SQUARE_IMPORT,
})

# Square's batch limit for inventory changes.
BATCH = 100

_pending = threading.local()


def physical_counts(products, occurred_at=None):
    """The `PHYSICAL_COUNT` changes that set Square to what `products` hold."""
    occurred_at = occurred_at or datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return [
        {
            "type": "PHYSICAL_COUNT",
            "physical_count": {
                "catalog_object_id": fp.square_variation_id,
                "location_id": settings.SQUARE_LOCATION_ID,
                "state": "IN_STOCK",
                "quantity": str(fp.number_on_hand),
                "occurred_at": occurred_at,
            },
        }
        for fp in products
    ]


@contextmanager
def made_by(source):
    """Movements inside this block were made by `source`.

    The ledger wraps its write in this so a passthrough's count — which moves
    on the raw row and reaches the finished row through
    `mirror_passthrough_stock` — is recognised as a Square sale there too,
    without the signal having to be told where the movement came from.
    """
    previous = getattr(_pending, "source", None)
    _pending.source = source
    try:
        yield
    finally:
        _pending.source = previous


def schedule(product_ids, *, source=None):
    """Push these products' counts to Square once the current transaction commits."""
    source = source or getattr(_pending, "source", None)
    if source in SQUARE_AUTHORED or not _enabled():
        return
    ids = getattr(_pending, "ids", None)
    if ids is None:
        ids = _pending.ids = set()
    ids.update(product_ids)
    transaction.on_commit(flush)


def flush():
    """Send every pending count in as few calls as Square allows."""
    ids = getattr(_pending, "ids", None)
    if not ids:
        return
    _pending.ids = set()
    products = list(FinishedProduct.objects.filter(
        pk__in=ids, is_active=True, square_variation_id__gt="",
    ))
    changes = physical_counts(products)
    if not changes:
        return
    try:
        from square.client import Client

        client = Client(
            access_token=settings.SQUARE_ACCESS_TOKEN,
            environment=settings.SQUARE_ENVIRONMENT,
            timeout=10,
        )
        for i in range(0, len(changes), BATCH):
            result = client.inventory.batch_change_inventory(body={
                "idempotency_key": str(uuid.uuid4()),
                "changes": changes[i:i + BATCH],
            })
            if result.is_error():
                logger.error(
                    "Square stock push refused for %s: %s",
                    _skus(products), result.errors,
                )
                return
    except Exception:
        logger.exception("Square stock push failed for %s", _skus(products))


def _enabled():
    return bool(
        settings.SQUARE_PUSH_STOCK
        and settings.SQUARE_ACCESS_TOKEN
        and settings.SQUARE_LOCATION_ID
    )


def _skus(products):
    return ", ".join(p.sku or str(p.pk) for p in products)
