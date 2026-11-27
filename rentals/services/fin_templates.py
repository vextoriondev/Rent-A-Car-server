"""Templates for financial notifications. Only {name} substitution and [optional parts]: no expressions are ever evaluated."""
from decimal import Decimal
from html import escape
from .sms_alpha import render, sms_stats

PLACEHOLDERS = ('party_name', 'party_role', 'title', 'amount', 'action', 'direction_label', 'reference', 'original_reference',
                'period', 'invoice_number', 'vehicle', 'method', 'date', 'balance', 'balance_label', 'breakdown', 'deducted', 'contact')

_TAIL = ' Ref: {reference}.[ Help: {contact}.]'
_BILL = ' Ref: {reference}.[ Billing: {contact}.]'

DEFAULTS = {
    # key: (label, role, sms, email subject, email intro)
    'driver.salary': ('Driver salary payment', 'driver',
        'TASIN: Dear {party_name}, salary Tk {amount} paid[ for {period}].[ Deducted Tk {deducted}.][ {balance_label} Tk {balance}.]' + _TAIL,
        'Salary payment Tk {amount} - {reference}', 'A salary payment has been recorded for you.'),
    'driver.advance': ('Driver advance payment', 'driver', 'TASIN: Dear {party_name}, advance Tk {amount} paid.' + _TAIL,
        'Advance payment Tk {amount} - {reference}', 'An advance has been paid to you.'),
    'driver.fuel': ('Driver fuel/gas money', 'driver', 'TASIN: Dear {party_name}, fuel/gas payment Tk {amount} completed.[ Vehicle: {vehicle}.]' + _TAIL,
        'Fuel/gas payment Tk {amount} - {reference}', 'A fuel/gas payment has been made to you.'),
    'driver.paid': ('Driver other payment', 'driver', 'TASIN: Dear {party_name}, Tk {amount} paid to you.[ {balance_label} Tk {balance}.]' + _TAIL,
        'Payment Tk {amount} - {reference}', 'A payment to you has been recorded.'),
    'owner.paid': ('Owner payment', 'owner', 'TASIN: Dear {party_name}, Tk {amount} paid[ for {period}].[ {balance_label} Tk {balance}.]' + _TAIL,
        'Owner payment Tk {amount} - {reference}', 'A payment to you has been recorded.'),
    'client.received': ('Client payment received', 'client',
        'TASIN: Dear {party_name}, Tk {amount} received[ for invoice {invoice_number}].[ {balance_label} Tk {balance}.]' + _BILL,
        'Payment received Tk {amount} - {reference}', 'We have received your payment. Thank you.'),
    'client.paid': ('Money paid to client', 'client', 'TASIN: Dear {party_name}, Tk {amount} paid to you.' + _BILL,
        'Payment to you Tk {amount} - {reference}', 'A payment from us to you has been recorded.'),
    'vendor.paid': ('Garage/vendor payment', 'vendor', 'TASIN: Dear {party_name}, Tk {amount} paid to you.[ {balance_label} Tk {balance}.]' + _TAIL,
        'Payment Tk {amount} - {reference}', 'A payment to your business has been recorded.'),
    'party.received': ('Money received from a driver/owner/vendor', '', 'TASIN: Dear {party_name}, Tk {amount} received from you.[ {balance_label} Tk {balance}.]' + _TAIL,
        'Money received Tk {amount} - {reference}', 'We have recorded money received from you.'),
    'party.combined': ('Combined payment', '', 'TASIN: Dear {party_name}, Tk {amount} {action}. {breakdown}.' + _TAIL,
        'Combined payment Tk {amount} - {reference}', 'One combined transaction has been recorded.'),
    'party.noncash': ('Non-cash posting (no money moved)', '', 'TASIN: Dear {party_name}, {title}: Tk {amount}. No money was transferred.[ {balance_label} Tk {balance}.]' + _TAIL,
        '{title} Tk {amount} (no money transferred) - {reference}', 'An accounting entry was recorded on your account. No money was transferred.'),
    'party.reversal': ('Reversal / correction', '',
        'TASIN: Dear {party_name}, transaction[ {original_reference}] for Tk {amount} has been reversed. New ref: {reference}.[ Contact: {contact}.]',
        'Reversal of Tk {amount} - {reference}', 'A previously recorded transaction has been reversed. This is a correction, not a payment.'),
    'admin.alert': ('Admin financial alert', 'admin',
        'TASIN: {title}.[ {party_role}: {party_name}.] {direction_label}: Tk {amount}.[ {breakdown}.] Ref: {reference}.',
        'Admin: {title} Tk {amount} - {reference}', 'A financial transaction was recorded.'),
}

DEMO = {'party_name': 'Karim Mia', 'party_role': 'Driver', 'title': 'Salary payment', 'amount': '18,000', 'action': 'paid', 'direction_label': 'Paid',
        'reference': 'TXN-DEMO-000125', 'original_reference': 'TXN-DEMO-000101', 'period': 'Nov 2026', 'invoice_number': 'INV-DEMO-007',
        'vehicle': 'DHAKA METRO GA 11-2233', 'method': 'Cash', 'date': '28 Nov 2026', 'balance': '2,000', 'balance_label': 'Remaining salary due',
        'breakdown': 'Salary 18,000; Fuel/Gas 2,500', 'deducted': '1,000', 'contact': '01700000000'}


def tk(value) -> str:
    """22000.00 -> 22,000 ; 1250.50 -> 1,250.50 (Decimal only, no float)."""
    d = Decimal(value).quantize(Decimal('0.01'))
    s = f'{d:,.2f}'
    return s[:-3] if s.endswith('.00') else s


def unknown(text: str) -> list:
    import re
    return sorted({n for n in re.findall(r'\{(\w+)\}', text or '') if n not in PLACEHOLDERS})


def effective(org, key) -> tuple:
    """(sms, subject, intro, version) with the organization's overrides applied."""
    from ..models import NotifyTemplate
    label, role, sms, subject, intro = DEFAULTS[key]
    row = NotifyTemplate.objects.filter(organization=org, key=key).first()
    if not row:
        return sms, subject, intro, 0
    return row.sms.strip() or sms, row.email_subject.strip() or subject, row.email_intro.strip() or intro, row.version


def preview(key, sms='', subject='', intro='') -> dict:
    label, role, d_sms, d_subject, d_intro = DEFAULTS[key]
    s, su, it = sms.strip() or d_sms, subject.strip() or d_subject, intro.strip() or d_intro
    values = dict(DEMO)
    if role:
        values['party_role'] = role.title()
    text = render(s, values)
    rows = [('Transaction reference', values['reference']), ('Date', values['date']), ('Amount', f"Tk {values['amount']}")]
    return {'text': text, **sms_stats(text), 'unknown': sorted(set(unknown(s) + unknown(su) + unknown(it))), 'subject': render(su, values),
            'html': email_html('TASIN ENTERPRISE', {}, render(su, values), values['party_name'], render(it, values), rows,
                               [('Salary', '18,000'), ('Fuel/Gas', '2,500')], '20,500', 'Help: ' + values['contact'], True)}


def email_html(company, company_info, heading, recipient, intro, rows, lines, total, contact_line, is_test) -> str:
    """Responsive, inline-styled, everything escaped. Only data passed in is shown (no invented logo or address)."""
    e = lambda v: escape(str(v))
    cell = 'padding:6px 8px;border-bottom:1px solid #e2e8f0;font-size:14px;'
    table = ''.join(f'<tr><td style="{cell}color:#64748b">{e(k)}</td><td style="{cell}text-align:right">{e(v)}</td></tr>' for k, v in rows if v)
    items = ''
    if lines:
        body = ''.join(f'<tr><td style="{cell}">{e(k)}</td><td style="{cell}text-align:right">Tk {e(v)}</td></tr>' for k, v in lines)
        items = f'<h3 style="font-size:14px;margin:18px 0 6px">Breakdown</h3><table role="presentation" width="100%" cellspacing="0">{body}</table>'
    footer = ' · '.join(e(v) for v in (company_info.get('address'), company_info.get('phone'), company_info.get('email')) if v)
    banner = '<div style="background:#fef3c7;color:#92400e;padding:8px 20px;font-size:12px">TEST NOTIFICATION - not a real financial receipt.</div>' if is_test else ''
    return ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
            '<body style="margin:0;background:#f1f5f9;font-family:Arial,Helvetica,sans-serif;color:#0f172a">'
            '<table role="presentation" width="100%" cellspacing="0" style="padding:12px"><tr><td align="center">'
            '<table role="presentation" width="100%" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:8px;overflow:hidden">'
            f'<tr><td style="background:#0f2547;color:#ffffff;padding:16px 20px;font-size:18px;font-weight:bold">{e(company)}</td></tr>'
            f'<tr><td>{banner}</td></tr><tr><td style="padding:20px"><h2 style="font-size:17px;margin:0 0 12px">{e(heading)}</h2>'
            f'<p style="font-size:14px">Dear {e(recipient)},</p><p style="font-size:14px">{e(intro)}</p>'
            f'<table role="presentation" width="100%" cellspacing="0">{table}</table>{items}'
            + (f'<p style="font-size:16px;font-weight:bold;text-align:right">Total: Tk {e(total)}</p>' if total else '')
            + (f'<p style="font-size:14px">{e(contact_line)}</p>' if contact_line else '')
            + f'</td></tr><tr><td style="background:#f8fafc;color:#64748b;padding:12px 20px;font-size:12px">{e(company)}'
            + (f'<br>{footer}' if footer else '') + '</td></tr></table></td></tr></table></body></html>')
