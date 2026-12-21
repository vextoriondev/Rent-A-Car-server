"""Financial transaction notifications (SMS + email). These tables describe *messages about* money; they never hold or change
a balance. One `FinancialEvent` is one logical business transaction (not one ledger row); each `FinancialNotification` is
one channel to one audience, and is also the durable outbox row: it is written in the same database transaction as the money."""
from django.conf import settings
from django.db import models
from django.db.models import Q
from .organizations import Organization
from .parties import Party
from .tasin import Garage

User = settings.AUTH_USER_MODEL


class NotifySettings(models.Model):
    organization = models.OneToOneField(Organization, on_delete=models.CASCADE, related_name='notify_settings')
    email_enabled = models.BooleanField(default=False)
    email_sender_name = models.CharField(max_length=80, blank=True, default='')
    email_reply_to = models.CharField(max_length=254, blank=True, default='')
    test_email = models.CharField(max_length=254, blank=True, default='')
    admin_phone = models.CharField(max_length=20, blank=True, default='')       # recipient of admin financial alerts
    admin_email = models.CharField(max_length=254, blank=True, default='')
    driver_contact = models.CharField(max_length=40, blank=True, default='')    # support numbers printed inside the messages
    owner_contact = models.CharField(max_length=40, blank=True, default='')
    client_contact = models.CharField(max_length=40, blank=True, default='')
    vendor_contact = models.CharField(max_length=40, blank=True, default='')
    channels = models.JSONField(default=dict, blank=True)      # {"driver": {"sms": true, "email": true}, ...}; a missing key means on
    categories = models.JSONField(default=dict, blank=True)    # {"fuel": true, "custom": true, "reversal": true, "noncash": true}
    masking_required = models.BooleanField(default=False)      # when on, nothing is sent without an approved Sender ID (no silent non-masking fallback)
    sender_id_approved = models.BooleanField(default=False)    # the admin attests Alpha approved the Sender ID; the API cannot verify it
    content_id = models.CharField(max_length=40, blank=True, default='')
    live_daily_limit = models.PositiveIntegerField(default=100)
    live_monthly_limit = models.PositiveIntegerField(default=1500)
    last_email_test_at = models.DateTimeField(null=True, blank=True)
    last_email_test_ok = models.BooleanField(null=True, blank=True)
    last_email_test_msg = models.CharField(max_length=300, blank=True, default='')
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)


class NotifySequence(models.Model):
    """Per-organization, per-year counter for notification references of events that have no unique account transaction id."""
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='+')
    year = models.PositiveIntegerField()
    last = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['organization', 'year'], name='uniq_notify_sequence')]


class NotifyTemplate(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='notify_templates')
    key = models.CharField(max_length=40)
    sms = models.TextField(blank=True, default='')            # blank = built-in default
    email_subject = models.CharField(max_length=200, blank=True, default='')
    email_intro = models.TextField(blank=True, default='')
    version = models.PositiveIntegerField(default=1)
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['organization', 'key'], name='uniq_notify_template_key')]


class FinancialEvent(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='financial_events')
    event_key = models.CharField(max_length=160)               # idempotency: one row per business transaction
    reference = models.CharField(max_length=64)
    kind = models.CharField(max_length=40)
    module = models.CharField(max_length=20)
    title = models.CharField(max_length=160)
    direction = models.CharField(max_length=20)                # paid | received | noncash | reversed | expense | transfer
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    role = models.CharField(max_length=10, blank=True, default='')   # driver | owner | client | vendor | ''
    party = models.ForeignKey(Party, null=True, blank=True, on_delete=models.SET_NULL, related_name='financial_events')
    garage = models.ForeignKey(Garage, null=True, blank=True, on_delete=models.SET_NULL, related_name='financial_events')
    party_name = models.CharField(max_length=180, blank=True, default='')
    vehicle_reg = models.CharField(max_length=64, blank=True, default='')
    invoice_number = models.CharField(max_length=40, blank=True, default='')
    period = models.CharField(max_length=20, blank=True, default='')
    method = models.CharField(max_length=40, blank=True, default='')
    source_reference = models.CharField(max_length=120, blank=True, default='')
    txn_date = models.DateField()
    lines = models.JSONField(default=list, blank=True)         # [{"label": str, "amount": "0.00", "cash": bool}]
    balance_label = models.CharField(max_length=60, blank=True, default='')
    balance = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)   # read from the ledger, never computed here
    flags = models.JSONField(default=list, blank=True)         # noncash | reversal | fuel | custom
    original = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='reversals')
    original_reference = models.CharField(max_length=64, blank=True, default='')
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [models.UniqueConstraint(fields=['organization', 'event_key'], name='uniq_financial_event_key')]
        indexes = [models.Index(fields=['organization', 'reference'])]


class FinancialNotification(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Queued'
        PROCESSING = 'processing', 'Processing'
        SUBMITTED = 'submitted', 'Submitted to provider'
        DELIVERED = 'delivered', 'Delivered (confirmed by provider)'
        FAILED = 'failed', 'Failed'
        SKIPPED = 'skipped', 'Skipped'
        UNKNOWN = 'unknown', 'Delivery unknown'
        CANCELLED = 'cancelled', 'Cancelled before sending'

    event = models.ForeignKey(FinancialEvent, on_delete=models.CASCADE, related_name='notifications')
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='financial_notifications')
    channel = models.CharField(max_length=6)                   # sms | email
    audience = models.CharField(max_length=6)                  # party | admin
    role = models.CharField(max_length=10, blank=True, default='')
    recipient_name = models.CharField(max_length=180, blank=True, default='')
    intended = models.CharField(max_length=254, blank=True, default='')      # the registered contact the message is about
    destination = models.CharField(max_length=254, blank=True, default='')   # where it is really sent (test mode: the test contact)
    mode = models.CharField(max_length=8, blank=True, default='')            # test | live
    template_key = models.CharField(max_length=40, blank=True, default='')
    template_version = models.PositiveIntegerField(default=0)                # 0 = built-in default
    subject = models.CharField(max_length=250, blank=True, default='')
    message = models.TextField()
    html = models.TextField(blank=True, default='')
    segments = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    reason = models.TextField(blank=True, default='')
    attempts = models.PositiveIntegerField(default=0)
    retryable = models.BooleanField(default=False)             # only a definite provider refusal may be retried by hand
    provider = models.CharField(max_length=12, blank=True, default='')
    provider_id = models.CharField(max_length=120, blank=True, default='')
    retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    provider_code = models.CharField(max_length=40, blank=True, db_default='', default='')
    provider_response = models.TextField(blank=True, default='')             # secrets redacted
    delivery_raw = models.CharField(max_length=60, blank=True, default='')
    claim_token = models.CharField(max_length=36, blank=True, default='')
    claimed_at = models.DateTimeField(null=True, blank=True)
    provider_called_at = models.DateTimeField(null=True, blank=True)         # set just before the HTTP call: after this, never auto-retry
    submitted_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [models.UniqueConstraint(fields=['event', 'channel', 'audience'], name='uniq_fin_notification_target')]
        indexes = [models.Index(fields=['status', 'created_at']), models.Index(fields=['organization', 'created_at'])]
