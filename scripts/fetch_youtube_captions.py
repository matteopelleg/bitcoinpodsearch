#!/usr/bin/env python3
"""Fetch YouTube captions first for Bitcoin Pod Search episodes.

Contributors should try YouTube captions before running Whisper locally:

  1. Find the episode's YouTube video (a link in the RSS item description,
     otherwise a title search on YouTube).
  2. Download English subtitles with yt-dlp (manual captions preferred, else
     auto-generated). Fetch only `en` -- never `en.*`, which downloads every
     translated track and quickly triggers HTTP 429 rate limits.
  3. Convert the VTT to the repository's H:MM:SS.d cue format and write
     transcripts/<show_id>/<episode_id>.txt.
  4. Wait a random 30-45 seconds between every YouTube request (search,
     channel listing, caption download) so YouTube does not rate-limit you.
     Requests are sequential; nothing is parallelised.
  5. Print the episodes that still need the Whisper fallback (no matching
     video / no English captions / unusable captions). For those, download the
     public RSS audio_url and transcribe locally with Whisper per protocol.txt.

Usage:
  python3 scripts/fetch_youtube_captions.py --show 23 23-abc123def456 23-000111222333
  python3 scripts/fetch_youtube_captions.py --show 23 --episodes-file claim_ids.txt

Exit codes:
  0  finished (episodes written and/or reported for Whisper fallback)
  1  usage, queue or local tool error
  2  YouTube rate-limited; stop YouTube requests and use Whisper for the rest
"""

import argparse
import html
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MATCH_MIN_SCORE = 0.50
MIN_CUES, MIN_WORDS = 3, 10  # validator hard minimums
RATE_LIMIT_RE = re.compile(
    r'HTTP Error 429|Too Many Requests|rate.?limit|not a bot',
    re.I,
)
YT_LINK_RE = re.compile(
    r'(?:youtube\.com/(?:watch\?v=|shorts/|live/|embed/)|youtu\.be/)([\w-]{11})'
)


class RateLimited(RuntimeError):
    """YouTube returned HTTP 429 / a bot check; stop making YouTube requests."""


def find_ytdlp() -> str:
    exe = shutil.which('yt-dlp') or shutil.which('yt-dlp.exe')
    if exe:
        return exe
    fallback = Path.home() / '.local' / 'bin' / 'yt-dlp'
    if fallback.exists():
        return str(fallback)
    sys.exit('error: yt-dlp not found in PATH (install it: pip install -U yt-dlp)')


class YouTubeClient:
    """Run yt-dlp with a random delay between every YouTube request."""

    def __init__(self, binary: str, delay_min: float, delay_max: float):
        if delay_max < delay_min:
            sys.exit('error: --delay-max must be >= --delay-min')
        self.binary = binary
        self.delay_min = delay_min
        self.delay_max = delay_max
        self.last_request = None

    def _wait(self):
        if self.last_request is not None and self.delay_max > 0:
            delay = random.uniform(self.delay_min, self.delay_max)
            print(f'  waiting {delay:.1f}s before next YouTube request (rate limit)',
                  flush=True)
            time.sleep(delay)

    def run(self, args, timeout=300):
        self._wait()
        print('  yt-dlp ' + ' '.join(args[1:]), flush=True)
        try:
            r = subprocess.run(
                [self.binary, *args], capture_output=True, text=True,
                timeout=timeout, stdin=subprocess.DEVNULL,
            )
        finally:
            self.last_request = time.time()
        combined = (r.stderr or '') + '\n' + (r.stdout or '')
        if r.returncode != 0 and RATE_LIMIT_RE.search(combined):
            raise RateLimited(combined.strip().splitlines()[-1] if combined.strip() else 'rate limited')
        return r


def norm_title(s: str) -> str:
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
    s = re.sub(r'[^a-z0-9 ]', ' ', s.lower())
    return re.sub(r'\s+', ' ', s).strip()


def title_similarity(a: str, b: str) -> float:
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return 0.0
    ta, tb = set(na.split()), set(nb.split())
    jacc = len(ta & tb) / max(1, len(ta | tb))
    sub = 1.0 if na in nb or nb in na else 0.0
    return max(jacc, sub * 0.9)


def load_queue(show_id: str) -> dict:
    p = ROOT / 'queue' / 'shows' / f'{show_id}.json'
    if not p.exists():
        sys.exit(f'error: queue file not found: {p}\n'
                 'Run from a current checkout (re-sync origin/main) or fetch the show queue first.')
    return json.loads(p.read_text(encoding='utf-8'))


def load_feed_items(show_id: str) -> list:
    """Return [{title, audio_url, youtube_id}] from the show's RSS feed."""
    feeds_path = ROOT / 'feeds.json'
    if not feeds_path.exists():
        return []
    try:
        feeds = json.loads(feeds_path.read_text(encoding='utf-8'))
    except Exception:
        return []
    entry = feeds.get(str(show_id)) or {}
    feed_url = entry.get('feed') if isinstance(entry, dict) else None
    if not feed_url:
        return []
    try:
        req = urllib.request.Request(feed_url, headers={
            'User-Agent': 'Mozilla/5.0 (bitcoinpodsearch-youtube-captions)'})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
        root = ET.fromstring(data)
    except Exception as e:
        print(f'  could not read RSS feed {feed_url}: {e}', flush=True)
        return []
    items = []
    for item in root.findall('.//item'):
        enc = item.find('enclosure')
        audio_url = enc.get('url') if enc is not None else ''
        title = (item.findtext('title') or '').strip()
        raw = ET.tostring(item, encoding='unicode')
        m = YT_LINK_RE.search(raw)
        items.append({
            'title': title,
            'audio_url': audio_url,
            'youtube_id': m.group(1) if m else None,
        })
    return items


def find_feed_item(ep: dict, feed_items: list):
    audio_url = ep.get('audio_url') or ''
    if audio_url:
        for it in feed_items:
            if it['audio_url'] == audio_url:
                return it
    title = ep.get('title') or ''
    for it in feed_items:
        if norm_title(it['title']) == norm_title(title):
            return it
    return None


def search_youtube(client: YouTubeClient, query: str):
    r = client.run([
        '--flat-playlist', '--no-warnings', '--print',
        '%(id)s\t%(channel)s\t%(title)s', f'ytsearch5:{query}',
    ], timeout=240)
    results = []
    for line in (r.stdout or '').splitlines():
        parts = line.split('\t', 2)
        if len(parts) == 3 and len(parts[0]) == 11:
            results.append({'id': parts[0], 'channel': parts[1], 'title': parts[2]})
    return results


def download_captions(client: YouTubeClient, video_id: str, workdir: Path):
    for p in workdir.glob('ep*.vtt'):
        p.unlink()
    client.run([
        '--skip-download', '--no-warnings',
        '--write-subs', '--write-auto-subs',
        '--sub-langs', 'en', '--sub-format', 'vtt', '--convert-subs', 'vtt',
        '-o', str(workdir / 'ep.%(ext)s'),
        f'https://www.youtube.com/watch?v={video_id}',
    ], timeout=300)
    candidates = sorted(workdir.glob('ep*.vtt'))
    preferred = [p for p in candidates if p.name == 'ep.en.vtt']
    if preferred:
        return preferred[0]
    return candidates[0] if candidates else None


def parse_vtt_timestamp(s: str) -> float:
    parts = s.strip().split(':')
    if len(parts) == 3:
        h, m, sec = parts
    elif len(parts) == 2:
        h, m, sec = '0', parts[0], parts[1]
    else:
        raise ValueError(f'bad VTT timestamp: {s!r}')
    return int(h) * 3600 + int(m) * 60 + float(sec)


def clean_vtt_text(line: str) -> str:
    line = re.sub(r'<[^>]*>', '', line)       # inline timestamps, <c> tags, voice tags
    line = html.unescape(line)
    line = ''.join(ch for ch in line if ch >= ' ' or ch == '\t')
    return ' '.join(line.split())


def parse_vtt(path: Path):
    text = path.read_text(encoding='utf-8', errors='replace')
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    ts_re = re.compile(
        r'^((?:\d+:)?\d{2}:\d{2}\.\d{3})\s+-->\s+((?:\d+:)?\d{2}:\d{2}\.\d{3})'
    )
    cues = []
    current_start = 0.0
    current_end = 0.0
    current_lines: list[str] = []
    active = False
    for line in text.split('\n'):
        m = ts_re.match(line.strip())
        if m:
            if active:
                cues.append((current_start, current_end, current_lines))
            current_start = parse_vtt_timestamp(m.group(1))
            current_end = parse_vtt_timestamp(m.group(2))
            current_lines = []
            active = True
        elif active and line.strip():
            # Auto-caption cues can contain a single-space line inside the cue;
            # blank/whitespace-only lines are skipped without ending the cue.
            current_lines.append(line)
    if active:
        cues.append((current_start, current_end, current_lines))
    return cues


def fmt_tenths(tenths: int) -> str:
    tenths = max(0, int(tenths))
    h, rem = divmod(tenths, 36000)
    m, rem = divmod(rem, 600)
    s, d = divmod(rem, 10)
    return f'{h}:{m:02d}:{s:02d}.{d}'


def vtt_to_cue_text(vtt_path: Path) -> str:
    """Convert a VTT file (manual or YouTube auto captions) to cue blocks."""
    raw = vtt_path.read_text(encoding='utf-8', errors='replace')
    auto = bool(re.search(r'align:|position:|<c[.>]|<(?:\d+:)?\d{2}:\d{2}\.\d{3}>', raw))
    cues = parse_vtt(vtt_path)
    out = []
    prev_line = ''
    prev_start_tenths = 0
    for start, end, body_lines in cues:
        if auto:
            parts = []
            for line in body_lines:
                text = clean_vtt_text(line)
                if not text:
                    continue
                if text == prev_line:
                    continue
                if prev_line and len(text) > len(prev_line) and text.endswith(prev_line):
                    delta = text[:len(text) - len(prev_line)].strip()
                elif prev_line and len(prev_line) > len(text) and prev_line.endswith(text):
                    delta = ''
                else:
                    delta = text
                prev_line = text
                if delta:
                    parts.append(delta)
            text = ' '.join(parts).strip()
        else:
            parts = [clean_vtt_text(l) for l in body_lines]
            text = ' '.join(p for p in parts if p).strip()
        if not text:
            continue
        start_t = max(prev_start_tenths, int(round(max(0.0, start) * 10)))
        end_t = max(start_t, int(round(max(0.0, end) * 10)))
        prev_start_tenths = start_t
        out.append(f'{fmt_tenths(start_t)} --> {fmt_tenths(end_t)}\n{text}')
    return '\n\n'.join(out) + ('\n' if out else '')


def read_episode_ids(args) -> list:
    ids = []
    for item in args.episode_ids:
        ids.append(item.strip())
    if args.episodes_file:
        p = Path(args.episodes_file)
        if not p.exists():
            sys.exit(f'error: episodes file not found: {p}')
        for raw in p.read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if not line or line.startswith('#') or line.lower().startswith('episode_ids'):
                continue
            if line.startswith('- '):
                line = line[2:].strip()
            if not line or line.lower() == 'all remaining':
                continue
            ids.append(line.split()[0].rstrip(','))
    # preserve order, drop blanks/dupes
    seen = set()
    clean = []
    for i in ids:
        if i and i not in seen:
            seen.add(i)
            clean.append(i)
    return clean


def main() -> int:
    ap = argparse.ArgumentParser(
        description='Fetch YouTube captions for Bitcoin Pod Search episodes first, '
                    'falling back to Whisper when captions are unavailable.')
    ap.add_argument('--show', required=True, help='show_id, e.g. 23')
    ap.add_argument('episode_ids', nargs='*', help='episode_ids to try on YouTube')
    ap.add_argument('--episodes-file', help='file with one episode_id per line')
    ap.add_argument('--delay-min', type=float, default=30.0,
                    help='minimum random delay between YouTube requests (default 30s)')
    ap.add_argument('--delay-max', type=float, default=45.0,
                    help='maximum random delay between YouTube requests (default 45s)')
    args = ap.parse_args()

    ids = read_episode_ids(args)
    if not ids:
        ap.error('provide episode ids or --episodes-file')

    show_id = str(args.show)
    queue = load_queue(show_id)
    episodes = {e['episode_id']: e for e in queue.get('episodes', [])}
    show_name = queue.get('name', '')
    feed_items = load_feed_items(show_id)
    client = YouTubeClient(find_ytdlp(), args.delay_min, args.delay_max)

    out_dir = ROOT / 'transcripts' / show_id
    out_dir.mkdir(parents=True, exist_ok=True)

    written, fallback = [], []
    for ep_id in ids:
        ep = episodes.get(ep_id)
        if not ep:
            print(f'{ep_id}: not in queue/shows/{show_id}.json (already done or wrong id); skipping',
                  flush=True)
            continue
        out_path = out_dir / f'{ep_id}.txt'
        if out_path.exists() and out_path.stat().st_size > 0:
            print(f'{ep_id}: transcript already exists, skipping', flush=True)
            continue

        title = ep.get('title') or ''
        print(f'== {ep_id}: {title}', flush=True)
        video = None
        try:
            # Do not trust an arbitrary YouTube link in show notes: it is often a
            # related/guest video ("Links Mentioned"), not the episode video.
            query = f'{show_name} {title}'.strip()
            results = search_youtube(client, query)
            best = None
            for r in results:
                score = title_similarity(title, r['title'])
                if best is None or score > best['score']:
                    best = {**r, 'score': score}
            if best and best['score'] >= MATCH_MIN_SCORE:
                video = best
            if not video:
                fallback.append((ep_id, 'no matching YouTube video'))
                print('  no matching YouTube video', flush=True)
                continue

            print(f'  video {video["id"]} ({video.get("channel", "")}): '
                  f'{video.get("title", "")} [score {video.get("score", 0):.2f}]', flush=True)
            with tempfile.TemporaryDirectory(prefix='bps-yt-') as tmp:
                vtt = download_captions(client, str(video['id']), Path(tmp))
                if not vtt:
                    fallback.append((ep_id, 'no English captions'))
                    print('  no English captions available', flush=True)
                    continue
                text = vtt_to_cue_text(vtt)
        except RateLimited as e:
            print(f'  YouTube rate-limited: {e}', flush=True)
            print('  stopping YouTube requests; falling back to Whisper for this and remaining episodes',
                  flush=True)
            fallback.append((ep_id, 'YouTube rate-limited'))
            remaining = ids[ids.index(ep_id) + 1:]
            fallback.extend((rid, 'YouTube rate-limited (not attempted)') for rid in remaining)
            break
        except subprocess.TimeoutExpired:
            fallback.append((ep_id, 'yt-dlp timed out'))
            print('  yt-dlp timed out', flush=True)
            continue

        cues = [b for b in text.split('\n\n') if b.strip()]
        words = len(text.split())
        if len(cues) < MIN_CUES or words < MIN_WORDS:
            fallback.append((ep_id, f'captions too short ({len(cues)} cues, {words} words)'))
            print('  captions too short; use Whisper fallback', flush=True)
            continue
        out_path.write_text(text, encoding='utf-8')
        written.append(ep_id)
        print(f'  wrote {out_path.relative_to(ROOT)} ({len(cues)} cues, {words} words)', flush=True)

    print('\n--- SUMMARY ---')
    print(f'YouTube captions written: {len(written)}')
    for ep_id in written:
        print(f'  {ep_id}')
    print(f'Needs Whisper fallback: {len(fallback)}')
    for ep_id, reason in fallback:
        print(f'  {ep_id}: {reason}')
    print('\nValidate written transcripts with:')
    if written:
        print(f'  python3 scripts/validate_transcripts.py ' +
              ' '.join(str(out_dir / f'{e}.txt') for e in written))
    if any('rate-limited' in reason for _, reason in fallback):
        print('YouTube rate-limited this run: use the RSS audio + Whisper fallback for the listed episodes.')
        return 2
    if fallback:
        print('For the listed episodes, download audio_url from the queue and transcribe with Whisper.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
