from django.conf import settings
from django.db import models
from django.db.models import Q


class OfficeProfile(models.Model):
    party = models.OneToOneField('rentals.Party', on_delete=models.PROTECT, related_name='office')
    organization = models.ForeignKey('rentals.Organization', on_delete=models.CASCADE)
    code = models.CharField(max_length=40)
    address = models.TextField(blank=True)
    designation = models.CharField(max_length=100, blank=True)
    department = models.CharField(max_length=100, blank=True)
    joining_date = models.DateField(null=True)
    active = models.BooleanField(default=True)
    monthly_salary = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    emergency_contact = models.CharField(max_length=160, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['organization', 'code'], name='office_unique_code'),
            models.CheckConstraint(condition=Q(monthly_salary__gte=0), name='office_nonnegative_salary'),
        ]


class EmploymentChange(models.Model):
    profile = models.ForeignKey(OfficeProfile, on_delete=models.CASCADE, related_name='changes')
    snapshot = models.JSONField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    recorded_at = models.DateTimeField(auto_now_add=True)


class OfficeAttendance(models.Model):
    profile = models.ForeignKey(OfficeProfile, on_delete=models.PROTECT, related_name='attendance')
    date = models.DateField()
    status = models.CharField(max_length=12)
    check_in = models.DateTimeField(null=True)
    check_out = models.DateTimeField(null=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['profile', 'date'], name='office_daily_register')]


class LeaveType(models.Model):
    organization = models.ForeignKey('rentals.Organization', on_delete=models.CASCADE)
    name = models.CharField(max_length=80)
    entitlement = models.PositiveIntegerField(
        null=True, help_text='Optional day entitlement for the configured period'
    )
    start = models.DateField(null=True)
    end = models.DateField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['organization', 'name'], name='office_leave_name')]


class LeaveRequest(models.Model):
    profile = models.ForeignKey(OfficeProfile, on_delete=models.PROTECT, related_name='leaves')
    category = models.ForeignKey(LeaveType, on_delete=models.PROTECT)
    start = models.DateField()
    end = models.DateField()
    reason = models.TextField()
    # Explicitly selected days avoid assuming a working week or weekend policy.
    dates = models.JSONField()
    status = models.CharField(max_length=10, default='Pending')
    created_at = models.DateTimeField(auto_now_add=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+'
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+'
    )
    decided_at = models.DateTimeField(null=True)
    decision = models.TextField(blank=True)
