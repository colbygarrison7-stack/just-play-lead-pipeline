"""Unit tests for ICP filtering, strict email validation, and Google Sheets deduplication."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from bs4 import BeautifulSoup

import config
from filters import evaluate_club, is_conditional_generic_email, is_valid_raw_email
from scraper import LeadRecord, _clean_city_name
from sheets_sync import SheetsSync


class TestICPFilters(unittest.TestCase):
    def test_excludes_mega_club_by_ops_title(self):
        soup = BeautifulSoup(
            """
            <html><title>Metro Elite VBC</title><body>
              <div>Jane Doe - Head Coach <a href="mailto:jane@metroelitevbc.com">jane@metroelitevbc.com</a></div>
              <div>Mark Taylor - Director of Operations</div>
              <p>We field 10 teams across 12U–17U.</p>
            </body></html>
            """,
            "lxml",
        )
        ev = evaluate_club("Metro Elite VBC", "Volleyball", "https://metroelitevbc.com", {"https://metroelitevbc.com": soup})
        self.assertFalse(ev.accepted)
        self.assertIn("director of operations", ev.rejection_reason.lower())

    def test_excludes_mega_club_by_bookkeeper_or_cfo(self):
        for title in ("CFO", "Bookkeeper"):
            soup = BeautifulSoup(
                f"<html><title>Titan Club</title><body><p>Sam Reed, Owner sam@titanclub.org</p><p>Pat Lee - {title}</p><p>We run 8 club teams.</p></body></html>",
                "lxml",
            )
            ev = evaluate_club("Titan Club", "Basketball", "https://titanclub.org", {"https://titanclub.org": soup})
            self.assertFalse(ev.accepted)

    def test_excludes_mega_club_over_30_teams(self):
        soup = BeautifulSoup(
            """
            <html><title>Giant Hoops</title><body>
              <div>Mike Smith, Founder <a href="mailto:mike@gianthoops.org">mike@gianthoops.org</a></div>
              <p>Our club currently fields 35 travel teams.</p>
            </body></html>
            """,
            "lxml",
        )
        ev = evaluate_club("Giant Hoops", "Basketball", "https://gianthoops.org", {"https://gianthoops.org": soup})
        self.assertFalse(ev.accepted)
        self.assertIn("35", ev.rejection_reason)

    def test_excludes_public_school_and_city_rec(self):
        s_school = BeautifulSoup("<html><title>Lincoln High School Athletics</title><body><p>Head Coach Tom Ray tom@lincoln.k12.tx.us</p></body></html>", "lxml")
        ev_school = evaluate_club("Lincoln High School", "Basketball", "https://lincoln.k12.tx.us", {"https://lincoln.k12.tx.us": s_school})
        self.assertFalse(ev_school.accepted)

        s_rec = BeautifulSoup("<html><title>City of Plano Parks & Rec</title><body><p>Head Coach Dan White dan@plano.gov</p></body></html>", "lxml")
        ev_rec = evaluate_club("City of Plano Parks & Rec", "Volleyball", "https://plano.gov", {"https://plano.gov": s_rec})
        self.assertFalse(ev_rec.accepted)

    def test_rejects_unpaired_generic_info_email(self):
        soup = BeautifulSoup(
            """
            <html><title>Summit VBC</title><body>
              <section><h2>Staff</h2><p>Sarah Connor - Club Founder</p></section>
              <footer><p>General inquiries: info@summitvbc.org</p></footer>
              <p>We field 6 teams across 12U, 13U, 14U, 15U, 16U, 17U.</p>
            </body></html>
            """,
            "lxml",
        )
        ev = evaluate_club("Summit VBC", "Volleyball", "https://summitvbc.org", {"https://summitvbc.org": soup})
        self.assertFalse(ev.accepted)

    def test_accepts_generic_info_only_when_paired_with_full_name_in_block(self):
        soup = BeautifulSoup(
            """
            <html><title>Summit VBC</title><body>
              <div class="staff-card">
                <h3>Sarah Connor</h3>
                <p>Club Founder &amp; Head Coach</p>
                <a href="mailto:info@summitvbc.org">info@summitvbc.org</a>
              </div>
              <p>We run 6 competitive teams across 12U-17U. Tryouts on Oct 18, 2026.</p>
            </body></html>
            """,
            "lxml",
        )
        ev = evaluate_club("Summit VBC", "Volleyball", "https://summitvbc.org", {"https://summitvbc.org": soup})
        self.assertTrue(ev.accepted)
        self.assertIsNotNone(ev.contact)
        self.assertEqual(ev.contact.email, "info@summitvbc.org")
        self.assertEqual(ev.contact.first_name, "Sarah")
        self.assertEqual(ev.contact.last_name, "Connor")
        self.assertIn("6 teams", ev.size_note)

    def test_accepts_direct_personal_email_and_extracts_hook(self):
        soup = BeautifulSoup(
            """
            <html><title>Cascade Hoops Club</title><body>
              <div class="coach-card">
                Marcus Allen, Founder &amp; Head Coach — <a href="mailto:mallen@cascadehoops.org">mallen@cascadehoops.org</a>
              </div>
              <p>We run 8 competitive AAU teams across 11U-17U. Fall 2026 tryouts held October 12. Venmo or check accepted for registration fees.</p>
            </body></html>
            """,
            "lxml",
        )
        ev = evaluate_club("Cascade Hoops Club", "Basketball", "https://cascadehoops.org", {"https://cascadehoops.org": soup})
        self.assertTrue(ev.accepted)
        self.assertEqual(ev.contact.email, "mallen@cascadehoops.org")
        self.assertIn("8 teams", ev.size_note)
        self.assertIn("October 12", ev.personalization_hook)

    def test_email_validators(self):
        self.assertTrue(is_valid_raw_email("coach.mike@apexhoops.org"))
        self.assertTrue(is_conditional_generic_email("info@apexhoops.org"))
        self.assertTrue(is_conditional_generic_email("admin@apexhoops.org"))
        self.assertFalse(is_valid_raw_email("noreply@apexhoops.org"))
        self.assertFalse(is_valid_raw_email("logo@2x.png"))
        self.assertFalse(is_valid_raw_email("user@wixpress.com"))

    def test_city_name_sanitization(self):
        self.assertEqual(_clean_city_name("Basketball Camano Island"), "Camano Island")
        self.assertEqual(_clean_city_name("Youth Volleyball Tacoma"), "Tacoma")
        self.assertEqual(_clean_city_name("Cheney"), "Cheney")


class TestSheetsSync(unittest.TestCase):
    def test_deduplication_and_exact_column_mapping(self):
        mock_ws = MagicMock()
        mock_ws.title = "Leads"
        mock_ws.row_values.return_value = list(config.SHEET_HEADERS)
        mock_ws.col_values.return_value = ["Direct Email", "EXISTING@club.org "]

        sync = SheetsSync()
        sync._worksheet = mock_ws
        sync._headers = list(config.SHEET_HEADERS)

        leads = [
            LeadRecord("2026-11-25", "Dup Club", "Volleyball", "Seattle, WA", "Jane", "Doe", "Head Coach", "existing@club.org", "6 teams", "Tryouts Nov 10"),
            LeadRecord("2026-11-25", "Net New Club", "Basketball", "Tacoma, WA", "John", "Smith", "Club Founder", "john@newclub.org", "8 teams", "12U-17U travel"),
            LeadRecord("2026-11-25", "Intra-Batch Dup", "Basketball", "Tacoma, WA", "John", "Smith", "Club Founder", "JOHN@NEWCLUB.ORG", "8 teams", "12U-17U travel"),
        ]
        stats = sync.append_leads(leads)
        self.assertEqual(stats, {"submitted": 3, "skipped_duplicates": 2, "appended": 1})
        rows = mock_ws.append_rows.call_args[0][0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0],
            [
                "2026-11-25",
                "Net New Club",
                "Basketball",
                "Tacoma, WA",
                "John",
                "Smith",
                "Club Founder",
                "john@newclub.org",
                "8 teams",
                "12U-17U travel",
                "Ready to Send",
            ],
        )


if __name__ == "__main__":
    unittest.main()
