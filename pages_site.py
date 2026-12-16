r"""Builds the GitHub Pages site for the Instagram bot from a repo whose media is stored in Git LFS.

GitHub Pages never serves LFS files itself (it would serve the small pointer text instead of the video),
so .github/workflows/pages.yml runs this script, downloads the real files, and deploys them with
actions/deploy-pages.

To stay inside Pages' 1 GB site limit and the LFS download allowance, only the media that Instagram
still needs soon goes online: every Reel and carousel due between 12 hours ago and DAYS_AHEAD days
from now that is not in publish_log_instagram.json yet.

    python pages_site.py list      -> prints the LFS paths to download (comma-separated, for git lfs pull --include)
    python pages_site.py build     -> writes _site/ (index.html, .nojekyll, media/, carousels/)
"""
import datetime as dt, json, os, shutil, sys
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
DAYS_AHEAD = float(os.environ.get('PAGES_DAYS_AHEAD', '4'))
SITE = os.path.join(HERE, '_site')
POINTER = b'version https://git-lfs'


def load(name, default):
    p = os.path.join(HERE, name)
    return json.load(open(p, encoding='utf-8')) if os.path.exists(p) else default


def wanted():
    sched = load('publish_schedule.json', {'items': []})
    log = load('publish_log_instagram.json', {'posts': {}}).get('posts', {})
    tz = ZoneInfo(sched.get('timezone', 'Europe/Berlin'))
    now = dt.datetime.now(tz)
    lo, hi = now - dt.timedelta(hours=12), now + dt.timedelta(days=DAYS_AHEAD)
    paths, rows = [], []
    for it in sched['items']:
        ig = it.get('instagram')
        if not ig:
            continue
        for kind, d, t in (('reel', ig.get('date'), ig.get('time', '19:00')),
                           ('carousel', ig.get('carousel_date'), ig.get('carousel_time', '12:00'))):
            if not d or f"{it['id']}:{kind}" in log:
                continue
            when = dt.datetime.fromisoformat(f'{d}T{t}').replace(tzinfo=tz)
            if not lo <= when <= hi:
                continue
            if kind == 'reel':
                p = f"media/{os.path.basename(it['file'])}"
                if os.path.exists(os.path.join(HERE, p)):
                    paths.append(p)
            else:
                cdir = os.path.join(HERE, 'carousels', it['id'])
                if os.path.isdir(cdir):
                    paths += [f"carousels/{it['id']}/{f}" for f in sorted(os.listdir(cdir))
                              if f.lower().endswith(('.jpg', '.jpeg'))]
            rows.append((when.strftime('%a %d %b %H:%M'), it['id'], kind))
    return paths, rows


def build():
    paths, rows = wanted()
    if os.path.exists(SITE):
        shutil.rmtree(SITE)
    os.makedirs(SITE)
    open(os.path.join(SITE, '.nojekyll'), 'w').close()
    bad = []
    for p in paths:
        src = os.path.join(HERE, p)
        with open(src, 'rb') as f:
            if f.read(len(POINTER)) == POINTER:          # LFS file was not downloaded
                bad.append(p); continue
        dst = os.path.join(SITE, p)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    html = ("<!doctype html><meta charset='utf-8'><title>Painted Clues · media</title>"
            "<style>body{font:16px system-ui;background:#141414;color:#F2EBDD;padding:32px}"
            "td{padding:6px 14px;border-bottom:1px solid #333}</style>"
            "<h1>Painted Clues</h1><p>Media online for the next posts.</p><table>"
            + ''.join(f'<tr><td>{w}</td><td>{i}</td><td>{k}</td></tr>' for w, i, k in rows) + '</table>')
    open(os.path.join(SITE, 'index.html'), 'w', encoding='utf-8').write(html)
    size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(SITE) for f in fs) / 1e6
    print(f'_site: {len(paths) - len(bad)} media files, {size:.0f} MB, {len(rows)} posts due in the next {DAYS_AHEAD:g} days')
    for p in bad:
        print('ERROR still an LFS pointer (not downloaded):', p)
    if size > 950:
        print('ERROR site is over the 1 GB GitHub Pages limit; lower PAGES_DAYS_AHEAD')
    return 1 if bad or size > 950 else 0


if __name__ == '__main__':
    if sys.argv[1:] == ['list']:
        print(','.join(wanted()[0]) or 'NONE')
    else:
        sys.exit(build())
