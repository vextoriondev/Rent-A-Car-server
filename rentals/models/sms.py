from django.conf import settings
from django.db import models
from django.db.models import Q
from .organizations import Organization
from .tasin import Duty

HARD_REQUEST_CAP = 6   # phase-one ceiling; enforced in code, not only by the editable `max_requests` field


class SmsConfig(models.Model):
    """Per-organization SMS settings. The API key is never stored in plain text: it is either an environment variable
    (ALPHA_SMS_API_KEY, preferred) or an encrypted value here. `requests_used` counts every attempted send, failed or not."""
    organization = models.OneToOneField(Organization, on_delete=models.CASCADE, related_name='sms_config')
    provider = models.CharField(max_length=20, default='alpha')
    api_key_enc = models.TextField(blank=True, default='')
    test_recipient = models.CharField(max_length=20, blank=True, default='')
    class TestRouting(models.TextChoices):
        REDIRECT = 'redirect', 'Send everything to the test number'
        APPROVED = 'approved', 'Send to the number on the record, only if approved'
    test_routing = models.CharField(max_length=10, choices=TestRouting.choices, default=TestRouting.REDIRECT)
    approved_numbers = models.JSONField(default=list, blank=True)   # normalized 8801XXXXXXXXX; used only by 'approved' routing
    class Mode(models.TextChoices):
        DISABLED = 'disabled', 'Disabled'
        TEST = 'test', 'Test'
        LIVE = 'live', 'Live recipients'

    enabled = models.BooleanField(default=False)                      # master switch
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.DISABLED)
    sender_id = models.CharField(max_length=20, blank=True, default='')   # only an approved Sender ID; blank means none is sent
    live_confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    live_confirmed_at = models.DateTimeField(null=True, blank=True)
    last_balance = models.CharField(max_length=30, blank=True, default='')
    max_requests = models.PositiveIntegerField(default=HARD_REQUEST_CAP)
    requests_used = models.PositiveIntegerField(default=0)
    last_check_at = models.DateTimeField(null=True, blank=True)
    last_check_ok = models.BooleanField(null=True, blank=True)
    last_check_msg = models.CharField(max_length=300, blank=True, default='')
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)


class SmsLog(models.Model):
    """One row per SMS request the system decided about. `state` is what the system knows, `delivery_state` what the
    provider's report says; 'submitted' is never proof of delivery."""
    class State(models.TextChoices):
        QUEUED = 'queued', 'Request being sent'
        SUBMITTED = 'submitted', 'Request submitted'
        REJECTED = 'rejected', 'Request failed'
        SKIPPED = 'skipped', 'Not sent'

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='sms_logs')
    event = models.CharField(max_length=20)                      # client_booking | driver_assignment | test | duty_created (phase-one rows)
    recipient_type = models.CharField(max_length=10, blank=True, default='')   # client | driver | test
    recipient_name = models.CharField(max_length=180, blank=True, default='')
    intended_number = models.CharField(max_length=32, blank=True, default='')  # the registered number (as stored) the message is about
    mode = models.CharField(max_length=10, blank=True, default='')             # test | live: how the destination was chosen
    dedupe_key = models.CharField(max_length=80, blank=True, default='')       # one decision per business event
    duty = models.ForeignKey(Duty, null=True, blank=True, on_delete=models.SET_NULL, related_name='sms_logs')
    duty_code = models.CharField(max_length=32, blank=True, default='')
    recipient = models.CharField(max_length=20, blank=True, default='')       # the number the request was actually sent to
    message = models.TextField(blank=True, default='')
    state = models.CharField(max_length=10, choices=State.choices, default=State.QUEUED)
    counted = models.BooleanField(default=False)                 # an API request was actually attempted
    http_status = models.PositiveIntegerField(null=True, blank=True)
    api_error_code = models.IntegerField(null=True, blank=True)
    api_msg = models.CharField(max_length=300, blank=True, default='')
    request_id = models.CharField(max_length=40, blank=True, default='')
    api_response = models.TextField(blank=True, default='')      # provider body, key redacted
    error = models.TextField(blank=True, default='')
    delivery_state = models.CharField(max_length=12, default='unknown')   # unknown | sent | delivered | failed
    delivery_raw = models.CharField(max_length=60, blank=True, default='')
    delivery_checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            # one decision per business event (client_booking:<duty>, driver_assignment:<duty>:<driver>): a refresh, an edit
            # or a concurrent double submit can never produce a second SMS
            models.UniqueConstraint(fields=['dedupe_key'], condition=~Q(dedupe_key=''), name='sms_one_per_event_key'),
        ]


class SmsCharge(models.Model):
    """One accepted Alpha request. Never infer a past price from today's configuration."""
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    request_id = models.CharField(max_length=120)
    accepted_at = models.DateTimeField()
    segments = models.PositiveIntegerField()
    masked = models.BooleanField()
    rate = models.DecimalField(max_digits=10, decimal_places=4)
    actual_cost = models.DecimalField(max_digits=14, decimal_places=4, null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['organization', 'request_id'], name='alpha_org_request')]
        indexes = [models.Index(fields=['organization', 'accepted_at'])]


class SmsBalance(models.Model):
    """Last verified balance for this workspace and provider key, independent of failed checks."""
    organization = models.OneToOneField(Organization, on_delete=models.CASCADE)
    key_fingerprint = models.CharField(max_length=64)
    verified_at = models.DateTimeField()
    amount = models.DecimalField(max_digits=18, decimal_places=4)
