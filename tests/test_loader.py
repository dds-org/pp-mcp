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
Sanity tests for the loader against the user's real file.

Run with: PP_FILE=/path/to/file.xml python -m unittest tests.test_loader
"""
from __future__ import annotations

import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path

# Allow running from project root without install
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from pp_mcp.loader import PortfolioFile


FILE = os.environ.get(
    "PP_FILE",
    "/mnt/user-data/uploads/Portfolio_Performance_Marcel_portfolio.xml",
)


class LoaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pf = PortfolioFile(FILE)

    def test_metadata(self) -> None:
        self.assertGreater(self.pf.version, 0)
        self.assertEqual(self.pf.base_currency, "EUR")

    def test_securities_count_sane(self) -> None:
        active = self.pf.securities(include_retired=False)
        all_secs = self.pf.securities(include_retired=True)
        self.assertGreaterEqual(len(active), 1)
        self.assertGreaterEqual(len(all_secs), len(active))

    def test_security_prices_have_sensible_magnitude(self) -> None:
        # Pick any security with a latest price and assert it's between 0.01 and 100000.
        # This catches scaling-factor mistakes (off by 1e8 would be huge or tiny).
        for s in self.pf.securities():
            if s.latest_price is None:
                continue
            self.assertGreater(s.latest_price, Decimal("0.001"), s.name)
            self.assertLess(s.latest_price, Decimal("100000"), s.name)

    def test_holdings_are_positive_shares(self) -> None:
        holdings = self.pf.holdings()
        self.assertGreater(len(holdings), 0, "Expected at least one open position")
        for uuid, shares in holdings.items():
            # No negative balances after dedup
            self.assertGreater(shares, Decimal("0"), f"Security {uuid} balance went negative: {shares}")

    def test_no_unresolved_references_break_iteration(self) -> None:
        # Just iterate everything — a broken reference would raise.
        list(self.pf.account_transactions())
        list(self.pf.portfolio_transactions())

    def test_buy_transaction_has_security_link(self) -> None:
        buys = list(self.pf.portfolio_transactions(types=("BUY",)))
        self.assertGreater(len(buys), 0)
        for b in buys:
            self.assertTrue(b.security_uuid, f"BUY without security: {b}")
            self.assertGreater(b.shares, 0, f"BUY with 0 shares: {b}")

    def test_taxonomies_have_assignments(self) -> None:
        taxonomies = self.pf.taxonomies()
        self.assertGreater(len(taxonomies), 0)
        # At least one taxonomy should classify at least one security
        total_assignments = sum(
            len(cat.assignments) for t in taxonomies for cat in t.categories
        )
        self.assertGreater(total_assignments, 0)

    def test_no_root_node_leak_in_taxonomies(self) -> None:
        for t in self.pf.taxonomies():
            for cat in t.categories:
                # The synthetic root wrapper would produce a category whose
                # name matches the taxonomy name with an empty path or self-named path.
                self.assertNotEqual(cat.path, (t.name,), f"Root leaked into {t.name}")

    def test_marcel_2024_dividends_match_pp(self) -> None:
        """
        Regression test for the bug where account-transactions hiding inside
        crossEntry chains were missed, and where account-shaped elements
        with non-<account> tag names (referenceAccount, accountTo) were not
        indexed. Expected totals come straight from Portfolio Performance.
        """
        marcel = [p for p in self.pf.portfolios() if p.name == "Marcel Depot Consorsbank"]
        self.assertEqual(len(marcel), 1)
        depot = marcel[0]
        self.assertIsNotNone(depot.reference_account_uuid)
        from datetime import date as _d
        divs_2024 = list(self.pf.account_transactions(
            account_uuid=depot.reference_account_uuid,
            types=("DIVIDENDS",),
            since=_d(2024, 1, 1), until=_d(2024, 12, 31),
        ))
        total_2024 = sum((t.amount for t in divs_2024), Decimal("0"))
        self.assertEqual(total_2024, Decimal("2070.82"), "2024 dividends for Marcel must match PP")

        divs_2025 = list(self.pf.account_transactions(
            account_uuid=depot.reference_account_uuid,
            types=("DIVIDENDS",),
            since=_d(2025, 1, 1), until=_d(2025, 12, 31),
        ))
        total_2025 = sum((t.amount for t in divs_2025), Decimal("0"))
        self.assertEqual(total_2025, Decimal("2390.74"), "2025 dividends for Marcel must match PP")

    def test_accounts_include_referenceaccount_tagged_ones(self) -> None:
        """The cash accounts only mentioned as <referenceAccount> must still be indexed."""
        names = {a.name for a in self.pf.accounts()}
        # These three were missed by the old loader because they only ever
        # appear with a non-<account> tag in this file:
        for required in ("Marcel Consors-Verrechnungskonto",
                         "Commerzbank Girokonto",
                         "Flatex Cashkonto"):
            self.assertIn(required, names)

    def test_fuzzy_excludes_retired_by_default(self) -> None:
        """Fuzzy search for 'Flatex' (retired) should yield nothing without include_retired."""
        active_hits = self.pf.find_portfolios_by_name("ETF Welt")
        self.assertEqual(active_hits, [], "Retired depot should not match by default")
        wider = self.pf.find_portfolios_by_name("ETF Welt", include_retired=True)
        self.assertEqual(len(wider), 1)
        self.assertEqual(wider[0].name, "ETF Weltportfolio")
        self.assertTrue(wider[0].is_retired)

    def test_every_account_transaction_has_an_attributable_account(self) -> None:
        """
        After the dual-strategy walker fix, no transaction should be orphaned —
        either it lives directly under an account's <transactions> list, or
        it's the cash leg of a crossEntry whose partner portfolio carries a
        referenceAccount.
        """
        orphans = [t for t in self.pf.account_transactions() if not t.account_uuid]
        self.assertEqual(orphans, [], f"{len(orphans)} account-transactions have no owning account")

    def test_find_security_by_isin(self) -> None:
        """find_securities should match ISIN as well as name and ticker."""
        hits = self.pf.find_securities("DE000BASF111")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].name, "BASF SE")

    def test_cash_balance_arithmetic(self) -> None:
        """
        Cash balance must equal sum(inflows) − sum(outflows) for every
        account, with the documented sign conventions.
        """
        INFLOW = {"DEPOSIT", "DIVIDENDS", "INTEREST", "SELL", "TAX_REFUND", "TRANSFER_IN"}
        OUTFLOW = {"REMOVAL", "BUY", "FEES", "TAXES", "TRANSFER_OUT"}
        for a in self.pf.accounts():
            inflow = Decimal("0")
            outflow = Decimal("0")
            for tx in self.pf.account_transactions(account_uuid=a.uuid):
                if tx.type in INFLOW:
                    inflow += tx.amount
                elif tx.type in OUTFLOW:
                    outflow += tx.amount
            expected = inflow - outflow
            actual = self.pf.cash_balance(a.uuid)
            self.assertEqual(actual, expected, f"Cash balance mismatch on {a.name}")

    def test_marcel_cash_balance_matches_pp(self) -> None:
        """
        Regression test pinning Marcel's Consors cash balance to the value
        Portfolio Performance itself reports. This catches misattribution
        of cross-entry cash legs: prior to using accounts' own <transactions>
        lists as the source of truth, this came out as -1881.19 EUR.
        """
        marcel = [a for a in self.pf.accounts() if "Marcel Consors" in a.name]
        self.assertEqual(len(marcel), 1)
        self.assertEqual(
            self.pf.cash_balance(marcel[0].uuid),
            Decimal("2179.49"),
            "Marcel cash balance must equal Portfolio Performance's value",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
