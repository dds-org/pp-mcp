# Copyright 2026 Daniels Digital Solutions UG
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
Loader for Portfolio Performance XML files.

Portfolio Performance stores its data via XStream serialization, which uses
relative XPath `reference` attributes to deduplicate identical objects. This
module parses the XML, resolves those references transparently, and exposes
clean Python dataclasses for the rest of the server.

Key scaling conventions (discovered empirically from real PP files):
    - <prices v="..."/>             value in 1e-8 currency units (BASF 7090000000 => 70.90 EUR)
    - <amount>...</amount>          monetary amount in cents (1e-2)
    - <shares>...</shares>          share count in 1e-8 units
    - <weight>...</weight>          taxonomy weight in basis points (10000 = 100%)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Iterator

from lxml import etree

# ---------- Scaling helpers ----------
PRICE_SCALE = Decimal("100000000")     # 1e8
SHARES_SCALE = Decimal("100000000")    # 1e8
AMOUNT_SCALE = Decimal("100")          # 1e2 (cents)
WEIGHT_SCALE = Decimal("100")          # basis-points-of-a-percent -> percent (10000 -> 100.00)


def _to_price(raw: str | None) -> Decimal | None:
    if raw is None or raw == "":
        return None
    return Decimal(raw) / PRICE_SCALE


def _to_amount(raw: str | None) -> Decimal | None:
    if raw is None or raw == "":
        return None
    return Decimal(raw) / AMOUNT_SCALE


def _to_shares(raw: str | None) -> Decimal | None:
    if raw is None or raw == "":
        return None
    return Decimal(raw) / SHARES_SCALE


def _parse_date(raw: str | None) -> date | None:
    """PP dates are ISO; some have time component, some don't."""
    if not raw:
        return None
    # Strip any time suffix
    return date.fromisoformat(raw[:10])


def _resolve_ref(elem: "etree._Element") -> "etree._Element":
    """
    Follow XStream `reference` attributes until a concrete element is
    reached. Module-level twin of PortfolioFile._resolve, for use from
    static helper methods.
    """
    seen: set[int] = set()
    cur = elem
    while "reference" in cur.attrib:
        key = id(cur)
        if key in seen:
            raise RuntimeError(f"Reference cycle on <{cur.tag}>")
        seen.add(key)
        ref = cur.attrib["reference"]
        matches = cur.xpath(ref)
        if not matches:
            raise RuntimeError(f"Unresolvable reference {ref!r} on <{cur.tag}>")
        cur = matches[0]
    return cur


# ---------- Dataclasses ----------
@dataclass
class Security:
    uuid: str
    name: str
    isin: str | None
    wkn: str | None
    ticker: str | None
    currency: str
    is_retired: bool
    latest_price: Decimal | None      # most recent close
    latest_price_date: date | None

    def __repr__(self) -> str:
        return f"Security({self.name!r} ISIN={self.isin})"


@dataclass
class Account:
    uuid: str
    name: str
    currency: str
    is_retired: bool


@dataclass
class Portfolio:
    uuid: str
    name: str
    is_retired: bool
    reference_account_uuid: str | None


@dataclass
class AccountTransaction:
    uuid: str
    date: date
    type: str                          # DEPOSIT, REMOVAL, DIVIDENDS, INTEREST, FEES, TAX_REFUND, BUY, SELL, …
    amount: Decimal                    # in account currency
    currency: str
    account_uuid: str
    security_uuid: str | None
    note: str | None
    source: str | None


@dataclass
class PortfolioTransaction:
    uuid: str
    date: date
    type: str                          # BUY, SELL, DELIVERY_INBOUND/OUTBOUND, TRANSFER_IN/OUT
    amount: Decimal                    # gross amount
    currency: str
    shares: Decimal
    portfolio_uuid: str
    security_uuid: str
    fees: Decimal                      # extracted from <units type="FEE">
    taxes: Decimal                     # extracted from <units type="TAX">
    note: str | None
    source: str | None

    @property
    def net_per_share(self) -> Decimal | None:
        if self.shares == 0:
            return None
        return self.amount / self.shares


@dataclass
class TaxonomyAssignment:
    """A security or account belongs to a category with a given weight (0..100)."""
    vehicle_class: str                 # "security" or "account"
    vehicle_uuid: str
    weight_pct: Decimal                # 100.00 means "fully in this category"


@dataclass
class TaxonomyCategory:
    name: str
    color: str | None
    path: tuple[str, ...]              # full path including parents, e.g. ("Aktien", "Welt", "Industrieländer")
    assignments: list[TaxonomyAssignment] = field(default_factory=list)


@dataclass
class Taxonomy:
    name: str
    categories: list[TaxonomyCategory] = field(default_factory=list)


# ---------- The Loader ----------
class PortfolioFile:
    """
    Wraps a parsed Portfolio Performance XML file.

    All public accessors return resolved data (references followed). The raw
    lxml tree is kept around for the lookups; nothing is mutated.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        self._tree = etree.parse(str(self.path))
        self._root = self._tree.getroot()
        if self._root.tag != "client":
            raise ValueError(f"Expected <client> root, got <{self._root.tag}>")
        self.version = int(self._root.findtext("version") or "0")
        self.base_currency = self._root.findtext("baseCurrency") or "EUR"

        # Map: uuid -> resolved (canonical) element, for quick lookups
        self._security_by_uuid: dict[str, etree._Element] = {}
        self._account_by_uuid: dict[str, etree._Element] = {}
        self._portfolio_by_uuid: dict[str, etree._Element] = {}
        self._build_uuid_indexes()

    # ---- reference resolution ----
    def _resolve(self, elem: etree._Element) -> etree._Element:
        """Follow XStream `reference` attributes until we reach a concrete element."""
        seen = set()
        cur = elem
        while "reference" in cur.attrib:
            key = id(cur)
            if key in seen:
                raise RuntimeError(f"Reference cycle on <{cur.tag}>")
            seen.add(key)
            ref = cur.attrib["reference"]
            matches = cur.xpath(ref)
            if not matches:
                raise RuntimeError(f"Unresolvable reference {ref!r} on <{cur.tag}>")
            cur = matches[0]
        return cur

    def _build_uuid_indexes(self) -> None:
        # Account- and portfolio-shaped objects can appear under several tag
        # names depending on their role in the parent (XStream uses the field
        # name, not the type name): a cash account may show up as <account>,
        # <referenceAccount>, <accountTo>, or <accountFrom>; a depot as
        # <portfolio>, <portfolioFrom>, or <portfolioTo>. Securities are
        # always tagged <security>. We index by uuid and pick the richest
        # canonical copy regardless of which tag it's wearing.
        ACCOUNT_TAGS = {"account", "referenceAccount", "accountTo", "accountFrom"}
        PORTFOLIO_TAGS = {"portfolio", "portfolioFrom", "portfolioTo"}

        def _take(target: dict[str, etree._Element], elem: etree._Element) -> None:
            uuid = elem.findtext("uuid")
            if not uuid:
                return
            existing = target.get(uuid)
            if existing is None:
                target[uuid] = elem
                return
            # Prefer the copy that actually carries <transactions>
            if existing.find("transactions") is None and elem.find("transactions") is not None:
                target[uuid] = elem

        for elem in self._root.iter():
            if "reference" in elem.attrib:
                continue
            tag = elem.tag
            if tag == "security":
                _take(self._security_by_uuid, elem)
            elif tag in ACCOUNT_TAGS:
                _take(self._account_by_uuid, elem)
            elif tag in PORTFOLIO_TAGS:
                _take(self._portfolio_by_uuid, elem)

    def _resolved_uuid(self, elem: etree._Element) -> str | None:
        """Given a (possibly-reference) <security>/<account>/<portfolio>, return its uuid."""
        if elem is None:
            return None
        try:
            return self._resolve(elem).findtext("uuid")
        except RuntimeError:
            return None

    # ---- Securities ----
    def securities(self, *, include_retired: bool = True) -> list[Security]:
        out: list[Security] = []
        for s in self._security_by_uuid.values():
            is_ret = s.findtext("isRetired") == "true"
            if is_ret and not include_retired:
                continue
            latest_price, latest_date = self._latest_price_of(s)
            out.append(Security(
                uuid=s.findtext("uuid") or "",
                name=s.findtext("name") or "(unnamed)",
                isin=s.findtext("isin") or None,
                wkn=s.findtext("wkn") or None,
                ticker=s.findtext("tickerSymbol") or None,
                currency=s.findtext("currencyCode") or self.base_currency,
                is_retired=is_ret,
                latest_price=latest_price,
                latest_price_date=latest_date,
            ))
        return out

    def security(self, uuid: str) -> Security | None:
        s = self._security_by_uuid.get(uuid)
        if s is None:
            return None
        latest_price, latest_date = self._latest_price_of(s)
        return Security(
            uuid=uuid,
            name=s.findtext("name") or "(unnamed)",
            isin=s.findtext("isin") or None,
            wkn=s.findtext("wkn") or None,
            ticker=s.findtext("tickerSymbol") or None,
            currency=s.findtext("currencyCode") or self.base_currency,
            is_retired=s.findtext("isRetired") == "true",
            latest_price=latest_price,
            latest_price_date=latest_date,
        )

    def _latest_price_of(self, security_elem: etree._Element) -> tuple[Decimal | None, date | None]:
        prices = security_elem.find("prices")
        if prices is None or len(prices) == 0:
            return None, None
        # Prices appear in chronological order in PP files; last child is newest.
        last = prices[-1]
        return _to_price(last.get("v")), _parse_date(last.get("t"))

    def price_history(self, security_uuid: str, *, since: date | None = None) -> list[tuple[date, Decimal]]:
        s = self._security_by_uuid.get(security_uuid)
        if s is None:
            return []
        prices = s.find("prices")
        if prices is None:
            return []
        out: list[tuple[date, Decimal]] = []
        for p in prices:
            d = _parse_date(p.get("t"))
            if d is None:
                continue
            if since is not None and d < since:
                continue
            v = _to_price(p.get("v"))
            if v is not None:
                out.append((d, v))
        return out

    # ---- Accounts ----
    def accounts(self, *, include_retired: bool = True) -> list[Account]:
        out: list[Account] = []
        for a in self._account_by_uuid.values():
            is_ret = a.findtext("isRetired") == "true"
            if is_ret and not include_retired:
                continue
            out.append(Account(
                uuid=a.findtext("uuid") or "",
                name=a.findtext("name") or "(unnamed)",
                currency=a.findtext("currencyCode") or self.base_currency,
                is_retired=is_ret,
            ))
        return out

    # ---- Portfolios ----
    def portfolios(self, *, include_retired: bool = True) -> list[Portfolio]:
        out: list[Portfolio] = []
        for p in self._portfolio_by_uuid.values():
            is_ret = p.findtext("isRetired") == "true"
            if is_ret and not include_retired:
                continue
            ref_acc = p.find("referenceAccount")
            out.append(Portfolio(
                uuid=p.findtext("uuid") or "",
                name=p.findtext("name") or "(unnamed)",
                is_retired=is_ret,
                reference_account_uuid=self._resolved_uuid(ref_acc),
            ))
        return out

    # ---- Account transactions ----
    def account_transactions(
        self,
        *,
        account_uuid: str | None = None,
        types: tuple[str, ...] | None = None,
        since: date | None = None,
        until: date | None = None,
    ) -> Iterator[AccountTransaction]:
        """
        Iterate over every account-transaction in the file.

        Walks the entire document, not just <accounts>/<account>/<transactions>,
        because XStream often emits canonical copies deep inside crossEntry
        chains while leaving placeholder <reference> elements in the obvious
        location. Transactions are deduplicated by uuid, and each transaction
        is attributed to its nearest enclosing canonical <account> (i.e. the
        account whose ledger it actually belongs to).
        """
        seen: set[str] = set()
        for tx in self._root.iter("account-transaction"):
            canonical = self._resolve(tx) if "reference" in tx.attrib else tx
            uuid = canonical.findtext("uuid")
            if not uuid or uuid in seen:
                continue
            seen.add(uuid)
            ttype = canonical.findtext("type")
            if types and ttype not in types:
                continue
            d = _parse_date(canonical.findtext("date"))
            if d is None:
                continue
            if since and d < since:
                continue
            if until and d > until:
                continue
            owning_account = self._enclosing_canonical_account(canonical)
            owning_uuid = owning_account.findtext("uuid") if owning_account is not None else None
            if account_uuid and owning_uuid != account_uuid:
                continue
            amount = _to_amount(canonical.findtext("amount")) or Decimal("0")
            sec_elem = canonical.find("security")
            acc_currency = (
                owning_account.findtext("currencyCode") if owning_account is not None else None
            ) or self.base_currency
            yield AccountTransaction(
                uuid=uuid,
                date=d,
                type=ttype or "",
                amount=amount,
                currency=canonical.findtext("currencyCode") or acc_currency,
                account_uuid=owning_uuid or "",
                security_uuid=self._resolved_uuid(sec_elem) if sec_elem is not None else None,
                note=canonical.findtext("note") or None,
                source=canonical.findtext("source") or None,
            )

    @staticmethod
    def _enclosing_canonical_account(elem: etree._Element) -> etree._Element | None:
        """
        Find the canonical account that 'owns' this account-transaction.

        Strategy:

        1. If the transaction lives in an account's own <transactions> list
           — i.e. its grandparent is a non-crossEntry <transactions> whose
           parent is an account-shaped element — that account is the owner.

        2. If the transaction lives inside a <crossEntry> (the typical
           cash-side of a BUY/SELL), the owner is the reference-account of
           the *partner* portfolio in the crossEntry. Concretely: walk up
           to the crossEntry, find the sibling <portfolio> (or its
           ancestor), and read its <referenceAccount>.

        Returns None if neither strategy succeeds.
        """
        ACCOUNT_TAGS = {"account", "referenceAccount", "accountTo", "accountFrom"}
        PORTFOLIO_TAGS = {"portfolio", "portfolioFrom", "portfolioTo"}

        # --- Strategy 1: direct <transactions>-list membership ---
        cur = elem.getparent()
        while cur is not None and cur.tag != "transactions":
            cur = cur.getparent()
        if cur is not None:
            owner = cur.getparent()
            if owner is not None:
                if "reference" in owner.attrib:
                    try:
                        owner = _resolve_ref(owner)
                    except RuntimeError:
                        owner = None
                if owner is not None and owner.tag in ACCOUNT_TAGS:
                    return owner

        # --- Strategy 2: crossEntry-embedded → use portfolio's referenceAccount ---
        cur = elem.getparent()
        while cur is not None and cur.tag != "crossEntry":
            cur = cur.getparent()
        if cur is None:
            return None
        # crossEntry's children carry the partner objects. Find a portfolio.
        portfolio_elem: etree._Element | None = None
        for child in cur:
            tag = child.tag
            if tag in PORTFOLIO_TAGS:
                portfolio_elem = child
                break
        if portfolio_elem is None:
            return None
        if "reference" in portfolio_elem.attrib:
            try:
                portfolio_elem = _resolve_ref(portfolio_elem)
            except RuntimeError:
                return None
        ref_acc = portfolio_elem.find("referenceAccount")
        if ref_acc is None:
            return None
        if "reference" in ref_acc.attrib:
            try:
                ref_acc = _resolve_ref(ref_acc)
            except RuntimeError:
                return None
        return ref_acc if ref_acc.tag in ACCOUNT_TAGS else None

    # ---- Portfolio transactions ----
    def portfolio_transactions(
        self,
        *,
        portfolio_uuid: str | None = None,
        security_uuid: str | None = None,
        types: tuple[str, ...] | None = None,
        since: date | None = None,
        until: date | None = None,
    ) -> Iterator[PortfolioTransaction]:
        """
        Iterate every portfolio-transaction in the file (deduplicated by uuid),
        attributed to its enclosing canonical <portfolio>.
        """
        seen: set[str] = set()
        for tx in self._root.iter("portfolio-transaction"):
            canonical = self._resolve(tx) if "reference" in tx.attrib else tx
            uuid = canonical.findtext("uuid")
            if not uuid or uuid in seen:
                continue
            seen.add(uuid)
            ttype = canonical.findtext("type")
            if types and ttype not in types:
                continue
            d = _parse_date(canonical.findtext("date"))
            if d is None:
                continue
            if since and d < since:
                continue
            if until and d > until:
                continue
            sec_elem = canonical.find("security")
            sec_uuid = self._resolved_uuid(sec_elem) if sec_elem is not None else None
            if security_uuid and sec_uuid != security_uuid:
                continue
            owning_portfolio = self._enclosing_canonical_portfolio(canonical)
            owning_uuid = owning_portfolio.findtext("uuid") if owning_portfolio is not None else None
            if portfolio_uuid and owning_uuid != portfolio_uuid:
                continue
            fees, taxes = self._units_breakdown(canonical)
            yield PortfolioTransaction(
                uuid=uuid,
                date=d,
                type=ttype or "",
                amount=_to_amount(canonical.findtext("amount")) or Decimal("0"),
                currency=canonical.findtext("currencyCode") or self.base_currency,
                shares=_to_shares(canonical.findtext("shares")) or Decimal("0"),
                portfolio_uuid=owning_uuid or "",
                security_uuid=sec_uuid or "",
                fees=fees,
                taxes=taxes,
                note=canonical.findtext("note") or None,
                source=canonical.findtext("source") or None,
            )

    @staticmethod
    def _enclosing_canonical_portfolio(elem: etree._Element) -> etree._Element | None:
        """
        Find the canonical portfolio that 'owns' this portfolio-transaction.

        Uses the same dual strategy as _enclosing_canonical_account:
        first try direct <transactions>-list membership, then fall back to
        the crossEntry's partner portfolio if present.
        """
        PORTFOLIO_TAGS = {"portfolio", "portfolioFrom", "portfolioTo"}

        # Strategy 1: direct membership
        cur = elem.getparent()
        while cur is not None and cur.tag != "transactions":
            cur = cur.getparent()
        if cur is not None:
            owner = cur.getparent()
            if owner is not None:
                if "reference" in owner.attrib:
                    try:
                        owner = _resolve_ref(owner)
                    except RuntimeError:
                        owner = None
                if owner is not None and owner.tag in PORTFOLIO_TAGS:
                    return owner

        # Strategy 2: crossEntry-embedded
        cur = elem.getparent()
        while cur is not None and cur.tag != "crossEntry":
            cur = cur.getparent()
        if cur is None:
            return None
        for child in cur:
            tag = child.tag
            if tag in PORTFOLIO_TAGS:
                if "reference" in child.attrib:
                    try:
                        child = _resolve_ref(child)
                    except RuntimeError:
                        return None
                return child
        return None

    @staticmethod
    def _units_breakdown(tx: etree._Element) -> tuple[Decimal, Decimal]:
        fees = Decimal("0")
        taxes = Decimal("0")
        units = tx.find("units")
        if units is None:
            return fees, taxes
        for u in units:
            utype = u.get("type")
            amt_elem = u.find("amount")
            if amt_elem is None:
                continue
            raw = amt_elem.get("amount")
            value = _to_amount(raw) or Decimal("0")
            if utype == "FEE":
                fees += value
            elif utype == "TAX":
                taxes += value
        return fees, taxes

    # ---- Fuzzy lookups ----
    def find_accounts_by_name(self, query: str, *, include_retired: bool = False) -> list[Account]:
        """
        Case-insensitive substring match over account names. Used so the
        user can say "Marcel Verrechnungs" instead of pasting a UUID.

        By default only active accounts are searched — retired accounts
        usually point at history the user no longer cares about. Pass
        `include_retired=True` to widen the search.
        """
        if not query:
            return []
        q = query.casefold().strip()
        out: list[Account] = []
        for a in self.accounts(include_retired=include_retired):
            if q in a.name.casefold():
                out.append(a)
        return out

    def find_portfolios_by_name(self, query: str, *, include_retired: bool = False) -> list[Portfolio]:
        """Case-insensitive substring match over depot names. Active only by default."""
        if not query:
            return []
        q = query.casefold().strip()
        out: list[Portfolio] = []
        for p in self.portfolios(include_retired=include_retired):
            if q in p.name.casefold():
                out.append(p)
        return out

    def find_securities(self, query: str, *, include_retired: bool = False) -> list[Security]:
        """
        Case-insensitive substring match over a security's identifiers:
        name, ISIN, WKN, or ticker. Use this so the user can say "BASF" or
        "DE000BASF111" or "BAS.DE" and the LLM finds the right UUID without
        scanning the full list.
        """
        if not query:
            return []
        q = query.casefold().strip()
        out: list[Security] = []
        for s in self.securities(include_retired=include_retired):
            haystacks = (s.name, s.isin or "", s.wkn or "", s.ticker or "")
            if any(q in h.casefold() for h in haystacks):
                out.append(s)
        return out

    def depots_sharing_account(self, account_uuid: str) -> list[Portfolio]:
        """Every depot whose referenceAccount points at the given account."""
        out: list[Portfolio] = []
        for p in self.portfolios(include_retired=True):
            if p.reference_account_uuid == account_uuid:
                out.append(p)
        return out

    # ---- Cash balance ----
    def cash_balance(self, account_uuid: str, *, as_of: date | None = None) -> Decimal:
        """
        Compute the cash balance of one account as of a given date
        (inclusive). Sums every account-transaction up to that date with
        the appropriate sign convention.

        Sign convention (cash movement on the account):
        - Inflows (positive):  DEPOSIT, DIVIDENDS, INTEREST, SELL,
                               TAX_REFUND, TRANSFER_IN
        - Outflows (negative): REMOVAL, BUY, FEES, TAXES, TRANSFER_OUT

        Anything outside this set is ignored — it doesn't affect cash.
        """
        INFLOW = {"DEPOSIT", "DIVIDENDS", "INTEREST", "SELL", "TAX_REFUND", "TRANSFER_IN"}
        OUTFLOW = {"REMOVAL", "BUY", "FEES", "TAXES", "TRANSFER_OUT"}
        balance = Decimal("0")
        for tx in self.account_transactions(account_uuid=account_uuid, until=as_of):
            if tx.type in INFLOW:
                balance += tx.amount
            elif tx.type in OUTFLOW:
                balance -= tx.amount
        return balance

    # ---- Current holdings ----
    def holdings(self, *, portfolio_uuid: str | None = None) -> dict[str, Decimal]:
        """
        Compute current share count per security, summed across portfolios
        (or restricted to one portfolio).

        Buys / inbound deliveries / transfers-in add shares; sells / outbound
        deliveries subtract them.

        Returns only positive balances. Securities with a net-zero or
        net-negative balance (e.g. a sell-only history because the original
        purchases predate the data file) are suppressed; use
        :meth:`orphan_balances` to inspect them.
        """
        balances = self._raw_balances(portfolio_uuid=portfolio_uuid)
        return {uuid: bal for uuid, bal in balances.items() if bal > Decimal("0.00000001")}

    def orphan_balances(self, *, portfolio_uuid: str | None = None) -> dict[str, Decimal]:
        """Zero or negative net-share balances — usually data-history artefacts."""
        balances = self._raw_balances(portfolio_uuid=portfolio_uuid)
        return {uuid: bal for uuid, bal in balances.items() if bal <= Decimal("0.00000001")}

    def _raw_balances(self, *, portfolio_uuid: str | None) -> dict[str, Decimal]:
        ADD = {"BUY", "DELIVERY_INBOUND", "TRANSFER_IN"}
        SUB = {"SELL", "DELIVERY_OUTBOUND", "TRANSFER_OUT"}
        balances: dict[str, Decimal] = {}
        for tx in self.portfolio_transactions(portfolio_uuid=portfolio_uuid):
            sign = Decimal("1") if tx.type in ADD else (Decimal("-1") if tx.type in SUB else Decimal("0"))
            if sign == 0:
                continue
            balances[tx.security_uuid] = balances.get(tx.security_uuid, Decimal("0")) + sign * tx.shares
        return balances

    # ---- Taxonomies ----
    def taxonomies(self) -> list[Taxonomy]:
        out: list[Taxonomy] = []
        for tax in self._root.findall("taxonomies/taxonomy"):
            name = tax.findtext("name") or "(unnamed)"
            t = Taxonomy(name=name)
            root_cat = tax.find("root")
            if root_cat is not None:
                self._walk_taxonomy(root_cat, tuple(), t, is_root=True)
            out.append(t)
        return out

    def _walk_taxonomy(self, cat_elem: etree._Element, parent_path: tuple[str, ...], out: Taxonomy, *, is_root: bool = False) -> None:
        name = cat_elem.findtext("name") or ""
        # The synthetic <root> wrapper carries the taxonomy's own name; treat
        # it purely as a container, never as a user-visible category.
        path = parent_path if is_root else (parent_path + (name,) if name else parent_path)
        color = cat_elem.findtext("color") or None
        assignments_elem = cat_elem.find("assignments")
        assignments: list[TaxonomyAssignment] = []
        if assignments_elem is not None:
            for a in assignments_elem:
                vehicle = a.find("investmentVehicle")
                if vehicle is None:
                    continue
                vclass = vehicle.get("class") or ""
                v_uuid = self._resolved_uuid(vehicle) or ""
                weight_raw = a.findtext("weight") or "0"
                weight_pct = Decimal(weight_raw) / WEIGHT_SCALE
                assignments.append(TaxonomyAssignment(
                    vehicle_class=vclass,
                    vehicle_uuid=v_uuid,
                    weight_pct=weight_pct,
                ))
        if not is_root and path:
            out.categories.append(TaxonomyCategory(
                name=name, color=color, path=path, assignments=assignments
            ))
        children = cat_elem.find("children")
        if children is not None:
            for sub in children:
                self._walk_taxonomy(sub, path, out, is_root=False)


__all__ = [
    "PortfolioFile",
    "Security",
    "Account",
    "Portfolio",
    "AccountTransaction",
    "PortfolioTransaction",
    "Taxonomy",
    "TaxonomyCategory",
    "TaxonomyAssignment",
]
