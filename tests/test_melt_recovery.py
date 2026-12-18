import gc
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from scale_stub import stable_scale_snapshot

from app import app
from core.database import database_connection, initialize_database


class MeltRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.scale_patch = patch("main_screen.routes.monitor.snapshot", side_effect=stable_scale_snapshot)
        self.scale_patch.start()
        self.addCleanup(self.scale_patch.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.original_path = app.config["DATABASE_PATH"]
        app.config["DATABASE_PATH"] = Path(self.temporary.name) / "test.db"
        initialize_database(app)
        with app.app_context():
            connection = database_connection()
            self.admin_id = connection.execute("SELECT id FROM users WHERE role='admin'").fetchone()[0]
            self.furnaces, self.products = [], []
            for name in ("A", "B"):
                furnace = connection.execute("INSERT INTO product_images (image_name,image_url,stored_filename,captured_at,created_by,created_at,image_type) VALUES (?, '/furnace', ?, '2026-10-09', 'admin', '2026-10-09', 'furnace')", (name, f"furnace-{name}")).lastrowid
                product = connection.execute("INSERT INTO product_images (image_name,image_url,stored_filename,captured_at,created_by,created_at,image_type,furnace_id) VALUES ('Aluminium', '/product', ?, '2026-10-09', 'admin', '2026-10-09', 'product', ?)", (f"product-{name}", furnace)).lastrowid
                self.furnaces.append(furnace)
                self.products.append(product)
            self.operator_id = connection.execute("INSERT INTO users (username,password_hash,role,created_at) VALUES ('operator','unused','user','2026-10-09')").lastrowid
            connection.execute("INSERT INTO user_permissions (user_id,screen) VALUES (?, 'main')", (self.operator_id,))
            connection.commit()
            connection.close()
        self.client = self.new_client(self.admin_id, "admin")
        for index in range(2):
            self.allocate(index)

    def tearDown(self):
        self.client = None
        app.config["DATABASE_PATH"] = self.original_path
        gc.collect()
        self.temporary.cleanup()

    def new_client(self, user_id, username):
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=user_id, username=username)
        return client

    def test_capture_requires_stable_nonzero_current_reading(self):
        payload = {"product_image_id": self.products[0], "furnace_id": self.furnaces[0], "weight": "5"}
        for state in (
            {"scale_connected": False, "weight_stable": False, "weight": ""},
            {"scale_connected": True, "weight_stable": False, "weight": "5"},
            {"scale_connected": True, "weight_stable": True, "weight": "6"},
        ):
            with self.subTest(state=state), patch("main_screen.routes.monitor.snapshot", return_value=state):
                self.assertEqual(self.client.post("/api/weight-captures", json=payload).status_code, 409)
        for weight in ("0", "00000", "0.000", "-0", "-1", "abc5"):
            with self.subTest(weight=weight):
                self.assertEqual(self.client.post("/api/weight-captures", json={**payload, "weight": weight}).status_code, 400)
        self.assertIsNone(self.client.get("/api/melts/unfinished").json["melt"])
        with patch("main_screen.routes.monitor.snapshot", return_value={
                "scale_connected": True, "weight_stable": True, "weight": "00005"}):
            response = self.client.post("/api/weight-captures", json=payload)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["weight"], "00005")

    def capture(self, weight, furnace=0, client=None, **extra):
        response = (client or self.client).post("/api/weight-captures", json={
            "product_image_id": self.products[furnace], "furnace_id": self.furnaces[furnace],
            "weight": str(weight), **extra,
        })
        self.assertEqual(response.status_code, 201, response.json)
        return response.json

    def test_capture_allows_small_live_change_and_saves_latest_weight(self):
        with patch("main_screen.routes.monitor.snapshot", return_value={
                "scale_connected": True, "weight_stable": True, "weight": "5.4"}):
            response = self.client.post("/api/weight-captures", json={
                "product_image_id": self.products[0], "furnace_id": self.furnaces[0], "weight": "5"})
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(response.json["weight"], "5.4")

    def test_fluctuating_capture_checks_latest_weight_against_allocation(self):
        with app.app_context(), database_connection() as connection:
            connection.execute("UPDATE melt_material_limits SET allocated_kg='5.2' WHERE furnace_id=?", (self.furnaces[0],))
        with patch("main_screen.routes.monitor.snapshot", return_value={
                "scale_connected": True, "weight_stable": True, "weight": "5.4"}):
            response = self.client.post("/api/weight-captures", json={
                "product_image_id": self.products[0], "furnace_id": self.furnaces[0], "weight": "5"})
        self.assertEqual(response.status_code, 409, response.json)
        self.assertEqual(response.json["code"], "allocation_exceeded")

    def allocate(self, furnace=0):
        context = self.client.get(f"/api/material-allocations/{self.furnaces[furnace]}").json
        response = self.client.put(f"/api/material-allocations/{self.furnaces[furnace]}", json={
            "melt_number": context["melt_number"],
            "materials": [{"product_image_id": self.products[furnace], "allocated_kg": "10000"}],
        })
        self.assertEqual(response.status_code, 200, response.json)

    def verify_and_allocate_next(self, furnace=0):
        context = self.client.get(f"/api/material-allocations/{self.furnaces[furnace]}").json
        response = self.client.post(f"/api/material-allocations/{self.furnaces[furnace]}/complete", json={
            "melt_number": context["melt_number"], "main_completed_at": context["main_completed_at"],
        })
        self.assertEqual(response.status_code, 200, response.json)
        self.allocate(furnace)

    def complete(self, melt, client=None):
        return (client or self.client).post("/api/melts/complete", json={
            "furnace_id": melt["furnace_id"], "melt_number": melt["melt_number"],
            "capture_ids": melt["capture_ids"],
        })

    def test_restart_restores_melt_and_capture_without_browser_state_continues_it(self):
        first = self.capture(5)
        second = self.capture(2)
        initialize_database(app)
        self.client = self.new_client(self.admin_id, "admin")
        recovered = self.client.get("/api/melts/unfinished").json["melt"]
        self.assertEqual(recovered["melt_number"], "A1")
        self.assertEqual(recovered["melt_total_weight"], 7)
        self.assertEqual(recovered["capture_ids"], [first["id"], second["id"]])
        self.assertEqual(recovered["last_product_id"], self.products[0])
        continued = self.capture(3)
        self.assertEqual(continued["melt_number"], "A1")
        self.assertEqual(continued["melt_count"], 3)
        self.assertEqual(continued["melt_total_weight"], 10)

    def test_only_explicit_completion_advances_serial_and_stale_capture_is_rejected(self):
        melt = self.capture(7)
        self.assertEqual(self.complete(melt).status_code, 200)
        self.assertIsNone(self.client.get("/api/melts/unfinished").json["melt"])
        stale = self.client.post("/api/weight-captures", json={
            "furnace_id": self.furnaces[0], "product_image_id": self.products[0],
            "weight": "1", "melt_number": "A1", "melt_serial": 1,
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.post(f"/api/weight-captures/{melt['id']}/cancel").status_code, 409)
        self.verify_and_allocate_next()
        self.assertEqual(self.capture(2)["melt_number"], "A2")

    def test_latest_open_melt_is_recovered_and_furnace_lookup_finds_other_open_melt(self):
        self.capture(5)
        b = self.capture(2, furnace=1)
        self.assertEqual(self.client.get("/api/melts/unfinished").json["melt"]["melt_number"], "B1")
        a = self.client.get(f"/api/melts/unfinished?furnace_id={self.furnaces[0]}").json["melt"]
        self.assertEqual(a["melt_number"], "A1")
        self.assertEqual(self.complete(b).status_code, 200)
        self.assertEqual(self.client.get("/api/melts/unfinished").json["melt"]["melt_number"], "A1")

    def test_next_operator_can_continue_and_complete_same_melt(self):
        first = self.capture(5)
        operator = self.new_client(self.operator_id, "operator")
        self.assertEqual(operator.get("/api/melts/unfinished").json["melt"]["melt_number"], "A1")
        melt = self.capture(2, client=operator)
        self.assertEqual(self.complete(melt, client=operator).status_code, 200)
        with app.app_context():
            connection = database_connection()
            rows = connection.execute("SELECT id,captured_by_username,melt_completed_at FROM weight_captures ORDER BY id").fetchall()
            connection.close()
        self.assertEqual(rows[0]["id"], first["id"])
        self.assertEqual([row["captured_by_username"] for row in rows], ["admin", "operator"])
        self.assertTrue(all(row["melt_completed_at"] for row in rows))

    def test_switching_furnaces_keeps_each_melt_open_until_explicit_completion(self):
        first_a = self.capture(5)
        first_b = self.capture(2, furnace=1)
        for furnace, first in ((0, first_a), (1, first_b)):
            recovered = self.client.get(f"/api/melts/unfinished?furnace_id={self.furnaces[furnace]}").json["melt"]
            self.assertEqual(recovered["melt_number"], first["melt_number"])
            self.assertEqual(recovered["melt_count"], 1)
        continued_a = self.capture(3, melt_number=first_a["melt_number"], melt_serial=first_a["melt_serial"])
        continued_b = self.capture(4, furnace=1, melt_number=first_b["melt_number"], melt_serial=first_b["melt_serial"])
        self.assertEqual((continued_a["melt_number"], continued_a["melt_count"], continued_a["melt_total_weight"]), ("A1", 2, 8))
        self.assertEqual((continued_b["melt_number"], continued_b["melt_count"], continued_b["melt_total_weight"]), ("B1", 2, 6))
        self.assertEqual(self.complete(continued_b).status_code, 200)
        self.verify_and_allocate_next(1)
        self.assertEqual(self.capture(1, furnace=1)["melt_number"], "B2")
        self.assertEqual(self.capture(1)["melt_number"], "A1")
        open_a = self.client.get(f"/api/melts/unfinished?furnace_id={self.furnaces[0]}").json["melt"]
        self.assertEqual(self.complete(open_a).status_code, 200)
        self.verify_and_allocate_next()
        self.assertEqual(self.capture(2)["melt_number"], "A2")

    def test_stale_completion_cannot_partially_complete_melt(self):
        first = self.capture(5)
        self.capture(2)
        self.assertEqual(self.complete(first).status_code, 409)
        recovered = self.client.get("/api/melts/unfinished").json["melt"]
        self.assertEqual(recovered["melt_count"], 2)
        self.assertEqual(self.complete(recovered).status_code, 200)

    def test_no_captures_or_cancelled_only_capture_has_no_open_melt(self):
        self.assertIsNone(self.client.get("/api/melts/unfinished").json["melt"])
        melt = self.capture(5)
        self.assertEqual(self.client.post(f"/api/weight-captures/{melt['id']}/cancel").status_code, 200)
        self.assertIsNone(self.client.get("/api/melts/unfinished").json["melt"])

    def test_recovered_total_enforces_limit_without_browser_melt_fields(self):
        self.client.put("/api/melt-threshold-settings", json={"melt_threshold_kg": "7"})
        self.capture(5)
        self.client = self.new_client(self.admin_id, "admin")
        response = self.client.post("/api/weight-captures", json={
            "furnace_id": self.furnaces[0], "product_image_id": self.products[0], "weight": "3",
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["code"], "threshold_exceeded")
        recovered = self.client.get("/api/melts/unfinished").json["melt"]
        self.assertEqual(recovered["melt_number"], "A1")
        self.assertEqual(recovered["melt_count"], 1)
        self.assertEqual(recovered["melt_total_weight"], 5)


if __name__ == "__main__":
    unittest.main()
