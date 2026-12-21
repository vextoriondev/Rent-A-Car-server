# Tasin Enterprise notification coverage

The table covers 32 financial workflows. It describes the application and automated tests. Real provider verification covers a single isolated salary payment. Both roles used the administrator's confirmed test destinations. Independent driver delivery and the running Railway service have not been verified.

## Incident and verification on 21 December 2026

The salary and garage payments were saved. Neither had a financial event, a delivery row or a provider request. An isolated reproduction with the 0050 schema failed on the missing retry_at column and rolled back the notification savepoint. Migration 0051 added retry_at, provider_code and the two expense recipient fields. Django reported no remaining Neon migrations. The two payments were left untouched and no historical receipts were resent.

The workspace also had sending disabled and both channel switches off. The earlier local server had dispatch paused. No SMS budget was consumed by either missed transaction. The driver and garage had no usable email. The driver form and quick add now save an optional email address. A failed notification write now warns the operator to avoid repeating a successful payment.

The isolated salary test generated four pending records. One worker pass submitted four single-attempt messages. Alpha accepted both single-segment SMS with HTTP 200 and error code 0. Its recipient status was Sent. Gmail accepted both messages with SMTP 250. The administrator confirmed both messages arrived in the same Gmail inbox. The separate test driver phone and inbox received no direct submission. Neither handset receipt nor delivery to an independent party is confirmed. Alpha charged 0.4000 per SMS and reported a balance of 1501.3000 at the check. No custom sender was requested. The report did not identify the actual sender. A recipient status must match the request ID and normalized destination before the application will record delivery or a definitive failure.

Local Django and Next returned HTTP 200. The local worker started with a 15-second interval. The Railway health endpoint returned HTTP 200. Railway environment variables and the deployed worker are unverified. The shared workspace still requires one Super Admin activation for automatic live delivery.

## Workflow coverage

For each posting the financial outbox plans separate SMS and email rows for the administrator and any linked or explicitly addressed counterparty. A missing channel, opt-out or disabled setting records the reason. Each role receives its own receipt, even at shared destinations. Repeat processing cannot resend the same job. A typed name or a vehicle alone never selects a person. Internal movements go to the administrator. Non-cash events describe the entry without claiming a payment.

The last column lists representative test methods from `rentals/tests/test_finnotify.py` and `rentals/tests/test_notification_completion.py`. These tests use simulated transports or check the saved notification records. They do not establish live delivery for every transaction type.

| # | Workflow | Before | Current coverage | Example regression test |
|---|---|---|---|---|
| 1 | Generated monthly salary | Missing | Implemented for posted driver accruals. Dry runs stay silent. | `test_generated_salary_and_attendance_allowance` |
| 2 | Salary payment, partial payment, advances and fuel deducted | Implemented | Preserved one driver settlement with breakdown and salary due | `test_partial_salary_with_advance_and_fuel_is_one_combined_breakdown` |
| 3 | Standalone driver payout | Implemented | Preserved driver receipt | `test_ad_hoc_payout` |
| 4 | Salary reversal | Partial | Corrected cash reimbursement total and reversal reference | `test_salary_reversal_is_a_correction_not_a_payment` |
| 5 | Driver advance and reversal | Implemented | Preserved driver receipt and correction | `test_advance_reversal` |
| 6 | Fuel or gas advance, payable, return, reimbursement and reversal | Implemented | Preserved driver direction and non-cash distinctions | `test_cash_return_of_unspent_fuel`, `test_cash_fuel_reimbursement` |
| 7 | Manual allowance, food, overtime, bonus and reversal | Missing | Implemented for salary payable changes | `test_earnings_and_reversal` |
| 8 | Attendance or duty allowance run and reversal | Missing | Implemented once per posted batch and driver | `test_generated_salary_and_attendance_allowance` |
| 9 | Mileage billing | Missing | Implemented for the frozen driver bill. No separate mileage payout exists. | `test_trip_invoice_and_mileage_bill` |
| 10 | Owner rent and reversal | Implemented | Preserved owner accrual and reversal | `test_rent_and_reversal_reach_owner_and_admin` |
| 11 | Owner extra charges and reversal | Partial | Added linked reversal | `test_owner_adjustment_and_void` |
| 12 | Owner payment and due settlement | Implemented | Preserved owner payment and remaining payable | `test_partial_and_full_owner_payment` |
| 13 | Client and company collections and outstanding dues | Implemented | Preserved receipt and remaining due | `test_due_collection_without_invoice` |
| 14 | Invoice issue and cancellation | Partial | Added linked cancellation | `test_invoice_cancellation` |
| 15 | Invoice receipt, partial or final | Implemented | Preserved one collection, including receipt through a vehicle | `test_partial_then_full_invoice_payment_with_remaining_due` |
| 16 | Invoice payment reversal or refund | Missing | Implemented with restored customer balance and original payment link | `test_refund_restores_due` |
| 17 | Walk-in invoice | Missing | Implemented using the walk-in contact only | `test_trip_invoice_and_mileage_bill` |
| 18 | Vehicle money received or paid, including client refunds | Partial | Added registered selector and explicit contacts. Invoice client takes precedence. | `test_vehicle_invoice_and_external_refund` |
| 19 | Garage bill, adjustment and cancellation | Implemented | Preserved garage payable notices | `test_bill_adjustment_and_cancellation_are_noncash` |
| 20 | Garage payments, partial payments and reversal | Implemented | Preserved garage receipts, due and correction | `test_bill_is_noncash_then_payment_and_reversal` |
| 21 | Daily expense including fuel, oil, maintenance, parts and suppliers | Partial | Added explicit vendor contacts | `test_expense_contact_and_cancellation` |
| 22 | Daily expense reversal and correction | Partial | Added original recipient reversal, then separate replacement posting | `test_expense_contact_and_cancellation` |
| 23 | Expense request payment, correction and reversal | Partial | Added stored payee contacts and reversal. Draft, submission and approval stay silent. | `test_request_stays_silent_until_paid` |
| 24 | Custom debit or credit, miscellaneous income or expense | Partial | Added registered and explicit recipients | `test_explicit_custom_contact`, `test_registered_contact_wins_over_typed_details` |
| 25 | Cashbook or bank transfer | Partial | Administrator only, enabled by default with non-cash postings | `test_internal_transfer_only_alerts_admin` |
| 26 | Combined driver or owner payments | Implemented | Preserved one receipt with itemized lines | `test_one_message_per_recipient_with_exact_breakdown_and_total`, `test_owner_combined_and_privacy` |
| 27 | Agreement rent and payroll obligations | Partial | Added central posting per positive obligation, including driver-only agreements | `test_adjustments_bills_and_closing` |
| 28 | Agreement collections, payouts and salary advances | Implemented | Preserved one notification event per payment | `test_agreement_payments_and_settlements_worker` |
| 29 | Agreement expense and reversal | Partial | Added the registered external payer when applicable | `test_agreement_expense_and_its_reversal` |
| 30 | Agreement credit, adjustment, deduction and reimbursement | Missing | Implemented per standalone charge and affected party | `test_adjustments_bills_and_closing` |
| 31 | Billing invoice and void | Missing | Implemented separate issue and cancellation notices | `test_adjustments_bills_and_closing` |
| 32 | Settlement close and reopen | Partial | Added versioned notices per participating party with due or credit | `test_agreement_payments_and_settlements_worker` |

Opening data, internal carry-forward of an unchanged balance, inventory changes without a purchase, drafts, rejected transactions, reports and booking or duty edits do not create new payment receipts. The existing duty and reminder behavior is preserved. No new automatic booking or duty SMS was enabled. Supplier purchases, owner advances and refunds without dedicated ledger operations follow the actual expense, custom or vehicle payment used. There is no automatic classification by name.

## Delivery and operation

- The read-only audit found 577 SMS and 577 email records skipped with sending disabled across workspaces. No failed financial deliveries appeared. The older agreement adapter could also report an unavailable SMS provider. The configured workspace uses the central outbox. Historical skips are never replayed.
- In Settings → Notifications, a Super Admin can turn on SMS, select Live Recipient Mode, enter `ENABLE LIVE SMS`, and save. Enable email on the Email tab. New transactions dispatch automatically after commit. This activation applies to the shared workspace, so verify the contacts and environment first.
- The Alpha balance check succeeded. The six-request budget is limited to tests. Live SMS has no application quota. Provider limits and available credit still apply. An optional custom sender needs Alpha approval. A provider request ID shows acceptance. Only an explicit delivery report confirms delivery.
- Gmail uses authenticated SMTP over TLS with HTML and plain text. The existing Resend option remains available for its configured senders. The application does not store the Gmail password in its database.
- Neon has migration `0051_notification_retries_and_expense_contacts`. Apply it before using this code on any additional database. Railway's existing pre-deploy migration command remains in place. The new `serve.py` starts Gunicorn and the existing `process_notifications --loop` worker together. An unexpected child exit triggers service restart. Setting `NOTICE_DELIVERY=off` suppresses background dispatch.
- Set `NOTIFY_ORG_ID`, `NOTIFY_ADMIN_PHONE`, `NOTIFY_ADMIN_EMAIL`, `ALPHA_SMS_API_KEY`, `EMAIL_FROM_ADDRESS`, `EMAIL_FROM_NAME` and `GMAIL_APP_PASSWORD` privately in the backend environment. The ignored local file and Railway backend Variables are separate. Saved administrator contacts take precedence over environment defaults. Verify them before activation. Test mode requires saved test destinations. Live delivery additionally requires `SMS_LIVE_ALLOWED=1`, Super Admin confirmation and enabled channels.
- Django runserver starts one local worker in the server process. It checks every 15 seconds and limits background recovery to the configured workspace when present. The worker retries eligible temporary failures after one and five minutes. Unknown outcomes stay on hold. A confirmed failure can be retried by an authorized administrator. Changing a destination, consent or sending mode before dispatch cancels affected deliveries.
