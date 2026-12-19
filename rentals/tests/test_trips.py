from django.contrib.auth import get_user_model
from django.test import TestCase
from rentals.models import Organization, Membership, Party, PartyUser, Vehicle, Duty, MileageLog


class Trips(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = Organization.objects.create(name='Trip checks')
        cls.admin = get_user_model().objects.create_user('manager')
        cls.user = get_user_model().objects.create_user('driver')
        for user, role in [(cls.admin, 'admin'), (cls.user, 'driver')]:
            Membership.objects.create(user=user, organization=cls.org, role=role)
        cls.owner, cls.driver, cls.customer = [
            Party.objects.create(organization=cls.org, kind=k, name=k) for k in ('owner','driver','customer')]
        cls.car = Vehicle.objects.create(organization=cls.org, owner=cls.owner, registration='ABC')
        PartyUser.objects.create(organization=cls.org, user=cls.user, party=cls.driver)
        cls.base = f'/api/v1/orgs/{cls.org.pk}/'
        cls.duty = dict(date='2026-12-15', started_at='2026-12-15T22:00', ended_at='2026-12-17T06:00',
                        client_name='Guest', customer_address='Dhaka', customer_contact='01700000001',
                        driver_name='External', vehicle_reg='EXT', owner_name='Outside', pickup_location='A',
                        destination='B', agreed_rent=450)
        cls.km = dict(driver_id=cls.driver.pk, vehicle_id=cls.car.pk, started_at='2026-12-15T22:30',
                      ended_at='2026-12-16T00:10', start_km='10', end_km='42.5')

    def setUp(self):
        self.client.force_login(self.admin)

    def send(self, path, body, code=200, method='post'):
        result = getattr(self.client, method)(self.base+path, data=body, content_type='application/json')
        self.assertEqual(result.status_code, code, result.content[:300])
        return result.json()

    def test_walk_in_and_edit(self):
        pk = self.send('tasin-duties',self.duty)['id']
        path = 'tasin-duties/'+pk
        self.send(path, dict(self.duty, destination='C'), method='put')
        saved = self.client.get(self.base+'tasin-duties?date_val=2026-12-16').json()[0]
        self.assertEqual((saved['clientId'], saved['destination'], saved['ownerName']), ('','C','Outside'))
        self.assertEqual(Party.objects.count(),3)
        self.send(path+'/status', {'status':'Completed'})
        self.assertEqual(self.send(path+'/walkin-invoice',{})['invoice'],'WI-'+pk)
        self.send(path+'/walkin-invoice',{},409)
        self.send(path,self.duty,409,'put')

    def test_registered_mixed_schedule(self):
        data = dict(self.duty, driver_id=str(self.driver.pk), vehicle_id=str(self.car.pk), client_id=str(self.customer.pk))
        self.send('tasin-duties',dict(data, client_id=str(self.owner.pk)),404)
        self.send('tasin-duties',dict(data,ended_at='2026-12-12T01:00'),422)
        pk = self.send('tasin-duties',data)['id']
        self.send('tasin-duties',dict(data,client_id=''),409)
        self.send('tasin-duties/'+pk,dict(data,client_id=''),method='put')
        d=Duty.objects.get(pk=pk)
        self.assertIsNone(d.client)
        self.assertEqual((d.driver,d.owner,d.vehicle),(self.driver,self.owner,self.car))
        self.send('tasin-duties',dict(data,date='2026-12-17',started_at='2026-12-17T06:00',ended_at='2026-12-17T09:00'))

    def test_mileage(self):
        self.send('kilometers',dict(self.km,end_km=1),422)
        self.send('kilometers',dict(self.km,start_km=-1),422)
        pk=self.send('kilometers', self.km)['id']
        path=f'kilometers/{pk}'
        self.send('kilometers',self.km,409)
        self.send('kilometers',dict(self.km,started_at='2026-12-15T23:50'),409)
        self.send(path+'/bill',{'rate':3},422)
        self.send(path,self.km,method='put')
        self.send(path+'/approve',{})
        bill=self.send(path+'/bill',{'rate':3})
        self.assertEqual(bill['amount'],'97.50')
        self.send(path+'/bill',{'rate':3},409)
        self.send(path,self.km,409,'put')
        later=dict(self.km,started_at='2026-12-16T01:00',ended_at='2026-12-16T02:00',start_km=0,end_km=0)
        self.send('kilometers',later,422)
        self.send('kilometers',dict(later,reset_reason='New instrument'))
        car=Vehicle.objects.create(organization=self.org,registration='XYZ',owner=self.owner)
        self.send('kilometers',dict(later,vehicle_id=car.pk, started_at='2026-12-16T03:00',ended_at='2026-12-16T04:00'))
        self.assertEqual(MileageLog.objects.count(),3)

    def test_driver_scope(self):
        duty=self.send('tasin-duties',dict(self.duty,driver_id=str(self.driver.pk),vehicle_id=str(self.car.pk)))
        self.client.force_login(self.user)
        self.send('kilometers',dict(self.km,driver_id=self.owner.pk),422)
        self.send('kilometers',dict(self.km,reset_reason='Reset'),403)
        pk=self.send('kilometers',dict(self.km,duty_id=duty['id']))['id']
        self.send('kilometers',self.km,409)
        self.send(f'kilometers/{pk}/approve',{},403)
        rows=self.client.get(self.base+'kilometers?start=2026-12-15&end=2026-12-15').json()
        self.assertEqual(len(rows['rows']),1)
        self.assertFalse(rows['bill'])


    def test_overlapping_report_dates_and_snapshot(self):
        data = dict(self.duty, driver_id=str(self.driver.pk), vehicle_id=str(self.car.pk))
        duty = self.send('tasin-duties', data)['id']
        self.driver.name = 'New name'
        self.driver.save()
        self.send('tasin-duties/'+duty, dict(data, description='Updated'), method='put')
        window = dict(start_date='2026-12-16', end_date='2026-12-16', fields=[])
        row = self.send('custom-report-builder', dict(window, module='duties'))['rows'][0]
        self.assertEqual((row['driver'], row['client'], row['owner']), ('driver', 'Guest', 'owner'))
        self.assertEqual(row['end'], '2026-12-17T06:00+06:00')
        self.send('tasin-maintenance', dict(date=data['date'], started_at=data['started_at'],
                  ended_at=data['ended_at'], vehicle_reg='ABC', garage_name='Workshop',
                  problem_description='Repair', service_type='Custom', custom_purpose='Mirror replacement'))
        work = self.send('custom-report-builder', dict(window, module='maintenance'))['rows'][0]
        self.assertEqual(work['type'], 'Mirror replacement')

    def test_approval_and_rounding(self):
        data = dict(self.km, start_km='0', end_km='0.50', rate='2.01')
        path = 'kilometers/'+str(self.send('kilometers', data)['id'])
        self.send(path+'/approve', {})
        self.send(path, dict(data, notes='Correction'), method='put')
        self.send(path+'/bill', {'rate':'2.01'}, 422)
        self.send(path+'/approve', {})
        self.send(path+'/bill', {'rate':'2.02'}, 422)
        bill = self.send(path+'/bill', {'rate':'2.01'})
        self.assertEqual(bill['amount'], '1.01')

    def test_inventory_conflict(self):
        part = dict(name='Bearing', part_code='A-1', supplier='Workshop', quantity=5, notes='Original')
        self.send('spare-parts', part)
        self.send('spare-parts', dict(part, expected_quantity=4), 409)
        del part['notes']
        self.send('spare-parts', dict(part, expected_quantity=5, quantity=3))
        row = self.client.get(self.base+'spare-parts').json()[0]
        self.assertEqual((row['quantity'], row['notes']), (3, 'Original'))

    def test_workspace_and_external_mileage(self):
        org = Organization.objects.create(name='Separate workspace')
        owner = Party.objects.create(organization=org, kind='owner', name='Other owner')
        car = Vehicle.objects.create(organization=org, registration='Other', owner=owner)
        self.send('kilometers', dict(self.km, vehicle_id=car.pk), 422)
        self.send('tasin-duties', dict(self.duty, vehicle_id=str(car.pk)), 404)
        self.assertEqual(self.client.get(f'/api/v1/orgs/{org.pk}/kilometers?start=2026-12-15&end=2026-12-16').status_code, 403)
        pk = self.send('tasin-duties', self.duty)['id']
        trip = dict(self.km, duty_id=pk, vehicle_id=None, driver_id=None)
        logged = self.send('kilometers', trip)
        self.assertEqual((logged['driver'],logged['vehicle']), ('External','EXT'))
        self.send('tasin-duties/'+pk, dict(self.duty, vehicle_reg='Changed'), 409, 'put')
        self.send('kilometers', dict(trip, ended_at='2026-12-18T00:00'), 422)
