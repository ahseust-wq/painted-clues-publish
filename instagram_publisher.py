"""Painted Clues - Instagram publisher bot.

Normal setup (no PC needed): this script lives in a public GitHub repository together with the Reels
(media/*.mp4) and carousel images (carousels/<id>/*.jpg). GitHub Pages serves those files at
https://<you>.github.io/<repo>/..., and a GitHub Actions workflow runs `run` every 15 minutes. When an item's
time in publish_schedule.json has come, the bot gives Instagram the github.io link, waits for processing,
publishes, and the workflow commits publish_log_instagram.json so nothing is ever posted twice.

Instagram's API has no scheduling of its own: "scheduled" here means the workflow posts at the right time.

Settings come from environment variables (GitHub: Settings -> Secrets and variables -> Actions):
  IG_ACCESS_TOKEN  (secret)    long-lived token
  IG_USER_ID       (secret)    Instagram account ID
  IG_HOST          (variable)  graph.instagram.com  = "Instagram API with Instagram Login" (no Facebook Page needed;
                                                     token lasts 60 days, refresh-token.yml renews it monthly)
                               graph.facebook.com   = "Instagram API with Facebook Login" (needs a linked Facebook
                                                     Page; Page token does not expire)
  PUBLIC_BASE_URL  (variable)  e.g. https://yourname.github.io/painted-clues-publish
On a PC the same values can sit in ig_config.json instead. Without PUBLIC_BASE_URL the bot falls back to
uploading the video file from this computer (Facebook Login host only).

Commands:
  python instagram_publisher.py check            account, token and today's publishing allowance
  python instagram_publisher.py plan             what goes out when, and whether each file is online
  python instagram_publisher.py run [--dry-run]  post everything that is due (up to GRACE_HOURS late)
  python instagram_publisher.py post c003 [--kind reel|carousel] [--force]   post one item now
  python instagram_publisher.py status
  python instagram_publisher.py refresh-token    (Instagram Login only) prints a renewed 60-day token
  python instagram_publisher.py setup --app-id ID --app-secret SECRET --user-token TOKEN
                                                 (Facebook Login only) short token -> Page token + account ID
Needs:  pip install requests tzdata
"""
import argparse, datetime as dt, json, os, sys, time

for _s in (sys.stdout, sys.stderr):                      # Windows logs: keep ü, · and … printable
    try:
        _s.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEDULE = os.path.join(HERE, 'publish_schedule.json')
LOG = os.path.join(HERE, 'publish_log_instagram.json')
CONFIG = os.path.join(HERE, 'ig_config.json')
API_VERSION = os.environ.get('IG_API_VERSION', 'v25.0')
BLOCK_CODES = ('4 ', '9 ', '368 ', '17 ', '32 ', '613 ')  # Instagram "we restrict certain activity" / rate limits
COOLDOWN_HOURS = 12        # after such an error, that kind of post (reel or carousel) pauses this long
MAX_TRIES = 3              # a post that keeps failing is given up after this many attempts
GRACE_HOURS = 20           # GitHub often runs the 15-min schedule only every few hours; late posts still go out
THUMB_OFFSET_MS = 300      # Reel cover = this moment of the video (frame 1 is the hook headline)
SHARE_TO_FEED = True
MEDIA_DIR = 'media'        # Reels in the repo/site:      media/c001_short.mp4
CAROUSEL_DIR = 'carousels'  # carousel slides:            carousels/c002/01.jpg ... 07.jpg (JPEG, 1080x1350)


# ------------------------------------------------------------------ settings
def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    return default


def save_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def settings(need_token=True):
    c = load_json(CONFIG, {})
    s = dict(token=os.environ.get('IG_ACCESS_TOKEN') or c.get('access_token', ''),
             ig=os.environ.get('IG_USER_ID') or c.get('ig_user_id', ''),
             host=os.environ.get('IG_HOST') or c.get('host', 'graph.facebook.com'),
             base=(os.environ.get('PUBLIC_BASE_URL') or c.get('public_base_url', '')).rstrip('/'))
    if need_token and not (s['token'] and s['ig']):
        sys.exit('No Instagram token / account ID. Set the IG_ACCESS_TOKEN and IG_USER_ID secrets '
                 '(GitHub) or ig_config.json (PC). See PUBLISHING_SETUP.md.')
    return s


def graph(s):
    return f"https://{s['host']}/{API_VERSION}"


def stamp():
    return dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def local_dt(sched, date, time_):
    from zoneinfo import ZoneInfo
    return dt.datetime.fromisoformat(f'{date}T{time_}').replace(tzinfo=ZoneInfo(sched['timezone']))


def tomorrow_line(it):
    t = it.get('instagram_tomorrow') or it.get('tomorrow', '')
    if not t:
        return ''
    return (t if t.startswith(('Sunday', 'Next', 'Tomorrow')) else f'Tomorrow: {t}') + ". Follow so you don't miss it."


def caption(sched, it, kind='reel'):
    """Reel caption, or the carousel version: same story, but it asks for the swipe and the save."""
    y = it.get('youtube', {})
    ig = it['instagram']
    title = ig.get('title') or y.get('title', '')
    hook = ig.get('hook') or y.get('hook', '')
    if kind == 'carousel':
        parts = [ig.get('carousel_title') or f'{title} Swipe for the evidence →', '',
                 ig.get('carousel_hook') or hook, '', 'Save this case for your next museum visit.', '']
    else:
        parts = [title, '', hook, '']
    if ig.get('send'):
        parts += [ig['send'], '']
    if tomorrow_line(it):
        parts += [tomorrow_line(it), '']
    parts += ['Paintings (public domain): ' + ' · '.join(it['credits']), '', sched.get('instagram_hashtags', '')]
    return '\n'.join(parts)[:2200]


def reel_name(it):
    return os.path.basename(it['file'])


def reel_url(s, it):
    return f"{s['base']}/{MEDIA_DIR}/{reel_name(it)}" if s['base'] else ''


def reel_local(it):
    """The video in the repo (media/...) or, on the PC, where the renderer put it (out/...)."""
    for p in (os.path.join(HERE, MEDIA_DIR, reel_name(it)), os.path.join(HERE, it['file'])):
        if os.path.exists(p):
            return p
    return None


def carousel_files(it):
    folder = os.path.join(HERE, CAROUSEL_DIR, it['id'])
    if not os.path.isdir(folder):
        return []
    return sorted(f for f in os.listdir(folder) if f.lower().endswith(('.jpg', '.jpeg')))[:10]


LFS_POINTER = b'version https://git-lfs'


def lfs_pointer(path):
    """In the GitHub Actions checkout, LFS files are small pointer texts: 'version https://git-lfs ... size N'."""
    try:
        with open(path, 'rb') as f:
            head = f.read(200)
    except OSError:
        return None
    if not head.startswith(LFS_POINTER):
        return None
    for line in open(path, encoding='utf-8', errors='ignore'):
        if line.startswith('size '):
            return int(line.split()[1])
    return 0


def real_size(path):
    n = lfs_pointer(path)
    return os.path.getsize(path) if n is None else n


def jpeg_bytes(path, url=None):
    """The JPEG itself: from disk, or from the published URL when the checkout only has the LFS pointer."""
    if lfs_pointer(path) is None:
        with open(path, 'rb') as f:
            return f.read()
    if not url:
        return b''
    import requests
    r = requests.get(url, timeout=60)
    return r.content if r.status_code == 200 else b''


def jpeg_size(path, url=None):
    """Width and height from a JPEG header (no Pillow needed on GitHub)."""
    data = jpeg_bytes(path, url)
    if data[:2] != b'\xff\xd8':
        return None
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1; continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7:i + 9], 'big'), int.from_bytes(data[i + 5:i + 7], 'big')
        i += 2 + int.from_bytes(data[i + 2:i + 4], 'big')
    return None


def carousel_problem(it, base=''):
    """Instagram rules: 2-10 JPEG images, aspect between 4:5 and 1.91:1, all the same shape, under 8 MB each."""
    files = carousel_files(it)
    if len(files) < 2:
        return f"carousels/{it['id']} needs at least 2 JPEG images"
    shapes = set()
    for name in files:
        p = os.path.join(HERE, CAROUSEL_DIR, it['id'], name)
        if real_size(p) > 8 * 1024 * 1024:
            return f'{name} is over 8 MB'
        wh = jpeg_size(p, f"{base}/{CAROUSEL_DIR}/{it['id']}/{name}" if base else None)
        if not wh and not base and lfs_pointer(p) is not None:
            continue                                # LFS pointer and nowhere to fetch it from: can't check here
        if not wh:
            return f'{name} is not a readable JPEG'
        ratio = wh[0] / wh[1]
        if ratio < 0.8 - 0.01 or ratio > 1.91 + 0.01:
            return f'{name} is {wh[0]}x{wh[1]}; Instagram needs between 4:5 and 1.91:1'
        shapes.add(round(ratio, 3))
    if len(shapes) > 1:
        return 'carousel images have different shapes; Instagram crops them all to the first one'
    return None


def url_ok(url):
    """True only when the real file is online. github.io can take a minute or two to publish, and a branch-built
    Pages site would serve the LFS pointer text instead of the video, which Instagram rejects."""
    import requests
    try:
        r = requests.get(url, timeout=30, stream=True, headers={'Range': 'bytes=0-63'})
        head = next(r.iter_content(64), b'')
        r.close()
        if r.status_code not in (200, 206):
            return False
        if head.startswith(LFS_POINTER):
            print(f'  {url} serves an LFS pointer, not the file: set Pages source to "GitHub Actions" (pages.yml)')
            return False
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ API
def api(s, method, path, **params):
    import requests
    url = path if path.startswith('http') else f'{graph(s)}/{path}'
    q = {**params, 'access_token': s['token']} if s.get('token') else params
    for attempt in range(4):
        if method == 'POST':                       # long captions go in the body, not the URL
            r = requests.post(url, data=q, timeout=60)
        else:
            r = requests.request(method, url, params=q, timeout=60)
        if r.status_code < 500:
            break
        time.sleep(5 * (attempt + 1))
    data = r.json() if r.content else {}
    if r.status_code >= 400 or 'error' in data:
        err = data.get('error', {})
        raise RuntimeError(f"{err.get('code')} {err.get('error_user_msg') or err.get('message') or r.text[:200]}")
    return data


def wait_ready(s, container_id, minutes=15):
    end = time.time() + minutes * 60
    while time.time() < end:
        st = api(s, 'GET', container_id, fields='status_code,status')
        code = st.get('status_code')
        if code == 'FINISHED':
            return
        if code in ('ERROR', 'EXPIRED'):
            raise RuntimeError(f"Instagram could not process the media: {st.get('status')}")
        time.sleep(10)
    raise RuntimeError('processing took longer than 15 minutes')


def publish_reel(s, sched, it):
    common = dict(media_type='REELS', caption=caption(sched, it), share_to_feed=str(SHARE_TO_FEED).lower(),
                  thumb_offset=THUMB_OFFSET_MS)
    if s['base']:                                   # normal path: Instagram fetches the file from github.io
        url = reel_url(s, it)
        if not url_ok(url):
            raise RuntimeError(f'{url} is not online yet (GitHub Pages still deploying?)')
        box = api(s, 'POST', f"{s['ig']}/media", video_url=url, **common)
    else:                                           # fallback: upload the file from this computer
        import requests
        if 'facebook' not in s['host']:
            raise RuntimeError('without PUBLIC_BASE_URL, uploads from a PC need IG_HOST=graph.facebook.com')
        path = reel_local(it)
        size = os.path.getsize(path)
        box = api(s, 'POST', f"{s['ig']}/media", upload_type='resumable', **common)
        with open(path, 'rb') as f:
            r = requests.post(box['uri'], data=f, timeout=900, headers={
                'Authorization': f"OAuth {s['token']}", 'offset': '0', 'file_size': str(size)})
        if r.status_code >= 400:
            raise RuntimeError(f'upload failed: {r.status_code} {r.text[:200]}')
    wait_ready(s, box['id'])
    return api(s, 'POST', f"{s['ig']}/media_publish", creation_id=box['id'])['id']


def publish_carousel(s, sched, it):
    if not s['base']:
        raise RuntimeError('carousels need PUBLIC_BASE_URL (Instagram only takes images from a web address)')
    urls = [f"{s['base']}/{CAROUSEL_DIR}/{it['id']}/{n}" for n in carousel_files(it)]
    for u in urls:
        if not url_ok(u):
            raise RuntimeError(f'{u} is not online yet (Pages deploy still running, or not in the upcoming window)')
    problem = carousel_problem(it, s['base'])
    if problem:
        raise RuntimeError(problem)
    kids = [api(s, 'POST', f"{s['ig']}/media", image_url=u, is_carousel_item='true')['id'] for u in urls]
    for k in kids:                                  # every slide must be processed before the album is built
        wait_ready(s, k, minutes=3)
    parent = api(s, 'POST', f"{s['ig']}/media", media_type='CAROUSEL', children=','.join(kids),
                 caption=caption(sched, it, 'carousel'))
    wait_ready(s, parent['id'], minutes=5)
    return api(s, 'POST', f"{s['ig']}/media_publish", creation_id=parent['id'])['id']


# ------------------------------------------------------------------ schedule logic
def jobs(sched, log):
    """Each item can have a Reel (instagram.date/time) and a carousel (instagram.carousel_date/time)."""
    out = []
    for it in sched['items']:
        ig = it.get('instagram')
        if not ig:
            continue
        for kind, d, t in (('reel', ig.get('date'), ig.get('time', '19:00')),
                           ('carousel', ig.get('carousel_date'), ig.get('carousel_time', '12:00'))):
            if d:
                key = f"{it['id']}:{kind}"
                out.append((local_dt(sched, d, t), key, kind, it, key in log['posts']))
    return sorted(out, key=lambda j: j[0])


def do_job(s, sched, log, key, kind, it, dry):
    if kind == 'reel':
        where = reel_url(s, it) or reel_local(it)
        if not where:
            print(f'  {key}: video not found (media/{reel_name(it)}), skipped'); return
        if dry:
            print(f'  {key}: would post Reel from {where}\n{caption(sched, it)}\n'); return
        mid = publish_reel(s, sched, it)
    else:
        if not carousel_files(it):
            print(f'  {key}: no images in {CAROUSEL_DIR}/{it["id"]}, skipped'); return
        if dry:
            problem = carousel_problem(it, s['base'])
            print(f'  {key}: would post carousel {CAROUSEL_DIR}/{it["id"]} ({len(carousel_files(it))} images)'
                  + (f'  PROBLEM: {problem}' if problem else '') + f'\n{caption(sched, it, "carousel")}\n'); return
        mid = publish_carousel(s, sched, it)
    log['posts'][key] = dict(media_id=mid, posted=dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'))
    save_json(LOG, log)
    print(f'  {key}: posted (media id {mid})')


# ------------------------------------------------------------------ commands
def cmd_run(a):
    sched, log = load_json(SCHEDULE, None), load_json(LOG, {'posts': {}})
    now = dt.datetime.now(dt.timezone.utc)
    due = [j for j in jobs(sched, log) if not j[4] and j[0] <= now]
    if not due:
        nxt = next((j for j in jobs(sched, log) if not j[4]), None)
        print(f'{stamp()}  nothing due' + (f'; next: {nxt[1]} at {nxt[0]:%d %b %H:%M} {sched["timezone"]}' if nxt else ''))
        return
    s = settings(need_token=not a.dry_run)
    failed = 0
    cool = log.setdefault('cooldown', {})
    for when, key, kind, it, _ in due:
        until = cool.get(kind)
        if until and dt.datetime.fromisoformat(until) > now:
            print(f'{stamp()}  {key}: Instagram restricted {kind}s; paused until {until[:16]} UTC'); continue
        tries = log.get('errors', {}).get(key, {}).get('tries', 0)
        if tries >= MAX_TRIES:
            print(f'{stamp()}  {key}: failed {tries} times, given up. Post it with: post {it["id"]} --kind {kind}'); continue
        late = (now - when).total_seconds() / 3600
        if late > 48:
            continue                                  # long past: don't flood the log
        if late > GRACE_HOURS:
            print(f'{stamp()}  {key}: {late:.1f} h late, skipped. Post it with: post {it["id"]} --kind {kind}'); continue
        print(f'{stamp()}  {key}: due {when:%d %b %H:%M}, posting')
        try:
            do_job(s, sched, log, key, kind, it, a.dry_run)
            if log.get('errors', {}).pop(key, None) is not None:
                save_json(LOG, log)
        except Exception as e:
            failed += 1
            msg = str(e).replace('\n', ' ')[:500]
            print(f'  {key}: FAILED {msg}. It will be retried on the next run.')
            print(f'::error title=Instagram {key} failed::{msg}')     # shows in the run summary
            if not a.dry_run:                         # keep the reason in the log file too
                log.setdefault('errors', {})[key] = dict(
                    time=dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), error=msg, tries=tries + 1)
                if msg.startswith(BLOCK_CODES):          # stop hammering a restricted action: that looks like spam
                    cool[kind] = (now + dt.timedelta(hours=COOLDOWN_HOURS)).isoformat(timespec='seconds')
                    print(f'::warning::Instagram restricted {kind}s; no {kind} attempts for {COOLDOWN_HOURS} h')
                    save_json(LOG, log)
                    continue
                save_json(LOG, log)
    if failed and os.environ.get('GITHUB_ACTIONS'):
        sys.exit(1)                                  # makes the failed run show red in the Actions tab


def cmd_post(a):
    sched, log = load_json(SCHEDULE, None), load_json(LOG, {'posts': {}})
    it = next((i for i in sched['items'] if i['id'] == a.id), None)
    if not it or 'instagram' not in it:
        sys.exit(f'{a.id} has no instagram block in publish_schedule.json')
    key = f'{a.id}:{a.kind}'
    if key in log['posts'] and not a.force:
        sys.exit(f"{key} was already posted ({log['posts'][key]['posted']}). Add --force to post again.")
    try:
        do_job(settings(), sched, log, key, a.kind, it, False)
    except Exception as e:
        msg = str(e).replace('\n', ' ')[:500]
        print(f'::error title=Instagram {key} failed::{msg}')
        log.setdefault('errors', {})[key] = dict(
            time=dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), error=msg)
        save_json(LOG, log)
        sys.exit(f'{key}: FAILED {msg}')


def cmd_plan(a):
    sched, log = load_json(SCHEDULE, None), load_json(LOG, {'posts': {}})
    s = settings(need_token=False)
    now = dt.datetime.now(dt.timezone.utc)
    print(f"Times: {sched['timezone']}   Files from: {s['base'] or '(this computer)'}\n")
    for when, key, kind, it, done in jobs(sched, log):
        if kind == 'reel':
            ok = bool(reel_local(it)) and (not s['base'] or a.offline or url_ok(reel_url(s, it)))
        else:
            ok = not carousel_problem(it, '' if a.offline else s['base']) and bool(s['base']) and (a.offline or all(
                url_ok(f"{s['base']}/{CAROUSEL_DIR}/{it['id']}/{n}") for n in carousel_files(it)[:1]))
        state = 'POSTED' if done else ('NOT ONLINE / MISSING' if not ok else ('due now' if when <= now else 'ready'))
        print(f"{when:%a %d %b %H:%M}  {key:14}  {state:20}  {(it.get('youtube') or {}).get('title', '')}")


def cmd_check(a):
    s = settings()
    if 'instagram' in s['host']:
        me = api(s, 'GET', 'me', fields='user_id,username,followers_count,media_count')
    else:
        me = api(s, 'GET', s['ig'], fields='username,followers_count,media_count')
    print(f"@{me.get('username')}  followers {me.get('followers_count')}  posts {me.get('media_count')}  ({s['host']})")
    if 'instagram' in s['host'] and str(me.get('user_id', s['ig'])) != str(s['ig']):
        print(f"NOTE: IG_USER_ID should be {me.get('user_id')}")
    lim = api(s, 'GET', f"{s['ig']}/content_publishing_limit", fields='quota_usage,config')
    for d in lim.get('data', []):
        print(f"posted through the API in the last 24 h: {d.get('quota_usage')} of {d.get('config', {}).get('quota_total')}")
    print(f"files served from: {s['base'] or '(not set: PC upload fallback)'}")


def cmd_refresh(a):
    """Instagram Login tokens last 60 days; refreshing gives a fresh 60 days (token must be over 24 h old)."""
    s = settings()
    if 'instagram' not in s['host']:
        sys.exit('Only needed for IG_HOST=graph.instagram.com. Facebook Page tokens do not expire.')
    r = api(s, 'GET', 'https://graph.instagram.com/refresh_access_token', grant_type='ig_refresh_token')
    if os.environ.get('GITHUB_ACTIONS'):
        print(f"::add-mask::{r['access_token']}")
        with open(os.environ['GITHUB_OUTPUT'], 'a') as f:
            f.write(f"token={r['access_token']}\n")
        print(f"token refreshed, valid for {int(r.get('expires_in', 0)) // 86400} days")
    else:
        print(r['access_token'])


def cmd_setup(a):
    """Facebook Login only: short user token (Graph API Explorer) -> long-lived user token -> Page token."""
    s = dict(token='', host='graph.facebook.com')
    ex = api(s, 'GET', 'oauth/access_token', grant_type='fb_exchange_token', client_id=a.app_id,
             client_secret=a.app_secret, fb_exchange_token=a.user_token)
    s['token'] = ex['access_token']
    pages = api(s, 'GET', 'me/accounts', fields='name,access_token,instagram_business_account{id,username}')['data']
    linked = [p for p in pages if p.get('instagram_business_account')]
    if not linked:
        sys.exit('No Facebook Page with a linked Instagram professional account was found for this login.')
    if a.page:
        linked = [p for p in linked if a.page.lower() in p['name'].lower()] or linked
    p = linked[0]
    acc = p['instagram_business_account']
    save_json(CONFIG, dict(ig_user_id=acc['id'], username=acc.get('username'), page=p['name'],
                           access_token=p['access_token'], host='graph.facebook.com', created=stamp()))
    print(f"Saved ig_config.json for @{acc.get('username')} (Page '{p['name']}').")
    print(f"For GitHub: secret IG_USER_ID = {acc['id']}; secret IG_ACCESS_TOKEN = the access_token in ig_config.json.")


def cmd_status(a):
    log = load_json(LOG, {'posts': {}})
    for k, v in log['posts'].items():
        print(f"{k:14}  {v['posted']}  media {v['media_id']}")
    if not log['posts']:
        print('Nothing posted yet.')


def main():
    p = argparse.ArgumentParser(description='Painted Clues Instagram publisher')
    sub = p.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run'); r.add_argument('--dry-run', action='store_true')
    po = sub.add_parser('post'); po.add_argument('id')
    po.add_argument('--kind', default='reel', choices=['reel', 'carousel']); po.add_argument('--force', action='store_true')
    pl = sub.add_parser('plan'); pl.add_argument('--offline', action='store_true', help='do not test the github.io links')
    sub.add_parser('check'); sub.add_parser('status'); sub.add_parser('refresh-token')
    st = sub.add_parser('setup')
    st.add_argument('--app-id', required=True); st.add_argument('--app-secret', required=True)
    st.add_argument('--user-token', required=True); st.add_argument('--page', default='')
    a = p.parse_args()
    {'run': cmd_run, 'post': cmd_post, 'plan': cmd_plan, 'check': cmd_check, 'status': cmd_status,
     'refresh-token': cmd_refresh, 'setup': cmd_setup}[a.cmd](a)


if __name__ == '__main__':
    main()
