import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

_TEST_DB = tempfile.NamedTemporaryFile(prefix="classic-seed-tests-", suffix=".db", delete=False)
_TEST_DB.close()
os.environ.setdefault("DB_PATH", _TEST_DB.name)
os.environ.setdefault("AUTH_SECRET", "local-test-only-auth-secret")
os.environ.setdefault("PHOTON_JWT_SECRET", "local-test-only-photon-secret")

import app as backend  # noqa: E402


class ClassicAutoSeedTests(unittest.TestCase):
    def _panel_with_db(self, setup_rows):
        tmp = tempfile.TemporaryDirectory(prefix="classic-seed-case-")
        self.addCleanup(tmp.cleanup)
        with patch.object(backend, "DB", os.path.join(tmp.name, "test.db")), \
             patch.object(backend, "LOGIN_ONLY", False), \
             patch.object(backend, "ADMIN_PASSWORD", "test-admin-password"):
            backend.init_db()
            with backend.app.app_context():
                conn = backend.db()
                for row in setup_rows:
                    conn.execute(
                        "INSERT INTO tournaments(name,type,status,data,created_at) VALUES (?,?,?,?,?)",
                        row)
                conn.commit()
            client = backend.app.test_client()
            client.post("/painel/login", data={"password": "test-admin-password"}, base_url="https://localhost")
            response = client.get("/painel", base_url="https://localhost")
            self.assertEqual(response.status_code, 200)
            with backend.app.app_context():
                rows = backend.db().execute(
                    "SELECT name,status,data,time,invitation_opens,invitation_closes,registration_opens FROM tournaments ORDER BY id").fetchall()
                return [(r["name"], r["status"], json.loads(r["data"]), r["time"],
                         r["invitation_opens"], r["invitation_closes"], r["registration_opens"]) for r in rows]

    def test_panel_creates_classic_when_only_other_tournaments_exist(self):
        rows = self._panel_with_db([
            ("Torneio de Teste", 0, 5, json.dumps({"marker": "preserve"}), backend.now_iso())
        ])
        self.assertEqual([row[0] for row in rows], ["Torneio de Teste", "Torneio Clássico"])
        self.assertEqual(rows[0][2], {"marker": "preserve"})
        self.assertEqual(rows[1][1], 1)
        self.assertEqual(len(rows[1][2]["maps"]), len(backend.ALL_MAPS))

    def test_seed_payload_has_exact_backbone_regional_requirement_contract(self):
        rows = self._panel_with_db([])
        self.assertEqual(len(rows), 1)
        data = rows[0][2]
        self.assertEqual(rows[0][1], 1)
        self.assertEqual(data["setting"]["RegionServer"], "SA")
        self.assertEqual(data["setting"]["RegionCluster"], "SA")
        start = datetime.fromisoformat(rows[0][3].replace("Z", "+00:00"))
        opens = datetime.fromisoformat(rows[0][4].replace("Z", "+00:00"))
        closes = datetime.fromisoformat(rows[0][5].replace("Z", "+00:00"))
        registration = datetime.fromisoformat(rows[0][6].replace("Z", "+00:00"))
        end = datetime.fromisoformat(data["endAt"].replace("Z", "+00:00"))
        self.assertEqual(opens, registration)
        self.assertLess(opens, start)
        self.assertGreater(start, datetime.now(start.tzinfo))
        self.assertEqual(closes, start + timedelta(hours=24))
        self.assertEqual(end, closes)

        requirements = data["tournament-data"]["invitation-setting"]["requirements"]
        self.assertEqual(requirements["@min-rank"], 0)
        self.assertEqual(
            requirements["custom-requirement"],
            [{"@name": "server_region", "@value": "sa"}],
        )

    def test_panel_does_not_duplicate_or_update_existing_classic(self):
        original_data = {"marker": "existing-classic-must-not-change"}
        rows = self._panel_with_db([
            ("Torneio Clássico", 0, 3, json.dumps(original_data), backend.now_iso())
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "Torneio Clássico")
        self.assertEqual(rows[0][1], 3)
        self.assertEqual(rows[0][2], original_data)

    def test_seed_migrates_legacy_running_classic_once_when_no_one_joined(self):
        tmp = tempfile.TemporaryDirectory(prefix="classic-seed-migration-")
        self.addCleanup(tmp.cleanup)
        with patch.object(backend, "DB", os.path.join(tmp.name, "test.db")), \
             patch.object(backend, "LOGIN_ONLY", False):
            backend.init_db()
            now = datetime.now().astimezone()
            start = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            legacy_data = backend.classic_data("Torneio Clássico", start_at=now - timedelta(hours=1))
            with backend.app.app_context():
                backend.db().execute(
                    "INSERT INTO tournaments(name,type,status,data,time,invitation_opens,"
                    "invitation_closes,registration_opens,is_admin,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    ("Torneio Clássico", 0, 5, json.dumps(legacy_data), start, start,
                     start, start, 1, backend.now_iso()))
                backend.db().commit()

            backend.seed_tournament()
            with backend.app.app_context():
                row = backend.db().execute(
                    "SELECT status,data,time,invitation_opens,registration_opens "
                    "FROM tournaments WHERE name='Torneio Clássico'").fetchone()
                self.assertEqual(row["status"], 1)
                first_start = row["time"]
                self.assertTrue(json.loads(row["data"])["_clientUpcomingVisible"])
                self.assertGreater(backend.parse_panel_datetime(first_start), datetime.now().astimezone())
                self.assertLessEqual(
                    backend.parse_panel_datetime(row["registration_opens"]), datetime.now().astimezone())
            backend.seed_tournament()
            with backend.app.app_context():
                self.assertEqual(backend.db().execute(
                    "SELECT time FROM tournaments WHERE name='Torneio Clássico'").fetchone()[0],
                    first_start)


if __name__ == "__main__":
    unittest.main()
