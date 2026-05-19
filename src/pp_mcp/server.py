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
Portfolio Performance MCP server.

Exposes a read-only Portfolio Performance XML file to Claude via MCP tools.

Run locally:

    export PP_FILE=/path/to/your.portfolio.xml
    uv run pp-mcp-server

or with pip:

    pip install mcp[cli] lxml
    PP_FILE=/path/to/your.portfolio.xml python -m pp_mcp.server

Then in Claude Desktop, register this command as an MCP server.
"""
from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from .loader import PortfolioFile

# ---------- Setup ----------
mcp = FastMCP("portfolio-performance")

_pf_cache: dict[str, tuple[float, PortfolioFile]] = {}


def _portfolio() -> PortfolioFile:
    """Load the configured file, reusing the parsed tree until the file changes on disk."""
    path = os.environ.get("PP_FILE")
    if not path:
        raise RuntimeError(
            "Environment variable PP_FILE is not set. Point it at your Portfolio Performance XML file."
        )
    p = Path(path).expanduser().resolve()
    mtime = p.stat().st_mtime
    cached = _pf_cache.get(str(p))
    if cached and cached[0] == mtime:
        return cached[1]
    pf = PortfolioFile(p)
    _pf_cache[str(p)] = (mtime, pf)
    return pf


# ---------- JSON helpers ----------
def _money(d: Decimal | None) -> float | None:
    """Render Decimal money values as float for JSON. Two decimals is enough for the LLM."""
    if d is None:
        return None
    return float(d.quantize(Decimal("0.01")))


def _shares(d: Decimal | None) -> float | None:
    if d is None:
        return None
    return float(d.quantize(Decimal("0.00000001")))


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _parse_optional_date(value: str | None) -> date | None:
    if not value:
        return None
    return date.fromisoformat(value[:10])


# ---------- Tools ----------
@mcp.tool()
def get_portfolio_summary() -> dict[str, Any]:
    """
    Return a high-level summary of the portfolio file: base currency, file version,
    counts of active securities/accounts/portfolios, and the total market value
    of all current holdings at their latest known prices.
    """
    pf = _portfolio()
    securities = pf.securities(include_retired=False)
    sec_by_uuid = {s.uuid: s for s in pf.securities()}  # include retired for lookup
    holdings = pf.holdings()
    orphans = pf.orphan_balances()

    total_value = Decimal("0")
    unpriced: list[str] = []
    for uuid, shares in holdings.items():
        s = sec_by_uuid.get(uuid)
        if not s or s.latest_price is None:
            unpriced.append(s.name if s else uuid)
            continue
        # Skip FX conversion — note currency mismatch if any.
        total_value += shares * s.latest_price

    return {
        "file": str(pf.path),
        "file_version": pf.version,
        "base_currency": pf.base_currency,
        "active_securities": len(securities),
        "active_accounts": len(pf.accounts(include_retired=False)),
        "active_portfolios": len(pf.portfolios(include_retired=False)),
        "retired_accounts": [a.name for a in pf.accounts(include_retired=True) if a.is_retired],
        "retired_portfolios": [p.name for p in pf.portfolios(include_retired=True) if p.is_retired],
        "open_positions": len(holdings),
        "total_market_value": _money(total_value),
        "valuation_caveat": (
            "Total is the simple sum of shares × latest price per security. "
            "It does NOT convert currencies — positions held in non-base currencies "
            "are summed in their native currency. Securities without a known price "
            "are listed in 'unpriced_positions' and excluded. By default, retired "
            "accounts and depots are excluded from breakdowns; pass include_retired=True "
            "on the relevant tool to include them."
        ),
        "unpriced_positions": unpriced,
        "orphan_balances_note": (
            f"{len(orphans)} securities have a zero-or-negative net balance "
            "(usually sell-only history from before this file's data starts)."
        ) if orphans else None,
    }


@mcp.tool()
def list_securities(include_retired: bool = False) -> list[dict[str, Any]]:
    """
    List all securities (stocks, ETFs, funds, indices) in the portfolio file.

    Args:
        include_retired: If True, also include securities marked as retired
            (typically positions that have been fully sold).
    """
    pf = _portfolio()
    return [
        {
            "uuid": s.uuid,
            "name": s.name,
            "isin": s.isin,
            "wkn": s.wkn,
            "ticker": s.ticker,
            "currency": s.currency,
            "is_retired": s.is_retired,
            "latest_price": _money(s.latest_price),
            "latest_price_date": _iso(s.latest_price_date),
        }
        for s in pf.securities(include_retired=include_retired)
    ]


@mcp.tool()
def list_accounts(include_retired: bool = False) -> list[dict[str, Any]]:
    """List all cash accounts (Verrechnungskonten) in the portfolio file."""
    pf = _portfolio()
    return [
        {
            "uuid": a.uuid,
            "name": a.name,
            "currency": a.currency,
            "is_retired": a.is_retired,
        }
        for a in pf.accounts(include_retired=include_retired)
    ]


@mcp.tool()
def list_portfolios(include_retired: bool = False) -> list[dict[str, Any]]:
    """List all securities depots (Depots) in the portfolio file."""
    pf = _portfolio()
    return [
        {
            "uuid": p.uuid,
            "name": p.name,
            "is_retired": p.is_retired,
            "reference_account_uuid": p.reference_account_uuid,
        }
        for p in pf.portfolios(include_retired=include_retired)
    ]


@mcp.tool()
def get_holdings(
    depot: str | None = None,
    include_retired: bool = False,
) -> dict[str, Any] | list[dict[str, Any]]:
    """
    Get current holdings (open positions) — share counts per security.

    Args:
        depot: Fuzzy substring of a depot name. Omit to sum across all
            active depots.
        include_retired: By default, retired depots are excluded from
            fuzzy matching. Set to True to look up historical depots
            (e.g. closed Flatex "ETF Weltportfolio" or "Wertpapierdepot").

    Returns one entry per security with non-zero balance, with the current
    market value at the latest known price (in the security's own currency —
    no FX conversion).

    On an ambiguous or unknown depot name, returns an `ambiguous` / `no_match`
    object instead of holdings, so the LLM can pick the right depot.
    """
    pf = _portfolio()

    portfolio_uuid: str | None = None
    if depot:
        matches = pf.find_portfolios_by_name(depot, include_retired=include_retired)
        if not matches:
            wider = pf.find_portfolios_by_name(depot, include_retired=True)
            if wider:
                return {
                    "no_match": f"{depot!r} only matches retired depots.",
                    "retired_candidates": [{"name": p.name, "uuid": p.uuid} for p in wider],
                    "hint": "Pass include_retired=True to include them.",
                }
            return {
                "no_match": f"No depot name contains {depot!r}.",
                "available_depots": [p.name for p in pf.portfolios(include_retired=False)],
            }
        if len(matches) > 1:
            return {
                "ambiguous": f"{depot!r} matches multiple depots — please pick one.",
                "candidates": [
                    {"name": p.name, "uuid": p.uuid, "is_retired": p.is_retired}
                    for p in matches
                ],
            }
        portfolio_uuid = matches[0].uuid

    sec_by_uuid = {s.uuid: s for s in pf.securities()}
    holdings = pf.holdings(portfolio_uuid=portfolio_uuid)
    rows: list[dict[str, Any]] = []
    for uuid, shares in holdings.items():
        s = sec_by_uuid.get(uuid)
        market_value: Decimal | None = None
        if s and s.latest_price is not None:
            market_value = shares * s.latest_price
        rows.append({
            "security_uuid": uuid,
            "security_name": s.name if s else "(unknown)",
            "isin": s.isin if s else None,
            "ticker": s.ticker if s else None,
            "shares": _shares(shares),
            "currency": s.currency if s else None,
            "latest_price": _money(s.latest_price) if s else None,
            "latest_price_date": _iso(s.latest_price_date) if s else None,
            "market_value": _money(market_value),
        })
    rows.sort(key=lambda r: -(r["market_value"] or 0))
    return rows


@mcp.tool()
def get_transactions(
    security_uuid: str | None = None,
    portfolio_uuid: str | None = None,
    account_uuid: str | None = None,
    types: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """
    Get transactions from accounts and portfolios.

    Args:
        security_uuid: Filter to one security.
        portfolio_uuid: Filter to one depot (only affects portfolio-side transactions).
        account_uuid: Filter to one account (only affects account-side transactions).
        types: Filter by transaction type. Common values:
            Portfolio side: BUY, SELL, DELIVERY_INBOUND, DELIVERY_OUTBOUND, TRANSFER_IN, TRANSFER_OUT
            Account side:   DEPOSIT, REMOVAL, DIVIDENDS, INTEREST, FEES, TAX_REFUND, BUY, SELL
        since: Inclusive lower bound on transaction date, ISO format (YYYY-MM-DD).
        until: Inclusive upper bound on transaction date, ISO format.
        limit: Maximum rows to return (defaults to 200; chronological, newest first).

    Returns a dict with separate `portfolio_transactions` and `account_transactions`
    lists. Note: a BUY appears in BOTH because PP records the share movement on
    the portfolio side and the cash movement on the account side.
    """
    pf = _portfolio()
    sec_by_uuid = {s.uuid: s for s in pf.securities()}
    type_filter = tuple(types) if types else None
    since_d = _parse_optional_date(since)
    until_d = _parse_optional_date(until)

    pf_txs = list(pf.portfolio_transactions(
        portfolio_uuid=portfolio_uuid,
        security_uuid=security_uuid,
        types=type_filter,
        since=since_d,
        until=until_d,
    ))
    pf_txs.sort(key=lambda t: t.date, reverse=True)

    acc_txs = list(pf.account_transactions(
        account_uuid=account_uuid,
        types=type_filter,
        since=since_d,
        until=until_d,
    ))
    if security_uuid:
        acc_txs = [t for t in acc_txs if t.security_uuid == security_uuid]
    acc_txs.sort(key=lambda t: t.date, reverse=True)

    return {
        "portfolio_transactions": [
            {
                "uuid": t.uuid,
                "date": _iso(t.date),
                "type": t.type,
                "portfolio_uuid": t.portfolio_uuid,
                "security_uuid": t.security_uuid,
                "security_name": (sec_by_uuid.get(t.security_uuid).name if sec_by_uuid.get(t.security_uuid) else None),
                "shares": _shares(t.shares),
                "amount": _money(t.amount),
                "currency": t.currency,
                "fees": _money(t.fees),
                "taxes": _money(t.taxes),
                "note": t.note,
                "source": t.source,
            }
            for t in pf_txs[:limit]
        ],
        "account_transactions": [
            {
                "uuid": t.uuid,
                "date": _iso(t.date),
                "type": t.type,
                "account_uuid": t.account_uuid,
                "security_uuid": t.security_uuid,
                "security_name": (sec_by_uuid.get(t.security_uuid).name if t.security_uuid and sec_by_uuid.get(t.security_uuid) else None),
                "amount": _money(t.amount),
                "currency": t.currency,
                "note": t.note,
                "source": t.source,
            }
            for t in acc_txs[:limit]
        ],
        "truncated_portfolio": len(pf_txs) > limit,
        "truncated_account": len(acc_txs) > limit,
        "total_portfolio_matches": len(pf_txs),
        "total_account_matches": len(acc_txs),
    }


@mcp.tool()
def get_dividends_summary(
    year: int | None = None,
    depot: str | None = None,
    account: str | None = None,
    include_retired: bool = False,
) -> dict[str, Any]:
    """
    Aggregate received dividends, optionally restricted to a year, a depot,
    or an account.

    Args:
        year: If set, only count dividends booked in that calendar year.
        depot: Fuzzy substring of a depot name. Dividends are booked on
            cash accounts in Portfolio Performance, so this is resolved via
            the depot's reference account. If the depot's reference account
            is shared with another depot (e.g. "Depot von Max" and
            "Marcel Depot Consorsbank" share "Marcel Consors-Verrechnungskonto"),
            the dividends cannot be split unambiguously between them; the
            response notes this and returns the joint total.
        account: Fuzzy substring of a cash account name. Use this if you
            want the raw account-side sum (and don't care about depot
            grouping).
        include_retired: By default, retired accounts and depots are
            excluded from the unfiltered aggregation and from fuzzy
            matching. Set to True to look at historical accounts
            (e.g. closed Flatex / DAB).

    Behaviour:
        - Both `depot` and `account` omitted → return totals across every
          *active* account, with a per-account-and-per-depot breakdown.
        - Fuzzy match with one hit → use it.
        - Fuzzy match with multiple hits → return an `ambiguous` response
          listing candidates so the LLM (and ultimately the user) can pick.
        - No hits → return `no_match` with the available names.
    """
    pf = _portfolio()
    sec_by_uuid = {s.uuid: s for s in pf.securities()}
    since = date(year, 1, 1) if year else None
    until = date(year, 12, 31) if year else None

    # Resolve filters
    target_account_uuids: list[str] | None = None
    filter_description: str | None = None

    if depot and account:
        return {"error": "Pass either `depot` or `account`, not both."}

    if depot:
        matches = pf.find_portfolios_by_name(depot, include_retired=include_retired)
        if not matches:
            # If they typed a depot we don't see and include_retired wasn't on,
            # check if widening would find something — and tell them so.
            wider = pf.find_portfolios_by_name(depot, include_retired=True)
            if wider:
                return {
                    "no_match": f"{depot!r} only matches retired depots.",
                    "retired_candidates": [{"name": p.name, "uuid": p.uuid} for p in wider],
                    "hint": "Pass include_retired=True to include them.",
                }
            return {
                "no_match": f"No depot name contains {depot!r}.",
                "available_depots": [p.name for p in pf.portfolios(include_retired=False)],
            }
        if len(matches) > 1:
            return {
                "ambiguous": f"{depot!r} matches multiple depots — please pick one.",
                "candidates": [
                    {"name": p.name, "uuid": p.uuid, "is_retired": p.is_retired}
                    for p in matches
                ],
            }
        depot_obj = matches[0]
        if not depot_obj.reference_account_uuid:
            return {"error": f"Depot {depot_obj.name!r} has no reference account; cannot attribute dividends."}
        target_account_uuids = [depot_obj.reference_account_uuid]
        # Note when the reference account is shared with active depots
        sharing_depots = [
            d for d in pf.depots_sharing_account(depot_obj.reference_account_uuid)
            if d.uuid != depot_obj.uuid and (not d.is_retired or include_retired)
        ]
        if sharing_depots:
            filter_description = (
                f"depot {depot_obj.name!r} (via reference account; SHARED with: "
                f"{[d.name for d in sharing_depots]} — totals cannot be split unambiguously)"
            )
        else:
            filter_description = f"depot {depot_obj.name!r}"

    elif account:
        matches = pf.find_accounts_by_name(account, include_retired=include_retired)
        if not matches:
            wider = pf.find_accounts_by_name(account, include_retired=True)
            if wider:
                return {
                    "no_match": f"{account!r} only matches retired accounts.",
                    "retired_candidates": [{"name": a.name, "uuid": a.uuid} for a in wider],
                    "hint": "Pass include_retired=True to include them.",
                }
            return {
                "no_match": f"No account name contains {account!r}.",
                "available_accounts": [a.name for a in pf.accounts(include_retired=False)],
            }
        if len(matches) > 1:
            return {
                "ambiguous": f"{account!r} matches multiple accounts — please pick one.",
                "candidates": [
                    {"name": a.name, "uuid": a.uuid, "is_retired": a.is_retired}
                    for a in matches
                ],
            }
        account_obj = matches[0]
        target_account_uuids = [account_obj.uuid]
        filter_description = f"account {account_obj.name!r}"

    # Collect dividends
    if target_account_uuids:
        txs = []
        for uuid in target_account_uuids:
            txs.extend(pf.account_transactions(
                account_uuid=uuid, types=("DIVIDENDS",), since=since, until=until,
            ))
    else:
        # Unfiltered case: exclude retired accounts unless explicitly asked
        txs = list(pf.account_transactions(types=("DIVIDENDS",), since=since, until=until))
        if not include_retired:
            retired_uuids = {a.uuid for a in pf.accounts(include_retired=True) if a.is_retired}
            txs = [t for t in txs if t.account_uuid not in retired_uuids]

    # Aggregate per security
    by_sec: dict[str, dict[str, Any]] = {}
    grand_total: dict[str, Decimal] = {}
    for tx in txs:
        s = sec_by_uuid.get(tx.security_uuid) if tx.security_uuid else None
        key = tx.security_uuid or "(unknown)"
        entry = by_sec.setdefault(key, {
            "security_uuid": tx.security_uuid,
            "security_name": s.name if s else "(unknown)",
            "isin": s.isin if s else None,
            "totals_by_currency": {},
            "payment_count": 0,
        })
        entry["payment_count"] += 1
        prev = Decimal(str(entry["totals_by_currency"].get(tx.currency, "0")))
        entry["totals_by_currency"][tx.currency] = prev + tx.amount
        grand_total[tx.currency] = grand_total.get(tx.currency, Decimal("0")) + tx.amount

    # Normalize Decimal -> float
    for v in by_sec.values():
        v["totals_by_currency"] = {c: _money(amt) for c, amt in v["totals_by_currency"].items()}
    rows = sorted(by_sec.values(), key=lambda r: -(r["totals_by_currency"].get(pf.base_currency) or 0))

    result: dict[str, Any] = {
        "year": year,
        "filter": filter_description,
        "include_retired": include_retired,
        "payment_count": len(txs),
        "totals_by_currency": {c: _money(a) for c, a in grand_total.items()},
        "by_security": rows,
    }

    # Per-account and per-depot breakdown only when no filter is active
    if target_account_uuids is None:
        acc_by_uuid = {a.uuid: a.name for a in pf.accounts(include_retired=True)}
        retired_acc_uuids = {a.uuid for a in pf.accounts(include_retired=True) if a.is_retired}
        per_account: dict[str, Decimal] = {}
        for tx in txs:
            per_account[tx.account_uuid] = per_account.get(tx.account_uuid, Decimal("0")) + tx.amount
        result["by_account"] = [
            {
                "account": acc_by_uuid.get(uuid, "(unknown)"),
                "account_uuid": uuid,
                "is_retired": uuid in retired_acc_uuids,
                "total": _money(total),
            }
            for uuid, total in sorted(per_account.items(), key=lambda x: -x[1])
        ]
        # Depot view (using referenceAccount); skip retired depots by default
        depot_rows: list[dict[str, Any]] = []
        seen_acc: set[str] = set()
        for p in pf.portfolios(include_retired=include_retired):
            if not p.reference_account_uuid or p.reference_account_uuid in seen_acc:
                continue
            total = per_account.get(p.reference_account_uuid)
            if not total:
                continue
            sharing = [
                d for d in pf.depots_sharing_account(p.reference_account_uuid)
                if include_retired or not d.is_retired
            ]
            depot_rows.append({
                "depots": [d.name for d in sharing],
                "reference_account": acc_by_uuid.get(p.reference_account_uuid, "(?)"),
                "total": _money(total),
                "note": "These depots share one reference account; the dividend total cannot be split between them." if len(sharing) > 1 else None,
            })
            seen_acc.add(p.reference_account_uuid)
        result["by_depot_group"] = sorted(depot_rows, key=lambda r: -(r["total"] or 0))

    return result


@mcp.tool()
def get_asset_allocation(taxonomy_name: str) -> dict[str, Any]:
    """
    Compute current allocation by a taxonomy (classification scheme).

    Args:
        taxonomy_name: Name of the taxonomy as defined in Portfolio Performance.
            Typical German PP defaults: "Asset Classes", "Asset Allocation",
            "Regionen", "Branchen (GICS)".

    For each category, returns the sum of (current shares × latest price × weight)
    of all securities classified into it. Securities can be split across multiple
    categories with weights (e.g. an MSCI World ETF 70% Industrieländer / 30% Schwellenländer).

    Note: this is the LATEST-PRICE valuation. No FX conversion. Cash account
    classifications use a placeholder of 0 since cash balances aren't tracked
    here (you'd need balance computation from account transactions for that).
    """
    pf = _portfolio()
    sec_by_uuid = {s.uuid: s for s in pf.securities()}
    holdings = pf.holdings()

    # Per-security market value in security's currency
    security_value: dict[str, tuple[Decimal, str]] = {}
    for uuid, shares in holdings.items():
        s = sec_by_uuid.get(uuid)
        if not s or s.latest_price is None:
            continue
        security_value[uuid] = (shares * s.latest_price, s.currency)

    target_tax = None
    for t in pf.taxonomies():
        if t.name == taxonomy_name:
            target_tax = t
            break
    if target_tax is None:
        return {
            "error": f"Taxonomy {taxonomy_name!r} not found.",
            "available": [t.name for t in pf.taxonomies()],
        }

    # Accumulate per-category totals (per currency, since no FX)
    by_category: list[dict[str, Any]] = []
    for cat in target_tax.categories:
        totals: dict[str, Decimal] = {}
        contributing = 0
        for a in cat.assignments:
            if a.vehicle_class != "security":
                continue
            val = security_value.get(a.vehicle_uuid)
            if val is None:
                continue
            value, currency = val
            weighted = value * a.weight_pct / Decimal("100")
            totals[currency] = totals.get(currency, Decimal("0")) + weighted
            contributing += 1
        if totals:
            by_category.append({
                "path": " / ".join(cat.path),
                "name": cat.name,
                "color": cat.color,
                "totals_by_currency": {c: _money(a) for c, a in totals.items()},
                "contributing_securities": contributing,
            })

    # Sort by base-currency value descending
    def _sk(r: dict[str, Any]) -> float:
        return -(r["totals_by_currency"].get(pf.base_currency) or 0)
    by_category.sort(key=_sk)

    return {
        "taxonomy": taxonomy_name,
        "categories": by_category,
        "note": "Values are simple latest-price × shares × weight. No FX conversion. Only securities are aggregated (accounts excluded).",
    }


@mcp.tool()
def get_price_history(security_uuid: str, since: str | None = None, limit: int = 500) -> dict[str, Any]:
    """
    Return historical price points for a security.

    Args:
        security_uuid: UUID of the security (get one from list_securities).
        since: ISO date — earliest date to include (default: all history).
        limit: Max points returned. If the full history exceeds this, the
            response is downsampled to roughly `limit` evenly-spaced points
            so the LLM still sees the overall shape.
    """
    pf = _portfolio()
    s = pf.security(security_uuid)
    if s is None:
        return {"error": f"Security {security_uuid!r} not found."}
    since_d = _parse_optional_date(since)
    points = pf.price_history(security_uuid, since=since_d)
    total = len(points)
    sampled = points
    if total > limit:
        step = total / limit
        sampled = [points[int(i * step)] for i in range(limit)]
    return {
        "security_uuid": security_uuid,
        "security_name": s.name,
        "currency": s.currency,
        "total_points": total,
        "returned_points": len(sampled),
        "downsampled": total > limit,
        "prices": [{"date": _iso(d), "price": _money(p)} for d, p in sampled],
    }


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
