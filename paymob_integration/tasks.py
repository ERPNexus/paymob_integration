"""Recovers a lost webhook and expires an abandoned checkout. Paymob's webhook retry behaviour
is undocumented and this app assumes it is zero (plans/README.md); this scheduled job is the only
thing that discovers a payment through Transaction Inquiry instead. It produces a Paymob
Transaction row and hands off to `paymob.processor.process_transaction` — it is not a second
Payment Entry write path (rules/payments.md rule 1).
"""

import frappe
from frappe.utils import add_to_date, now_datetime

from paymob_integration.paymob import client, events, inquiry, processor, settings, states, transactions

RECONCILE_BATCH_SIZE = 50
STALE_PENDING_MINUTES = 20


def reconcile_pending_attempts():
	"""One attempt's failure never aborts the batch — each attempt is inquired on inside its own
	try/except in the loop below, so a single permanently-failing attempt cannot block the rest.
	"""
	config = settings.get_settings()
	if not settings.is_enabled(config):
		return

	cutoff = add_to_date(now_datetime(), minutes=-STALE_PENDING_MINUTES)
	rows = frappe.get_all(
		"Paymob Payment Attempt",
		filters={"state": "Pending", "creation": ["<", cutoff]},
		or_filters=[["last_polled_at", "is", "not set"], ["last_polled_at", "<", cutoff]],
		fields=["name", "payment_request"],
		order_by="creation asc",
		limit=RECONCILE_BATCH_SIZE,
	)
	for row in rows:
		try:
			_reconcile(row.name)
		except client.PaymobError:
			frappe.logger("paymob").info(
				f"reconciliation failed payment_request={row.payment_request or 'unknown'} attempt={row.name}"
			)
		except Exception:
			# Without the frames' variables: they hold the customer's data from Paymob's answer.
			frappe.log_error(
				"Paymob reconciliation failed",
				frappe.get_traceback(),
				reference_doctype="Paymob Payment Attempt",
				reference_name=row.name,
			)

	_sweep_unprocessed_refunds(cutoff)


def _sweep_unprocessed_refunds(cutoff):
	"""A parent re-send whose inquiry failed (`processor.process_transaction` propagated
	`client.PaymobError` without marking the row processed) is retried by nobody else — the
	poller above only looks at attempts still `Pending`. Each row gets its own try/except so one
	permanently-failing inquiry cannot starve the rest of the batch.

	Parent re-sends only (`has_parent_transaction = 0`). An unprocessed *child* refund row was
	left that way by something other than a failed inquiry — a raised ledger error, a broken save
	— and retrying it here every run would re-drive a money-posting path nobody diagnosed.
	"""
	rows = frappe.get_all(
		"Paymob Transaction",
		filters={
			"event_kind": "Refund",
			"has_parent_transaction": 0,
			"processed": 0,
			"creation": ["<", cutoff],
		},
		fields=["name", "payment_request"],
		order_by="creation asc",
		limit=RECONCILE_BATCH_SIZE,
	)
	for row in rows:
		try:
			processor.process_transaction(row.name)
		except client.PaymobError:
			frappe.logger("paymob").info(
				f"refund sweep failed payment_request={row.payment_request or 'unknown'} txn={row.name}"
			)


def _reconcile(attempt_name):
	# Read-then-write on a state field: lock the row before deciding (rules/frappe-discipline.md).
	attempt = frappe.get_doc("Paymob Payment Attempt", attempt_name, for_update=True)
	if attempt.state != "Pending":
		# A webhook landed between selection and now — nothing left for the poller to do.
		return

	try:
		credentials = settings.get_credential_set(
			attempt.country, attempt.currency, attempt.mode, settings.attempt_company(attempt)
		)
	except frappe.ValidationError:
		# Credentials for this attempt's country/currency/mode were disabled or removed after
		# checkout. That's not a Paymob API failure (client.PaymobError), so left uncaught it would
		# abort the whole batch instead of just this attempt. Stamp last_polled_at so a permanently
		# unconfigured attempt doesn't monopolize every bounded batch, and move on.
		attempt.db_set("last_polled_at", frappe.utils.now_datetime())
		frappe.logger("paymob").info(
			f"reconciliation skipped payment_request={attempt.payment_request} attempt={attempt.name} "
			"reason=credentials_unavailable"
		)
		return

	try:
		obj = inquiry.by_reference(credentials, attempt.special_reference)
	finally:
		# The only db_set the phase adds. It runs even on a network failure, so one
		# permanently-failing attempt cannot starve newer ones out of every bounded batch — a
		# timestamp is bookkeeping, not payment state.
		attempt.db_set("last_polled_at", frappe.utils.now_datetime())

	if obj is None:
		_expire_if_due(attempt)
	else:
		_hand_off(attempt, obj)


def _expire_if_due(attempt):
	"""Only an *answered* inquiry that found nothing may expire an attempt
	(rules/implementation-gate.md §11). A timeout, a 5xx or a repeated 401 never reaches here — it
	propagates out of `inquiry.by_reference` to the batch loop, and the attempt stays Pending for
	the next run. Auth-token expiry and intention expiry share no code path.
	"""
	if not attempt.expires_at or attempt.expires_at > frappe.utils.now_datetime():
		return
	states.check(attempt.state, "Expired")
	attempt.state = "Expired"
	attempt.save(ignore_permissions=True)
	frappe.logger("paymob").info(
		f"attempt expired payment_request={attempt.payment_request} attempt={attempt.name}"
	)


def _hand_off(attempt, obj):
	"""Called directly, not enqueued: the poller is already a background job, and a direct call
	keeps the batch's per-attempt error isolation and makes the integration test synchronous.
	"""
	kind = events.classify_event(obj)
	doc = transactions.store(
		obj, kind, attempt.name, attempt.payment_request, source="Inquiry", hmac_verified=0
	)
	if doc is None:
		# A row for this event already exists (a webhook redelivery, or an earlier inquiry). Reuse
		# it rather than no-op: if its own enqueue/worker crashed before `process_transaction`
		# marked it processed, this reconciliation pass is the only thing left that will ever
		# process it. `process_transaction` is idempotent on `processed`, so if the row was already
		# handled this is a no-op.
		doc = frappe.get_doc("Paymob Transaction", transactions.key_for(obj, kind))
	previous_state = attempt.state
	# A posting that fails takes back only itself: `last_polled_at` and the attempts before it stay.
	# Set here because `transactions.store` commits, which ends every earlier savepoint.
	frappe.db.savepoint("paymob_process")
	try:
		processor.process_transaction(doc.name)
	except Exception:
		frappe.db.rollback(save_point="paymob_process")
		raise
	_log_recovery(attempt, doc, previous_state)


def _log_recovery(attempt, txn, previous_state):
	current_state = frappe.db.get_value("Paymob Payment Attempt", attempt.name, "state")
	if current_state == previous_state:
		return
	frappe.logger("paymob").info(
		f"poller recovery payment_request={attempt.payment_request} attempt={attempt.name} "
		f"from={previous_state} to={current_state}"
	)
