// Copyright (c) 2026, Mitesh and contributors
// For license information, please see license.txt

frappe.ui.form.on("ZKTeco Config", {
	refresh(frm) {
		if (frm.doc.enable_sync) {
			frm.add_custom_button(__("Test Connection"), async () => {
				// Call the whitelisted helper DIRECTLY — do not use
				// frm.call("test_connection").
				//
				// frm.call() on a plain method name goes through
				// run_doc_method, which first calls doc.check_if_latest().
				// That compares the form's copy of the document against the
				// database and refuses to run when they differ, saying
				// "ZKTeco Config has been modified after you have opened it.
				//  Please refresh to get the latest document."
				//
				// The scheduler refreshes this Single's `last_sync` every
				// five minutes, so the form was routinely stale and the
				// button simply never worked. Testing connectivity needs
				// nothing from the form — the helper reads the server, port
				// and credentials from the database itself, so it always
				// tests the LIVE configuration.
				try {
					const r = await frappe.call({
						method:
							"kreativ_attendance.attendance.zkteco_sync.test_connection",
					});

					if (r && r.message) {
						if (r.message.ok) {
							frappe.msgprint({
								title: __("Connection Successful"),
								message: `Connected successfully! Found ${r.message.total_transactions} transactions for today.<br>
										  Status: ${r.message.status_code}<br>
										  URL: ${r.message.url}`,
								indicator: "green",
							});
						} else {
							frappe.msgprint({
								title: __("Connection Failed"),
								message: r.message.error || __("Unknown error"),
								indicator: "red",
							});
						}
					}
				} catch (e) {
					frappe.msgprint({
						title: __("Connection Failed"),
						message:
							(e && (e.message || e.exception)) ||
							__("Unknown error"),
						indicator: "red",
					});
				}
			}, __("Test"));
		}
	},
});
