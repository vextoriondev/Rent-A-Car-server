"""Restore the BYTES of demo files whose content went missing (the host disk is not persistent, so a redeploy wipes uploads while the
database records survive). Uses POST /files/{id}/replace on the existing records: no new records, no duplicates."""
import io, sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import make_api
a = make_api()
def make_img(title, sub, color, size=(900, 600)):
    im = Image.new('RGB', size, color)
    dr = ImageDraw.Draw(im)
    try: f1, f2 = ImageFont.truetype('arial.ttf', 44), ImageFont.truetype('arial.ttf', 26)
    except Exception: f1 = f2 = ImageFont.load_default()
    dr.rectangle([20, 20, size[0] - 20, size[1] - 20], outline='white', width=4)
    dr.text((50, 60), title, fill='white', font=f1)
    dr.text((50, 160), sub, fill='white', font=f2)
    dr.text((50, size[1] - 90), 'FICTIONAL TEST DATA - NOT A REAL DOCUMENT', fill='yellow', font=f2)
    b = io.BytesIO(); im.save(b, 'JPEG', quality=88); return b.getvalue()


def make_pdf(title, sub):
    im = Image.new('RGB', (1240, 1754), 'white')
    dr = ImageDraw.Draw(im)
    try: f1, f2 = ImageFont.truetype('arial.ttf', 54), ImageFont.truetype('arial.ttf', 32)
    except Exception: f1 = f2 = ImageFont.load_default()
    dr.text((100, 150), title, fill='black', font=f1)
    for n, line in enumerate(sub.split('|')): dr.text((100, 300 + n * 60), line, fill='black', font=f2)
    dr.text((100, 1600), 'FICTIONAL TEST DATA - NOT A REAL DOCUMENT', fill='red', font=f2)
    b = io.BytesIO(); im.save(b, 'PDF', resolution=150); return b.getvalue()


cols = ['#1f4e79', '#7b2d26', '#2e5d34', '#5b3a82', '#7a5c00']
restored = missing = failed = 0
for kind in ('document', 'profile'):
    st, d = a.get(a.o(f'/files?kind={kind}&limit=200'))
    for n, it in enumerate(d.get('items', [])):
        probe = a.s.get(f"{a.origin}/backend{it['urls']['thumb' if it['hasThumb'] else 'download']}", timeout=60)
        if probe.status_code == 200:
            continue
        missing += 1
        name = it['fileName']
        if name.lower().endswith('.pdf'):
            data, ct = make_pdf(f'{it["category"] or "Document"} (sample)', f'File: {name}|Restored demo file r' + str(int(__import__('time').time()))), 'application/pdf'
        else:
            data, ct = make_img(name, 'QA DEMO IMAGE r' + str(int(__import__('time').time())), cols[n % 5], (600, 600) if kind == 'profile' else (900, 600)), 'image/jpeg'
        r = a.s.post(f"{a.base}/orgs/{a.org}/files/{it['id']}/replace", files={'file': (name, data, ct)}, headers=a._h(), timeout=180)
        a.calls += 1
        if r.status_code == 200: restored += 1
        else:
            failed += 1; print('  FAIL', name, r.status_code, r.text[:150])
print(f'missing {missing}, restored {restored}, failed {failed}')
