"""Tests for the ZKTeco Config form and the sync heartbeat.

WHY THESE TESTS EXIST
---------------------
The "Test Connection" button on the ZKTeco Config form was broken in two
separate ways, and both were reported as "the button does nothing":

1. `frm.call("test_connection")` on a Single goes through `run_doc_method`,
   which looks the method up on the DOCUMENT. The doctype had no
   `test_connection`, so it died with
   "'ZKTecoConfig' object has no attribute 'test_connection'".

2. Once the document method existed, it still failed for anybody who left
   the form open for more than a few minutes:

       "ZKTeco Config has been modified after you have opened it.
        Please refresh to get the latest document."

   `run_doc_method` calls `doc.check_if_latest()` first. The scheduler
   refreshes `last_sync` (and the auth `token`) every few minutes, and
   those writes bumped the document's `modified` timestamp — so the form
   was stale within five minutes and EVERY document method on it was
   refused.

The fix has two halves, and both are pinned here: the document method
exists, and the machine heartbeat no longer bumps `modified`.
"""
import unittest
from unittest.mock import patch

import frappe

from kreativ_attendance.attendance import zkteco_sync
from kreativ_attendance.kreativ_attendance.doctype.zkteco_config.zkteco_config import (
    ZKTecoConfig,
)


class TestZKTecoConfigDocumentMethod(unittest.TestCase):
    """The form's button calls the DOCUMENT method."""

    def test_the_document_has_a_test_connection_method(self):
        self.assertTrue(
            hasattr(ZKTecoConfig, "test_connection"),
            "ZKTecoConfig has no test_connection() — frm.call('test_connection') "
            "runs it as a document method and would raise AttributeError",
        )

    def test_the_method_is_whitelisted(self):
        """`@frappe.whitelist()` is what lets the client call it.

        In this Frappe version `whitelist()` registers the function in the
        global `frappe.whitelisted` set — it does not set a flag on the
        function object.
        """
        method = getattr(ZKTecoConfig, "test_connection", None)
        self.assertIsNotNone(method)
        self.assertIn(
            method,
            frappe.whitelisted,
            "test_connection() must be @frappe.whitelist()",
        )

    def test_the_method_delegates_to_the_fresh_auth_helper(self):
        """It must use the helper that authenticates fresh, not the stored token."""
        with patch.object(
            zkteco_sync, "test_connection", return_value={"ok": True, "total_transactions": 7}
        ) as helper:
            doc = frappe.get_doc("ZKTeco Config", "ZKTeco Config")
            result = doc.test_connection()

        helper.assert_called_once()
        self.assertEqual(result, {"ok": True, "total_transactions": 7})


class TestHeartbeatDoesNotInvalidateOpenForms(unittest.TestCase):
    """The machine heartbeat must not bump the document's `modified`."""

    def test_heartbeat_writes_with_update_modified_false(self):
        with patch.object(frappe.db, "set_single_value") as set_value:
            zkteco_sync._heartbeat("last_sync", "2026-12-10 12:00:00")

        set_value.assert_called_once_with(
            "ZKTeco Config",
            "last_sync",
            "2026-12-10 12:00:00",
            update_modified=False,
        )

    def test_heartbeat_leaves_the_modified_timestamp_alone(self):
        """The real thing: write a heartbeat and check `modified` did not move."""
        before = frappe.db.get_single_value("ZKTeco Config", "modified")
        original = frappe.db.get_single_value("ZKTeco Config", "last_sync")

        zkteco_sync._heartbeat("last_sync", original)
        frappe.db.commit()

        after = frappe.db.get_single_value("ZKTeco Config", "modified")
        self.assertEqual(
            before,
            after,
            "The heartbeat bumped `modified` — every open ZKTeco Config form "
            "is now stale and Frappe refuses to run document methods on it",
        )

    def test_the_sync_writes_last_sync_through_the_heartbeat(self):
        """The sync must not use a plain set_single_value for `last_sync`."""
        import inspect

        source = inspect.getsource(zkteco_sync.sync_zkteco_transactions)
        self.assertIn(
            '_heartbeat("last_sync"',
            source,
            "sync_zkteco_transactions() must write last_sync via _heartbeat()",
        )
        self.assertNotIn(
            'set_single_value("ZKTeco Config", "last_sync"',
            source,
            "sync_zkteco_transactions() writes last_sync directly — it would "
            "bump `modified` and invalidate every open config form",
        )

    def test_the_token_write_also_goes_through_the_heartbeat(self):
        """The auth token is refreshed every cycle too (device JWT = 300s)."""
        import inspect

        source = inspect.getsource(zkteco_sync._get_fresh_token)
        self.assertNotIn(
            'set_single_value("ZKTeco Config", "token"',
            source,
            "the token write must go through _heartbeat() as well",
        )
        self.assertEqual(source.count('_heartbeat("token"'), 2)
