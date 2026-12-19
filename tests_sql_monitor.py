import unittest

import app as parkwise_app
import sql_logger


class FakeCursor:
    rowcount = 1

    def execute(self, operation, *args, **kwargs):
        if "/* FAIL */" in operation:
            error = RuntimeError("Duplicate value 'user@example.com' phone 9876543210")
            error.msg = str(error)
            error.errno = 1062
            error.sqlstate = "23000"
            raise error
        return "executed"

    def executemany(self, operation, seq_params):
        return "executed"


class SqlLoggerTests(unittest.TestCase):
    def setUp(self):
        sql_logger.clear_logs()

    def tearDown(self):
        sql_logger.clear_logs()

    def test_counts_statement_types_without_logging_bound_values(self):
        cursor = sql_logger.wrap_cursor(FakeCursor())
        cursor.execute("SELECT user_id FROM users WHERE email=%s", ("user@example.com",))
        cursor.execute("INSERT INTO users (phone, password_hash) VALUES (%s, %s)", ("9876543210", "secret-value"))
        cursor.execute("UPDATE users SET name=%s WHERE user_id=%s", ("Example", 1))
        cursor.execute("DELETE FROM users WHERE user_id=%s", (1,))

        logs, stats = sql_logger.get_logs()
        self.assertEqual(stats["total"], 4)
        self.assertEqual((stats["select"], stats["insert"], stats["update"], stats["delete"]), (1, 1, 1, 1))
        self.assertEqual(stats["success"], 4)
        self.assertTrue(all(log["status"] == "SUCCESS" for log in logs))
        serialized = repr(logs)
        for secret in ("user@example.com", "9876543210", "secret-value"):
            self.assertNotIn(secret, serialized)
        self.assertTrue(all(log["duration_ms"] >= 0 for log in logs))
        self.assertTrue(all(log["timestamp"] for log in logs))

    def test_failed_query_is_logged_once_with_redacted_error(self):
        cursor = sql_logger.wrap_cursor(FakeCursor())
        with self.assertRaises(RuntimeError):
            cursor.execute("/* FAIL */ UPDATE users SET phone=%s", ("9876543210",))

        logs, stats = sql_logger.get_logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["update"], 1)
        self.assertEqual(logs[0]["status"], "FAILED")
        self.assertIn("1062", logs[0]["error"])
        self.assertNotIn("user@example.com", repr(logs))
        self.assertNotIn("9876543210", repr(logs))

    def test_admin_only_monitor_page_and_api(self):
        client = parkwise_app.app.test_client()
        self.assertEqual(client.get("/admin/sql-monitor").status_code, 302)
        self.assertEqual(client.get("/api/admin/sql-logs").status_code, 401)

        with client.session_transaction() as session:
            session["user_id"] = 7
            session["name"] = "Regular User"
            session["role"] = "user"
        self.assertEqual(client.get("/admin/sql-monitor").status_code, 302)
        self.assertEqual(client.get("/api/admin/sql-logs").status_code, 403)

        with client.session_transaction() as session:
            session["role"] = "admin"
        self.assertEqual(client.get("/admin/sql-monitor").status_code, 200)
        response = client.get("/api/admin/sql-logs")
        self.assertEqual(response.status_code, 200)
        self.assertIn("stats", response.get_json())

    def test_admin_can_clear_logs(self):
        sql_logger.wrap_cursor(FakeCursor()).execute("SELECT 1")
        client = parkwise_app.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = 7
            session["name"] = "Administrator"
            session["role"] = "admin"
        response = client.post("/api/admin/sql-logs/clear")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["success"], True)
        logs, stats = sql_logger.get_logs()
        self.assertEqual(logs, [])
        self.assertEqual(stats["total"], 0)

    def test_admin_filters_by_type_status_and_search(self):
        cursor = sql_logger.wrap_cursor(FakeCursor())
        cursor.execute("SELECT user_id FROM users WHERE user_id=%s", (1,))
        with self.assertRaises(RuntimeError):
            cursor.execute("/* FAIL */ UPDATE users SET phone=%s", ("1234567890",))
        client = parkwise_app.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = 7
            session["name"] = "Administrator"
            session["role"] = "admin"

        response = client.get("/api/admin/sql-logs?type=SELECT&status=SUCCESS&search=users")
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(len(result["logs"]), 1)
        self.assertEqual(result["logs"][0]["query_type"], "SELECT")


if __name__ == "__main__":
    unittest.main()
