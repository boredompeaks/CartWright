"""Pure tax engine: values in, values out (no DB, clock or settings).

One order, one currency, no conversion. Within a tax kind the line amounts sum to
the rounded kind total.
"""

from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

from common.money import currency_exponent, quantize_money

PERCENT = Decimal("100")

LINE_SCOPES = ("line", "invoice")
ROUNDING_MODES = ("half_up", "half_even")
DISCOUNT_BASES = ("before_tax", "after_tax")
SHIPPING_TAXABILITIES = (
    "never",
    "always",
    "same_as_dominant_line",
)
PRICE_DISPLAYS = ("inclusive", "exclusive", "both")

MERCHANDISE = "merchandise"
SHIPPING = "shipping"
TAX_KIND_MAX_LENGTH = 40


class TaxError(Exception):
    """Base class for every tax refusal (never a silent zero)."""


class TaxRateUnavailable(TaxError):
    """No effective policy/rate serves this place of supply and currency."""


class NoMatchingTaxRule(TaxError):
    """A line or the shipping charge has no rule in the selected policy."""


class TaxNotReconciled(TaxError):
    """The emitted lines cannot be reconciled to one exact total."""


class InvalidTaxInput(TaxError):
    """A value the engine cannot price exactly (bad rate, bad discount, ...)."""


@dataclass(frozen=True)
class TaxDestination:
    """The destination as typed at checkout; ``country`` is ISO 3166 or empty."""

    country: str = ""
    region: str = ""
    postal_code: str = ""


@dataclass(frozen=True)
class TaxableLine:
    """One order line; ``tax_code`` is the policy key, never a rate."""

    key: str
    tax_code: str
    unit_price: Decimal
    quantity: int
    discount_share: Decimal = Decimal("0.00")
    hsn_code: str = ""
    kind: str = "goods"

    @property
    def gross(self):
        return self.unit_price * self.quantity


@dataclass(frozen=True)
class TaxRule:
    """One rate component of a policy."""

    tax_kind: str
    rate: Decimal
    jurisdiction: str
    inclusive: bool
    applies_to: frozenset = field(default_factory=lambda: frozenset({MERCHANDISE}))
    tax_code: str = "standard"
    reverse_charge: bool = False
    exempt: bool = False
    exemption_reason: str = ""
    hsn_code: str = ""

    def __post_init__(self):
        # One spelling per component, for selection, rounding and the snapshot.
        if self.rate < 0:
            raise InvalidTaxInput("a tax rate cannot be negative")
        kind = self.tax_kind.casefold()
        if len(kind) > TAX_KIND_MAX_LENGTH:
            raise InvalidTaxInput(f"tax component name too long: {self.tax_kind!r}")
        object.__setattr__(self, "tax_kind", kind)


@dataclass(frozen=True)
class RoundingPolicy:
    scope: str = "line"
    mode: str = "half_up"

    def __post_init__(self):
        if self.scope not in LINE_SCOPES:
            raise InvalidTaxInput(f"unknown rounding scope {self.scope!r}")
        if self.mode not in ROUNDING_MODES:
            raise InvalidTaxInput(f"unknown rounding mode {self.mode!r}")


@dataclass(frozen=True)
class TaxPolicy:
    """One regime's rules for one place of supply and currency."""

    code: str
    version: str
    seller_jurisdiction: str
    place_of_supply: str
    currency: str
    inclusive: bool
    rules: tuple = ()
    rounding: RoundingPolicy = field(default_factory=RoundingPolicy)
    discount_basis: str = "before_tax"
    shipping_taxability: str = "same_as_dominant_line"
    price_display: str = "inclusive"
    reverse_charge_enabled: bool = False
    regime: str = ""

    def __post_init__(self):
        if self.discount_basis not in DISCOUNT_BASES:
            raise InvalidTaxInput(f"unknown discount basis {self.discount_basis!r}")
        if self.shipping_taxability not in SHIPPING_TAXABILITIES:
            raise InvalidTaxInput(
                f"unknown shipping taxability {self.shipping_taxability!r}"
            )
        if self.price_display not in PRICE_DISPLAYS:
            raise InvalidTaxInput(f"unknown price display {self.price_display!r}")
        if not self.rules:
            raise TaxRateUnavailable(
                f"tax policy {self.code}/{self.version} has no rules"
            )


@dataclass(frozen=True)
class TaxLineQuote:
    """One emitted tax component for one line (or for shipping)."""

    line_key: str
    tax_kind: str
    jurisdiction: str
    rate: Decimal
    base: Decimal
    amount: Decimal
    inclusive: bool
    reverse_charge: bool = False
    exemption_reason: str = ""
    tax_code: str = "standard"
    hsn_code: str = ""
    is_shipping: bool = False


@dataclass(frozen=True)
class TaxQuote:
    """The priced tax of one order, reconciled by construction."""

    currency: str
    policy_code: str
    policy_version: str
    place_of_supply: str
    inclusive: bool
    lines: tuple
    merchandise_tax: Decimal
    shipping_tax: Decimal
    tax_total: Decimal
    payable_total: Decimal

    @property
    def tax_payable(self):
        """Tax added on top of the stored line/shipping amounts."""
        return sum(
            (line.amount for line in self.lines if not line.inclusive),
            Decimal("0.00"),
        )


def _quantum(currency):
    exponent = currency_exponent(currency)
    if exponent is None:
        raise InvalidTaxInput(f"currency {currency!r} has no minor unit")
    return Decimal(1).scaleb(-exponent)


def round_tax(value, *, currency, mode):
    """Round one amount with the policy's mode at the currency exponent."""
    if mode == "half_even":
        return quantize_money(value, currency)
    if mode == "half_up":
        return value.quantize(_quantum(currency), rounding=ROUND_HALF_UP)
    raise InvalidTaxInput(f"unknown rounding mode {mode!r}")


def allocate_discount(lines, discount, *, currency):
    """Split ``discount`` pro-rata by gross, summing exactly; never rounds a coupon
    silently.
    """
    lines = tuple(lines)
    discount = Decimal(discount)
    if discount < 0:
        raise InvalidTaxInput("discount cannot be negative")
    quantum = _quantum(currency)
    gross = {line.key: line.gross for line in lines}
    total = sum(gross.values(), Decimal("0.00"))
    if total <= 0:
        if discount != 0:
            raise InvalidTaxInput("cannot discount a zero merchandise total")
        return {key: Decimal("0.00") for key in gross}
    if discount > total:
        raise InvalidTaxInput("discount exceeds the merchandise gross")
    if discount % quantum != 0:
        raise InvalidTaxInput(
            f"discount {discount} is not a whole number of {currency} minor units"
        )
    exact = {key: discount * value / total for key, value in gross.items()}
    shares = {
        key: value.quantize(quantum, rounding=ROUND_FLOOR)
        for key, value in exact.items()
    }
    remainder = int((discount - sum(shares.values(), Decimal("0.00"))) / quantum)
    ranked = sorted(gross, key=lambda key: (-(exact[key] - shares[key]), key))
    for index in range(remainder):
        shares[ranked[index]] += quantum
    if sum(shares.values(), Decimal("0.00")) != discount:
        raise TaxNotReconciled("discount allocation did not sum to the discount")
    return shares


def normalise_jurisdiction(value):
    return str(value or "").strip().upper()


def resolve_place_of_supply(
    destination,
    *,
    seller_jurisdiction,
    lines,
    customer_tax_id="",
    customer_jurisdiction="",
):
    """Goods: ship-to. B2B services: the registration jurisdiction when known."""
    del seller_jurisdiction  # the policy table owns the rate split
    country = normalise_jurisdiction(destination.country)
    region = normalise_jurisdiction(destination.region)
    base = f"{country}-{region}" if country and region else (region or country)
    if not base:
        raise TaxRateUnavailable("no destination to resolve a place of supply from")
    lines = tuple(lines)
    goods = [line for line in lines if getattr(line, "kind", "goods") == "goods"]
    if customer_tax_id and len(goods) != len(lines):
        registered = normalise_jurisdiction(customer_jurisdiction)
        if registered:
            return registered
    return base


def _matches_place(policy_place, wanted):
    policy_place = normalise_jurisdiction(policy_place)
    wanted = normalise_jurisdiction(wanted)
    if not policy_place:
        return True
    return wanted == policy_place or wanted.startswith(policy_place + "-")


def _rule_matches(rule, line):
    if MERCHANDISE not in rule.applies_to:
        return False
    if rule.tax_code != line.tax_code:
        return False
    return not (
        rule.hsn_code and not str(line.hsn_code or "").startswith(rule.hsn_code)
    )


def _most_specific(rules):
    """Keep, per tax kind, only the longest matching HSN prefix."""
    by_kind: dict[str, list] = {}
    for rule in rules:
        by_kind.setdefault(rule.tax_kind, []).append(rule)
    selected: list = []
    for group in by_kind.values():
        keyed = [rule for rule in group if rule.hsn_code]
        if keyed:
            longest = max(len(rule.hsn_code) for rule in keyed)
            chosen = [rule for rule in keyed if len(rule.hsn_code) == longest]
        else:
            chosen = group
        seen = set()
        for rule in chosen:
            key = (rule.tax_kind, rule.hsn_code)
            if key in seen:
                # Two equally specific rows would add their rates: fail closed.
                raise TaxRateUnavailable(
                    "overlapping tax rate rows for the same component"
                )
            seen.add(key)
        selected.extend(chosen)
    return selected


def _line_rules(policy, line):
    """Rules for a line: the most specific HSN prefix, else the generic rows."""
    matches = [rule for rule in policy.rules if _rule_matches(rule, line)]
    return _most_specific(matches)


def select_policy(*, place_of_supply, currency, as_of, rates):
    """Choose by most specific place, then latest start, then highest version."""
    candidates = []
    for row in rates:
        if normalise_jurisdiction(row.currency) != normalise_jurisdiction(currency):
            continue
        starts = getattr(row, "effective_from", None)
        ends = getattr(row, "effective_to", None)
        if starts is not None and as_of < starts:
            continue
        if ends is not None and as_of > ends:
            continue
        if not _matches_place(getattr(row, "place_of_supply", ""), place_of_supply):
            continue
        candidates.append(row)
    if not candidates:
        raise TaxRateUnavailable(
            f"no tax policy for {place_of_supply or 'unknown'} in {currency} "
            f"effective {as_of}"
        )

    def specificity(row):
        return len(normalise_jurisdiction(getattr(row, "place_of_supply", "")))

    best = max(specificity(row) for row in candidates)
    winners = [row for row in candidates if specificity(row) == best]
    if len(winners) != 1:
        # Choosing by date or version would silently pick a rate: refuse.
        names = sorted(f"{row.code}/{getattr(row, 'version', '')}" for row in winners)
        raise TaxRateUnavailable(
            f"ambiguous tax policy for {place_of_supply or 'unknown'} in "
            f"{currency} effective {as_of} (overlapping): " + ", ".join(names)
        )
    return build_policy(winners[0])


def build_policy(row):
    """Turn one loaded policy row (+ its rule rows) into the pure value."""
    rules = tuple(
        _build_rule(rule, inclusive=bool(row.inclusive))
        for rule in getattr(row, "rules", ())
    )
    return TaxPolicy(
        code=row.code,
        version=str(row.version),
        seller_jurisdiction=getattr(row, "seller_jurisdiction", ""),
        place_of_supply=getattr(row, "place_of_supply", ""),
        currency=row.currency,
        inclusive=bool(row.inclusive),
        rules=rules,
        rounding=RoundingPolicy(
            scope=getattr(row, "rounding_scope", "line"),
            mode=getattr(row, "rounding_mode", "half_up"),
        ),
        discount_basis=getattr(row, "discount_basis", "before_tax"),
        shipping_taxability=getattr(
            row, "shipping_taxability", "same_as_dominant_line"
        ),
        price_display=getattr(row, "price_display", "inclusive"),
        reverse_charge_enabled=bool(getattr(row, "reverse_charge_enabled", False)),
        regime=getattr(row, "regime", ""),
    )


def _build_rule(rule, *, inclusive):
    return TaxRule(
        tax_kind=rule.tax_kind,
        rate=Decimal(rule.rate),
        jurisdiction=rule.jurisdiction,
        inclusive=inclusive,
        applies_to=frozenset(rule.applies_to),
        tax_code=rule.tax_code,
        reverse_charge=bool(rule.reverse_charge),
        exempt=bool(rule.exempt),
        exemption_reason=rule.exemption_reason,
        hsn_code=rule.hsn_code,
    )


def _dominant_line(lines):
    return sorted(lines, key=lambda line: (-line.gross, line.key))[0]


def _shipping_rules(policy, shipping_amount, lines):
    if shipping_amount <= 0 or policy.shipping_taxability == "never":
        return []
    if not lines:
        tax_code, hsn = "standard", ""
    else:
        dominant = _dominant_line(lines)
        tax_code, hsn = dominant.tax_code, dominant.hsn_code
    rules = [
        rule
        for rule in policy.rules
        if SHIPPING in rule.applies_to
        and rule.tax_code == tax_code
        and (not rule.hsn_code or str(hsn or "").startswith(rule.hsn_code))
    ]
    rules = _most_specific(rules)
    if not rules:
        raise NoMatchingTaxRule(
            f"shipping is taxable under policy {policy.code} but no rule applies"
        )
    return rules


def _exact_components(base, rules, *, reverse_charge_enabled):
    """Exact tax and taxable base per rule.

    Inclusive components sharing a base are extracted together (18% as 9+9 is ``base
    * 18 / 118``), and their taxable base is net of the extracted tax.
    """
    priced = [(rule, rule.reverse_charge and reverse_charge_enabled) for rule in rules]
    inclusive_rate = sum(
        (
            rule.rate
            for rule, reverse in priced
            if rule.inclusive and not rule.exempt and not reverse
        ),
        Decimal("0.00"),
    )
    inclusive_pool = (
        base * inclusive_rate / (PERCENT + inclusive_rate)
        if inclusive_rate
        else Decimal("0.00")
    )
    net_base = base - inclusive_pool
    results = []
    for rule, reverse in priced:
        if rule.exempt or reverse:
            exact, taxable = Decimal("0.00"), base
        elif rule.inclusive:
            exact = (
                inclusive_pool * rule.rate / inclusive_rate
                if inclusive_rate
                else Decimal("0.00")
            )
            taxable = net_base
        else:
            exact = base * rule.rate / PERCENT
            taxable = base
        results.append((rule, exact, reverse, taxable))
    return results


def _reconcile(entries, *, currency, rounding):
    """Round ``(line_key, base, exact)`` entries to the rounded group total."""
    if not entries:
        return {}
    quantum = _quantum(currency)
    target = round_tax(
        sum((exact for _key, _base, exact in entries), Decimal("0.00")),
        currency=currency,
        mode=rounding.mode,
    )
    if rounding.scope == "invoice":
        amounts = {
            key: exact.quantize(quantum, rounding=ROUND_FLOOR)
            for key, _base, exact in entries
        }
        units = int((target - sum(amounts.values(), Decimal("0.00"))) / quantum)
        ranked = sorted(
            (entry for entry in entries if entry[2] > 0),
            key=lambda entry: (-(entry[2] - amounts[entry[0]]), entry[0]),
        )
        if units and not ranked:
            raise TaxNotReconciled(f"no tax line can take {units} {currency} units")
        for index in range(units):
            amounts[ranked[index % len(ranked)][0]] += quantum
    else:
        amounts = {
            key: round_tax(exact, currency=currency, mode=rounding.mode)
            for key, _base, exact in entries
        }
        residual = target - sum(amounts.values(), Decimal("0.00"))
        # An exempt or reverse-charged row never absorbs the residual.
        ranked = [
            entry[0]
            for entry in sorted(
                (entry for entry in entries if entry[2] > 0),
                key=lambda e: (-e[1], e[0]),
            )
        ]
        if residual and not ranked:
            raise TaxNotReconciled(f"cannot reconcile {residual} {currency} of tax")
        skipped = 0
        index = 0
        while residual != 0:
            if skipped >= len(ranked):
                raise TaxNotReconciled(f"cannot reconcile {residual} {currency} of tax")
            key = ranked[index % len(ranked)]
            step = quantum if residual > 0 else -quantum
            if amounts[key] + step >= 0:
                amounts[key] += step
                residual -= step
                skipped = 0
            else:
                skipped += 1
            index += 1
    if sum(amounts.values(), Decimal("0.00")) != target:
        raise TaxNotReconciled("tax lines do not sum to their rounded total")
    return amounts


@dataclass(frozen=True)
class _Component:
    """One unrounded tax component; ``line`` is None for shipping."""

    line: TaxableLine | None
    rule: TaxRule
    base: Decimal
    exact: Decimal
    reverse_charge: bool


def _validate_amounts(lines, shipping_amount):
    if shipping_amount < 0:
        raise InvalidTaxInput("shipping amount cannot be negative")
    for line in lines:
        if line.quantity < 0:
            raise InvalidTaxInput(f"line {line.key} has a negative quantity")
        if line.unit_price < 0:
            raise InvalidTaxInput(f"line {line.key} has a negative price")
        if line.discount_share < 0:
            raise InvalidTaxInput(f"line {line.key} has a negative discount share")
        if line.discount_share > line.gross:
            raise InvalidTaxInput(f"line {line.key} discount exceeds its gross")


def _taxable_amount(policy, line):
    """A fully discounted line is taxed on nothing, whatever the discount basis."""
    if policy.discount_basis == "before_tax" or line.discount_share == line.gross:
        return line.gross - line.discount_share
    return line.gross


def _components(policy, amount, rules, *, line):
    return [
        _Component(line, rule, base, exact, reverse_charge)
        for rule, exact, reverse_charge, base in _exact_components(
            amount, rules, reverse_charge_enabled=policy.reverse_charge_enabled
        )
    ]


def _price_components(policy, lines, shipping_amount):
    """Every unrounded component of the order, lines first, then shipping."""
    components = []
    for line in lines:
        rules = _line_rules(policy, line)
        if not rules:
            raise NoMatchingTaxRule(
                f"no tax rule applies to line {line.key} ({line.tax_code})"
            )
        amount = _taxable_amount(policy, line)
        components += _components(policy, amount, rules, line=line)
    shipping_rules = _shipping_rules(policy, shipping_amount, lines)
    components += _components(policy, shipping_amount, shipping_rules, line=None)
    return components


def _round_by_kind(policy, components):
    """(component, rounded amount) pairs, grouped by tax kind.

    Each kind is reconciled on its own, so its lines sum to its rounded total.
    """
    by_kind: dict[str, list[_Component]] = {}
    for component in components:
        by_kind.setdefault(component.rule.tax_kind, []).append(component)
    rounded = []
    for kind, group in by_kind.items():
        # The identity breaks rounding ties, so its format decides who gets a unit.
        identities = [
            f"{c.line.key if c.line else 'shipping'}|{kind}|{index}"
            for index, c in enumerate(group)
        ]
        amounts = _reconcile(
            [
                (identity, c.base, c.exact)
                for identity, c in zip(identities, group, strict=True)
            ],
            currency=policy.currency,
            rounding=policy.rounding,
        )
        rounded += [
            (c, amounts[identity])
            for identity, c in zip(identities, group, strict=True)
        ]
    return rounded


def _line_quote(component, amount, *, currency):
    line, rule = component.line, component.rule
    if rule.exempt:
        reason = rule.exemption_reason
    else:
        reason = "reverse charge" if component.reverse_charge else ""
    return TaxLineQuote(
        line_key=line.key if line else "",
        tax_kind=rule.tax_kind,
        jurisdiction=rule.jurisdiction,
        rate=rule.rate,
        base=quantize_money(component.base, currency),
        amount=amount,
        inclusive=rule.inclusive,
        reverse_charge=component.reverse_charge,
        exemption_reason=reason,
        tax_code=rule.tax_code,
        hsn_code=line.hsn_code if line else "",
        is_shipping=line is None,
    )


def _sum_amounts(quotes):
    return sum((quote.amount for quote in quotes), Decimal("0.00"))


def quote_tax(*, policy, lines, shipping_amount):
    """Price one order's tax. Refuses, never zero, when no rule matches."""
    _quantum(policy.currency)  # refuses a currency with no minor unit
    shipping_amount = Decimal(shipping_amount)
    lines = tuple(lines)
    _validate_amounts(lines, shipping_amount)

    # Reconciled per tax kind, so each kind's lines sum exactly and the grand
    # total is their sum by construction.
    components = _price_components(policy, lines, shipping_amount)
    quotes = tuple(
        _line_quote(component, amount, currency=policy.currency)
        for component, amount in _round_by_kind(policy, components)
    )

    merchandise_tax = _sum_amounts(q for q in quotes if not q.is_shipping)
    shipping_tax = _sum_amounts(q for q in quotes if q.is_shipping)
    tax_total = merchandise_tax + shipping_tax
    if tax_total != _sum_amounts(quotes):
        raise TaxNotReconciled("tax total disagrees with its lines")
    net = sum((line.gross - line.discount_share for line in lines), Decimal("0.00"))
    return TaxQuote(
        currency=policy.currency,
        policy_code=policy.code,
        policy_version=policy.version,
        place_of_supply=policy.place_of_supply,
        inclusive=policy.inclusive,
        lines=quotes,
        merchandise_tax=merchandise_tax,
        shipping_tax=shipping_tax,
        tax_total=tax_total,
        payable_total=net
        + shipping_amount
        + _sum_amounts(q for q in quotes if not q.inclusive),
    )


def tax_share_for_return(
    snapshot_lines, order_item, quantity_returned, *, prior_quantity_returned=0
):
    """The exclusive tax to add to a return, from the frozen snapshot.

    Rounded cumulative shares, so split returns cannot over-refund.
    """
    quantity = order_item.quantity
    if quantity <= 0:
        raise InvalidTaxInput("order item has no quantity")
    quantity_returned = int(quantity_returned)
    prior = int(prior_quantity_returned)
    if not 0 <= prior <= quantity:
        raise InvalidTaxInput("prior returned quantity is outside the ordered quantity")
    if not 0 <= quantity_returned <= quantity - prior:
        raise InvalidTaxInput("returned quantity is outside the ordered quantity")
    exclusive_tax = sum(
        (
            Decimal(line.tax_amount)
            for line in snapshot_lines
            if line.order_item_id == order_item.pk and not line.inclusive
        ),
        Decimal("0.00"),
    )
    return cumulative_share(exclusive_tax, prior, quantity_returned, quantity)


def cumulative_share(total, prior, part, whole, currency=None):
    """``part`` units of ``total`` after ``prior``, as rounded cumulative shares."""
    return quantize_money(total * (prior + part) / whole, currency) - quantize_money(
        total * prior / whole, currency
    )
