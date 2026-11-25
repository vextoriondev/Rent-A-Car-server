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
    test_mode = models.BooleanField(default=True)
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
    event = models.CharField(max_length=20)                      # duty_created | test
    duty = models.ForeignKey(Duty, null=True, blank=True, on_delete=models.SET_NULL, related_name='sms_logs')
    duty_code = models.CharField(max_length=32, blank=True, default='')
    recipient = models.CharField(max_length=20, blank=True, default='')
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
            # one SMS decision per duty per event: a refresh, an edit or a double submit can never send a second one
            models.UniqueConstraint(fields=['duty', 'event'], condition=Q(duty__isnull=False), name='sms_one_per_duty_event'),
        ]
