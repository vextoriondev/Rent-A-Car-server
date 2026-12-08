"""Regression tests for the security defects reproduced in the 2026-12-08 audit."""
import json
from datetime import date
from django.contrib.auth import get_user_model
from django.test import TestCase, Client, override_settings
from rentals.models import Organization, Branch, Membership, Duty, TripDispatch, AccessRequest, UserModulePermission
from rentals.rbac import is_super_admin

User = get_user_model()
PASSWORD = 'Str0ng-Passphrase-91'


class Base(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='A')
        self.other = Organization.objects.create(name='B')
        branch = Branch.objects.create(organization=self.org, name='Main')
        self.admin = User.objects.create_user('orgadmin', password=PASSWORD)
        Membership.objects.create(organization=self.org, user=self.admin, role='admin', branch=branch)
        self.boss = User.objects.create_user('boss', password=PASSWORD)
        Membership.objects.create(organization=self.org, user=self.boss, role='admin', is_super_admin=True)
        self.staff = User.objects.create_user('worker', password=PASSWORD)
        Membership.objects.create(organization=self.org, user=self.staff, role='staff', branch=branch)

    def as_(self, user):
        c = Client()
        c.force_login(user)
        return c

    def send(self, user, method, path, body):
        return getattr(self.as_(user), method)(f'/api/v1/orgs/{self.org.pk}/{path}', data=json.dumps(body), content_type='application/json')

    def users(self, user, body):
        return self.send(user, 'post', 'tasin-settings/users', body)


class EscalationTests(Base):
    SPELLINGS = ['super_admin', 'superadmin', 'SuperAdmin', 'SUPER_ADMIN', 'super-admin', 'Super Admin', ' superadmin ']

    def test_admin_cannot_create_a_super_admin_under_any_spelling(self):
        for i, role in enumerate(self.SPELLINGS):
            r = self.users(self.admin, {'username': f'x{i}', 'password': PASSWORD, 'role': role})
            self.assertEqual(r.status_code, 403, (role, r.content))
            self.assertFalse(User.objects.filter(username=f'x{i}').exists())

    def test_admin_cannot_promote_themselves(self):
        for role in self.SPELLINGS:
            r = self.send(self.admin, 'put', f'tasin-settings/users/{self.admin.pk}/profile', {'role': role})
            self.assertEqual(r.status_code, 403, (role, r.content))
        self.assertFalse(is_super_admin(self.admin, self.org))

    def test_unknown_role_is_refused(self):
        self.assertEqual(self.users(self.boss, {'username': 'y', 'password': PASSWORD, 'role': 'root'}).status_code, 422)

    def test_super_admin_may_create_a_super_admin(self):
        r = self.users(self.boss, {'username': 'second', 'password': PASSWORD, 'role': 'superadmin'})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(is_super_admin(User.objects.get(username='second'), self.org))


class DelegationTests(Base):
    # the default admin holds no 'delete' on owners
    HIDDEN = {'owners': {'can_view': False, 'can_delete': True}}

    def test_delete_without_view_is_still_checked_on_create(self):
        r = self.users(self.admin, {'username': 'z', 'password': PASSWORD, 'module_permissions': self.HIDDEN})
        self.assertEqual(r.status_code, 403, r.content)

    def test_delete_without_view_is_still_checked_on_profile_update(self):
        r = self.send(self.admin, 'put', f'tasin-settings/users/{self.staff.pk}/profile', {'module_permissions': self.HIDDEN})
        self.assertEqual(r.status_code, 403, r.content)
        self.assertFalse(UserModulePermission.objects.filter(user=self.staff, can_delete=True).exists())

    def test_initial_modules_cannot_grant_what_the_actor_lacks(self):
        r = self.users(self.admin, {'username': 'z2', 'password': PASSWORD, 'role': 'admin', 'initial_modules': ['owners']})
        self.assertEqual(r.status_code, 403, r.content)

    def test_access_request_approval_checks_every_action(self):
        req = AccessRequest.objects.create(organization=self.org, user=self.staff, requested_module='owners', can_view=True, can_delete=True)
        r = self.send(self.admin, 'post', f'access-requests/{req.pk}/approve', {})
        self.assertEqual(r.status_code, 403, r.content)
        req.refresh_from_db()
        self.assertEqual(req.status, 'Pending')

    def test_admin_can_still_create_an_ordinary_user(self):
        r = self.users(self.admin, {'username': 'plain', 'password': PASSWORD, 'role': 'staff'})
        self.assertEqual(r.status_code, 200, r.content)


class PasswordAndRegistrationTests(Base):
    def test_weak_passwords_refused_on_create_and_reset(self):
        for pw in ('a', '12345678', 'password'):
            self.assertEqual(self.users(self.boss, {'username': 'weak', 'password': pw}).status_code, 422, pw)
            self.assertEqual(self.send(self.boss, 'post', f'tasin-settings/users/{self.staff.pk}/reset-password', {'new_password': pw}).status_code, 422, pw)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.check_password(PASSWORD))

    @override_settings(ALLOW_PUBLIC_REGISTRATION=False)
    def test_public_registration_is_closed_by_default(self):
        before = Organization.objects.count()
        r = Client().post('/api/v1/auth/register', data=json.dumps({'organization_name': 'N', 'username': 'stranger', 'password': PASSWORD}), content_type='application/json')
        self.assertEqual(r.status_code, 403, r.content)
        self.assertEqual(Organization.objects.count(), before)


class IsolationTests(Base):
    def test_dispatch_history_of_another_organization_is_not_visible(self):
        duty = Duty.objects.create(organization=self.other, duty_id='DTY-9', date=date.today(), client_name='Secret', vehicle_reg='X', driver_name='D', pickup_location='a', destination='b')
        TripDispatch.objects.create(duty=duty, channel='SMS', driver_phone='01700000000', status='Sent')
        r = self.as_(self.admin).get(f'/api/v1/orgs/{self.org.pk}/duties/{duty.pk}/dispatches')
        self.assertEqual(r.status_code, 404, r.content)
        self.assertNotIn(b'01700000000', r.content)

    def test_permissions_of_another_organizations_user_are_not_visible(self):
        foreign = User.objects.create_user('foreign', password=PASSWORD)
        Membership.objects.create(organization=self.other, user=foreign, role='admin')
        r = self.as_(self.admin).get(f'/api/v1/orgs/{self.org.pk}/rbac/permissions?user_id={foreign.pk}')
        self.assertEqual(r.status_code, 404, r.content)

    def test_removing_a_user_here_keeps_their_account_for_another_organization(self):
        Membership.objects.create(organization=self.other, user=self.staff, role='staff')
        r = self.as_(self.boss).delete(f'/api/v1/orgs/{self.org.pk}/tasin-settings/users/{self.staff.pk}')
        self.assertEqual(r.status_code, 200, r.content)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.is_active)
        self.assertFalse(Membership.objects.filter(user=self.staff, organization=self.org).exists())

    def test_five_failures_from_one_address_do_not_lock_out_another(self):
        def login(ip, pw):
            return Client().post('/api/v1/auth/login', data=json.dumps({'username': 'worker', 'password': pw}), content_type='application/json', HTTP_X_FORWARDED_FOR=ip)
        for _ in range(5):
            login('203.0.113.9', 'nope')
        self.assertEqual(login('203.0.113.9', PASSWORD).status_code, 429)
        self.assertEqual(login('198.51.100.4', PASSWORD).status_code, 200)
