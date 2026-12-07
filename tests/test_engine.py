import csv
import io
import json
import time
import unittest
from pathlib import Path

from reconcile.demo import demo, score_benchmark
from reconcile.engine import MAX_CSV_BYTES, export_csv, money, parse_csv, reconcile


def edit(text, **changes):
    rows = list(csv.DictReader(io.StringIO(text)))
    for k, v in changes.items():
        rows[0][k] = v
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=rows[0])
    w.writeheader()
    w.writerows(rows)
    return out.getvalue()


def edit_record(text, record_id, **changes):
    rows = list(csv.DictReader(io.StringIO(text)))
    row = next(row for row in rows if row["id"] == record_id)
    row.update(changes)
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=rows[0])
    w.writeheader()
    w.writerows(rows)
    return out.getvalue()


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.d, self.truth = demo()

    def run_engine(self):
        return reconcile(**{k + "_csv": v for k, v in self.d.items()})

    def test_fixture_truth(self):
        r = self.run_engine()
        actual = {b: g["status"] for g in r["groups"] for b in g["bank_ids"]}
        for t in self.truth:
            self.assertEqual(
                actual.get(t["bank_id"], "UNALLOCATED"), t["expected_status"], t
            )

    def test_fixture_allocation_matches_truth(self):
        score = score_benchmark(self.run_engine(), self.truth)
        self.assertEqual(score["mismatches"], [])
        self.assertEqual(score["correct"], score["records"])

    def test_bank_posting_without_statement_link_is_reported(self):
        rows = list(csv.DictReader(io.StringIO(self.d["journal"])))
        entry = next(r["entry_id"] for r in rows if r["account"] == "BANK" and r["bank_id"])
        # The same cash receipt posted a second time under a new entry, without a bank link.
        repost = [
            dict(r, id=f"{r['id']}-RP", entry_id=f"{entry}-RP", bank_id="")
            for r in rows
            if r["entry_id"] == entry
        ]
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows + repost)
        self.d["journal"] = out.getvalue()

        result = self.run_engine()
        unlinked = [i for i in result["issues"] if i["code"] == "UNLINKED_BANK_POSTING"]
        bank_line = next(r["id"] for r in repost if r["account"] == "BANK")
        self.assertEqual([i["ids"] for i in unlinked], [[bank_line]])
        self.assertIn(f"{entry}-RP", unlinked[0]["detail"])

    def test_demo_has_no_unlinked_bank_postings(self):
        codes = {i["code"] for i in self.run_engine()["issues"]}
        self.assertNotIn("UNLINKED_BANK_POSTING", codes)

    def test_benchmark_rejects_correct_status_with_wrong_invoice(self):
        r = self.run_engine()
        group = next(g for g in r["groups"] if g["bank_ids"] == ["B001"])
        self.assertEqual(group["status"], "MATCHED")
        group["invoice_ids"] = ["INV-002"]  # status unchanged, allocation wrong
        score = score_benchmark(r, self.truth)
        self.assertEqual(score["status_correct"], score["records"])
        self.assertEqual(score["allocation_correct"], score["records"] - 1)
        self.assertEqual(score["correct"], score["records"] - 1)
        self.assertEqual(score["mismatches"][0]["bank_id"], "B001")
        self.assertEqual(score["mismatches"][0]["invoice_ids"], ["INV-002"])

    def test_benchmark_rejects_missing_allocation(self):
        r = self.run_engine()
        r["groups"] = [g for g in r["groups"] if g["bank_ids"] != ["B043"]]
        score = score_benchmark(r, self.truth)
        [miss] = score["mismatches"]
        self.assertEqual(miss["status"], "UNALLOCATED")
        self.assertEqual(miss["expected_invoice_ids"], ["BATCH-A", "BATCH-B"])

    def test_committed_truth_file_matches_fixture(self):
        committed = json.loads(
            (Path(__file__).resolve().parents[1] / "data/demo/truth.json").read_text()
        )
        self.assertEqual(committed, self.truth)

    def test_no_record_reuse(self):
        r = self.run_engine()
        for k in ("bank_ids", "invoice_ids"):
            ids = [x for g in r["groups"] for x in g[k]]
            self.assertEqual(len(ids), len(set(ids)))

    def test_determinism(self):
        self.assertEqual(self.run_engine(), self.run_engine())

    def test_split_batch(self):
        shapes = [
            g["shape"] for g in self.run_engine()["groups"] if g["status"] == "MATCHED"
        ]
        self.assertIn("2:1", shapes)
        self.assertIn("1:2", shapes)

    def test_fees_review(self):
        g = next(g for g in self.run_engine()["groups"] if "B044" in g["bank_ids"])
        self.assertIn("FEE_EXPLAINS_DIFFERENCE", g["flags"])
        self.assertEqual(g["status"], "REVIEW")

    def test_detached_fee_never_explains_difference(self):
        self.d["journal"] = edit_record(
            self.d["journal"], "B044C", entry_id="DETACHED"
        )
        g = next(g for g in self.run_engine()["groups"] if "B044" in g["bank_ids"])
        self.assertNotIn("FEE_EXPLAINS_DIFFERENCE", g["flags"])
        self.assertIn("LEDGER_MISMATCH", g["flags"])

    def test_currency_never_net(self):
        self.d["bank"] = edit(self.d["bank"], currency="EUR")
        g = self.run_engine()["groups"][0]
        self.assertIsNone(g["difference"])
        self.assertIn("CURRENCY_CONFLICT", g["flags"])

    def test_party_conflict(self):
        self.d["bank"] = edit(self.d["bank"], party="OTHER")
        self.assertIn("PARTY_CONFLICT", self.run_engine()["groups"][0]["flags"])

    def test_date_window(self):
        self.d["bank"] = edit(self.d["bank"], date="2025-01-01")
        self.assertIn("DATE_WINDOW", self.run_engine()["groups"][0]["flags"])

    def test_invalid_money(self):
        for x in ("NaN", "Infinity", "1.001", "bad", "1000000000001"):
            with self.assertRaises(ValueError):
                money(x)

    def test_cents_exact(self):
        self.assertEqual(money("0.29"), 29)

    def test_zero_value_journal_line_rejected(self):
        journal = edit_record(self.d["journal"], "B001A", debit="0", credit="0")
        with self.assertRaisesRegex(ValueError, "exactly one positive"):
            parse_csv(journal, "journal")

    def test_invalid_date(self):
        with self.assertRaises(ValueError):
            parse_csv(edit(self.d["bank"], date="2026-02-30"), "bank")

    def test_non_canonical_iso_dates_are_rejected(self):
        # Python 3.11+ fromisoformat accepts these, but duplicate detection compares the
        # date text: a re-keyed copy dated 20260105 escaped DUPLICATE_SUSPECT.
        for value in ("20260105", "2026-W02-1", "2026-005", "2026-01-05T00:00", "２０２６-01-05"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
                parse_csv(edit(self.d["bank"], date=value), "bank")

    def test_reformatted_duplicate_bank_row_cannot_bypass_quarantine(self):
        rows = list(csv.DictReader(io.StringIO(self.d["bank"])))
        copy = dict(rows[0], id=rows[0]["id"] + "-DUP", date=rows[0]["date"].replace("-", ""))
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows + [copy])
        self.d["bank"] = out.getvalue()
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            self.run_engine()

    def test_equal_lines_in_one_entry_are_not_duplicates(self):
        # One receipt clearing two equal invoices posts two identical AR credits in the
        # same entry. Those lines were quarantined as duplicates, which forced a valid
        # split payment into LEDGER_MISMATCH review.
        bank = (
            "id,date,party,currency,amount,reference,description\n"
            "B1,2026-01-10,Acme,TRY,200.00,I1;I2,two invoices\n"
        )
        invoices = (
            "id,date,party,currency,amount,description\n"
            "I1,2026-01-01,Acme,TRY,100.00,January fee\n"
            "I2,2026-01-02,Acme,TRY,100.00,February fee\n"
        )
        journal = (
            "id,entry_id,date,bank_id,account,currency,debit,credit\n"
            "J1,E1,2026-01-10,B1,BANK,TRY,200.00,0\n"
            "J2,E1,2026-01-10,B1,AR,TRY,0,100.00\n"
            "J3,E1,2026-01-10,B1,AR,TRY,0,100.00\n"
        )
        r = reconcile(bank, invoices, journal)
        self.assertEqual([g["status"] for g in r["groups"]], ["MATCHED"])
        self.assertEqual(r["issues"], [])

    def test_fully_repeated_journal_entry_is_quarantined(self):
        bank = (
            "id,date,party,currency,amount,reference,description\n"
            "B1,2026-01-10,Acme,TRY,100.00,I1,payment\n"
        )
        invoices = (
            "id,date,party,currency,amount,description\n"
            "I1,2026-01-01,Acme,TRY,100.00,January fee\n"
        )
        journal = (
            "id,entry_id,date,bank_id,account,currency,debit,credit\n"
            "J1,E1,2026-01-10,B1,BANK,TRY,100.00,0\n"
            "J2,E1,2026-01-10,B1,AR,TRY,0,100.00\n"
            "J3,E1,2026-01-10,B1,BANK,TRY,100.00,0\n"
            "J4,E1,2026-01-10,B1,AR,TRY,0,100.00\n"
        )
        r = reconcile(bank, invoices, journal)
        duplicates = [i for i in r["issues"] if i["code"] == "DUPLICATE_SUSPECT"]
        self.assertEqual([i["ids"] for i in duplicates], [["J1", "J2", "J3", "J4"]])
        self.assertEqual(r["groups"][0]["status"], "REVIEW")
        self.assertIn("LEDGER_MISMATCH", r["groups"][0]["flags"])

    def test_duplicate_id_rejected(self):
        with self.assertRaises(ValueError):
            parse_csv(self.d["bank"] + self.d["bank"].splitlines()[1] + "\n", "bank")

    def test_bad_schema(self):
        with self.assertRaises(ValueError):
            parse_csv("id,date\na,b", "bank")

    def test_control_characters_are_rejected(self):
        for value in ("ACME\x00Corp", "ACME\x1fCorp", "ACME\u200bCorp", "ACME\u202eCorp"):
            with self.subTest(value=repr(value)), self.assertRaisesRegex(
                ValueError, "control or formatting characters"
            ):
                parse_csv(edit(self.d["bank"], party=value), "bank")

    def test_csv_inputs_have_type_and_size_limits(self):
        with self.assertRaisesRegex(TypeError, "UTF-8 text"):
            parse_csv(b"id,date", "bank")
        with self.assertRaisesRegex(ValueError, "exceeds"):
            parse_csv("x" * (MAX_CSV_BYTES + 1), "bank")
        with self.assertRaisesRegex(ValueError, "Unknown"):
            parse_csv("id\n1", "unknown")

    def test_unbalanced_ledger_blocks_match(self):
        self.d["journal"] = edit(self.d["journal"], debit="1124")
        r = self.run_engine()
        self.assertIn("UNBALANCED_ENTRY", [i["code"] for i in r["issues"]])
        self.assertEqual(r["groups"][0]["status"], "REVIEW")

    def test_cross_date_journal_entry_blocks_match(self):
        rows = list(csv.DictReader(io.StringIO(self.d["journal"])))
        entry_id = rows[0]["entry_id"]
        linked = [row for row in rows if row["entry_id"] == entry_id]
        self.assertGreaterEqual(len(linked), 2)
        self.d["journal"] = edit_record(
            self.d["journal"], linked[-1]["id"], date="2026-08-31"
        )
        result = self.run_engine()
        conflict = next(
            issue for issue in result["issues"] if issue["code"] == "ENTRY_DATE_CONFLICT"
        )
        self.assertEqual(set(conflict["ids"]), {row["id"] for row in linked})
        group = next(group for group in result["groups"] if rows[0]["bank_id"] in group["bank_ids"])
        self.assertEqual(group["status"], "REVIEW")
        self.assertIn("LEDGER_MISMATCH", group["flags"])

    def test_missing_reference_review_only(self):
        g = next(g for g in self.run_engine()["groups"] if "B049" in g["bank_ids"])
        self.assertEqual(g["status"], "REVIEW")

    def test_mixed_bank_links_quarantine_entire_journal_entry(self):
        rows = list(csv.DictReader(io.StringIO(self.d["journal"])))
        entry_id = rows[0]["entry_id"]
        linked = [row for row in rows if row["entry_id"] == entry_id]
        other_bank = next(
            row["id"]
            for row in csv.DictReader(io.StringIO(self.d["bank"]))
            if row["id"] != rows[0]["bank_id"]
        )
        self.d["journal"] = edit_record(
            self.d["journal"], linked[-1]["id"], bank_id=other_bank
        )
        result = self.run_engine()
        conflict = next(
            issue for issue in result["issues"] if issue["code"] == "ENTRY_BANK_CONFLICT"
        )
        self.assertEqual(set(conflict["ids"]), {row["id"] for row in linked})
        group = next(
            group for group in result["groups"] if rows[0]["bank_id"] in group["bank_ids"]
        )
        self.assertEqual(group["status"], "REVIEW")
        self.assertIn("LEDGER_MISMATCH", group["flags"])

    def test_ambiguity_not_allocated(self):
        self.assertNotIn(
            "B050", [b for g in self.run_engine()["groups"] for b in g["bank_ids"]]
        )

    def test_invalid_policy(self):
        with self.assertRaises(ValueError):
            reconcile(
                self.d["bank"], self.d["invoices"], self.d["journal"], tolerance=-1
            )

    def test_unknown_reference(self):
        self.d["bank"] = edit(self.d["bank"], reference="NO-SUCH-INVOICE")
        g = self.run_engine()["groups"][0]
        self.assertIn("UNKNOWN_REFERENCE", g["flags"])

    def test_csv_injection(self):
        r = self.run_engine()
        r["groups"][0]["party"] = "=1+1"
        self.assertIn("'=1+1", export_csv(r))

    def test_empty_valid_files(self):
        d = {k: v.splitlines()[0] + "\n" for k, v in self.d.items()}
        r = reconcile(d["bank"], d["invoices"], d["journal"])
        self.assertEqual(r["groups"], [])

    def test_amount_tolerance(self):
        self.d["invoices"] = edit(self.d["invoices"], amount="1125.01")
        self.assertEqual(self.run_engine()["groups"][0]["status"], "MATCHED")

    def test_negative_payment(self):
        g = next(g for g in self.run_engine()["groups"] if "B052" in g["bank_ids"])
        self.assertEqual(g["status"], "MATCHED")
        self.assertLess(g["bank_amount"], 0)


def scale_inputs(n, chain=False):
    """n bank receipts, invoices and balanced journal entries (2 lines each)."""
    bank = ["id,date,party,currency,amount,reference,description"]
    invoices = ["id,date,party,currency,amount,description"]
    journal = ["id,entry_id,date,bank_id,account,currency,debit,credit"]
    for k in range(n):
        amount = 100 + k % 900
        refs = f"I{k:05}" + (f";I{k + 1:05}" if chain and k + 1 < n else "")
        bank.append(f"B{k:05},2026-09-05,P{k % 50},TRY,{amount},{refs},Receipt {k}")
        invoices.append(f"I{k:05},2026-09-01,P{k % 50},TRY,{amount},Invoice {k}")
        if 2 * k + 1 < n:
            journal.append(f"J{k:05}A,E{k:05},2026-09-05,B{k:05},BANK,TRY,{amount},0")
            journal.append(f"J{k:05}B,E{k:05},2026-09-05,,AR,TRY,0,{amount}")
    return ["\n".join(rows) + "\n" for rows in (bank, invoices, journal)]


class ScaleTest(unittest.TestCase):
    """The documented 10,000-row limit must be usable, not a 45-second request."""

    def test_max_rows_finish_quickly(self):
        bank, invoices, journal = scale_inputs(10_000)
        started = time.perf_counter()
        result = reconcile(bank, invoices, journal)
        elapsed = time.perf_counter() - started
        self.assertEqual(len(result["groups"]), 10_000)
        self.assertEqual(result["summary"]["matched"], 5_000)
        # Linear indexing runs this in about half a second; the previous
        # full-journal scans per bank record took ~45 s on the same machine.
        self.assertLess(elapsed, 10, f"10,000-row reconciliation took {elapsed:.1f}s")

    def test_long_reference_chain_is_one_settlement_group(self):
        # B0 -> I0,I1; B1 -> I1,I2; ... every receipt is connected to the next.
        bank, invoices, journal = scale_inputs(3_000, chain=True)
        result = reconcile(bank, invoices, journal)
        self.assertEqual(len(result["groups"]), 1)
        group = result["groups"][0]
        self.assertEqual(group["shape"], "3000:3000")
        self.assertEqual(group["bank_ids"], sorted(group["bank_ids"]))


if __name__ == "__main__":
    unittest.main()
