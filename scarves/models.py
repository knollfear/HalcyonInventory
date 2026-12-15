import re
import secrets
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from colorfield.fields import ColorField
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models
from django.core.validators import (
    MinValueValidator,
    MaxValueValidator,
    RegexValidator,
)
from django.utils import timezone

from . import seasons

from .colorbands import BAND_CHOICES


class ActiveQuerySet(models.QuerySet):
    """`.active()` on every model that retires instead of deleting.

    *Retire, don't delete* (`CLAUDE.md`) means `is_active=True` is the test
    for "still part of the shop" on products, recipes, blanks and crew alike,
    and it was written out by hand at over a hundred sites. That is how the
    rule gets broken: `candidates()` once remembered the product's flag and
    forgot the recipe's, and a retired colorway kept being asked for. A
    filter with a name is the same query, spelt once.

    Reverse managers inherit it, so `recipe.finished_products.active()` reads
    the same as `FinishedProduct.objects.active()`.
    """

    def active(self):
        return self.filter(is_active=True)


class FinishedProductQuerySet(ActiveQuerySet):
    """The two readings of "a live product" that every planner and sheet needs."""

    def dyed(self):
        """Active, and on a colorway somebody still dyes.

        The join through `recipe` drops undyed passthroughs by construction
        (`recipe` is null on those — see *Undyed stock* in
        `docs/claude/stock.md`), and `recipe__is_active` drops a retired
        colorway, which a retired *product* never did on its own. Fancy veils
        are in: they carry a colorway.
        """
        return self.active().filter(recipe__is_active=True)

    def dyeable(self):
        """What a dye bath can make: `dyed()`, on a blank that goes in the pot.

        Fancy veils are dyed scarves with extra line work added, so they pass
        `dyed()` and are excluded here — a shortage of one is not answered by
        dyeing. This is the planner's set (`production.candidates`,
        `top_ups`) and the one the reference sheets print from.
        """
        return self.dyed().filter(raw_product__made_in_a_dye_bath=True)


class RawProductQuerySet(ActiveQuerySet):
    """The reorder pages' reading of a blank: one that arrives from somewhere.

    `bought_in()` is the `is_bought_in` property spelt as a query, because
    `private/raw-inventory/` asks it of a whole category at once and a
    property cannot filter a table. One definition of the concept, in two
    shapes — the property for a row, this for a page.

    **Keyed on the fancy pairing rather than on `made_in_a_dye_bath`**, which
    is the obvious-looking test and is wrong here. That flag answers "can a
    bath produce this", and the answer is no for things nobody calls fancy:
    Cotton Pima DK is unchecked, has a supplier, a listing, a cost and forty
    on the shelf. Hiding it from the page a delivery gets booked on would be
    a real shelf gone missing with nothing saying so, where the failure the
    other way is a row too many on a list.
    """

    def bought_in(self):
        return self.filter(plain_counterparts__isnull=True)


class DyeBrand(models.Model):
    """
    Optional normalization of dye brands (Jacquard, Dharma, etc.)
    """
    name = models.CharField(max_length=100, unique=True)

    website = models.URLField(blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


#: Brand given to a dye typed in from a recipe page. The dye is real and the
#: recipe needs it now; which brand's jar it was is a question for later, and
#: making it a required answer up front is how the dye ends up not recorded at
#: all. `Dye.needs_review` is what makes "later" findable.
UNCATEGORIZED_BRAND = "Uncategorized"

#: A leading catalog number, with or without punctuation after it: the `416 `
#: of `416 Peacock Blue`, the `#25 - ` of `#25 - Sapphire`.
_NUMBER_PREFIX = re.compile(r"^\s*#?\d+\s*[-–—.:)]?\s*")


#: A trailing parenthetical: the `(Primary)` of `402 Fire Engine Red
#: (Primary)`. Dharma marks its mixing primaries this way.
_TRAILING_PAREN = re.compile(r"\s*\([^()]*\)\s*$")


def dye_match_key(name):
    """What makes two dye names the same dye, for "is this already on file?".

    Neither the catalog number nor the `(Primary)` tag is part of what the
    dye *is* — both are catalog furniture, and both are exactly what somebody
    typing from memory leaves off. Matching on the full string means "Fire
    Engine Red" doesn't find `402 Fire Engine Red (Primary)`, and the second
    Fire Engine Red gets created beside the first. From then on the two
    split a history that reads as complete on either row.

    This is a comparison key only. Nothing is ever displayed or stored from
    here: the name on the jar keeps its number, because that is how the jar
    is found on the shelf.
    """
    key = dye_sort_name(name)
    while True:
        shorter = _TRAILING_PAREN.sub("", key)
        if shorter == key or not shorter:
            break
        key = shorter
    key = " ".join(key.split()).casefold()
    # Trailing marks go the same way, for the same reason: Dharma stars a
    # few names (`409 Dark Navy*`) and nobody types the star.
    return re.sub(r"[^0-9a-z]+$", "", key) or key


def dye_sort_name(name):
    """A dye name with any leading catalog number taken off.

    Dharma and Jacquard both ship their dyes numbered — `416 Peacock Blue`,
    `402 Fire Engine Red` — and the number is worth keeping, because it is
    what is printed on the jar. But it is also the first thing a sort or a
    search sees, so an alphabetical list of dyes comes out in catalog order
    and a person hunting for peacock reads all 84 entries. Filed under P
    instead, with the number still showing.

    A name that is *only* a number keeps it, since the alternative is a dye
    with no name at all.
    """
    return _NUMBER_PREFIX.sub("", name).strip() or name


class Dye(models.Model):
    """
    Represents a dye color you keep in inventory.
    """
    name = models.CharField(max_length=100)
    #: Blank means "nobody has recorded this dye's colour yet", and every
    #: consumer already treats an unparseable hex as no answer: `colorutils`
    #: leaves it out of the palette, `colorbands` claims no band for it, and
    #: the production sheet draws an empty chip. That is the whole reason a
    #: dye can be added mid-entry with no colour — the alternative is the old
    #: default, a confident red that reaches the rainbow sheet, the games and
    #: the dye-collection page as a fact nobody typed.
    hex_color = ColorField(blank=True, default="")
    brand = models.ForeignKey(
        DyeBrand,
        on_delete=models.PROTECT,
        related_name="dyes",
    )
    in_stock = models.BooleanField(default=True)
    # Optional extra fields
    sku = models.CharField(
        max_length=50,
        blank=True,
        help_text="Manufacturer or internal SKU",
    )
    notes = models.TextField(blank=True)

    class Meta:
        unique_together = ("name", "brand")
        ordering = ["brand__name", "name"]

    def __str__(self):
        return f"{self.name} ({self.brand.name})"

    @property
    def sort_name(self):
        """This dye's name with any leading catalog number taken off."""
        return dye_sort_name(self.name)

    @property
    def needs_review(self):
        """Added mid-entry and never cleaned up: no colour, or no real brand.

        Not a validity check — a dye like this works everywhere, it just
        contributes nothing to any colour question until somebody fills it
        in. The admin's dye list, filtered to "needs review", is where
        that gets finished.
        """
        return not self.hex_color or self.brand.name == UNCATEGORIZED_BRAND


class RawProductCategory(models.Model):
    """
    Silk, yarn, etc. Expandable without code changes.
    """
    name = models.CharField(max_length=50, unique=True)
    square_category_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="Square CATEGORY catalog object ID.",
    )
    dye_book_bath_units = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=(
            "How many units one dye-book bath covers on this table. Yarn is "
            "5 — the book writes every amount for a five-skein bath, so a "
            "four-skein bath takes 80% of what is written. "
            "**Null means the book has no figures for this fibre**, and no "
            "amount is printed for it. Silk is null on purpose: the ounces "
            "on a recipe are the book's yarn numbers, and what a silk scarf "
            "drinks is a different question nobody has answered. Setting a "
            "basis on a second category claims those same numbers apply "
            "there, which is the one way to get this wrong quietly — the "
            "sheet would print a confident amount off the wrong fibre."
        ),
    )

    class Meta:
        verbose_name_plural = "Raw product categories"
        ordering = ["name"]

    def __str__(self):
        return self.name


class CatalogGroup(models.Model):
    """Several raw products sold under one Square item.

    Everywhere else the catalog's two axes are blank × colorway: the Square
    ITEM is the blank (`Silk Infinity`) and each VARIATION is a recipe. That
    holds because one blank really does come in many colorways.

    Undyed stock inverts it. A yarn we sell exactly as it arrives has no
    colorway at all, and the thing a customer picks between is the *yarn* —
    so the item is "Undyed Yarn" and the variations are the blanks. Same two
    axes, swapped.

    Rather than teach `RawProduct` to be sometimes-an-item, the grouping is
    named here and pointed at. A raw product with no group is its own item,
    which is every scarf blank and stays the default.
    """

    name = models.CharField(
        max_length=150,
        unique=True,
        help_text="The Square item name, e.g. 'Undyed Yarn'.",
    )
    square_item_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="Square CatalogItem ID for the group's item.",
    )
    category = models.ForeignKey(
        RawProductCategory,
        on_delete=models.PROTECT,
        related_name="catalog_groups",
        help_text="Square category for the group's item.",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Supplier(models.Model):
    """Who a blank is bought from, as one row rather than twenty-five copies.

    **The evidence this was needed is the repetition.** 25 active blanks
    carried an `order_url` between them and those URLs resolved to three
    domains: Wool2dye4 eighteen times, Dharma six, Knomad once. Everything
    true of Wool2dye4 — the contact, how long it takes, the fact that they
    ship in packs — was therefore written nowhere, because there was nowhere
    to write it that wasn't eighteen places.

    **It does not replace `RawProduct.order_url`, which answers a different
    question.** Those URLs are *product* pages —
    `wool2dye4.com/suri-silk-cloud-mini.html` — so the blank says "where do
    I buy this exact thing" and the supplier says "who am I buying it from".
    Collapsing the two would trade a working one-click reorder for a
    homepage.

    **A supplier is often a person, and that is the case this exists for.**
    The notions come from the next stall over: `Wild Yam Pottery` makes the
    yarn bowls, a neighbour makes the yarn cards. They have no store page
    and never will, so the reorder column has nothing to link to — and the
    fix is a card of our own to link at, not a text field pretending to be
    a URL. `reorder_link` is where that preference lives.
    """

    name = models.CharField(max_length=150, unique=True)
    website = models.URLField(
        blank=True,
        help_text="The supplier's own site, when they have one.",
    )
    contact = models.CharField(
        max_length=300,
        blank=True,
        help_text=(
            "How to reach them — a name, a phone number, a stall. Free text "
            "on purpose: 'Sarah, 555-0143' and 'the pottery stall by the "
            "joust field' are both the real answer for somebody here, and a "
            "structured contact form would refuse the second one."
        ),
    )
    lead_time_days = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=(
            "Roughly how long between ordering and having it, in days.\n\n"
            "**Null means nobody has said**, and that is different from "
            "zero. Nothing computes an order-by date from a null, because a "
            "date derived from a guess is exactly the kind of number that "
            "reads as a fact — see the par argument in CLAUDE.md."
        ),
    )
    notes = models.TextField(
        blank=True,
        help_text="Anything else about dealing with them.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Uncheck when you stop buying from them. Retire, don't delete.",
    )

    objects = ActiveQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        from django.urls import reverse

        return reverse("supplier_detail", args=[self.pk])

    @property
    def blank_count(self):
        return self.raw_products.active().count()


class RawProduct(models.Model):
    """
    Represents an undyed base product: skein of yarn, silk scarf, etc.
    """
    name = models.CharField(max_length=150)
    category = models.ForeignKey(
        RawProductCategory,
        on_delete=models.PROTECT,
        related_name="raw_products",
    )
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="Your cost for this raw product.",
    )
    suggested_price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True,
        blank=True,
        help_text="Suggested retail price for finished items made from this raw product.",
    )
    number_per_dye_bath = models.PositiveIntegerField(
        default=4,
        help_text="How many of this raw item you normally dye in one bath.",
    )
    made_in_a_dye_bath = models.BooleanField(
        default=True,
        help_text=(
            "Uncheck for anything a dye bath cannot produce, and it drops off "
            "every production list.\n\n"
            "The case this exists for is the fancy veils. A fancy veil is an "
            "already-dyed scarf with extra line work added — so it *has* a "
            "colorway and passes every dyed-only query in the app, but you "
            "can never answer a shortage of one by dyeing. Sending somebody "
            "to the dye room for it is asking for a thing that isn't made "
            "there.\n\n"
            "Undyed passthroughs are excluded by their null recipe instead "
            "and don't need this — see FinishedProduct.recipe. Two markers "
            "because they are two different claims: a passthrough was never "
            "dyed at all, a fancy veil was dyed and then worked on."
        ),
    )
    fancying_cost = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        null=True,
        blank=True,
        help_text=(
            "What it costs to turn one plain blank into this fancy one — the "
            "line work, and nothing else. Set this on the *fancy* blank; "
            "leave it empty on everything you buy.\n\n"
            "It exists so a fancy blank's cost has exactly one home. `price` "
            "is what a supplier charges, and a fancy veil has no supplier: it "
            "is a plain veil somebody worked on. Storing its whole cost in "
            "`price` meant the same silk was priced in two rows, so a "
            "supplier increase landed on the plain one and the fancy one "
            "quietly kept last year's number — which is how the three fancy "
            "blanks drifted $8.96, $13.78 and $17.30 away from plain-plus-"
            "fancying, each by a different amount and none of them wrong "
            "anywhere you could see it.\n\n"
            "Read `blank_cost`, never `price`, for what a blank costs."
        ),
    )
    fancy_counterpart = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="plain_counterparts",
        limit_choices_to={"made_in_a_dye_bath": False},
        help_text=(
            "The fancy version of this blank, if it has one. A half circle "
            "veil becomes a fancy half circle veil and nothing else — the "
            "pairing is one to one, because a veil cannot become a fancy "
            "shawl.\n\n"
            "Set on the *plain* blank, pointing at the fancy one. What it "
            "buys is routing at production time: a bath of five can be "
            "reported as four plain and one fancy, so a fancy veil is "
            "recorded as it is made rather than reconstructed later from a "
            "conversion.\n\n"
            "Blank means this has no fancy version, which is every yarn and "
            "most silk. That is what keeps fancy a silk-only concern without "
            "anything having to check for silk — a category test would break "
            "the day a fancy shawl exists, the same way it would have for "
            "'made in a dye bath'."
        ),
    )
    order_url = models.TextField(
        blank=True,
        help_text=(
            "The product page for this exact blank, when there is one. Not "
            "the supplier — that is `supplier`, and it is a separate "
            "question: this is 'where do I buy this thing', that is 'who "
            "from'.\n\n"
            "**One per line, because one blank is often bought from several "
            "listings.** The yarn cutters are four Amazon pages that all "
            "ring as one product — the crew cannot tell them apart at the "
            "till and nobody needs them to — so splitting the product to "
            "hold four links would invent four counts nobody records. The "
            "first line is the headline link (`reorder_link`); the rest are "
            "`extra_order_urls`. Kept as lines in one column rather than a "
            "table of links: the listing itself carries the price and the "
            "picture, and the invoice records what was actually paid."
        ),
    )
    supplier = models.ForeignKey(
        "Supplier",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="raw_products",
        help_text=(
            "Who this is bought from. PROTECT rather than SET_NULL: a "
            "supplier with blanks pointing at it is one you have bought "
            "from, and retiring is how it goes away — the rule the whole "
            "catalogue follows."
        ),
    )
    number_on_hand = models.PositiveIntegerField(
        default=0,
        help_text="How many undyed units you currently have.",
    )
    sku = models.CharField(
        max_length=50,
        blank=True,
        help_text="Your internal SKU or supplier's item number.",
    )
    invoice_description = models.CharField(
        max_length=300,
        blank=True,
        editable=False,
        help_text=(
            "What the supplier calls this on their paperwork, in their "
            "words.\n\n"
            "`Machine Hemmed 8mm Habotai Scarves 21\" x 76\" Circle` is an "
            "Infinity, and there is no way to derive that — not from the "
            "name, not from the fibre, not by any amount of reading. It is "
            "simply a fact somebody knows. But it only has to be said once, "
            "and then it is worth more than a reading: an exact match is a "
            "certainty where a model is a suggestion.\n\n"
            "**Nothing types this in.** It is written by confirming an "
            "invoice line against this blank — the choice somebody was "
            "making anyway — which is why it is `editable=False`. Confirming "
            "a different wording replaces it, and confirming this wording "
            "against a *different* blank takes it off this one, so a "
            "mis-match heals the next time somebody gets it right rather "
            "than leaving two blanks claiming the same line."
        ),
    )
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(
        default=True,
        help_text="Uncheck if you no longer use this raw product.",
    )
    par_level = models.PositiveIntegerField(
        default=100,
        help_text="Target undyed quantity to keep on hand. 0 = no par set.",
    )
    finished_par_default = models.PositiveIntegerField(
        default=8,
        help_text=(
            "Par given to a new finished product made from this blank. Only "
            "applies at creation — changing it never rewrites the par of a "
            "product that already exists, because that would silently "
            "re-schedule production. Use the raw-product admin action "
            "'Bulk update finished product par' to change existing ones."
        ),
    )
    display_slots_default = models.PositiveIntegerField(
        default=2,
        help_text=(
            "How many units of a new colorway of this blank go on display — "
            "a peg that holds two skeins, a spot on the scarf pole. Only "
            "applies at creation, like finished_par_default; use the "
            "'Bulk update display slots' action to change existing ones. "
            "This is display *capacity*, and it is not a production target: "
            "see FinishedProduct.display_slots."
        ),
    )
    square_item_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="Square CatalogItem ID for this product.",
    )
    catalog_group = models.ForeignKey(
        CatalogGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="raw_products",
        help_text=(
            "Sell this under a shared Square item instead of one of its own. "
            "Blank for everything dyed, which is the normal case — see "
            "CatalogGroup for when it isn't."
        ),
    )

    counted_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text=(
            "When somebody last physically counted this shelf.\n\n"
            "Only an absolute count sets it. A delivery received does not: "
            "the raw-inventory page already draws that line — a count is a "
            "measurement and a delivery note is a claim about a change — and "
            "this is the same distinction with a date on it.\n\n"
            "It exists because raw stock is the one pile nothing recounts on "
            "its own. The finished side heals: a restock walk and the Sunday "
            "close both put an absolute count against what the app believed. "
            "Undyed yarn has no equivalent, and it only ever goes down when "
            "somebody records a dye bath — so a week of dyeing that has not "
            "been entered yet leaves this number too high, with nothing "
            "anywhere saying so. Ordering against a stale count under-buys "
            "exactly when the dye room has been busiest."
        ),
    )

    objects = RawProductQuerySet.as_manager()

    class Meta:
        ordering = ["category__name", "name"]

    def __str__(self):
        return f"{self.name} ({self.category.name})"

    @property
    def reorder_link(self):
        """Where the reorder column should point, as `(kind, href, label)`.

        **A link either way, and the product page wins.** A blank with its
        own page gets one click to the thing being ordered; a blank whose
        supplier is a person at the next stall gets the supplier's card,
        which is where the phone number is. Falling back to the supplier's
        homepage instead would be a click that lands nowhere useful.

        `None` when nothing is known, never an empty string — "nobody said"
        and "somebody said nothing" are different answers, and only one of
        them is a gap to go and fill.

        The preference lives here rather than in each template that prints
        it, so the two pages showing this column cannot drift apart.
        """
        urls = self.order_urls
        if urls:
            return ("product", urls[0], "Supplier page")
        if self.supplier_id:
            return ("supplier", self.supplier.get_absolute_url(), self.supplier.name)
        return None

    @staticmethod
    def split_order_urls(text) -> list:
        """One URL per line, blank lines and surrounding space dropped.

        The one reading of the column, so the form, the supply-mode save and
        the two properties below cannot disagree about what a line is.
        """
        return [line.strip() for line in (text or "").splitlines() if line.strip()]

    @property
    def order_urls(self) -> list:
        """Every place this blank is bought from, first line first."""
        return self.split_order_urls(self.order_url)

    @property
    def extra_order_urls(self) -> list:
        """The listings after the headline one, for the pages that print
        the reorder column: a product bought from four Amazon pages shows
        one link and three small numbered ones beside it."""
        return self.order_urls[1:]

    @property
    def bath_size(self) -> int:
        """How many of this blank go in one dye bath. Never 0.

        A blank with no bath size recorded is treated as one per bath, so a
        recorded bath still moves stock and a planned one still claims a
        skein. Every caller used to spell `number_per_dye_bath or 1` itself,
        and a caller that forgot the `or 1` divided by zero on the one blank
        nobody had got round to.
        """
        return self.number_per_dye_bath or 1

    @property
    def raw_shortage(self) -> int:
        """How many more to order to reach par — **what is coming counts.**

        Par is an *order signal*, not a stock reading. Something already on a
        supplier's van is not under par in any way that should make a page
        flash: a second order will not make the first arrive faster, and a
        page that keeps asking for one it already has gets ordered twice or
        stops being read. This is the same subtraction `production.in_flight`
        makes for baths already on a sheet — the claim is counted wherever it
        came from.

        **It is emphatically not added to `number_on_hand`.** That number is
        what a production run claims its blanks from, and yarn in transit is
        not something the dye room can touch. On order and on the shelf are
        different facts and only one of them can start a bath.

        The risk this takes on is an order that never arrives, quietly
        suppressing the signal for good. Nothing automatic un-suppresses it —
        that would be the app deciding — so every page that prints a shortage
        prints what is on order beside it, with the date and whether it is
        past the supplier's lead time. See `oldest_open_order`.
        """
        if self.par_level is None or self.par_level == 0:
            return 0
        return max(self.par_level - self.number_on_hand - self.on_order, 0)

    @property
    def on_order(self) -> int:
        """Units on a confirmed invoice whose goods have not turned up.

        Memoised per instance, and `prime_on_order` fills a whole page's
        worth in one query — a shortage column asks this once per row.
        """
        if getattr(self, "_on_order", None) is None:
            self._on_order = self.invoice_lines.filter(
                invoice__booked_at__isnull=False,
                invoice__received_on__isnull=True,
                # Given up on is not coming. This is what hands the reorder
                # signal back.
                invoice__written_off_on__isnull=True,
            ).aggregate(total=models.Sum("quantity"))["total"] or 0
        return self._on_order

    @property
    def oldest_open_order(self):
        """The longest-outstanding invoice carrying this blank, or None.

        What a page needs to say *why* a shortage is being held down, and the
        only way a forgotten order becomes visible: a date somebody can look
        at and judge.
        """
        return (
            SupplierInvoice.objects.filter(
                lines__raw_product=self,
                booked_at__isnull=False,
                received_on__isnull=True,
                written_off_on__isnull=True,
            )
            .select_related("supplier")
            .order_by("ordered_on", "booked_at")
            .first()
        )

    @property
    def order_is_late(self):
        """Past the supplier's lead time, when both are known.

        **Null lead time means nobody has said, and nothing is claimed.** A
        date derived from a guess is the `par` mistake with a delivery on the
        end of it — so this answers `False` rather than guessing, and the page
        prints the order's age either way.
        """
        invoice = self.oldest_open_order
        if invoice is None or invoice.ordered_on is None:
            return False
        days = invoice.supplier.lead_time_days if invoice.supplier_id else None
        if not days:
            return False
        return (timezone.localdate() - invoice.ordered_on).days > days

    def refresh_from_db(self, *args, **kwargs):
        """Reloading the row drops the memoised `on_order` with it.

        Without this the cache outlives the fact it caches: write an order
        off, reload the blank, and it still reports the units as coming —
        which would leave the reorder signal suppressed by an order that no
        longer exists, the exact failure the write-off was built to prevent.
        """
        self._on_order = None
        return super().refresh_from_db(*args, **kwargs)

    @staticmethod
    def prime_on_order(blanks):
        """Fill `on_order` for a page of blanks in one query.

        The property is correct on its own and every template can call it;
        this exists so a forty-row table does not ask forty times. Measured
        rather than assumed: it replaces one query per row with one for the
        page.
        """
        blanks = list(blanks)
        totals = dict(
            SupplierInvoiceLine.objects.filter(
                raw_product__in=blanks,
                invoice__booked_at__isnull=False,
                invoice__received_on__isnull=True,
                invoice__written_off_on__isnull=True,
            )
            .values_list("raw_product")
            .annotate(total=models.Sum("quantity"))
        )
        for blank in blanks:
            blank._on_order = totals.get(blank.pk, 0)
        return blanks

    @property
    def is_bought_in(self) -> bool:
        """Whether this blank arrives from a supplier at all.

        A fancy blank does not: it is a plain blank somebody added line work
        to, so nothing orders one and no reorder page should price one. The
        test is whether some other blank points here as its
        `fancy_counterpart`, rather than `made_in_a_dye_bath`, because that
        flag answers a different question — "can a bath produce this" — and a
        thing can fail it for reasons that have nothing to do with where it
        came from — and unlike the pairing, the flag is a typed answer that can
        simply be wrong: Cotton Pima DK carried it unchecked for a day while
        being a $6.80 yarn from Wool2dye4 with forty on the shelf.
        `RawProductQuerySet.bought_in` is this test over a whole page.
        """
        return not self.plain_counterparts.exists()

    @property
    def blank_cost(self):
        """What one of these costs, from wherever the cost actually lives.

        For anything bought, that is `price`. For a fancy blank it is the
        plain blank's cost plus `fancying_cost` — derived on every read, so
        the silk is priced in exactly one row and a supplier increase reaches
        the fancy version the moment it is typed.

        **Read this, not `price`.** `price` on a fancy blank is the supplier
        cost of a thing with no supplier, and is 0.
        """
        plain = self.plain_counterparts.first()
        if plain is None:
            return self.price or Decimal("0")
        return (plain.blank_cost or Decimal("0")) + (self.fancying_cost or Decimal("0"))


#: The finest weight the dye scale reads, and so the finest any amount is
#: asked for or printed. Dye is measured by feel here, not to the gram — a
#: figure with no mark on the scale for it is one nobody can hit.
SCALE_STEP = Decimal("0.1")


class Recipe(models.Model):
    """
    A dye recipe made from 1–5 dyes.
    Uses a through model (RecipeDye) so we can store order/ratio.
    """
    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True)
    dyes = models.ManyToManyField(
        Dye,
        through="RecipeDye",
        related_name="recipes",
    )
    is_active = models.BooleanField(default=True)

    color_bands = ArrayField(
        models.CharField(max_length=12, choices=BAND_CHOICES),
        default=list,
        blank=True,
        help_text=(
            "Which sections of the rainbow reference sheet this colorway is "
            "printed in. A red-and-orange scarf claims both and prints twice."
        ),
    )
    bands_confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When a person last confirmed the bands above. Null means nothing "
            "has been confirmed yet, so the sheet must not print this recipe: "
            "an unchecked guess that files a scarf under the wrong color is "
            "worse than leaving it off, because the failure is silent — you "
            "look in orange, it isn't there, and nothing says why."
        ),
    )

    objects = ActiveQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def dye_count(self):
        return self.dyes.count()

    @property
    def bands_confirmed(self) -> bool:
        return self.bands_confirmed_at is not None


class RecipeDye(models.Model):
    """
    Join table between Recipe and Dye.
    Allows 1–5 dyes per recipe with ordering and optional ratio/percentage.
    """
    recipe = models.ForeignKey(
        Recipe,
        on_delete=models.CASCADE,
        related_name="recipe_dyes",
    )
    dye = models.ForeignKey(
        Dye,
        on_delete=models.PROTECT,
        related_name="recipe_dyes",
    )
    order = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        help_text="Order in which this dye appears in the recipe.",
    )
    ratio = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        blank=True,
        null=True,
        help_text=(
            "Optional proportion (e.g. % of total). Not the dye-book amount "
            "— that is `book_ounces`, which is an absolute weight."
        ),
    )
    book_ounces = models.DecimalField(
        max_digits=5,
        decimal_places=1,
        blank=True,
        null=True,
        help_text=(
            "Ounces of this dye, exactly as the dye book writes it: the "
            "amount for one full bath of the category that carries a "
            "`dye_book_bath_units` basis (yarn, five skeins). Stored as "
            "written rather than per skein because that is what somebody is "
            "copying off the page, and a number typed in the form it is read "
            "in can be checked against the book by eye. One decimal place, "
            "because that is what the scale reads — a box offering "
            "hundredths invites a figure nobody can weigh out."
        ),
    )

    class Meta:
        unique_together = ("recipe", "dye")
        ordering = ["recipe", "order"]

    def __str__(self):
        return f"{self.recipe.name} - {self.dye.name} (#{self.order})"

    def ounces_for(self, units, basis):
        """Ounces of this dye for a bath of `units`, to the nearest tenth.

        None if unanswerable.

        **Dye is per skein; the book is per bath.** The book records one
        number for a five-skein bath because that is the bath that usually
        gets run, but nothing about the dye is per-bath — four skeins take
        four fifths of it. So the stored figure divides by the basis and
        multiplies back up, and a short bath is not sent out with a full
        bath's dye in it.

        None when there is no amount on file, and None when `basis` is None,
        which is what a fibre the dye book has no figures for looks like.
        Returning None rather than the book figure is the point: an ounces
        number printed beside a silk bath would be read at the sink as a
        measurement somebody took, and nobody took it.
        """
        if self.book_ounces is None or not basis:
            return None
        # **Rounded to what the scale reads, which is a tenth.** Four fifths
        # of 0.3 oz is 0.24, and printing that is false precision: there is no
        # mark on the scale for it, nobody can hit it, and a sheet that asks
        # for it is asking to be ignored. Dyeing is at the by-feel end of
        # precision, not the exact-flour-weights end — the honest figure here
        # is the one somebody can actually measure out.
        #
        # Never rounded away to nothing, though. A fifth of a tenth is 0.02,
        # and `0 oz` on a sheet reads as "no dye" rather than "not much" —
        # which is a bath somebody runs wrong. The floor is the smallest
        # weight the scale has a mark for.
        exact = Decimal(self.book_ounces) / Decimal(basis) * Decimal(units)
        rounded = exact.quantize(SCALE_STEP, rounding=ROUND_HALF_UP)
        if rounded == 0 and exact > 0:
            return SCALE_STEP
        return rounded


class FinishedProduct(models.Model):
    """
    A finished, dyed item: specific raw product + specific recipe.
    """
    name = models.CharField(
        max_length=200,
        help_text="Customer-facing name, e.g. 'Stormy Sea Silk Scarf'.",
    )
    raw_product = models.ForeignKey(
        RawProduct,
        on_delete=models.PROTECT,
        related_name="finished_products",
    )
    recipe = models.ForeignKey(
        Recipe,
        on_delete=models.PROTECT,
        related_name="finished_products",
        null=True,
        blank=True,
        help_text=(
            "The colorway. **Null means this was never dyed** — an undyed "
            "passthrough, bought and sold as it arrives. Null rather than a "
            "sentinel 'Undyed' recipe on purpose: every dyed-only query in "
            "the app joins through this FK, so a null row drops out of "
            "production planning, the rainbow sheets, the colour pages and "
            "the games by construction. A sentinel would need each of those "
            "to remember to exclude it, and a forgotten exclusion is silent "
            "— an undyed skein filed under a colour it doesn't have."
        ),
    )
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="Selling price of the finished item.",
    )
    number_on_hand = models.PositiveIntegerField(
        default=0,
        help_text="How many finished items of this kind you have.",
    )
    par = models.PositiveIntegerField(
        default=8,
        help_text="How many finished items of this kind you expect to have.",
    )
    TIER_HIGH = "high"
    TIER_MEDIUM = "medium"
    TIER_LOW = "low"
    TIER_CHOICES = [
        (TIER_HIGH, "High"),
        (TIER_MEDIUM, "Medium"),
        (TIER_LOW, "Low"),
    ]
    tier = models.CharField(
        max_length=8,
        choices=TIER_CHOICES,
        blank=True,
        help_text=(
            "How well this sells, said by a person — set at private/tiers/. "
            "Setting it writes par as the display plus that tier's baths, and "
            "the planner's *By tier* order dyes every High's first bath, then "
            "every Medium's, every Low's, then the second round. Discontinued "
            "is not a tier: it is par 0, the switch every page already "
            "honours. See `scarves/tiers.py`."
        ),
    )
    display_slots = models.PositiveIntegerField(
        default=2,
        help_text=(
            "How many of this go on display when the display is full — pegs "
            "times what a peg holds, or spots on the pole. **Capacity, not a "
            "target.** Nothing schedules production to fill it: a bigger "
            "display is somewhere to put stock, never a reason to make more, "
            "and par does not move when the shop gets a new rack.\n\n"
            "What it is for is telling the Sunday close where the backstock "
            "ends. `number_on_hand` counts display and backstock together, so "
            "`number_on_hand <= display_slots` is the app saying the bag is "
            "empty — which is exactly when the crew should be holding this "
            "product's kanban tag. Zero means this never goes on display, so "
            "no tag will ever come up for it and the close leaves it alone."
        ),
    )
    oven_dyed = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "Tick for a thing made in the oven rather than the microwave, and "
            "it moves from one kind of session to the other.\n\n"
            "**It lives here, on the blank-and-colorway pair, because that is "
            "what decides it.** It was on `Recipe` first, on the reasoning "
            "that a technique is a property of the colour and so needs "
            "answering once rather than a few hundred times. That is half "
            "true and the missing half is silent: silk is never oven-dyed — it "
            "always goes in the microwave — so a colorway dyed on both silk "
            "and yarn is oven work on one and not the other, and a flag on "
            "the colour cannot say so. It said 'oven' for both, which took "
            "the silk off the microwave sheet as well as putting it on an oven "
            "sheet for an appliance it never enters. The row looked like every "
            "other row either way.\n\n"
            "The same shape as `RawProduct.made_in_a_dye_bath` and for the "
            "same reason: a category test ('silk means microwave') is right "
            "today and wrong the day something arrives that breaks it, and it "
            "breaks silently. A typed answer per pair is always right and can "
            "be looked at.\n\n"
            "**Typed, never derived.** There is a rule — a colour name goes in "
            "the oven, an idea doesn't — and it is a rule about the world "
            "rather than about the string: `Forest Fire` is two colour words "
            "and is not oven work, `Burnt Orange` is two words and is. Every "
            "version of guessing is confidently wrong on the cases that "
            "decide it, and wrong here is silent — the row lands on the other "
            "session's sheet and reads like any other.\n\n"
            "**It partitions both ways, which is the load-bearing half.** An "
            "oven colorway on a microwave sheet sends somebody to make a thing "
            "that is not made there, and a microwave one missing from that "
            "sheet is a shortage nobody can see. `production.candidates(oven=)` "
            "returns two disjoint populations and defaults to the microwave, "
            "which keeps every existing caller meaning what it meant."
        ),
    )
    sku = models.CharField(
        max_length=50,
        blank=True,
        help_text="SKU/code for the finished product.",
    )
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    square_variation_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="Square CatalogItemVariation ID for this finished product.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = FinishedProductQuerySet.as_manager()

    class Meta:
        unique_together = ("raw_product", "recipe", "name")
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        """Fill in a SKU on the way in, if there isn't one.

        Generation used to live only in the `generate_skus` command, so
        anything created through the admin, the bulk matrix or a shell had no
        barcode until somebody remembered to run it. A product with no SKU
        can't be printed on a label or scanned in Square, and nothing said so
        — it simply wasn't there.

        Only ever fills a blank. A SKU that exists has been printed on
        reference sheets and stickers and handed to Square, none of which this
        app can rewrite, so `save()` must never change one.

        Fixtures are unaffected: `loaddata` goes through `save_base(raw=True)`
        and never calls this, so a deliberately blank SKU in a fixture stays
        blank. `FixtureSkuTests` pins that.

        Also settles a passthrough's count, which is not its own to hold —
        see `is_passthrough` and the `mirror_passthrough_stock` signal. The
        signal covers the raw row moving afterwards; this covers the row
        being created, when there was no passthrough for the signal to find.
        """
        # No recipe is a passthrough, not a half-built object — `base_for`
        # gives those the `UNDYED` half. Requiring a recipe here is what left
        # every undyed yarn with a blank SKU and nothing to scan.
        if not self.sku and self.raw_product_id:
            from .skus import unique_sku

            self.sku = unique_sku(self)
            # A caller passing update_fields didn't know a SKU was coming, so
            # add it — otherwise the value is set in memory and silently lost.
            self._also_update(kwargs, "sku")

        if self.is_passthrough and self.raw_product_id:
            stock = self.raw_product.number_on_hand
            if self.number_on_hand != stock:
                self.number_on_hand = stock
                self._also_update(kwargs, "number_on_hand")

        super().save(*args, **kwargs)

    @staticmethod
    def _also_update(kwargs, field):
        """Add `field` to an explicit `update_fields`, if one was given."""
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and field not in update_fields:
            kwargs["update_fields"] = list(update_fields) + [field]

    def fancy_product(self):
        """The one fancy product this could be finished as, or `None`.

        **One to one**, off `RawProduct.fancy_counterpart`: a half circle veil
        becomes a fancy half circle veil and nothing else. That is what lets
        production route a bath's output without asking anybody which blank —
        there is only one answer, so there is no question.

        `fancy.target_for` is the other shape, taking a blank because the
        conversion page lets somebody choose one. Both exist on purpose: the
        conversion page is retrospective and the person doing it is holding
        the scarf, while this runs at the moment a bath is accepted and has
        to be unambiguous with nobody to ask.
        """
        if self.recipe_id is None:
            return None
        blank = self.raw_product.fancy_counterpart
        if blank is None:
            return None
        return (
            FinishedProduct.objects.active()
            .filter(raw_product=blank, recipe_id=self.recipe_id)
            .select_related("raw_product", "recipe")
            .first()
        )

    @property
    def is_passthrough(self) -> bool:
        """Bought and sold as it arrives — no dye step, no colorway.

        The raw product and this row describe the *same physical skein*, which
        is the whole difference. For anything dyed they are two piles and the
        dye bath is the event that moves one to the other; here there is one
        pile with two names for it.
        """
        return self.recipe_id is None

    @property
    def variation_name(self) -> str:
        """What Square should call this variation.

        A colorway when there is one. For a passthrough the item is the group
        ("Undyed Yarn") and the thing being chosen between is the blank, so
        the blank's name is what belongs on the variation.
        """
        return self.recipe.name if self.recipe_id else self.raw_product.name

    def set_on_hand(self, value):
        """Write a counted quantity to whichever row actually holds it.

        **Prefer `ledger.count`**, which does this under a lock and writes
        the `InventoryLog` row in the same call. This is the bare write, for
        a shell or a fixture where no movement is being recorded.

        For anything dyed that is this row. For a passthrough it is the raw
        product — the two describe one pile, and writing here instead would
        be writing to a mirror: `save()` re-derives it, so the number would
        snap back and the stock take would look like it hadn't taken.
        """
        value = max(int(value), 0)
        if self.is_passthrough:
            raw = self.raw_product
            raw.number_on_hand = value
            raw.save(update_fields=["number_on_hand"])   # signal mirrors down
            self.refresh_from_db(fields=["number_on_hand"])
        else:
            self.number_on_hand = value
            self.save(update_fields=["number_on_hand"])

    @property
    def shortage(self) -> int:
        """
        How many more we need to reach par.
        Negative/zero => at or above par.
        """
        if self.par is None:
            return 0
        return max(self.par - self.number_on_hand, 0)

    @property
    def backstock(self) -> int:
        """What the app believes is still in the bag, never stored.

        `number_on_hand` is the *total* — what is hanging on the display and
        what is in the bag behind it, together — and that is deliberate.
        Storing a backstock number instead would let the shop's own furniture
        order dye baths: fill a new rack from the bags and a backstock tracker
        reads empty and calls for production, when nothing sold and the stock
        simply moved across the stall. Deriving it means moving a skein from
        bag to peg changes nothing anywhere.

        So this is a reading, not a record. It is what the Sunday close's
        expected list is built on, and nothing else should treat it as a
        trigger.
        """
        return max(self.number_on_hand - self.display_slots, 0)

    @property
    def display_hole(self) -> int:
        """How many homes on the display this can't fill. Nothing reads it yet.

        `number_on_hand < display_slots` means there is a bare peg or an empty
        spot on the pole, and once the display is mapped that is answerable
        from a desk instead of by walking the stall — which is the whole
        reason the capacity is recorded rather than remembered.

        **It is a merchandising reading, never a production trigger.** A hook
        that holds four exists precisely so that three is allowed to be
        enough; wiring this to a dye bath would put display size back on the
        path to production, which is the coupling the close was rebuilt to
        remove. Par decides what gets made, and par is about demand.
        """
        return max(self.display_slots - self.number_on_hand, 0)

    @property
    def bath_size(self) -> int:
        """How many of this come out of one dye bath. Never 0 — see `RawProduct.bath_size`."""
        return self.raw_product.bath_size

    @property
    def behind_a_bath(self) -> bool:
        """True when a whole dye bath still lands at or under par.

        This is the production page's red highlight, and it is a question about
        the *next bath*, not about the shelf being empty. With par 8 and a bath
        of 4: at 5 on hand a bath overshoots to 9, so the shortage of 3 is going
        to be rounded away whenever this recipe next gets dyed anyway — nothing
        to plan around. At 4 on hand a bath lands exactly on 8, and every step
        below that ends the bath still short. Those are the ones worth walking
        to, because they're where a session's work is fully used.

        Overshoot is normal and expected (a bath is a fixed size), so 'below par'
        on its own marks nearly everything and picks out nothing.
        """
        if self.par is None:
            return False
        return self.shortage >= self.bath_size


class FinishedProductImage(models.Model):
    """
    An image for a finished product. `image` holds an uploaded file (stored on
    the configured default storage — the S3 bucket in production, local disk in
    dev). `image_url` is kept as an optional fallback for externally-hosted
    images. Use the `url` property to get whichever is set.
    """
    finished_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.CASCADE,
        related_name="images",
    )
    image = models.ImageField(
        upload_to="finished_products/",
        blank=True,
        help_text="Uploaded image file (stored in the bucket).",
    )
    image_url = models.URLField(
        blank=True,
        help_text="Optional: URL of an externally-hosted image.",
    )
    alt_text = models.CharField(
        max_length=200,
        blank=True,
        help_text="Alt text / description for accessibility.",
    )
    order = models.PositiveSmallIntegerField(
        default=1,
        help_text="Ordering of images in galleries.",
    )
    square_image_id = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "Square's ID for this photo once `sync_to_square --images` has "
            "pushed it. Blank means Square has never seen it. This is what "
            "stops a second run stacking the same photo on the variation "
            "again — Square appends to `image_ids` and has no idea it is "
            "looking at a picture it already holds."
        ),
    )

    class Meta:
        ordering = ["finished_product", "order"]

    @property
    def url(self):
        """Presigned bucket URL for the uploaded file, else the external URL."""
        if self.image:
            return self.image.url
        return self.image_url

    def __str__(self):
        return f"Image for {self.finished_product.name} (#{self.order})"


class InventoryLog(models.Model):
    """
    Records any change to finished product inventory: production runs, sales, or manual adjustments.
    Positive quantity = items added. Negative quantity = items removed.
    """
    PRODUCTION = "production"
    SALE = "sale"
    ADJUSTMENT = "adjustment"
    LOG_TYPE_CHOICES = [
        (PRODUCTION, "Production"),
        (SALE, "Sale"),
        (ADJUSTMENT, "Adjustment"),
    ]

    finished_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.PROTECT,
        related_name="inventory_logs",
    )
    raw_product = models.ForeignKey(
        RawProduct,
        on_delete=models.PROTECT,
        related_name="inventory_logs",
        null=True,
        blank=True,
    )
    log_type = models.CharField(
        max_length=20,
        choices=LOG_TYPE_CHOICES,
        default=PRODUCTION,
    )
    quantity = models.IntegerField(
        help_text="Items added (positive) or removed (negative).",
    )
    sale_reference = models.CharField(
        max_length=100,
        blank=True,
        help_text="Square order ID for sale entries.",
    )

    #: Which part of the app wrote this row. Provenance was already being
    #: recorded — in `notes`, as a readable English sentence — and that is
    #: worth keeping, because a person reading one row wants the sentence.
    #: But counting them is a different question, and answering it off prose
    #: means a `LIKE` over wording that was never promised to stay still: one
    #: reworded message drops rows out of a total with nothing to show it
    #: happened. The rates are the point of the Sunday close (see CloseRun),
    #: so the axis they are counted on has to be a field.
    SOURCE_PRODUCTION_SHEET = "production_sheet"
    SOURCE_PRODUCTION_NEEDED = "production_needed"
    SOURCE_RECIPE_PAGE = "recipe_page"
    SOURCE_CARD_BACKFILL = "card_backfill"
    SOURCE_BULK_UPDATE = "bulk_update"
    SOURCE_SUNDAY_CLOSE = "sunday_close"
    SOURCE_RESTOCK = "restock"
    SOURCE_FANCY_CONVERSION = "fancy_conversion"
    SOURCE_SQUARE_WEBHOOK = "square_webhook"
    SOURCE_SQUARE_IMPORT = "square_import"
    SOURCE_UNMATCHED_SALE = "unmatched_sale"
    SOURCE_PRODUCTION_UNDO = "production_undo"
    SOURCE_TEST = "test"
    SOURCE_CHOICES = [
        (SOURCE_PRODUCTION_SHEET, "Production sheet"),
        (SOURCE_PRODUCTION_NEEDED, "Production-needed page"),
        (SOURCE_RECIPE_PAGE, "Recipe page"),
        (SOURCE_CARD_BACKFILL, "Kanban card backfill"),
        (SOURCE_BULK_UPDATE, "Bulk inventory update"),
        (SOURCE_SUNDAY_CLOSE, "Sunday close"),
        (SOURCE_RESTOCK, "Restocking the display"),
        (SOURCE_FANCY_CONVERSION, "Converted to fancy"),
        (SOURCE_SQUARE_WEBHOOK, "Square webhook"),
        (SOURCE_SQUARE_IMPORT, "Square sales import"),
        (SOURCE_UNMATCHED_SALE, "Unidentified sale, resolved"),
        (SOURCE_PRODUCTION_UNDO, "Production, taken back"),
        (SOURCE_TEST, "Simulated (fake_sale)"),
    ]
    source = models.CharField(
        max_length=30,
        choices=SOURCE_CHOICES,
        blank=True,
        db_index=True,
        help_text=(
            "Which flow wrote this row. Blank means it predates the field — "
            "not that nobody knows, since the notes usually say. Left blank "
            "rather than back-filled by pattern-matching those notes, because "
            "a guessed provenance counts identically to a recorded one and "
            "there is nothing on the row to say which it was."
        ),
    )
    EXACT = "exact"
    DAY = "day"
    MONTH = "month"
    DATE_PRECISION_CHOICES = [
        (EXACT, "Exact time"),
        (DAY, "Day only"),
        (MONTH, "Month only"),
    ]

    #: The row this one takes back, set on the *compensating* entry.
    #:
    #: Nothing here is ever edited or deleted — a production row that turned
    #: out not to have happened gets a negative row written beside it, so the
    #: ledger says a thing was recorded and then retracted, which is what
    #: actually occurred. Same bargain `closing.undo` already makes, and the
    #: reason `private/produced-since/` can show a retraction rather than a
    #: gap where a row used to be.
    #:
    #: It is also the single answer to "has this been taken back": a button
    #: gets double-tapped and a page gets reopened, so the guard has to be a
    #: row in the table and not a flag somebody remembers to set. PROTECT,
    #: because deleting the original would leave a reversal of nothing.
    reverses = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reversals",
        help_text=(
            "Set on a compensating entry: the earlier row this one takes "
            "back. Blank on everything that happened on its own account."
        ),
    )

    created_at = models.DateTimeField(auto_now_add=True)
    date_precision = models.CharField(
        max_length=10,
        choices=DATE_PRECISION_CHOICES,
        default=EXACT,
        help_text=(
            "How much of created_at is real. Back-filled entries from the "
            "old kanban cards often record only a month — this stops the app "
            "displaying a day nobody ever wrote down."
        ),
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.log_type} {self.quantity:+d} × {self.finished_product.name} on {self.when}"

    @property
    def when(self) -> str:
        """The date, said no more precisely than it is actually known.

        A card reading "9/2024" gets stored on the 1st so it sorts, but that
        day is an artefact of storage, not something anyone recorded — so it
        is never shown.
        """
        local = timezone.localtime(self.created_at)
        if self.date_precision == self.MONTH:
            return local.strftime("%b %Y")
        if self.date_precision == self.DAY:
            return local.strftime("%d %b %Y")
        return local.strftime("%d %b %Y, %H:%M")

    @property
    def day(self) -> str:
        """The date without the clock, at the precision actually known.

        What `private/produced-since/` groups on. A `month` row says only its
        month, so an old kanban entry heads its own group rather than being
        filed under a day nobody ever wrote down.
        """
        local = timezone.localtime(self.created_at)
        if self.date_precision == self.MONTH:
            return local.strftime("%b %Y")
        return local.strftime("%a %d %b %Y")

    @property
    def is_retracted(self) -> bool:
        """Whether a compensating entry has already taken this row back.

        Read off the table rather than off a flag, so a double-tapped Undo
        and a reopened page are the same no-op — the same reason
        `ProductionRunRow.is_accepted` keys on its log.

        Asked of one row at a time, on the way into a retraction. The pages
        that list these rows filter retracted ones out in the query instead,
        which is both cheaper and the only way to be sure a template can't
        render one by accident.
        """
        return bool(self.reversals.all())


class ProductImageUpload(models.Model):
    """
    Tracks a photo uploaded (direct-to-bucket via presigned POST) and its
    journey to being filed against a FinishedProduct. Matched automatically by
    decoding the barcode in the image; if that fails the uploader assigns it
    manually on the upload screen. This row is state/audit only — there is no
    operator review queue.
    """
    STATUS_PENDING = "pending"
    STATUS_MATCHED = "matched"
    STATUS_ASSIGNED = "assigned"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_MATCHED, "Matched (barcode)"),
        (STATUS_ASSIGNED, "Assigned (manual)"),
        (STATUS_FAILED, "Failed"),
    ]

    key = models.CharField(
        max_length=255,
        unique=True,
        help_text="Object key in the bucket.",
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
    )
    detected_sku = models.CharField(
        max_length=50,
        blank=True,
        help_text="SKU decoded from the barcode, if any.",
    )
    finished_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="image_uploads",
    )
    product_image = models.ForeignKey(
        FinishedProductImage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def preview_url(self):
        """URL of the uploaded file, so it can be shown while the uploader
        assigns it manually: presigned GET from the bucket, or the local
        storage URL in dev."""
        from django.conf import settings
        if not self.key:
            return ""
        if not settings.USE_S3:
            from django.core.files.storage import default_storage
            return default_storage.url(self.key)
        from .s3utils import presigned_get
        return presigned_get(self.key)

    def __str__(self):
        return f"{self.key} ({self.status})"


class Employee(models.Model):
    """Someone paid by the hour who reports their own.

    The roster used to be booth crew and only booth crew, because booth
    hours were the only thing reportable. It now covers anyone paid by the
    hour — dyeing is on the form too, at the same rate — so the boundary is
    "we pay this person hourly", not which job they do. See TimeEntry.

    Deliberately not a `django.contrib.auth` User. A seasonal crew would mean
    an account, a password and a reset request per person, all to protect a
    number they tell you anyway — so identity on the hours form is a name off
    a list plus a four-digit PIN.

    Be clear about what the PIN is for: it stops somebody tapping the wrong
    name, and it stops idle mischief from whoever finds the URL. It is not a
    secret and does not pretend to be one. The real control is that a person
    reads the week before it goes to payroll.
    """
    name = models.CharField(max_length=100, unique=True)
    pin = models.CharField(
        max_length=4,
        validators=[RegexValidator(r"^\d{4}$", "The PIN must be exactly four digits.")],
        help_text=(
            "Four digits, handed to the employee. Stored as typed so it can be "
            "read back to whoever forgets theirs — it guards a timesheet entry "
            "a person reviews, not an account."
        ),
    )
    is_active = models.BooleanField(
        default=True,
        help_text=(
            "Unticked takes them off the hours form without touching the hours "
            "they already reported."
        ),
    )
    user = models.OneToOneField(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="employee",
        help_text=(
            "The login this person uses, for the few who have one. Almost "
            "nobody does — the crew are deliberately account-less. It exists "
            "so a signed-in staff member isn't asked to pick their own name "
            "off a list and type a PIN on a page they have already "
            "authenticated for. Blank is the normal case and changes nothing."
        ),
    )
    pass_pdf = models.FileField(
        upload_to="crew_passes/",
        blank=True,
        help_text=(
            "This person's faire pass, as the PDF that gets handed out. It is "
            "served by `secret/handbook/` once they have read the page, which "
            "is the only reason the handbook has a name and a PIN on it at "
            "all — not to guard the pass, but to know whose to hand over. "
            "Blank tells them to contact Michael rather than showing a dead "
            "button."
        ),
    )
    notes = models.TextField(blank=True)

    objects = ActiveQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class TimeEntry(models.Model):
    """One person's hours for one day, as they reported them.

    Hours are a self-reported decimal rather than a clock-in and a clock-out.
    That is a deliberate trade: the arithmetic nobody wants to do at the end
    of a fair day disappears, and in exchange there is no start time to check
    a claim against. What replaces it is review — the weekly sheet flags the
    rows worth questioning, and a person signs the week off.

    **Every row says what kind of work it was.** This started out booth-only,
    with a note here saying a second kind must not be added without deciding
    what it meant for payroll first. That was the right precondition and it
    has been met: dyeing is paid by the hour at the same rate as the booth,
    so the week's grand total is still one number payroll can use — the kind
    only says what the hours were *for*.

    Because the rate is shared, `kind` is a reporting dimension and not a
    pricing one. Nothing in this app multiplies it by anything. If the two
    rates ever diverge, that is the moment this becomes a payroll field and
    the timesheet has to stop presenting one unqualified grand total.

    One row per employee per day **per kind**, enforced in the database. The
    constraint is what makes a second submission a correction rather than a
    second shift, and it used to be per day alone — which quietly meant a
    person who dyed in the morning and worked the booth in the afternoon had
    to pick one or add them together. Now each kind gets its own row and each
    is separately correctable, while a double-tapped Submit still lands on
    the same row it did before.
    """
    #: The two kinds of work that get reported by the hour. `booth` is the
    #: default because it is what every row written before this field existed
    #: was, and what the form was for.
    BOOTH = "booth"
    DYEING = "dyeing"
    KIND_CHOICES = [
        (BOOTH, "Booth"),
        (DYEING, "Dyeing"),
    ]

    employee = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="time_entries",
    )
    work_date = models.DateField(
        help_text="The day worked — not the day it was reported.",
    )
    kind = models.CharField(
        max_length=16,
        choices=KIND_CHOICES,
        default=BOOTH,
        help_text="What the hours were for. Both are paid the same hourly rate.",
    )
    hours = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        validators=[
            MinValueValidator(Decimal("0.25")),
            MaxValueValidator(Decimal("16")),
        ],
    )
    notes = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-work_date", "employee__name"]
        verbose_name_plural = "time entries"
        constraints = [
            models.UniqueConstraint(
                fields=["employee", "work_date", "kind"],
                name="one_time_entry_per_employee_per_day_per_kind",
            ),
        ]

    def __str__(self):
        return (
            f"{self.employee.name} — {self.hours}h {self.get_kind_display().lower()} "
            f"on {self.work_date:%d %b %Y}"
        )

    @property
    def was_revised(self) -> bool:
        """True once the day has been reported a second time.

        `auto_now` and `auto_now_add` fire microseconds apart on a fresh row,
        so a plain inequality would call everything revised — hence the
        one-second slack.
        """
        return (self.updated_at - self.created_at).total_seconds() > 1

    @property
    def reported_late_by(self) -> int:
        """Days between working the shift and reporting it; 0 for same day.

        A figure typed a fortnight later is a memory, not a record. The
        timesheet says so rather than presenting it like the rest.
        """
        return (timezone.localtime(self.created_at).date() - self.work_date).days



class LabelStock(models.Model):
    """One kind of die-cut label sheet, described by the numbers a PDF needs
    to put ink where the die-cuts are.

    A laser label sheet is plain paper with cuts in it; the printer knows
    nothing about the cuts. So a "template" is not a file — it's the eight
    measurements below, all of which every vendor publishes on the product
    page. That's why this is a table you type into rather than a template
    you upload: recovering die geometry from a vendor's .docx means
    reverse-engineering Word's cell rounding, and being 2mm out is only
    discoverable by wasting a sheet.

    Geometry is in **inches**, because that's the unit the vendor spec sheets
    use and it should be transcribable straight across. The two offsets are in
    **millimetres**, because they exist to correct a printer's feed
    registration and that's what you measure with a ruler. Both units are in
    the field names so they can't be misread.
    """

    name = models.CharField(max_length=150, unique=True)
    purchase_url = models.URLField(
        blank=True,
        help_text="Where to buy more of this stock. Shown on the label page.",
    )

    page_width_in = models.DecimalField(max_digits=6, decimal_places=4, default=Decimal("8.5"))
    page_height_in = models.DecimalField(max_digits=6, decimal_places=4, default=Decimal("11"))

    label_width_in = models.DecimalField(max_digits=6, decimal_places=4)
    label_height_in = models.DecimalField(max_digits=6, decimal_places=4)

    columns = models.PositiveSmallIntegerField()
    rows = models.PositiveSmallIntegerField()

    margin_left_in = models.DecimalField(
        max_digits=6, decimal_places=4,
        help_text="Sheet edge to the left edge of the first column.",
    )
    margin_top_in = models.DecimalField(
        max_digits=6, decimal_places=4,
        help_text="Sheet edge to the top edge of the first row.",
    )
    pitch_x_in = models.DecimalField(
        max_digits=6, decimal_places=4,
        help_text="Left edge of one column to the left edge of the next "
                  "(label width + the gap, not the gap on its own).",
    )
    pitch_y_in = models.DecimalField(
        max_digits=6, decimal_places=4,
        help_text="Top edge of one row to the top edge of the next.",
    )

    x_offset_mm = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("0"),
        help_text="Nudge every label right (+) or left (−) to correct this "
                  "printer's registration. Print the calibration sheet first.",
    )
    y_offset_mm = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("0"),
        help_text="Nudge every label up (+) or down (−).",
    )

    is_active = models.BooleanField(default=True)

    objects = ActiveQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def labels_per_sheet(self) -> int:
        return self.columns * self.rows

    @property
    def is_continuous(self) -> bool:
        """True for a thermal roll: one label per 'sheet'.

        A roll is the degenerate case of this table — a 1 × 1 grid whose page
        size *is* the label, with no margins, no pitch and no registration to
        get wrong. Only two of the eight numbers matter, which is why adding a
        label printer needs no new model.

        Two behaviours have to know the difference. There is no part-used
        sheet to resume, so `start_at` is always 1; and a marker sticker would
        print after every single run for no one to read, doubling the label
        count on short runs instead of saving anything.
        """
        return self.labels_per_sheet == 1

    def overflow_in(self):
        """How far the last column/row runs past the sheet, in inches.

        Positive on either axis means the numbers are wrong — a transposed
        digit in a pitch is the likeliest typo when adding a stock, and it
        prints a whole ruined sheet before anyone notices. `LabelStockTests`
        asserts this is clear for every seeded stock, and `clean()` refuses
        to save one that isn't.
        """
        right = (
            self.margin_left_in
            + (self.columns - 1) * self.pitch_x_in
            + self.label_width_in
        )
        bottom = (
            self.margin_top_in
            + (self.rows - 1) * self.pitch_y_in
            + self.label_height_in
        )
        return right - self.page_width_in, bottom - self.page_height_in

    def clean(self):
        super().clean()
        tolerance = Decimal("0.01")
        over_x, over_y = self.overflow_in()
        if over_x > tolerance:
            raise ValidationError(
                f"{self.columns} columns at {self.pitch_x_in}in pitch run "
                f"{over_x:.4f}in off the right edge of a "
                f"{self.page_width_in}in sheet."
            )
        if over_y > tolerance:
            raise ValidationError(
                f"{self.rows} rows at {self.pitch_y_in}in pitch run "
                f"{over_y:.4f}in off the bottom of a "
                f"{self.page_height_in}in sheet."
            )


class BoothPhoto(models.Model):
    """A photo sent in from the booth, and the reason it was sent.

    Two reasons, one form, because there is one moment when a phone comes out
    at a stall and asking someone to pick the right page first is how you get
    no photos at all:

    * **share** — something worth putting on the website or Instagram.
    * **unidentified** — a scarf nobody could name, sold anyway. The photo,
      the time, and the first six characters of the barcode are what let the
      sale be reconstructed later; see `UnmatchedSale`.

    Identified by `Employee` and a PIN rather than a login, for the same
    reason the hours form is: a seasonal crew would need an account each, and
    the page would then be behind exactly the door the people it was built for
    can't open. Attribution still matters here — a sharing permission nobody
    can attribute is not a permission — so the employee is required, not
    optional.
    """

    REASON_SHARE = "share"
    REASON_UNIDENTIFIED = "unidentified"
    REASON_CHOICES = [
        (REASON_SHARE, "Something to share"),
        (REASON_UNIDENTIFIED, "A colorway nobody could identify"),
    ]

    image = models.ImageField(
        upload_to="booth/",
        help_text="The photo as sent, downscaled on the way in.",
    )
    employee = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="booth_photos",
        help_text="Who sent it. PROTECT because a permission with nobody "
                  "attached to it can't be relied on later.",
    )
    reason = models.CharField(max_length=20, choices=REASON_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    # --- reason: share -----------------------------------------------------
    # Two destinations, two ticks. Permission for the website is not
    # permission for Instagram: one is a shop page, the other is a feed with
    # an audience and a comment box, and people do say yes to one and no to
    # the other.
    share_website = models.BooleanField(default=False)
    share_instagram = models.BooleanField(default=False)
    people_in_photo = models.BooleanField(
        default=False,
        help_text="Someone recognisable is in the shot.",
    )
    people_agreed = models.BooleanField(
        default=False,
        help_text=(
            "They were asked and said yes. Separate from the ticks above "
            "because those record the *sender's* permission, and the sender "
            "cannot give permission on behalf of the person in the picture."
        ),
    )
    caption = models.TextField(blank=True)
    tag = models.CharField(
        max_length=200,
        blank=True,
        help_text="Anyone to tag, as the sender wrote it.",
    )

    # --- reason: unidentified sale ----------------------------------------
    sold_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the scarf sold, as reported. Defaults to the moment "
                  "the photo was sent, which is usually within a minute of it.",
    )
    sku_prefix = models.CharField(
        max_length=6,
        blank=True,
        help_text=(
            "First six characters of the barcode — the blank, not the "
            "colorway (SKUs are BLANK-DYEBATH). Nobody can read a colorway "
            "off a scarf they couldn't name, but the style is on the tag and "
            "it narrows a few hundred products to a few dozen."
        ),
    )
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_reason_display()} from {self.employee.name}"

    @property
    def when(self):
        """The moment this is about: the sale if one was reported, else the
        moment the photo arrived."""
        return self.sold_at or self.created_at

    @property
    def shareable(self) -> bool:
        """Whether this may actually be posted anywhere.

        A tick for a destination is not enough on its own: if there is a
        recognisable person in the shot, they have to have agreed too. The
        gallery leans on this rather than on the two destination flags, so
        the awkward case can't be posted by reading the wrong checkbox.
        """
        if not (self.share_website or self.share_instagram):
            return False
        return self.people_agreed if self.people_in_photo else True

    def candidate_products(self):
        """Products whose SKU starts with the reported prefix.

        Empty prefix means every active product — the reviewer picks by hand,
        which is the honest answer rather than pretending to have narrowed it.
        """
        products = FinishedProduct.objects.active()
        if self.sku_prefix:
            products = products.filter(sku__istartswith=self.sku_prefix)
        return products.select_related("raw_product", "recipe").order_by("name")


class UnmatchedSale(models.Model):
    """A Square line item this app could not tie to a FinishedProduct.

    Before this existed the webhook simply skipped those lines, so a scarf
    nobody could name was rung up, walked out of the tent, and left no trace
    anywhere: Square had the money, this app still had the stock, and nothing
    in either said they disagreed. Silence was the whole failure — the count
    was wrong and looked fine.

    A row lands here whenever the line item has no `catalog_object_id`, or has
    one this app doesn't know, whatever the reason (rung up as a generic
    item, sold as a custom amount, or a variation that was never synced).
    Getting it wrong in the cautious direction is cheap: a row that turns out
    not to be a scarf is dismissed in one click.

    Every row ends in exactly one of two states, and both of them are actions
    a person took:

    * **resolved** — matched to a product, so the stock moves and an
      `InventoryLog` SALE row is written, marked as a manual match.
    * **dismissed** — it was never a scarf (a tip, a bag, a hat), and it says
      so. Without this the queue could only grow, and a queue that can't be
      emptied stops being read.
    """

    order_id = models.CharField(max_length=100, db_index=True)
    line_uid = models.CharField(
        max_length=100,
        help_text="Square's per-line identifier within the order.",
    )
    name = models.CharField(max_length=255, blank=True)
    variation_name = models.CharField(max_length=255, blank=True)
    square_variation_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="Blank when the line had no catalog object at all — a "
                  "custom amount rather than an item.",
    )
    quantity = models.PositiveIntegerField(default=1)
    amount_cents = models.IntegerField(
        default=0,
        help_text="What it sold for, in cents. Kept because price is often "
                  "the strongest hint about which style it was.",
    )
    sold_at = models.DateTimeField(
        help_text="Square's time for the order, not the time we heard about it.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    resolved_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="manual_matches",
    )
    resolved_photo = models.ForeignKey(
        BoothPhoto,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matched_sales",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    dismissed_reason = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-sold_at"]
        constraints = [
            # Square sends order.updated more than once for the same order, so
            # without this the queue fills with copies of one sale and the
            # reviewer resolves the same scarf out of stock repeatedly.
            models.UniqueConstraint(
                fields=["order_id", "line_uid"],
                name="one_unmatched_row_per_order_line",
            ),
        ]

    def __str__(self):
        return f"{self.name or 'unnamed line'} × {self.quantity} on {self.sold_at:%d %b %Y}"

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None and self.dismissed_at is None

    @property
    def amount(self) -> Decimal:
        return Decimal(self.amount_cents) / 100


#: Words for a sheet's code. Chosen to be short, unambiguously spelled, and
#: readable off a photocopy — no homophones, no doubled letters that blur, and
#: nothing anyone has to think about how to spell. Someone types these in a
#: dye room while holding the paper.
RUN_ADJECTIVES = (
    "amber azure brisk bronze calm clever coastal copper coral crimson curious "
    "dapper deep dusty eager early easy emerald fabled fleet gentle gilded "
    "golden grand happy hardy hazel hidden humble idle indigo ivory jade jolly "
    "keen kindly lively lucky lunar marble mellow merry misty modest noble "
    "nimble northern olive opal patient pearl plucky polar prairie proud quiet "
    "rapid ready restless rosy royal ruby rugged rustic sable sandy scarlet "
    "shady sharp silent silver simple sleepy slender snowy solar sombre "
    "southern sparkling spry stately steady stormy sunny swift tawny tidy "
    "timber tranquil trusty umber upland velvet violet wandering warm western "
    "whispering wild windy winter wise woven zesty"
).split()

RUN_ANIMALS = (
    "adder badger bison bittern bobcat caribou chamois cheetah civet condor "
    "corgi cougar coyote crane cricket curlew dingo dormouse dunlin eagle "
    "egret falcon fennec ferret finch fisher gannet gecko gerbil gibbon "
    "godwit gopher goshawk grebe heron hoopoe ibex ibis impala jackal jaguar "
    "kestrel kingfisher kite koala kudu lapwing lemur leopard linnet lynx "
    "magpie manatee marmot marten meerkat merlin mongoose moorhen muntjac "
    "narwhal newt nuthatch ocelot opossum osprey otter panther pelican petrel "
    "pika plover polecat puffin quokka raccoon redshank reindeer roebuck "
    "sable serval shrew siskin skylark sparrow stoat swallow tapir teal tern "
    "thrush toucan vicuna vole wallaby walrus warbler weasel wombat wren"
).split()


def new_run_token():
    """The code identifying one production sheet: `42-brisk-wombat`.

    Two words and two digits because a person types this off paper when the
    QR won't read, and typing it *from the sheet* is what ties a photo to the
    run it claims to be of. A random string does that job too, right up until
    somebody has to transcribe `VnHePvvkqH__toMw` from a photocopy — at which
    point the fallback is one in name only.

    The digits are there for entropy, not decoration. Words alone give about
    fourteen bits, and with a handful of sheets open at once that is inside
    reach of a script; the pair of digits buys back most of what plain words
    give away. Worth being clear what is at stake either way: the URL is
    unlisted rather than secret, and the worst a guess wins is production
    recorded against a sheet, which is visible on the run's own page and
    correctable — see CLAUDE.md on what `secret/` does and doesn't promise.
    """
    return "-".join((
        f"{secrets.randbelow(100):02d}",
        secrets.choice(RUN_ADJECTIVES),
        secrets.choice(RUN_ANIMALS),
    ))


def normalize_token(text):
    """Compare codes the way a person types them.

    `42 Brisk Wombat`, `42-brisk-wombat` and `42BRISKWOMBAT` are the same
    answer. Punctuation and case are how a phone keyboard differs from a
    printed page, not how one sheet differs from another.

    Which is also why the code carries no punctuation beyond its separators:
    stripped here, a symbol would add nothing to the guesswork while costing
    a keystroke on the worst keyboard anyone will use for this. A third digit
    would buy real bits for the same effort, if it is ever wanted.
    """
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


#: How long an open sheet keeps claiming the planner. After this its baths
#: stop being subtracted from `production.candidates()`, so a forgotten
#: colorway is asked for again; the yarn it claimed is a separate question
#: (see `production.claimed_units`). The one copy of the bound — production
#: imports it from here, since the run's own `is_overdue` reads it.
OVERDUE_AFTER = timedelta(days=10)


class ProductionRun(models.Model):
    """One printed production sheet: a list of dye baths to go and do.

    The sheet is the work order and the paper is what goes to the sink —
    gloves, dye and water make a phone a bad thing to be holding. So the
    session is marked in pencil as it happens, and the phone is only picked up
    afterwards to say which of the baths actually got done.

    **The row is a bath, not a scarf.** A dye bath is one blank plus one
    recipe and yields `number_per_dye_bath` units of a single SKU, so a
    session is a handful of yes/no answers rather than a column of counts.
    "We got through 10 of the 20" is ten ticked rows, and nothing has to be
    added up by the person holding the pencil.

    Getting the answer back is one scan of one QR code for the whole sheet,
    not one per row: twenty codes would be twenty interactions to record what
    is genuinely one session's work. The token in that URL is what authorises
    the return — the same bargain as the other `secret/` pages, except scoped
    to a single sheet rather than standing open forever.

    **A run is a record, not scaffolding.** It used to be the latter — the
    paper was a work aid and the `InventoryLog` was the only thing that
    survived it — and that was right while a bath was modelled as one atomic
    event. It stopped being right once the sheet had to carry a session that
    takes one to three days: the plan gets edited, baths get called off, and
    a lot occasionally comes out of the pot ruined. None of those are
    answerable from the ledger, because the ledger only ever says what
    *entered* inventory. So the rows are kept, nothing here deletes, and the
    admin is read-only — the same bargain `CloseRun` makes for the same
    reason.

    This is also the surface a bill will eventually hang off, which is the
    other reason the rows have to mean something on their own. Do not build
    that on `submitted_by`: it is filled in from a remembered-PIN cookie as a
    record of who replied, and it is not a claim about who did the work.
    """

    token = models.CharField(
        max_length=32,
        unique=True,
        default=new_run_token,
        help_text=(
            "The sheet's code. Rides in the crew's return URL, prints as a QR "
            "code, and prints in plain text for someone to type when the QR "
            "won't read.\n\n"
            "**Editable, and changing it orphans the paper** — every printed "
            "copy of this sheet keeps pointing at the old code, which will "
            "then resolve to nothing. That is the point when a code has got "
            "out and you want it dead. When somebody may still be holding the "
            "sheet, prefer Revoke: it shuts the same door and the crew's page "
            "says so, where a rewritten token leaves them hunting for a "
            "character they think they mistyped."
        ),
    )
    revoked_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When somebody killed this sheet's printed code. The paper still "
            "says what it says and this app cannot reach into a dye room to "
            "change that, so revoking is how a code that got out stops "
            "working.\n\n"
            "**Revoked, not rotated.** Issuing a new token would leave the "
            "paper pointing at nothing and take the trail from the sheet to "
            "the run with it — the token is how a printed sheet and a record "
            "are the same thing. Setting this keeps every word of that and "
            "only refuses the door.\n\n"
            "It closes the no-login door and nothing else: the staff page at "
            "private/production-sheet/<pk>/ still accepts and cancels baths, "
            "so a session in progress is interrupted rather than lost. "
            "Reprint to hand the crew a working code."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the crew first reported back. A record of the first reply "
            "and nothing more — it decides no state on this sheet.\n\n"
            "It used to mean 'closed', on the reasoning that one tick proved "
            "somebody was working from the paper. That is true and it is not "
            "the same question: dyeing takes one to three days, so a sheet "
            "answered once is usually a sheet with most of its baths still "
            "wet. What is open, overdue or finished is read off the rows."
        ),
    )
    submitted_by = models.ForeignKey(
        Employee,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="production_runs",
        help_text=(
            "Whoever reported back, if their phone remembered them. A record, "
            "not a check: the token on the paper is what lets the report "
            "through, so asking for a PIN here would only add friction to a "
            "page reached by scanning a sheet you are already holding."
        ),
    )

    # Kept so the sheet can say what it asked for, and so a reprint can be
    # made to match. Not re-derived on submit: by then the shortages have
    # moved, and the question "what was on the paper?" has exactly one honest
    # answer, which is the rows.
    category = models.ForeignKey(
        RawProductCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="production_runs",
    )
    included_overshoot = models.BooleanField(
        default=False,
        help_text=(
            "Whether the sheet included products a whole bath would take past "
            "par. See FinishedProduct.behind_a_bath for the distinction."
        ),
    )
    oven = models.BooleanField(
        default=False,
        help_text=(
            "Whether this sheet is an oven run. Recorded rather than "
            "re-derived, for the reason the category and the bath sizes are: "
            "a reprint has to say what the paper said, and 'were these all "
            "oven colorways at the time?' has exactly one honest answer, "
            "which is what was written down.\n\n"
            "It also decides what the run page will let somebody add. The "
            "oven holds `production.OVEN_TRAYS` trays and nothing else fits "
            "in it, so a stovetop colorway appended to an oven sheet is a "
            "bath that cannot be run where the paper says to run it."
        ),
    )
    #: The Sunday close this list came out of, when that is where it came
    #: from. Blank for a list planned off par on `private/production-sheet/`.
    #:
    #: **Two signals, one claim.** The planner reads par and asks "what is
    #: short"; the close reads a physical walk of the display and hands back a
    #: stack of kanban cards. Those compete only if both can plan the same
    #: colorway, and what stops them is not a rule about which signal wins —
    #: it is that a `ProductionRunRow` is the single claim, keyed on finished
    #: product, whichever page wrote it. See `closeplan.claims`.
    #:
    #: Recorded rather than derived because it is the provenance of a work
    #: order and the close's own page reads it back: "these five are on list
    #: A" is answered by looking here.
    close_run = models.ForeignKey(
        "CloseRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="production_runs",
        help_text=(
            "The Sunday close whose cards this list was built from. Blank "
            "means it was planned from par shortages instead."
        ),
    )

    PAPER = "paper"
    DIRECT = "direct"
    REPORTING_CHOICES = [
        (PAPER, "Printed sheet, reported by QR"),
        (DIRECT, "No paper — reported on screen"),
    ]
    reporting = models.CharField(
        max_length=10,
        choices=REPORTING_CHOICES,
        default=PAPER,
        help_text=(
            "How this list comes back. Paper is the dye-room sheet: three "
            "printed documents, a pencil, and one QR scanned afterwards. "
            "Direct skips the printing — the same list, reported on screen.\n\n"
            "Asked once, when the list is made, because it is the one thing "
            "about a list that cannot be both. A page offering a printout "
            "*and* an on-screen report is a page asking somebody to decide "
            "again every time they open it, and the reporting flow is "
            "identical either way — only the door differs."
        ),
    )
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        kind = "Oven run" if self.oven else "Production run"
        return f"{kind} #{self.pk} ({self.rows.count()} baths)"

    @property
    def is_on_paper(self) -> bool:
        return self.reporting == self.PAPER

    # --- what state this sheet is in ---------------------------------------
    #
    # All four questions are answered off the *rows*, never off
    # `submitted_at`. A sheet used to be "open" until the first tick came
    # back, which made one tick out of twenty look like a finished session —
    # and since dyeing takes one to three days, that is exactly the window
    # the app was wrong in. The rows know how much of the work has actually
    # been accepted; the timestamp only knows that somebody once replied.
    #
    # `production.run_states` is the same four questions asked of a queryset,
    # and `OVERDUE_AFTER` above is the one copy of the age bound.

    @property
    def is_revoked(self) -> bool:
        """Whether the printed code still opens the crew's page.

        Deliberately not folded into `is_open` or any of the four run states.
        Those describe *the work* — what is pending, accepted, overdue — and
        revoking says nothing about the work; it is a fact about the door. A
        revoked sheet with baths still pending is exactly that, and the
        planner must go on subtracting them.
        """
        return self.revoked_at is not None

    @property
    def accepted_count(self) -> int:
        return sum(1 for row in self.rows.all() if row.is_accepted)

    @property
    def cancelled_count(self) -> int:
        return sum(1 for row in self.rows.all() if row.is_cancelled)

    @property
    def pending_count(self) -> int:
        return sum(1 for row in self.rows.all() if row.is_pending)

    @property
    def is_open(self) -> bool:
        """Something on this sheet is still waiting to be settled."""
        return self.pending_count > 0

    @property
    def is_closed(self) -> bool:
        """Nothing pending — every row was either accepted or cancelled.

        There is no run-level "retired" flag to go with this, on purpose.
        Retiring a sheet *is* cancelling what is left on it, so the closed
        state has exactly one meaning and cannot disagree with its own rows.
        """
        return not self.is_open

    @property
    def is_unreported(self) -> bool:
        """Nothing on this sheet has been accepted at all.

        Distinct from `is_open`, which a mostly-finished sheet also satisfies.
        This is the one that means the paper has not come back.
        """
        return self.accepted_count == 0

    @property
    def is_overdue(self) -> bool:
        """Open for longer than a dyeing session plausibly takes.

        The moment a sheet stops claiming the planner it has to become
        visible, or a colorway quietly stops being asked for — see
        `OVERDUE_AFTER`.
        """
        return self.is_open and self.created_at < timezone.now() - OVERDUE_AFTER

    @property
    def counts_against_the_plan(self) -> bool:
        """Open, and recent enough that its baths are still expected.

        The only one of the four that changes behaviour: these are the sheets
        `production.candidates()` subtracts, so a second sheet does not
        re-ask for baths the first one is already out getting dyed.
        """
        return self.is_open and not self.is_overdue


class ProductionRunRow(models.Model):
    """One dye bath on one sheet: one line, one tick box, one barcode.

    `quantity` is frozen when the sheet prints rather than read back off the
    raw product. The paper says "x4" and the paper is what the person worked
    from; if somebody edits the bath size next week, this row still has to
    mean what it said when it was in their hand.
    """

    run = models.ForeignKey(
        ProductionRun,
        on_delete=models.CASCADE,
        related_name="rows",
    )
    finished_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.PROTECT,
        related_name="production_rows",
    )
    order = models.PositiveSmallIntegerField(
        default=1,
        help_text="Position on the printed sheet, so the phone lists them in the same order.",
    )
    quantity = models.PositiveSmallIntegerField(
        help_text="Units this bath yields, as printed on the sheet.",
    )
    yielded = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=(
            "How many units this bath actually produced, once somebody "
            "accepted it into inventory. Null means nobody has yet.\n\n"
            "Zero is a real answer and is not the same as null: it means the "
            "bath ran and the whole lot was binned, so the blanks really were "
            "consumed. A cancelled row is the other thing — the bath never "
            "happened and nothing was used."
        ),
    )
    fancy_yield = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=(
            "How many of `yielded` were finished as fancy rather than plain. "
            "A subset, never an addition: five came out of a bath of five and "
            "one of them is fancy, so `yielded` is 5 and this is 1.\n\n"
            "Recorded here as well as in the ledger because this is the only "
            "place that says a fancy veil was made *as* one. The conversion "
            "page answers the other route — a plain scarf that had line work "
            "added later — and a question about fancy supply has to read "
            "both."
        ),
    )
    accepted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When this bath was accepted into inventory — dyed, dried, "
            "tagged, bagged and ready for the booth. Not when it went into "
            "the pot: dyeing takes one to three days and the stock does not "
            "exist for any of them."
        ),
    )
    cancelled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When this bath was called off. The bath never ran, so no blanks "
            "were consumed and the colorway goes back to being asked for on "
            "the next sheet.\n\n"
            "Deliberately not the same as accepting a yield of zero, which "
            "means the bath ran and the lot was lost."
        ),
    )
    applied_log = models.ForeignKey(
        InventoryLog,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=(
            "The stock movement this row caused. Set once and then never "
            "again — it is what stops a second submission, a double-tapped "
            "button or a re-scanned QR from dyeing the same bath twice on "
            "paper. Same failure the Square webhook had with redelivered "
            "orders, and the same fix."
        ),
    )
    unit_blank_cost = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        editable=False,
        help_text=(
            "What one blank cost when this bath was accepted. Frozen at that "
            "moment, like `quantity` is frozen when the sheet prints, and for "
            "a stronger version of the same reason: this is what a bill for "
            "the session is drawn from, and a bill has to be against the "
            "prices at the time. Derived on read, a supplier increase would "
            "silently rewrite what every past session was worth.\n\n"
            "Null means the row was accepted before the figures were kept, "
            "which is not zero — a statement reports those rows as unpriced "
            "rather than free."
        ),
    )
    output_retail = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        editable=False,
        help_text=(
            "The whole bath's output at the asking price when it was "
            "accepted — plain units at their price and any fancy ones at "
            "theirs, which is why this is a total where the cost beside it is "
            "a unit price.\n\n"
            "A total because the two halves of a split bath sell for "
            "different money, so no single unit price describes what came "
            "out. Blanks are the other way round: a bath eats `quantity` of "
            "one blank at one cost, however its output was finished."
        ),
    )

    class Meta:
        ordering = ["run", "order", "pk"]

    def __str__(self):
        return f"{self.finished_product.sku or self.finished_product.name} x{self.quantity}"

    # A row ends in exactly one of three states, and `is_pending` is the
    # honest fourth: nobody has said anything about it yet. A blank box is a
    # complete statement — "not accepted yet" — which is what lets a sheet be
    # five-of-twenty finished rather than fifteen-baths lossy.

    @property
    def is_accepted(self) -> bool:
        """Accepted into inventory, at whatever `yielded` says — including 0.

        Keyed on the log rather than on `accepted_at`, because the log is
        what stops a bath being counted twice and there must not be a second
        answer to "has this row moved anything".
        """
        return self.applied_log_id is not None

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled_at is not None

    @property
    def fancy_target(self):
        """The fancy product this bath's output could be finished as.

        `None` for anything with no fancy counterpart, which is every yarn
        and most silk — so the crew's form simply has no fancy box on those
        rows rather than offering one that leads nowhere.
        """
        return self.finished_product.fancy_product()

    @property
    def is_pending(self) -> bool:
        return not self.is_accepted and not self.is_cancelled

    @property
    def loss(self) -> int:
        """Units the bath was expected to make and didn't.

        Derived rather than stored, and answered from the row rather than
        from `InventoryLog`: the ledger says what entered inventory, and the
        row says what the session found. Raw movements have never been
        ledgered here, so this is the only place a scrap question can be
        asked — the same split the close makes when `closing.tally()` reads
        `CloseRunRow` instead of the log.
        """
        if self.yielded is None:
            return 0
        return max(self.quantity - self.yielded, 0)


class DisplayFixture(models.Model):
    """One piece of furniture the stock hangs on: a pegboard, a scarf pole.

    A grid, plus how many units one position holds. That is genuinely all the
    shape there is — the yarn board is a rectangle of pegs and every peg takes
    the same number of skeins, so a row/column pair addresses a position and
    `capacity_per_position` says what fits on it.

    **The capacity is a ceiling, not a target.** Swapping two-skein hooks for
    four-skein ones doubles what the board can absorb and must change nothing
    about how much gets dyed — see `FinishedProduct.display_slots` and the
    northstar in CLAUDE.md. It is one number on one row precisely so that the
    change is cheap and obviously has no other consequences.

    Orientation is data. Whether the board reads 6×7 or 7×6 is a thing to
    check against the wall, not a thing to decide in code.
    """

    name = models.CharField(max_length=120, unique=True)
    rows = models.PositiveIntegerField(default=7)
    columns = models.PositiveIntegerField(default=6)
    capacity_per_position = models.PositiveIntegerField(
        default=2,
        help_text=(
            "How many units one peg or spot holds. Two-skein hooks today. "
            "Capacity, never a production target."
        ),
    )
    raw_product = models.ForeignKey(
        "RawProduct",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="display_fixtures",
        help_text=(
            "The blank this board is for. In the shop a board tends to carry "
            "one product in all its colorways, and naming it here is what "
            "lets the board say which of that blank's colorways aren't up "
            "anywhere — the only gap worth fussing about, and one a global "
            "list can't express.\n\n"
            "**A lens, not a rule.** It never restricts what can be hung: a "
            "board that ends up carrying a stray from another blank is a "
            "thing that happens on a stall, and an app that refused it would "
            "be arguing with the shelf. Blank means a mixed board, which "
            "simply has no such report."
        ),
    )
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    objects = ActiveQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def ensure_positions(self):
        """Every cell of the grid has a row in the table. Adds only.

        A fixture without positions is a board that cannot be used: the grid
        renders as dashes, the editor offers no dropdowns, and there is
        nothing to hang a colorway on. That was survivable while boards were
        only ever built by `seed_display_board`, and it stopped being so the
        moment one got made in the admin — which is the obvious thing to do
        and produced a board that silently did nothing.

        So the pegs follow the fixture, wherever it is created from. Called
        by a `post_save` signal rather than from each site, for the same
        reason `mirror_passthrough_stock` is: a route that forgot would
        produce a board that looks fine in a list and is dead when opened.

        Adds only. Positions outside a shrunken grid are left alone rather
        than deleted — one of them may have a colorway on it, and quietly
        dropping that is worse than carrying a row `grid()` never reads.
        """
        existing = set(self.positions.values_list("row", "column"))
        missing = [
            DisplayPosition(fixture=self, row=row, column=column)
            for row in range(1, self.rows + 1)
            for column in range(1, self.columns + 1)
            if (row, column) not in existing
        ]
        if missing:
            DisplayPosition.objects.bulk_create(missing, ignore_conflicts=True)
        return len(missing)

    def grid(self):
        """Rows of positions, in reading order, with the gaps filled in.

        A fixture's positions are rows in the database and a board is a
        rectangle, so the two have to be reconciled somewhere. Doing it here
        means the template never has to reason about a missing peg — an
        unassigned position and one nobody has created yet look the same to
        it, which is right, because on the wall they are the same empty hook.
        """
        by_cell = {(p.row, p.column): p for p in self.positions.all()}
        return [
            [by_cell.get((r, c)) for c in range(1, self.columns + 1)]
            for r in range(1, self.rows + 1)
        ]


class DisplayPosition(models.Model):
    """One peg. What lives there, or what the space is used for instead.

    Three states, and telling the last two apart is the whole reason
    `reserved_label` exists rather than a bare null product:

    - **assigned** — a colorway lives here and the restock walk asks about it
    - **empty** — a real home with nothing assigned to it yet, which is a gap
      in the map and worth seeing
    - **reserved** — not a home at all. The price tag sits in the middle of the
      top row, and a space taken up by signage must never read as a colorway
      nobody has got round to assigning.

    `on_delete=SET_NULL` because a position is configuration, not history.
    Retiring a colorway empties its peg; it does not protect it. That is the
    one place the "retire, don't delete" rule doesn't apply, because there is
    nothing here anybody would want to read back later — the wall moved on.
    """

    fixture = models.ForeignKey(
        DisplayFixture,
        on_delete=models.CASCADE,
        related_name="positions",
    )
    row = models.PositiveIntegerField()
    column = models.PositiveIntegerField()
    finished_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="display_positions",
    )
    reserved_label = models.CharField(
        max_length=60,
        blank=True,
        help_text=(
            "Set when this space isn't a home — 'Price tag', signage. Blank "
            "means a real peg. A reserved position is never restocked, never "
            "counted, and never contributes display capacity."
        ),
    )

    class Meta:
        ordering = ["fixture", "row", "column"]
        constraints = [
            models.UniqueConstraint(
                fields=["fixture", "row", "column"],
                name="one_thing_per_display_position",
            ),
        ]

    def __str__(self):
        where = f"{self.fixture.name} r{self.row}c{self.column}"
        if self.reserved_label:
            return f"{where} ({self.reserved_label})"
        return f"{where}: {self.finished_product or 'empty'}"

    @property
    def is_home(self) -> bool:
        """A real peg a colorway can live on."""
        return not self.reserved_label


def sync_display_slots(product):
    """Write a product's display capacity from the map it appears on.

    **The map is the source and `display_slots` is what everything reads.**
    One writer, called whenever an assignment changes, rather than two numbers
    that agree until somebody edits one of them. The same bargain `save()`
    makes with SKUs: derived once, stored, and read everywhere without the
    reader needing to know where it came from.

    A product on no fixture is left exactly as it is rather than zeroed. Zero
    means "never goes on display", which would quietly drop it off the Sunday
    close — and "nobody has mapped this yet" is not the same claim as "this
    never goes out". The map page lists those instead, loudly, because a
    silently unmapped colorway is one the close stops asking about.
    """
    if product is None:
        return
    slots = sum(
        position.fixture.capacity_per_position
        for position in product.display_positions.select_related("fixture")
        if position.is_home and position.fixture.is_active
    )
    if slots and product.display_slots != slots:
        FinishedProduct.objects.filter(pk=product.pk).update(display_slots=slots)
        product.display_slots = slots


class RestockPass(models.Model):
    """One walk down a fixture, and somebody's name on the result.

    **This is a repeatable promise that a task was complete**, not an audit.
    It happens at open — where the week's production physically enters the
    display — and again at close, and at minimum at the end of every shift.
    The job is that the display is full; the reconciliation the Sunday close
    does is a different question with a different lifespan.

    Which is why this is not day-scoped the way `CloseRun` is. A close is one
    per evening because two would split one night's findings; a restock is as
    many as there were shifts, and each is its own completed promise.

    Unlike a `ProductionRun` this is worth keeping. A run is scaffolding and
    the `InventoryLog` is what survives it — true here too for the *stock* —
    but "was the board full when we opened?" is a real question about how the
    day went, and only the passes can answer it.
    """

    fixture = models.ForeignKey(
        DisplayFixture,
        on_delete=models.CASCADE,
        related_name="restock_passes",
    )
    employee = models.ForeignKey(
        Employee,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="restock_passes",
        help_text="Whose PIN signed the promise.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    is_full = models.BooleanField(
        default=False,
        help_text=(
            "Every peg on the board was answered in this pass. Expected at "
            "open and at close, and worth naming because of what it buys: "
            "afterwards *every* position has a fresh baseline, so everything "
            "the board predicts is trustworthy. After a partial pass some of "
            "it isn't.\n\n"
            "Frozen rather than derived, because the board gets colorways "
            "hung on it and a pass that covered everything at the time must "
            "keep saying so.\n\n"
            "This recognises completeness; nothing anywhere penalises the "
            "lack of it. A pass covering nine pegs is a completed piece of "
            "work, not a failed full check."
        ),
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        kind = "fully restocked" if self.is_full else "restocked"
        return f"{self.fixture.name} {kind} {self.created_at:%d %b %Y %H:%M}"


class RestockCheck(models.Model):
    """One peg, on one pass: what was expected there and what was really there.

    Most of these say "as predicted" and move nothing, which is the point —
    the ordinary answer has to be one tap or the walk stops happening. The
    two exceptions are where stock moves, and they are mirror images:

    - **short** — the peg couldn't be filled and the bag behind it is empty,
      so the app was over. The worked case: app says 3, one on the peg, none
      in the bag, and −2 puts it right.
    - **over** — the peg filled when the app said it couldn't, so the app was
      under. Worth the quick look precisely because the app predicted a gap
      and predicting gaps wrongly is how a colorway stops being offered.

    Row and column are frozen alongside the position, because the map gets
    rebuilt and a history that re-reads it would relocate things that already
    happened. Same reasoning as the production sheet freezing its bath size.
    """

    AS_PREDICTED = "as_predicted"
    SHORT = "short"
    OVER = "over"
    RESULT_CHOICES = [
        (AS_PREDICTED, "As predicted — filled as far as the app said it could"),
        (SHORT, "Couldn't fill it — the app was over"),
        (OVER, "Filled it anyway — the app was under"),
    ]

    restock_pass = models.ForeignKey(
        RestockPass,
        on_delete=models.CASCADE,
        related_name="checks",
    )
    position = models.ForeignKey(
        DisplayPosition,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="checks",
    )
    finished_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.PROTECT,
        related_name="restock_checks",
    )
    row = models.PositiveIntegerField()
    column = models.PositiveIntegerField()
    result = models.CharField(
        max_length=20,
        choices=RESULT_CHOICES,
        default=AS_PREDICTED,
    )
    expected = models.PositiveIntegerField(
        help_text=(
            "What the app said could go on this peg — `min(stock, capacity)`, "
            "frozen. A peg the app knew was empty expects zero, and "
            "confirming that is a completed job rather than a failure."
        ),
    )
    counted = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="The product's true total. Only an exception asks for one.",
    )
    applied_log = models.ForeignKey(
        InventoryLog,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=(
            "The adjustment this check caused, if it caused one. Set once — "
            "the page gets reopened and the button gets double-tapped."
        ),
    )

    class Meta:
        ordering = ["restock_pass", "row", "column"]
        constraints = [
            models.UniqueConstraint(
                fields=["restock_pass", "row", "column"],
                name="one_restock_check_per_peg",
            ),
        ]

    def __str__(self):
        return f"r{self.row}c{self.column} {self.finished_product}: {self.result}"


class CloseRun(models.Model):
    """One Sunday-night close: the app's empty bags, checked against the tags.

    The crew keep a product's kanban tag when the last of it comes out of the
    bag and goes onto the display. That is a statement about the **bag**, not
    about the shelf — there are still one to three units hanging on the pegs —
    and reading it as "we have none" is the mistake this model was rebuilt to
    stop making. `number_on_hand` counts display and backstock together, so
    the app's own version of the same statement is
    `number_on_hand <= display_slots`. Two systems, one physical pile, and the
    close is where they are read against each other while the van is still
    being loaded.

    Every answered row is a **count**, and the count is the total: fill the
    display, then count what is left in the bag. A tag in hand just means the
    second half is nothing, so the answer is a number between zero and the
    display's capacity and takes about as long as a tick did.

    **The failures are the deliverable, and that is what makes this a record.**
    A `ProductionRun` is deliberately scaffolding: it is how paper and phone
    found each other, and what survives it is the `InventoryLog`. Here the
    count of things found wrong *is* the output — "we fixed ten this weekend"
    is the number that means something, and it means it on its own. There are
    no points for the rows that agreed.

    Which is why nothing here computes a rate. The agreements are stored
    because the flow needs them — a tick is how a row stops coming back at
    somebody working down a pile they may not finish in one go — and not
    because they are half of a ratio. Reporting `4 / 50` would put the
    reassuring number next to the one worth acting on, and the reassuring one
    is not being graded.

    **One run per calendar day, and yesterday's is finished.** The day is the
    boundary rather than a button somebody presses, because the button is
    exactly what doesn't get pressed: the van is loaded, the phone goes in a
    pocket, and a run left open forever is indistinguishable from one that
    found nothing. Reopening the page on the same day lands back in the same
    run and picks up where it stopped, which is what the close actually needs
    — it happens in a car park in the dark and gets interrupted. Come back
    tomorrow and that day is a record: nothing on it can be ticked, counted or
    adjusted any more, and a correction to it goes through the ordinary
    inventory adjustment route with a reason attached, where it belongs.
    """

    day = models.DateField(
        unique=True,
        help_text=(
            "The day this close covers. Unique, because a second run for the "
            "same evening is the same evening — two rows would split one "
            "session's findings across both and make either one readable as "
            "the whole night's work."
        ),
    )
    token = models.CharField(
        max_length=32,
        unique=True,
        default=new_run_token,
        help_text=(
            "This close's code, in the URL. The PIN is checked once, when the "
            "day's run is opened; the token is what carries the steps after "
            "it, so packing up doesn't mean typing four digits four times."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    employee = models.ForeignKey(
        Employee,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="close_runs",
        help_text="Whoever's PIN opened the day's close.",
    )

    class Meta:
        ordering = ["-day"]

    def __str__(self):
        return f"Close {self.day:%d %b %Y} ({self.token})"

    @property
    def is_open(self) -> bool:
        """Today's run takes answers. Every other day is a record."""
        return self.day == timezone.localdate()


class CloseRunRow(models.Model):
    """One product on one close: what the app believed, and what was counted.

    **Every answered row carries a number, and the number is the total** —
    what is hanging on the display plus what is left in the bag once the
    display has been filled. The kanban tag is not the answer any more; it is
    what puts the product in front of somebody. Holding it means the bag is
    empty, so the count is bounded by `display_slots` and takes seconds.

    That is the pivot this model exists after. The close used to read a tag
    in hand as "set it to zero", which quietly deleted the one to three units
    still hanging on the pegs — and once display stock is invisible, every
    rack the shop adds reads as a sale and calls for a dye bath. Counting the
    display instead means stock moving from bag to peg changes nothing.

    The outcome is then just the sign of `counted - on_hand_before`, and the
    two disagreements point at opposite ends of the pipeline. **Missing** is
    the app undercounting — stock that arrived without being recorded.
    **Extra** is the app overcounting, which is stock that left without
    registering: a swapped sale, a hand-keyed line, or a webhook that has
    quietly stopped delivering. That last one is worth the page on its own,
    because a dropped sale physically becomes a tag in somebody's hand about
    a week later, and this finds it without cross-checking Square at all.

    Whether the row was *predicted* is a separate axis — see `added_by_tag`.
    """

    PENDING = "pending"
    CONFIRMED = "confirmed"
    MISSING = "missing"
    EXTRA = "extra"
    OUTCOME_CHOICES = [
        (PENDING, "Not counted yet"),
        (CONFIRMED, "Counted — the app agreed"),
        (MISSING, "Counted more than the app had — app undercounts"),
        (EXTRA, "Counted less than the app had — app overcounts"),
    ]

    run = models.ForeignKey(
        CloseRun,
        on_delete=models.CASCADE,
        related_name="rows",
    )
    finished_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.PROTECT,
        related_name="close_rows",
    )
    outcome = models.CharField(
        max_length=20,
        choices=OUTCOME_CHOICES,
        default=PENDING,
    )
    on_hand_before = models.PositiveIntegerField(
        help_text=(
            "What the app believed when this row was made. Frozen for the "
            "same reason a production row freezes its bath size: it is what "
            "the disagreement was measured against, and re-reading it later "
            "reads back the number this close already corrected."
        ),
    )
    counted = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "The true total found in hand — everything on display plus "
            "whatever is left in the bag after the display was filled. Every "
            "answered row has one; the outcome is the sign of "
            "`counted - on_hand_before`."
        ),
    )
    display_slots = models.PositiveIntegerField(
        default=0,
        help_text=(
            "What the display held when this row was made. Frozen for the "
            "same reason the production sheet freezes its bath size: the "
            "person answered '0, 1 or 2?' because that is what the paper and "
            "the pegs said that night, and re-reading it later reads back a "
            "display that has since been rebuilt."
        ),
    )
    added_by_tag = models.BooleanField(
        default=False,
        help_text=(
            "This row was not predicted — somebody was holding a tag the "
            "close didn't ask about. Kept apart from the *outcome*, which "
            "records which way the app was wrong: an unpredicted tag usually "
            "means an overcount but doesn't have to, and a predicted row can "
            "come out over too. Conflating the two put the wrong thing in the "
            "one number this page produces."
        ),
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    applied_log = models.ForeignKey(
        InventoryLog,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=(
            "The adjustment this row caused, if it caused one. Set once and "
            "never again — the page is reopened, the button is double-tapped, "
            "and somebody who remembers one more tag comes back to it. Same "
            "failure as a redelivered Square order, same fix."
        ),
    )

    class Meta:
        ordering = ["run", "finished_product__sku", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["run", "finished_product"],
                name="one_close_row_per_product",
            ),
        ]

    def __str__(self):
        return f"{self.finished_product.sku or self.finished_product.name}: {self.outcome}"

    @property
    def is_applied(self) -> bool:
        return self.applied_log_id is not None

    @property
    def off_by(self) -> int:
        """How far the app was wrong, whichever way — the size of the error.

        Not `on_hand_before`, which is what the app *believed*: the two only
        agree when the count was zero, and close history printed the belief
        as the error for every other overcount. `closing.tally` sums the same
        difference into its unit totals.
        """
        return abs((self.counted or 0) - self.on_hand_before)

    @property
    def is_answered(self) -> bool:
        return self.outcome != self.PENDING


class Faire(models.Model):
    """One year's run of the faire.

    Deliberately thin: a faire is an event, a year, and a way of knowing its
    days. `rule` says which — the Labor Day run generates them from
    `scarves/seasons.py`, and a faire whose dates are announced rather than
    derived is `manual` and has them entered.

    **`slug` is the event across years and `year` is the instance**, which is
    what makes "this faire against the same faire last year" a query. A second
    event — a spring faire, somewhere else entirely — is a new slug and
    changes nothing about this one.

    **Comparison never crosses slugs, and no report should offer it.** Week 1
    of one faire against week 1 of another is not a question anybody here
    asks, and it is not a question the number could answer: a weekend index
    counts position within *that* run, so two faires of different lengths,
    seasons and audiences share nothing but the integer. Scope every
    comparison to one slug and let the years vary.

    A year with no faire — 2020 — is simply a row that does not exist. That is
    better than a row marked cancelled, because every query that walks faires
    then excludes it by construction instead of by remembering to.
    """

    slug = models.SlugField(
        max_length=50,
        help_text="The event, stable across years — what a season-over-season comparison groups on.",
    )
    year = models.PositiveIntegerField(
        help_text="The calendar year this instance of it falls in.",
    )
    name = models.CharField(
        max_length=120,
        blank=True,
        help_text="Optional label. Blank reads as the slug and the year.",
    )
    rule = models.CharField(
        max_length=20,
        choices=seasons.RULE_CHOICES,
        default=seasons.LABOR_DAY_RULE,
        help_text=(
            "How this faire's days are known. A generated rule can be re-run "
            "for any year; a manual one has its dates entered, and "
            "`generate_faire` refuses it rather than inventing a pattern."
        ),
    )
    latitude = models.DecimalField(
        max_digits=8, decimal_places=5, null=True, blank=True,
        help_text="Where the faire is, for the weather fetch. Roughly is fine — the archive grid is about nine kilometres.",
    )
    longitude = models.DecimalField(
        max_digits=8, decimal_places=5, null=True, blank=True,
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-year", "slug"]
        constraints = [
            models.UniqueConstraint(
                fields=["slug", "year"],
                name="one_faire_per_event_per_year",
            ),
        ]

    def __str__(self):
        return self.name or f"{self.slug} {self.year}"

    @property
    def trading_days(self) -> int:
        """Days that actually traded — the denominator for any per-day figure."""
        return self.days.filter(traded=True).count()


class FaireDay(models.Model):
    """One trading day, carrying the weekend it belongs to.

    The weekend number is the axis every season-over-season comparison runs
    on, because Labor Day moves and so the calendar dates do not line up
    between years.

    `date` is unique across all faires, not just within one. That is a real
    constraint rather than a convenience: the booth is in one place at a time,
    so a date cannot belong to two faires, and making it a database fact means
    a sale is placed by date alone without first deciding which event to ask.
    If a second faire ever genuinely overlaps this one, the insert should fail
    loudly — being in two places is the thing that needs a decision, not a
    default.
    """

    faire = models.ForeignKey(
        Faire,
        on_delete=models.CASCADE,
        related_name="days",
    )
    date = models.DateField(unique=True)
    weekend = models.PositiveSmallIntegerField(
        help_text="Which weekend of the run, 1-based.",
    )
    is_labor_day = models.BooleanField(
        default=False,
        help_text=(
            "The Monday. It always lands in weekend 2, which is why that "
            "weekend has three trading days and every per-weekend total for "
            "it reads about a third high."
        ),
    )
    traded = models.BooleanField(
        default=True,
        help_text=(
            "Untick for a day the faire did not open. Three days in "
            "twenty-two years — a washed-out weekend in 2023 and one "
            "hurricane — so there is deliberately no workflow around this, "
            "just this checkbox. It matters because it is the denominator: "
            "counting 2023's washout as two traded days moves that season's "
            "per-day figure by nearly 12%."
        ),
    )
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["date"]
        constraints = [
            models.UniqueConstraint(
                fields=["faire", "date"],
                name="one_faire_day_per_date",
            ),
        ]

    def __str__(self):
        return f"{self.date:%a %d %b %Y} (weekend {self.weekend})"


class Sale(models.Model):
    """One order rung up at the till.

    **This is not `InventoryLog` and must never become it.** The two answer
    different questions and only one of them can answer this one:

    - `InventoryLog.created_at` is when the row was *written*, not when the
      sale happened — a CSV loaded on Monday piles Saturday onto Monday. Here
      `sold_at` is Square's own timestamp, which is what makes hour-of-day and
      weekend-over-weekend comparison possible at all.
    - A line `InventoryLog` cannot identify never reaches it; it goes to
      `UnmatchedSale`. A revenue total built on it is silently short.
    - There is no money on an `InventoryLog` row.
    - Its product FK is `PROTECT`, so a line item from a season before this
      app existed could never live there.

    So this ledger sits beside that one and **never moves stock**. Nothing here
    writes `number_on_hand`, and nothing here writes an `InventoryLog` row.
    """

    SOURCE_SQUARE_CSV = "square_csv"
    SOURCE_SQUARE_API = "square_api"
    SOURCE_APP = "app"
    SOURCE_CHOICES = [
        (SOURCE_SQUARE_CSV, "Square itemised CSV export"),
        (SOURCE_SQUARE_API, "Square Orders API"),
        (SOURCE_APP, "This app's own records"),
    ]

    order_id = models.CharField(
        max_length=100,
        unique=True,
        help_text="Square's Transaction ID, which is the order id.",
    )
    sold_at = models.DateTimeField(
        db_index=True,
        help_text="When Square says it happened, never when we imported it.",
    )
    location = models.CharField(max_length=120, blank=True)
    device = models.CharField(max_length=120, blank=True)
    customer_name = models.CharField(max_length=200, blank=True)
    card_brand = models.CharField(max_length=40, blank=True)
    source = models.CharField(
        max_length=20,
        choices=SOURCE_CHOICES,
        db_index=True,
        help_text=(
            "Which pipeline supplied this row. Square is today's writer, not "
            "the schema — when this app's own records take over, that is one "
            "new writer and no new reports, because nothing downstream "
            "branches on this. It is printed as a breakdown, the way "
            "`InventoryLog.source` already is, never used as a filter that "
            "changes what a total means."
        ),
    )
    imported_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sold_at"]

    def __str__(self):
        return f"{self.order_id} on {timezone.localtime(self.sold_at):%d %b %Y, %H:%M}"


class SaleLine(models.Model):
    """One line of an order: an item, a price point, a quantity and its money.

    **Identity is `item` plus `price point`, not the SKU.** Twenty of the
    thirty-six lines in a 2026 itemised export carry no SKU at all, and the
    seasons before that are worse — so a SKU-keyed importer would drop most of
    the history without saying so. Item is the style and price point is the
    colorway, and both are present on every row of every season.

    **It is also not Square's `Token` column**, which looks like a line
    identifier and is not: the same token repeats across orders for the same
    product, so keying on it collapses three separate sales of a triangle
    fringe into one. That mistake is silent and costs revenue off the total.

    The product links are `SET_NULL` rather than `PROTECT`, which is the
    opposite of what `InventoryLog` does, and deliberately. There the log is
    *about* a product, so losing the product would strand the row. Here the
    row carries `item_name` and `price_point` as text and means something
    without any link at all — the link is enrichment, so it is allowed to go.
    """

    PAYMENT = "payment"
    REFUND = "refund"
    EVENT_CHOICES = [
        (PAYMENT, "Payment"),
        (REFUND, "Refund"),
    ]

    sale = models.ForeignKey(
        Sale,
        on_delete=models.CASCADE,
        related_name="lines",
    )
    line_key = models.CharField(
        max_length=300,
        help_text=(
            "Item, price point and an occurrence counter — what makes this "
            "line unique inside its order, and what re-importing the same "
            "export matches on."
        ),
    )
    sold_at = models.DateTimeField(
        db_index=True,
        help_text="Copied from the order so hour-of-day queries need no join.",
    )
    event_type = models.CharField(
        max_length=20,
        choices=EVENT_CHOICES,
        default=PAYMENT,
        db_index=True,
    )

    category = models.CharField(
        max_length=120,
        blank=True,
        db_index=True,
        help_text=(
            "Square's category. Load-bearing for season-over-season totals: "
            "the wax hands were on this till through 2024 and are gone now, "
            "so a total that does not name its categories reads a "
            "discontinued line as a decline."
        ),
    )
    item_name = models.CharField(max_length=255, db_index=True)
    price_point = models.CharField(
        max_length=255,
        blank=True,
        help_text="The colorway, where one was rung up. 'Regular Price' means none was.",
    )
    sku = models.CharField(max_length=64, blank=True, db_index=True)
    square_variation_id = models.CharField(
        max_length=100,
        blank=True,
        db_index=True,
        help_text=(
            "Square's own id for the variation sold, where the source carried "
            "one — the Orders API does, the CSV export does not. Kept because "
            "it is the only durable handle on a line: item names get edited "
            "and catalogue objects get deleted, and this is what lets a "
            "category be resolved again later without re-fetching every order."
        ),
    )

    quantity = models.DecimalField(max_digits=9, decimal_places=2)
    gross_cents = models.IntegerField(default=0)
    discount_cents = models.IntegerField(default=0)
    net_cents = models.IntegerField(default=0)
    tax_cents = models.IntegerField(default=0)

    finished_product = models.ForeignKey(
        FinishedProduct,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sale_lines",
    )
    raw_product = models.ForeignKey(
        RawProduct,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sale_lines",
        help_text="The blank, matched off the item name. Coarser than the SKU and available for every season.",
    )

    source = models.CharField(
        max_length=20,
        choices=Sale.SOURCE_CHOICES,
        db_index=True,
    )
    notes = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-sold_at", "item_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["sale", "line_key"],
                name="one_sale_line_per_key",
            ),
        ]

    def __str__(self):
        return f"{self.quantity:g} × {self.item_name} ({self.price_point or 'no colorway'})"

    @property
    def net(self):
        """Net sales as a Decimal of dollars."""
        return Decimal(self.net_cents) / 100


class DayWeather(models.Model):
    """What the sky did on one trading day.

    Your sister already reads this row — the site this replaces carried it by
    hand — and the reason it is imported rather than pasted is written in that
    site's own data: its 2022 and 2023 weather are byte-identical copies of
    2021's, and 2024 has none at all. A row typed nine times a season stops
    being typed.

    **Fetched once, after the fact, and stored.** Nothing reads the network
    when a page renders: a report that makes an HTTP call is a report that
    sometimes does not render, and the weather on a weekend three years ago is
    not going to change.

    Cascades from its day for the same reason a product image cascades from
    its product — it is a description of that day, and with the day gone there
    is nothing left to describe.
    """

    day = models.OneToOneField(
        FaireDay,
        on_delete=models.CASCADE,
        related_name="weather",
    )
    high_f = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    low_f = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    mean_f = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    precipitation_in = models.DecimalField(
        max_digits=6, decimal_places=3, null=True, blank=True,
    )
    cloud_pct = models.DecimalField(
        max_digits=5, decimal_places=1, null=True, blank=True,
        help_text=(
            "Mean cloud cover over opening hours, not over the whole day. "
            "Fog at four in the morning is not weather anybody stood in."
        ),
    )
    humidity_pct = models.DecimalField(
        max_digits=5, decimal_places=1, null=True, blank=True,
        help_text="Mean relative humidity over opening hours.",
    )
    source = models.CharField(
        max_length=60,
        default="open-meteo",
        help_text="Where the reading came from, so a re-sourced season is visible.",
    )
    fetched_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["day__date"]
        verbose_name_plural = "day weather"

    def __str__(self):
        return f"{self.day.date:%d %b %Y}: {self.mean_f}°F"

    @property
    def was_wet(self):
        """Enough rain to be worth noticing on a chart.

        A hundredth of an inch is a passing shower nobody remembers; a tenth
        is the day the stall covers went up.
        """
        return self.precipitation_in is not None and self.precipitation_in >= Decimal("0.1")


class SupplierInvoice(models.Model):
    """One order as the supplier billed it, and the only thing that stops a
    delivery being booked twice.

    **The order number is the whole design.** Everything this shop buys
    arrives with one on the paperwork, and it is the one fact that makes a
    bill *identifiable* rather than just a list of quantities. Without it,
    booking a delivery is a delta nothing can check — type the same nine
    lines in twice, on two different evenings, and the shelf is 18 high with
    nothing anywhere saying so. `number_on_hand` only heals when somebody
    counts, and raw stock is the one pile nothing recounts on its own (see
    `RawProduct.counted_at`), so that error can sit for a season and then
    silently under-order.

    With the number, the second attempt is *loud*: the page names the
    invoice already booked, when, and what it moved. That is why this is the
    one place in the app where a delivery quantity and a cost may share a
    Save button — `docs/claude/stock.md` splits them everywhere else because
    a number typed beside the wrong button is written nowhere, and here the
    order number is what makes the pair safe.

    **It is a warning, not a lock.** A duplicate can still be booked, with an
    explicit tick that says so. Two suppliers can pick the same number, a
    number can be mistyped, an order can genuinely be re-sent — and a rule
    that argues with the person holding the paper gets worked around rather
    than obeyed. What matters is that it cannot happen *quietly*.

    **A draft is an invoice nobody has confirmed yet** (`booked_at` is null):
    what the reader proposed, sitting on its own page waiting for somebody to
    correct it. Nothing points at a draft and nothing it says has moved any
    stock, so discarding one really does delete it — the exception
    `CLAUDE.md` already names, for a row that has no history to protect.
    """

    order_number = models.CharField(
        max_length=60,
        db_index=True,
        help_text=(
            "The supplier's order or invoice number, normalised to upper "
            "case. Required to book, because it is what makes booking the "
            "same delivery twice visible instead of silent."
        ),
    )
    supplier = models.ForeignKey(
        "Supplier",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoices",
        help_text="Who sent it, when it matches a supplier already on file.",
    )
    ordered_on = models.DateField(
        null=True,
        blank=True,
        help_text=(
            "The date on the document. Null means nobody could read one — "
            "not today's date, which would be a guess wearing a fact's "
            "clothes."
        ),
    )
    document = models.FileField(
        upload_to="invoices/",
        blank=True,
        help_text=(
            "The PDF or photograph this was read from, kept so the cost on a "
            "blank has a basis somebody can open. Advice you cannot inspect "
            "is a decision in disguise."
        ),
    )
    pasted_text = models.TextField(
        blank=True,
        help_text=(
            "The text this was read from, when it arrived pasted out of an "
            "email rather than as a file. Kept for the same reason the "
            "document is: a cost with no basis anybody can open reads as a "
            "fact. One of the two is filled in, never both."
        ),
    )
    read_note = models.TextField(
        blank=True,
        help_text=(
            "What the reader made of the document, or why it made nothing of "
            "it. Diagnostic only; nothing reads it back."
        ),
    )
    received_on = models.DateField(
        null=True,
        blank=True,
        help_text=(
            "When the goods actually turned up. **Null means still on "
            "order**, and that is the whole of the status this needs.\n\n"
            "A date rather than a status field, because every other "
            "not-yet-happened in this app is one — a null `booked_at` is a "
            "draft, a null `counted_at` is a shelf nobody counted, a null "
            "`lead_time_days` is nobody having said. A date answers *when* as "
            "well as *whether*, which an enum with two values never can.\n\n"
            "It exists because most of these documents are **order "
            "confirmations, not delivery notes**. Booking one used to put the "
            "goods on the shelf the moment it was read — and `number_on_hand` "
            "is what a production run claims its blanks from, so the dye room "
            "could be sent to start baths against yarn still in a van. The "
            "cost is knowable at order time and lands then; the stock waits "
            "for the box."
        ),
    )
    written_off_on = models.DateField(
        null=True,
        blank=True,
        help_text=(
            "When it was given up on — lost, undeliverable, cancelled. The "
            "other way an order ends.\n\n"
            "**It closes the order without moving any stock**, which is the "
            "whole of what it does and the reason it cannot be folded into "
            "`received_on`: a received date says goods are on a shelf, and "
            "putting one here would claim a delivery that never happened. "
            "Two mutually exclusive events, each with its own date.\n\n"
            "What it really undoes is the *suppression*. An open order takes "
            "a blank's shortage off the reorder page — see "
            "`RawProduct.raw_shortage` — so an order that is never coming "
            "would hold that signal down for good, silently, which is the "
            "worst shape a bug takes here. This is the door that gives the "
            "signal back, and a person walks through it rather than a rule."
        ),
    )
    written_off_note = models.CharField(
        max_length=200,
        blank=True,
        help_text=(
            "Why, in whatever words fit — 'never shipped', 'back-ordered to "
            "March, cancelled', 'arrived soaked'. Free text because the real "
            "answers vary and a fixed list of reasons would collect "
            "'other'."
        ),
    )
    booked_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When somebody confirmed it. Null means it is still a draft.",
    )
    booked_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invoices_booked",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-ordered_on", "-created_at"]

    def __str__(self):
        who = self.supplier.name if self.supplier_id else "unknown supplier"
        return f"{self.order_number or 'no order number'} ({who})"

    def get_absolute_url(self):
        from django.urls import reverse

        return reverse("invoice_detail", args=[self.pk])

    @property
    def is_draft(self):
        return self.booked_at is None

    @property
    def is_on_order(self):
        """Confirmed, costed, still coming.

        An invoice whose prices are already true of the catalogue and whose
        goods are not yet anything the dye room can touch. It is also the
        only state that holds a reorder signal down, which is why giving up
        on one has to be expressible.
        """
        return (
            self.booked_at is not None
            and self.received_on is None
            and self.written_off_on is None
        )

    @property
    def is_written_off(self):
        """Ended without arriving. Costs stand; no stock ever moved."""
        return self.written_off_on is not None and self.received_on is None

    @property
    def units_on_order(self):
        return sum(line.quantity for line in self.lines.all()) if self.is_on_order else 0

    @property
    def state(self):
        """One word for what happened to this document.

        Derived from the dates rather than stored, so it cannot disagree with
        them — which is the reason there is no status column: a status and a
        date for the same event are two places to write one fact.
        """
        if self.booked_at is None:
            return "draft"
        if self.received_on is not None:
            return "received"
        if self.written_off_on is not None:
            return "written off"
        return "on order"

    @property
    def total(self):
        """What the booked lines came to, summed rather than stored.

        The document's own total is not this: it carries shipping and tax,
        which buy no stock and set no cost. Printed as what was booked, so it
        is never mistaken for what was paid.
        """
        return sum(
            (line.line_total or Decimal("0")) for line in self.lines.all()
        )

    @staticmethod
    def normalise_number(raw):
        """Upper case, one space between words, nothing on the ends.

        `w2d-1183`, `W2D-1183 ` and `W2D-1183` are one order, and a duplicate
        check that misses them because of a space is a duplicate check that
        does nothing on the evening it matters.
        """
        return re.sub(r"\s+", " ", (raw or "").strip()).upper()


class SupplierInvoiceLine(models.Model):
    """One line of one invoice: the pack, and the unit cost that derives from it.

    **An invoice line is where a pack size finally has a home.** A blank is
    bought ten or twenty-five at a time and the per-unit cost was somebody
    dividing by hand on the way to the basket — `docs/claude/stock.md` said
    this fact belongs with invoice ingestion precisely because it lands here
    as a by-product rather than as a schema change bought with data entry.
    `quantity` *is* the pack.

    **`unit_cost` is the replacement cost, and it is what gets written onto
    the blank.** Not an average of what was ever paid, not a layered FIFO
    cost — what one would cost to buy again today. If it cost a dollar and
    costs two now, it is worth two, and last year's dollar is not a number
    anything here needs.

    `previous_price` is kept beside it so a row says what it changed, which
    is the only way a costing decision can be checked afterwards. Lines
    cascade with their invoice because a line is part of a document rather
    than a record of its own; the *movement* it caused is on the blank, and
    that stands whatever happens here.
    """

    invoice = models.ForeignKey(
        SupplierInvoice,
        on_delete=models.CASCADE,
        related_name="lines",
    )
    raw_product = models.ForeignKey(
        RawProduct,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoice_lines",
        help_text=(
            "The blank this line bought.\n\n"
            "Null only ever on a draft: it is a line the reader could not "
            "match, sitting there as a question for somebody. Booking one is "
            "what settles it, and a booked line always names a blank — the "
            "page refuses a ticked row that doesn't, by name, rather than "
            "quietly dropping it."
        ),
    )
    description = models.CharField(
        max_length=300,
        blank=True,
        help_text=(
            "What the invoice itself called it, kept verbatim. This is the "
            "basis for the match beside it — a suggestion whose evidence is "
            "hidden is not something anybody can agree or disagree with."
        ),
    )
    quantity = models.PositiveIntegerField(
        default=0,
        help_text="How many arrived on this line — the pack.",
    )
    received_quantity = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "How many actually turned up, when it is not what was ordered.\n\n"
            "**Null means all of it**, which is the ordinary case and why "
            "this is nullable rather than a copy of `quantity` written on "
            "every line. Ordered 80 and received 50 are both true, so both "
            "are kept: `quantity` is what the document says was bought and "
            "this is what reached the shelf.\n\n"
            "Nothing here tracks the refund or the outstanding 30. A short "
            "delivery is settled with the supplier by a person; what the app "
            "needs is a shelf that matches the room."
        ),
    )
    line_total = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text=(
            "What the line came to, before shipping and tax — as billed, so "
            "it stays true of the document even when less arrives."
        ),
    )
    unit_cost = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="What one costs — this is what gets written onto the blank.",
    )
    previous_price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="What the blank cost before this line was booked.",
    )

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return f"{self.quantity} × {self.raw_product} @ {self.unit_cost}"

    @property
    def arrived(self):
        """How many reached the shelf: what turned up, else what was ordered."""
        return self.quantity if self.received_quantity is None else self.received_quantity

    @property
    def came_up_short(self):
        return self.received_quantity is not None and self.received_quantity != self.quantity

    @property
    def price_moved(self):
        """Whether booking this changed what the blank is believed to cost."""
        return self.previous_price is not None and self.previous_price != self.unit_cost


class Show(models.Model):
    """A show the booth might go to, or went to: the plan, and what came of it.

    **Every piece sold is a piece somebody has to dye again.** That is the
    whole reason this is more than a takings sheet. A show that sells 2,500
    pieces has sold 2,500 blanks and 2,500 pieces of dyeing, so what it costs
    rises with what it sells, and what is left to pay for the stall, the crew
    and the miles is a share of takings rather than all of it. At the Labor
    Day run that share is large enough that nobody needs to do the sum. At
    $1,500 a day the sum is the whole question.

    **Not a `Faire`.** A faire is an event the ledger is organised around and
    its dates are unique across the app, because the booth cannot be in two
    places at once. A show is being *weighed*, and two candidates on the same
    weekend is exactly what weighing looks like, so a show carries its own
    dates and claims none. Its actual takings are read off the ledger by date
    — only for a show marked going, so a candidate that lost out never reads
    the weekend the booth spent somewhere else.

    The per-piece figures are **copied in when the show is made**, from the
    last season of the Labor Day run, and then belong to the show. They are
    advice, printed and editable, and a plan made in January still says what
    it said in January once a new season's prices arrive. The dyeing rates
    start empty: nothing is agreed, so the box waits for the person who knows.
    """

    CONSIDERING = "considering"
    GOING = "going"
    PASSED = "passed"
    DECISION_CHOICES = [
        (CONSIDERING, "Considering"),
        (GOING, "Going"),
        (PASSED, "Passed on it"),
    ]

    name = models.CharField(max_length=150)
    location = models.CharField(max_length=200, blank=True)
    first_day = models.DateField()
    last_day = models.DateField()
    days_open = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1)],
        help_text=(
            "Days the stall trades. Not the span of the dates — a show over "
            "two weekends is four days open across nine — and it is the "
            "denominator of every per-day figure."
        ),
    )
    decision = models.CharField(
        max_length=20, choices=DECISION_CHOICES, default=CONSIDERING,
        help_text=(
            "Kept for the shows passed on too: what one was expected to make "
            "is worth reading again the next time it is offered."
        ),
    )
    round_trip_miles = models.PositiveIntegerField(default=0)
    trips = models.PositiveSmallIntegerField(
        default=1,
        help_text="Round trips made — two weekends driven home between is two.",
    )
    sales_per_day = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
        help_text="What a day is expected to take, before tax.",
    )
    silk_share = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(100)],
        help_text="Percent of takings that is silk.",
    )
    yarn_share = models.PositiveSmallIntegerField(
        default=0, validators=[MaxValueValidator(100)],
        help_text="Percent of takings that is dyed yarn. The rest is bought in.",
    )
    silk_price = models.DecimalField(
        max_digits=8, decimal_places=2, default=0, validators=[MinValueValidator(0)],
        help_text="What a silk piece sells for, on average.",
    )
    silk_blank = models.DecimalField(
        max_digits=8, decimal_places=2, default=0, validators=[MinValueValidator(0)],
        help_text="What its blank costs to replace.",
    )
    yarn_price = models.DecimalField(
        max_digits=8, decimal_places=2, default=0, validators=[MinValueValidator(0)],
    )
    yarn_blank = models.DecimalField(
        max_digits=8, decimal_places=2, default=0, validators=[MinValueValidator(0)],
    )
    bought_price = models.DecimalField(
        max_digits=8, decimal_places=2, default=0, validators=[MinValueValidator(0)],
        help_text="Notions and undyed yarn — sold as they arrive, so no dyeing.",
    )
    bought_cost = models.DecimalField(
        max_digits=8, decimal_places=2, default=0, validators=[MinValueValidator(0)],
    )
    silk_dyeing = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
        help_text=(
            "What dyeing one silk piece costs. Empty until somebody says — "
            "nothing is agreed, and the page says so rather than guess."
        ),
    )
    yarn_dyeing = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
    )
    card_fee_percent = models.DecimalField(
        max_digits=4, decimal_places=2, default=Decimal("2.7"),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text=(
            "Taken off every sale. 2.7% is what the Labor Day run's card "
            "takings and Square's payouts measured in 2026; cash pays none, "
            "so on a mostly-cash show it reads a little high."
        ),
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-first_day", "name"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(last_day__gte=models.F("first_day")),
                name="show_ends_after_it_starts",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.first_day:%b %Y})"

    @property
    def miles(self) -> int:
        return self.round_trip_miles * self.trips


class ShowCost(models.Model):
    """One thing a show costs that does not depend on what it sells.

    A line rather than a column per cost, because the list is different for
    every show — one charges a booth fee and one a percentage, one is a
    drive and one is three nights in a motel — and a column nobody fills is
    how a schema grows dimensions nothing reads.

    **The plan is a rate and the actual is a total.** A plan is reasoned in
    rates — so much a day for the crew, so much a mile — and a cost that
    happened arrives as one number off a receipt. A line with no actual
    carries its plan into the actual column and the page says it did, so a
    show half-reconciled never reads as a show that cost less.

    **The crew is one number a day**, not people × hours × rate: not
    everybody is paid the same or works the same hours, and the decomposed
    version is a fight rather than a figure.
    """

    PER_SHOW = "show"
    PER_DAY = "day"
    PER_MILE = "mile"
    PER_CHOICES = [
        (PER_SHOW, "for the show"),
        (PER_DAY, "a day open"),
        (PER_MILE, "a mile"),
    ]

    show = models.ForeignKey(Show, on_delete=models.CASCADE, related_name="costs")
    label = models.CharField(max_length=100)
    per = models.CharField(max_length=10, choices=PER_CHOICES, default=PER_SHOW)
    amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
        help_text="The planned rate — per show, per day open, or per mile.",
    )
    actual = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
        help_text="What it really came to, in total. Empty means as planned.",
    )
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "pk"]

    def __str__(self):
        return f"{self.label} ({self.show})"


class ChangeRequest(models.Model):
    """Something a Claude connector asked to have changed, waiting on a person.

    The MCP endpoint (`scarves/mcp.py`) can read and cannot write, and this
    is the one thing it can leave behind: a sentence saying what it would
    have done. "Increase par of every Homespun colorway to 15" is a complete
    request. A person reads it and does it by hand, or doesn't, and says
    which.

    **The text is all there is, on purpose.** Nothing here is structured
    enough to be applied by a button, because a request that can be applied
    by a button is a write with a delay on it — and the point of the page is
    that somebody who knows the shop reads the sentence first. *The app
    advises, a person decides* (`CLAUDE.md`), one step further out: here the
    advice is somebody else's Claude's.

    **Answered requests stay on file.** Done and rejected are both records of
    a decision, and the asker can read the answer back through the same
    connector, so a rejection does not have to be a phone call — though it
    usually will be.
    """

    PENDING = "pending"
    DONE = "done"
    REJECTED = "rejected"
    STATUS_CHOICES = [
        (PENDING, "Waiting"),
        (DONE, "Done"),
        (REJECTED, "Not doing it"),
    ]

    text = models.TextField(help_text="What was asked for, in the asker's words.")
    reason = models.TextField(
        blank=True,
        help_text="Why, if the asker said — the numbers or the conversation behind it.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING, db_index=True)
    #: Room for a real reply — what was left alone, a question back — and
    #: short of a second document. It was 300, sized for "done" or "call
    #: me", and the first request answered needed a list.
    ANSWER_MAX = 2000
    answer = models.TextField(
        max_length=ANSWER_MAX, blank=True,
        help_text="An optional reply to the asker, shown with the status.",
    )
    requested_by = models.ForeignKey(
        "auth.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
        help_text="Whose connector key filed it.",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        "auth.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"#{self.pk} {self.text[:60]}"


class ConnectorKey(models.Model):
    """One person's key to the MCP endpoint (`scarves/mcp.py`).

    A key belongs to a Django account, so a request through the connector is
    somebody's, and one person's access can be taken away without touching
    anybody else's. The owner makes and rotates it at `private/connector/`.

    **Only a hash is stored, and the key is shown once.** The page that makes
    a key prints it in the response to that click and never again; what stays
    is its last four characters, enough to tell which key a connector is
    holding. Somebody who loses theirs rotates it, which is the same button.
    A stored key would be readable by anything that can read this table, and
    this table sits beside the ones a connector is allowed to query — it is
    in `mcp.HIDDEN_TABLES` as well, so the read-only role is never granted it.

    One key per person. Rotating replaces it, and the old one stops working
    at that moment: the point of rotating is that the old key is no longer
    trusted.
    """

    user = models.OneToOneField("auth.User", on_delete=models.CASCADE, related_name="connector_key")
    key_hash = models.CharField(max_length=64, unique=True)
    last_four = models.CharField(max_length=4)
    created_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)

    #: The permission that lets an account hold a key at all. See `allowed`.
    PERMISSION = "scarves.use_connector"

    class Meta:
        permissions = [
            ("use_connector", "Can connect their own Claude to the shop's data"),
        ]

    def __str__(self):
        return f"{self.user} (…{self.last_four})"

    @classmethod
    def allowed(cls, user):
        """Whether `user` may hold a connector key.

        **This is the first place the app tells one signed-in person from
        another.** Every other staff page is open to anybody with a login,
        and that has been right: a login was already a statement of trust.
        A connector is a different grant — it hands the whole of the data to
        a model on somebody's own account, to be asked anything — so it is
        given to a person by name, in the admin, rather than coming with the
        login. Superusers have it like every other permission.

        Checked when a key is made *and* on every request, so taking the
        permission away switches the connector off without anybody having to
        remember to delete the key.
        """
        return bool(user and user.is_active and user.has_perm(cls.PERMISSION))

    @staticmethod
    def hash_of(key):
        import hashlib
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    @classmethod
    def issue(cls, user):
        """Make or replace `user`'s key. Returns the key itself, this once."""
        import secrets
        from django.utils import timezone
        key = "hs_" + secrets.token_urlsafe(32)
        cls.objects.update_or_create(user=user, defaults={
            "key_hash": cls.hash_of(key), "last_four": key[-4:],
            "created_at": timezone.now(), "last_used_at": None,
        })
        return key

    @classmethod
    def owner_of(cls, key):
        """The permitted user holding `key`, or `None`. Stamps the key as used."""
        from django.utils import timezone
        if not key:
            return None
        row = cls.objects.select_related("user").filter(key_hash=cls.hash_of(key)).first()
        if row is None or not cls.allowed(row.user):
            return None
        cls.objects.filter(pk=row.pk).update(last_used_at=timezone.now())
        return row.user
