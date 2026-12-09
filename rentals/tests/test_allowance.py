"""Task 03: configurable automatic daily allowance (manual / per duty / per attendance day)."""
import json
from datetime import date
from decimal import Decimal as D
from rentals.models import AccountTransaction, DriverAttendance, Duty, Membership, Party, PartyDetail
from rentals.services import finance as fin
from rentals.tests.test_invoicing_final import Base

TODAY = date.today()
PREV = date(TODAY.year - 1, 12, 1) if TODAY.month == 1 else date(TODAY.year, TODAY.month - 1, 1)
PERIOD = PREV.strftime('%Y-%m')


class AllowanceTests(Base):
    def setUp(self):
        super().setUp()
        Membership.objects.filter(user_id=self.c.session['_auth_user_id']).update(is_super_admin=True)
        self.drv = Party.objects.create(organization=self.org, kind='driver', name='Jabbar', phone='01700000009')
        PartyDetail.objects.create(party=self.drv, monthly_salary=25000, daily_allowance=300, status='Active')

    def mode(self, m):
        r = self.c.put(f'/api/v1/orgs/{self.org.pk}/finance-settings', data=json.dumps({'allowance_mode': m}), content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)

    def attend(self, days, status='Present'):
        for d in days:
            DriverAttendance.objects.create(organization=self.org, driver=self.drv, date=PREV.replace(day=d), status=status)

    def run_gen(self, **kw):
        return self.post('allowance-runs', {'period': PERIOD, **kw})

    def payable(self):
        return fin.balance(self.drv, fin.A.DRIVER_SALARY)

    def test_manual_mode_does_not_generate(self):
        self.attend(range(1, 6))
        self.assertEqual(self.run_gen().status_code, 409)
        self.assertEqual(self.payable(), 0)

    def test_per_attendance_300_x_20_days_is_6000_once(self):
        self.mode('per_attendance')
        self.attend(range(1, 21))
        self.attend([21, 22], 'Absent'); self.attend([23], 'Leave')          # not eligible; 24+ unrecorded: not present
        cash_rows = AccountTransaction.objects.count()
        r = self.run_gen()
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()['total'], r.json()['created'][0]['units']), ('6000.00', 20))
        self.assertEqual(self.payable(), D('6000'))
        again = self.run_gen().json()
        self.assertEqual((again['total'], again['created']), ('0.00', []))
        self.assertEqual(self.payable(), D('6000'))
        self.assertEqual(AccountTransaction.objects.count(), cash_rows)       # an accrual, not a second cash expense
        self.attend([25])                                                     # a later record adds only its own 300
        self.assertEqual(self.run_gen().json()['total'], '300.00')
        self.assertEqual(self.payable(), D('6300'))

    def test_per_duty_counts_completed_only(self):
        self.mode('per_duty')
        for i, st in enumerate(['Completed', 'Completed', 'Cancelled', 'Scheduled']):
            Duty.objects.create(organization=self.org, duty_id=f'D{i}', date=PREV.replace(day=3 + i), client=self.client_a, client_name='A', vehicle=self.vehicle,
                                vehicle_reg='DHA-1', driver=self.drv, driver_name='Jabbar', pickup_location='a', destination='b', status=st)
        r = self.run_gen().json()
        self.assertEqual((r['total'], r['created'][0]['units']), ('600.00', 2))
        done = Duty.objects.filter(status='Completed').first()
        Duty.objects.filter(pk=done.pk).update(status='Cancelled')            # cancelled later: history stays, but it is reported
        r2 = self.run_gen().json()
        self.assertEqual(self.payable(), D('600'))
        self.assertEqual(len(r2['cancelledAfterPosting']), 1)

    def test_salary_independent_scenario_with_allowance_and_deductions(self):
        """25,000 + 2,000 bonus + 3,000 allowance + 2,000 overtime + 3,000 previous = 35,000; less 5,000 advance and 2,000 fuel = 28,000; pay 20,000 -> 8,000."""
        self.mode('per_attendance')
        self.attend(range(1, 11))                                             # 10 days x 300
        fin.set_opening_balance(self.org, self.drv, None, 'salary_due', D('3000'), PREV)
        self.assertEqual(self.post('salary-accruals', {'period': PERIOD}).status_code, 200)
        self.assertEqual(self.run_gen().json()['total'], '3000.00')
        for kind, amt, k in (('bonus', 2000, 'b'), ('overtime', 2000, 'o')):
            self.assertEqual(self.post(f'drivers/{self.drv.pk}/earnings', {'kind': kind, 'amount': amt, 'date': str(PREV)}, k).status_code, 200)
        self.assertEqual(self.payable(), D('35000'))
        self.assertEqual(self.post(f'drivers/{self.drv.pk}/earnings', {'kind': 'daily_allowance', 'amount': 300, 'date': str(PREV)}, 'x').status_code, 409)
        self.assertEqual(self.payable(), D('35000'))                          # manual entry refused: never counted twice

    def test_reversal_frees_the_records(self):
        self.mode('per_attendance')
        self.attend([1, 2])
        eid = self.run_gen().json()['created'][0]['entryId']
        self.assertEqual(self.post(f'allowance-runs/{eid}/reverse', {'reason': 'wrong rate'}).status_code, 200)
        self.assertEqual(self.post(f'allowance-runs/{eid}/reverse', {'reason': 'again'}).status_code, 409)
        self.assertEqual(self.payable(), 0)
        self.assertEqual(self.run_gen().json()['total'], '600.00')            # authorised correction releases them

    def test_zero_rate_is_reported_not_posted(self):
        self.mode('per_attendance')
        PartyDetail.objects.filter(party=self.drv).update(daily_allowance=0)
        self.attend([1])
        r = self.run_gen().json()
        self.assertEqual((r['created'], len(r['missingRate'])), ([], 1))


class SalaryScenarioTests(AllowanceTests):
    def test_task04_independent_salary_scenario(self):
        """Basic 25,000 + bonus 2,000 + allowance 3,000 + overtime 2,000 + previous 3,000 = 35,000; less advance 5,000 and fuel advance 2,000 = 28,000;
        pay 20,000 -> remaining 8,000. Deductions are settlements, not cash: only the original issues and the 20,000 leave the account."""
        self.mode('per_attendance')
        self.attend(range(1, 11))
        fin.set_opening_balance(self.org, self.drv, None, 'salary_due', D('3000'), PREV)
        self.post('salary-accruals', {'period': PERIOD})
        self.run_gen()
        for kind, amt, k in (('bonus', 2000, 'b'), ('overtime', 2000, 'o')):
            self.post(f'drivers/{self.drv.pk}/earnings', {'kind': kind, 'amount': amt, 'date': str(PREV)}, k)
        self.assertEqual(self.post(f'drivers/{self.drv.pk}/advances', {'amount': 5000, 'date': str(PREV), 'account_id': self.cash.pk}, 'a1').status_code, 200)
        self.assertEqual(self.post(f'drivers/{self.drv.pk}/fuel-gas', {'amount': 2000, 'date': str(PREV), 'direction': 'driver_owes', 'account_id': self.cash.pk}, 'f1').status_code, 200)
        cash_rows = AccountTransaction.objects.filter(transaction_type='Expense').count()
        body = {'salary_month': PERIOD, 'payment_date': str(PREV), 'account_id': self.cash.pk, 'advance_adjustment': 5000, 'fuel_gas_settlement': 2000,
                'fuel_gas_mode': 'salary_deduction', 'amount_paid': 20000}
        r = self.post(f'drivers/{self.drv.pk}/salary-payments', body, 'sp1')
        self.assertEqual(r.status_code, 200, r.content)
        j = r.json()
        self.assertEqual((j['netPayable'], j['amountPaid'], j['remainingSalaryDue']), ('28000.00', '20000.00', '8000.00'))
        self.assertEqual(self.payable(), D('8000'))
        self.assertEqual(fin.balance(self.drv, fin.A.DRIVER_ADVANCE), 0)
        self.assertEqual(fin.balance(self.drv, fin.A.DRIVER_FUEL_GAS), 0)
        self.assertEqual(AccountTransaction.objects.filter(transaction_type='Expense').count(), cash_rows + 1)   # only the 20,000
        self.assertEqual(self.post(f'drivers/{self.drv.pk}/salary-payments', body, 'sp2').status_code, 409)      # duplicate month refused
        replay = self.post(f'drivers/{self.drv.pk}/salary-payments', body, 'sp1')
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(self.payable(), D('8000'))
