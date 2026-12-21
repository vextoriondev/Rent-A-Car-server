"""Expense approval workflow. A request is a business decision, not money: it moves cash only when it is PAID (one AccountTransaction)."""
from django.conf import settings
from django.db import models
from .organizations import Organization
from .tasin import AccountTransaction, FinancialAccount


class ExpenseRequest(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        PENDING = 'pending', 'Pending approval'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'
        PAID = 'paid', 'Paid'
        REVERSED = 'reversed', 'Reversed'

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='expense_requests')
    request_no = models.CharField(max_length=32)
    expense_date = models.DateField()
    category = models.CharField(max_length=80)
    title = models.CharField(max_length=180)
    note = models.TextField(blank=True, default='')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    vehicle_reg = models.CharField(max_length=64, blank=True, default='')
    recipient_phone = models.CharField(max_length=32, blank=True, db_default='', default='')
    recipient_email = models.CharField(max_length=254, blank=True, db_default='', default='')
    paid_to = models.CharField(max_length=180, blank=True, default='')
    payment_method = models.CharField(max_length=40, default='Cash')
    account = models.ForeignKey(FinancialAccount, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    reference = models.CharField(max_length=120, blank=True, default='')
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.CharField(max_length=500, blank=True, default='')
    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    paid_at = models.DateTimeField(null=True, blank=True)
    txn = models.ForeignKey(AccountTransaction, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    idempotency_key = models.CharField(max_length=120, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-id']
        constraints = [
            models.UniqueConstraint(fields=['organization', 'request_no'], name='uniq_expense_request_no'),
            models.UniqueConstraint(fields=['organization', 'idempotency_key'], condition=models.Q(idempotency_key__isnull=False), name='uniq_expense_request_idem'),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name='expense_request_amount_positive'),
        ]


class ExpenseRequestEvent(models.Model):
    """Approval history: every transition, who did it, when, and what changed. Never edited or deleted."""
    request = models.ForeignKey(ExpenseRequest, on_delete=models.CASCADE, related_name='events')
    action = models.CharField(max_length=20)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    actor_name = models.CharField(max_length=150, blank=True, default='')
    note = models.CharField(max_length=500, blank=True, default='')
    detail = models.JSONField(default=dict, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
