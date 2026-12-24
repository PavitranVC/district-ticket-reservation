"""Low-latency Playwright Firefox persistent-context engine for District.in."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import logging
import random
import re
import time
from typing import Any
from urllib.parse import urljoin, urlparse

from playwright.async_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, async_playwright

from src.config import BotConfig, is_district_https_url
from src.matcher import (
    MatchedShowtime,
    ShowtimeCandidate,
    match_and_rank_showtimes,
    match_date_label,
    match_format,
    match_movie_title,
)
from src.notifier import (
    NtfyPayload,
    build_booking_confirmed_payload,
    build_captcha_payload,
    build_hold_expired_payload,
    build_seat_locked_payload,
    build_status_payload,
    close_shared_http_client,
    send_all_notifications,
    send_ntfy,
)
from src.seat_scorer import (
    SINGLE_PASS_SEAT_EXTRACT_JS,
    _JOIN_TEXT_JS,
    RawSeat,
    ScreenBounds,
    SeatSelectionResult,
    select_best_seat,
)


logger = logging.getLogger("ticket_bot.engine")


HOLD_DEADLINE_BUFFER_SECONDS = 15
MIN_DETECTED_HOLD_SECONDS = 60
MAX_DETECTED_HOLD_SECONDS = 1200
HOLD_CHECK_MIN_SECONDS = 10.0
HOLD_CHECK_MAX_SECONDS = 15.0
REBOOK_COOLDOWN_MIN_SECONDS = 18.0
REBOOK_COOLDOWN_MAX_SECONDS = 35.0
BACKOFF_FACTOR = 1.5
BACKOFF_MAX_SECONDS = 300.0
EXTRA_PAUSE_CHANCE = 0.15
EXTRA_PAUSE_MIN_SECONDS = 12.0
EXTRA_PAUSE_MAX_SECONDS = 28.0

_TIMER_KEYWORD_RE = re.compile(
    r"\b(time|timer|mins?|minutes?|secs?|seconds?|hold|expire[sd]?|expiring|left|complete|remaining|countdown)\b",
    re.IGNORECASE,
)
_MMSS_CANDIDATE_RE = re.compile(r"(?<![\d:])(\d{1,2}):([0-5]\d)(?![\d:])")
_CLOCK_OR_DURATION_SUFFIX_RE = re.compile(r"^\s*(?:am|pm|hrs?|hours?)\b", re.IGNORECASE)

_CONFIRMED_URL_RE = re.compile(r"(?:confirmation|booking-confirmed|order-summary|ticket-booked)", re.IGNORECASE)
_STRONG_CONFIRMED_URL_RE = re.compile(r"(?:confirmation|booking-confirmed|ticket-booked)", re.IGNORECASE)
_CONFIRMED_DOM_RE = re.compile(r"\b(booking\s+confirmed|tickets?\s+booked|your\s+tickets)\b", re.IGNORECASE)
_PREPAYMENT_CHECKOUT_UI_RE = re.compile(
    r"\b(time\s+left|complete\s+(?:your\s+)?booking|payment\s+options|pay\s*₹)\b",
    re.IGNORECASE,
)
_EXPIRY_OR_FAILURE_DOM_RE = re.compile(
    r"\b(session\s+expired|time\s+expired|timed\s+out|seats?\s+released|payment\s+failed|booking\s+failed)\b",
    re.IGNORECASE,
)
_REVERTED_URL_RE = re.compile(r"/seat-layout/|/movies/[^?#]*-MV", re.IGNORECASE)


class _TransientPollError(Exception):
    """Recoverable transient/network/rate-limit/hydration failure during a poll."""


async def _dispatch_notifications(cfg: BotConfig, payload: NtfyPayload) -> dict[str, bool]:
    """Dispatch ntfy and any enabled backup notification channels in parallel."""
    return await send_all_notifications(cfg.notifications, payload, ntfy_sender=send_ntfy)


def _rand_float(rng: Any) -> float:
    if callable(rng):
        return float(rng())
    return float(rng.random())


def parse_hold_countdown_seconds(text: str) -> int | None:
    """Extract a valid checkout hold MM:SS countdown (60s..1200s) near timer keywords."""
    raw = str(text or "")
    if not raw:
        return None

    best_seconds: int | None = None
    best_distance: float = float("inf")

    for match in _MMSS_CANDIDATE_RE.finditer(raw):
        full_end = match.end()
        suffix = raw[full_end : full_end + 12]
        if _CLOCK_OR_DURATION_SUFFIX_RE.match(suffix):
            continue

        minutes = int(match.group(1))
        seconds = int(match.group(2))
        total_seconds = minutes * 60 + seconds
        if not (MIN_DETECTED_HOLD_SECONDS <= total_seconds <= MAX_DETECTED_HOLD_SECONDS):
            continue

        win_start = max(0, match.start() - 80)
        win_end = min(len(raw), full_end + 80)
        window_text = raw[win_start:win_end]
        rel_start = match.start() - win_start
        rel_end = full_end - win_start

        min_dist = float("inf")
        for kw_match in _TIMER_KEYWORD_RE.finditer(window_text):
            kw_start, kw_end = kw_match.start(), kw_match.end()
            if kw_end <= rel_start:
                dist = rel_start - kw_end
            elif kw_start >= rel_end:
                dist = kw_start - rel_end
            else:
                dist = 0
            if dist < min_dist:
                min_dist = dist

        if min_dist < best_distance:
            best_distance = min_dist
            best_seconds = total_seconds

    return best_seconds if best_distance < float("inf") else None


def compute_hold_deadline_seconds(detected_seconds: int | None, seat_hold_minutes: int = 8) -> tuple[int, bool]:
    """Return ``(total_hold_seconds, used_fallback)`` with a +15s buffer."""
    if detected_seconds is not None and MIN_DETECTED_HOLD_SECONDS <= detected_seconds <= MAX_DETECTED_HOLD_SECONDS:
        return int(detected_seconds) + HOLD_DEADLINE_BUFFER_SECONDS, False
    safe_minutes = max(1, min(60, int(seat_hold_minutes)))
    return safe_minutes * 60 + HOLD_DEADLINE_BUFFER_SECONDS, True


def is_district_or_local_url(url: str) -> bool:
    """Return True for District.in URLs, relative paths, or synthetic about:blank pages."""
    raw = str(url or "").strip()
    if not raw or raw == "about:blank":
        return True
    parsed = urlparse(raw)
    if not parsed.scheme:
        return True
    host = (parsed.hostname or "").lower()
    return host == "district.in" or host.endswith(".district.in")


def is_movie_detail_url(url: str) -> bool:
    """Return True when ``url`` points to a movie showtimes page (not seat-layout/checkout)."""
    raw = str(url or "")
    return bool(re.search(r"-MV\d+", raw, re.IGNORECASE)) and "/seat-layout/" not in raw.lower() and "/checkout" not in raw.lower()


def evaluate_checkout_hold_state(
    *,
    url: str = "",
    body_text: str = "",
    now_monotonic: float = 0.0,
    hold_deadline_monotonic: float | None = None,
    initial_checkout_url: str = "",
) -> tuple[str, str]:
    """Classify passive hold monitoring state as BOOKED, EXPIRED, EXTERNAL_PAYMENT, or ACTIVE."""
    clean_url = str(url or "").strip()
    text = str(body_text or "")
    on_district = is_district_or_local_url(clean_url)

    if on_district:
        exp_match = _EXPIRY_OR_FAILURE_DOM_RE.search(text)
        if exp_match:
            return "EXPIRED", f"Checkout expiry/failure detected: {exp_match.group(0)!r}"

        dom_booked = _CONFIRMED_DOM_RE.search(text)
        if dom_booked:
            return "BOOKED", f"Booking confirmation detected: {dom_booked.group(0)!r}"

    if on_district and _CONFIRMED_URL_RE.search(clean_url):
        is_order_summary_only = bool(re.search(r"order-summary", clean_url, re.IGNORECASE)) and not bool(
            _STRONG_CONFIRMED_URL_RE.search(clean_url)
        )
        if is_order_summary_only:
            if text.strip() and not _PREPAYMENT_CHECKOUT_UI_RE.search(text):
                return "BOOKED", f"Booking confirmation URL detected: {clean_url}"
        else:
            return "BOOKED", f"Booking confirmation URL detected: {clean_url}"

    if not on_district:
        if hold_deadline_monotonic is not None and now_monotonic >= hold_deadline_monotonic:
            return "EXPIRED", "Hold deadline expired while on external payment page"
        return "EXTERNAL_PAYMENT", "User on external payment gateway"

    if _REVERTED_URL_RE.search(clean_url):
        same_as_initial_checkout = bool(
            initial_checkout_url
            and clean_url == str(initial_checkout_url).strip()
            and _PREPAYMENT_CHECKOUT_UI_RE.search(text)
        )
        if not same_as_initial_checkout:
            return "EXPIRED", f"Navigated back to booking page without confirmation ({clean_url})"

    if hold_deadline_monotonic is not None and now_monotonic >= hold_deadline_monotonic:
        return "EXPIRED", "Seat hold timer deadline expired"

    return "ACTIVE", "Seat hold active at checkout"


def compute_triangular_jitter_seconds(
    min_seconds: float,
    max_seconds: float,
    *,
    poll_count: int = 0,
    rng: Any = random,
) -> float:
    """Sample human-like triangular jitter in [min, max] plus 15% extra 12-28s pause."""
    min_s = max(1.0, float(min_seconds))
    max_s = max(min_s, float(max_seconds))
    tri = (_rand_float(rng) + _rand_float(rng)) / 2.0
    base = min_s + tri * (max_s - min_s)

    extra_pause = 0.0
    if _rand_float(rng) < EXTRA_PAUSE_CHANCE:
        extra_pause = EXTRA_PAUSE_MIN_SECONDS + _rand_float(rng) * (EXTRA_PAUSE_MAX_SECONDS - EXTRA_PAUSE_MIN_SECONDS)

    periodic_variance = 0.0
    if poll_count > 0 and poll_count % 4 == 0:
        periodic_variance = (_rand_float(rng) - 0.5) * 3.0

    return max(min_s, min(max_s + EXTRA_PAUSE_MAX_SECONDS, base + extra_pause + periodic_variance))


def compute_backoff_delay_seconds(
    base_seconds: float,
    consecutive_failures: int,
    *,
    factor: float = BACKOFF_FACTOR,
    cap_seconds: float = BACKOFF_MAX_SECONDS,
) -> float:
    """Apply 1.5x exponential backoff per consecutive failure, capped at 300s."""
    safe_base = max(1.0, float(base_seconds))
    failures = max(0, int(consecutive_failures))
    if failures <= 0:
        return safe_base
    return min(cap_seconds, safe_base * (factor ** failures))


def compute_hold_check_interval_seconds(*, rng: Any = random) -> float:
    """Return passive hold-monitoring sleep interval in [10, 15] seconds."""
    tri = (_rand_float(rng) + _rand_float(rng)) / 2.0
    return HOLD_CHECK_MIN_SECONDS + tri * (HOLD_CHECK_MAX_SECONDS - HOLD_CHECK_MIN_SECONDS)


def compute_rebook_cooldown_seconds(*, rng: Any = random) -> float:
    """Return human cooldown duration in [18, 35] seconds before auto-rebooking."""
    tri = (_rand_float(rng) + _rand_float(rng)) / 2.0
    return REBOOK_COOLDOWN_MIN_SECONDS + tri * (REBOOK_COOLDOWN_MAX_SECONDS - REBOOK_COOLDOWN_MIN_SECONDS)


def format_duration_mmss(total_seconds: float) -> str:
    """Format seconds as MM:SS for status logs."""
    secs = max(0, int(-(-total_seconds // 1)))
    mm, ss = divmod(secs, 60)
    return f"{mm:02d}:{ss:02d}"


_EXTRACT_HOLD_CANDIDATES_JS = (
    r"""
() => {
  /*__JOIN_TEXT_JS__*/
  const cleanSpace = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  };
  const mmssQuickRe = /\d{1,2}:[0-5]\d/;
  const items = [];
  for (const el of document.querySelectorAll('div, span, p, time, strong, b, small, label, h1, h2, h3, h4')) {
    const txt = joinText(el, 200);
    if (!txt || !txt.includes(':') || !mmssQuickRe.test(txt)) continue;
    if (!isVisible(el)) continue;
    items.push(txt);
  }
  items.sort((a, b) => a.length - b.length);
  const bodyTxt = cleanSpace(document.body?.innerText || '') || joinText(document.body);
  if (bodyTxt) items.push(bodyTxt);
  return items;
}
""".replace("/*__JOIN_TEXT_JS__*/", _JOIN_TEXT_JS)
)


_PROBE_TRANSIENT_PAGE_JS = r"""
() => {
  const cleanSpace = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const title = cleanSpace(document.title || '').toLowerCase();
  const bodyText = cleanSpace(document.body?.innerText || document.body?.textContent || '').toLowerCase();
  const combined = `${title} ${bodyText}`.trim();
  const rateLimit = /\b(429\s*too\s*many\s*requests|too\s*many\s*requests|rate\s*limit(?:ed|\s+exceeded)|403\s*forbidden)\b/i.test(combined);
  const hasContent = Boolean(document.querySelector(
    'a[class*="cinemaDates" i], a[href*="fromdate="], a[href*="date="], [class*="movieDateText" i], [data-date], ' +
    'li[class*="movieSessions" i], [class*="cinemaSession" i], [class*="theatreSession" i], a[href*="-MV"], h1, h2, button, a'
  ));
  return {
    rate_limit: rateLimit,
    empty_hydration: !hasContent && bodyText.length < 30,
  };
}
"""


_CAPTCHA_DETECT_JS = r"""
() => {
  const title = (document.title || '').toLowerCase();
  const bodyText = (document.body?.innerText || '').slice(0, 4000).toLowerCase();
  const url = (window.location.href || '').toLowerCase();

  if (title.includes('access denied') || bodyText.includes('errors.edgesuite.net') || bodyText.includes('reference #')) {
    return 'EdgeSuite / Akamai Access Denied page detected';
  }
  if (
    title.includes('just a moment') ||
    title.includes('attention required') ||
    bodyText.includes('verify you are human') ||
    bodyText.includes('checking your browser') ||
    document.querySelector('#cf-challenge-running, [class*="cf-turnstile"], iframe[src*="challenges.cloudflare.com"]')
  ) {
    return 'Cloudflare / Turnstile verification detected';
  }
  const visibleCaptcha = Array.from(
    document.querySelectorAll('.g-recaptcha, .h-captcha, iframe[src*="recaptcha/api2/bframe"], iframe[src*="hcaptcha"]')
  ).some(el => {
    const r = el.getBoundingClientRect();
    return r.width > 60 && r.height > 60;
  });
  if (visibleCaptcha) {
    return 'reCAPTCHA / hCaptcha challenge detected';
  }
  if (/unusual traffic|bot verification|complete the security check|enter captcha/.test(bodyText)) {
    return 'Anti-bot verification text detected on page';
  }
  if (url.includes('/cdn-cgi/challenge') || url.includes('cf-chl')) {
    return 'Cloudflare challenge URL detected';
  }
  return null;
}
"""


_EXTRACT_DATES_JS = (
    r"""
() => {
  /*__JOIN_TEXT_JS__*/
  // PASS 1: Read geometry and metadata before any attribute writes.
  const rawNodes = Array.from(
    document.querySelectorAll('a[class*="cinemaDates" i], a[href*="fromdate="], a[href*="date="], [class*="movieDateText" i], [role="button"][data-date], [data-date]')
  );
  const textByEl = new Map();
  const candidates = [];
  for (const el of rawNodes) {
    const rawTxt = joinText(el) || String(el.getAttribute('data-date') || '').replace(/\s+/g, ' ').trim();
    if (!rawTxt) continue;
    const r = el.getBoundingClientRect();
    if (r.width >= 10 && r.height >= 10) {
      textByEl.set(el, rawTxt);
      candidates.push(el);
    }
  }

  const candidateSet = new Set(candidates);
  const outerNodes = candidates.filter(el => {
    let cur = el.parentElement;
    while (cur) {
      if (candidateSet.has(cur)) return false;
      cur = cur.parentElement;
    }
    return true;
  });

  const items = [];
  const pendingTags = [];
  const seen = new Set();
  const currentUrl = window.location.href || '';
  outerNodes.forEach((el, idx) => {
    const text = textByEl.get(el) || joinText(el) || String(el.getAttribute('data-date') || '').replace(/\s+/g, ' ').trim();
    const href = el.getAttribute('href') || '';
    const cls = typeof el.className === 'string' ? el.className : '';
    const key = `${text}::${href}`;
    if (!text || seen.has(key)) return;
    seen.add(key);

    const fromDateMatch = href.match(/fromdate=([^&]+)/i);
    const urlHasDate = Boolean(fromDateMatch && currentUrl.includes(`fromdate=${fromDateMatch[1]}`));
    const isActive =
      urlHasDate ||
      /\b(active|selected|current)\b/i.test(cls) ||
      /active/i.test(cls) ||
      el.getAttribute('aria-selected') === 'true' ||
      el.getAttribute('aria-current') === 'date' ||
      el.getAttribute('aria-current') === 'true' ||
      el.getAttribute('data-active') === 'true';

    pendingTags.push([el, String(idx)]);
    items.push({
      dom_idx: idx,
      text,
      href,
      is_active: isActive,
    });
  });

  // PASS 2: Batch all attribute writes after reads complete.
  document.querySelectorAll('[data-bot-date-idx]').forEach(el => el.removeAttribute('data-bot-date-idx'));
  for (const [el, val] of pendingTags) {
    el.setAttribute('data-bot-date-idx', val);
  }
  return items;
}
""".replace("/*__JOIN_TEXT_JS__*/", _JOIN_TEXT_JS)
)


_EXTRACT_SESSIONS_JS = (
    r"""
() => {
  /*__JOIN_TEXT_JS__*/
  const cleanSpace = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const dedupeFormatTokens = (s) => {
    const cleaned = cleanSpace(s);
    if (!cleaned) return '';
    const seen = new Set();
    const out = [];
    for (const tok of cleaned.split(' ')) {
      const key = tok.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        out.push(tok);
      }
    }
    return out.join(' ');
  };
  const CORE_FORMAT_RE = /\b(imax\s*2d|imax\s*3d|imax|4dx|mx4d|screenx|ice|pxl|p\[xl\]|ms\s*infinity|infinity\s*vision|3d|2d)\b/i;
  const STATUS_NOISE_RE = /\b(sold\s*out|house\s*full|housefull|filling\s*fast|fast\s*filling|almost\s*full|available|unavailable|disabled|booking\s*closed)\b/gi;
  const TIME_RE = /\b(\d{1,2}:\d{2}\s*(?:AM|PM))\b/i;
  const TIME_GLOBAL_RE = /\b\d{1,2}:\d{2}\s*(?:AM|PM)\b/gi;

  // PASS 1: Pure DOM / style reads (no attribute writes until Pass 2).
  const rowSelector = 'li[class*="movieSessions" i], [class*="cinemaSession" i], [class*="theatreSession" i], [data-cinema-id], [data-theatre-id]';
  let rows = Array.from(document.querySelectorAll(rowSelector));
  if (rows.length > 0) {
    const rowSet = new Set(rows);
    rows = rows.filter(el => {
      let cur = el.parentElement;
      while (cur) {
        if (rowSet.has(cur)) return false;
        cur = cur.parentElement;
      }
      return true;
    });
  } else {
    const rawRows = Array.from(document.querySelectorAll('li, section, div')).filter(el => {
      const txt = joinText(el, 2200);
      if (!txt || txt.length <= 15) return false;
      if (!TIME_RE.test(txt)) return false;
      const cinemaLinks = new Set(Array.from(el.querySelectorAll('a[href*="-CD"]')).map(a => a.getAttribute('href') || ''));
      if (cinemaLinks.size > 1) return false;
      return Boolean(
        cinemaLinks.size === 1 ||
        el.querySelector('h2, h3, h4, [class*="cinema" i], [class*="theatre" i], [class*="venue" i]') ||
        /pvr|inox|cinepolis|ags|palazzo|sathyam|escape|luxe|galaxy|venus|vishnu|apsara|rohini|broadway|sangam|vettri|kasi|mall|cinemas|theatre/i.test(txt)
      );
    });
    rows = rawRows.filter(el => !rawRows.some(other => other !== el && el.contains(other)));
  }

  let activeFormatPill = '';
  for (const el of document.querySelectorAll('[aria-selected="true"], [aria-pressed="true"], [class*="active" i], [class*="selected" i]')) {
    const txt = joinText(el, 40);
    if (!txt || TIME_RE.test(txt)) continue;
    if (el.closest(rowSelector)) continue;
    const m = txt.match(CORE_FORMAT_RE);
    if (m) {
      activeFormatPill = m[1].toUpperCase().replace(/\s+/g, ' ');
      break;
    }
  }

  const candidates = [];
  const pendingTags = [];
  let showIdx = 0;
  const seenBlocks = new WeakSet();

  for (const row of rows) {
    let theatreName = '';
    const nameSelectors = [
      'a[href*="-CD"]', '[class*="cinemaName" i]', '[class*="theatreName" i]',
      '[class*="venueName" i]', '[class*="cinemaTitle" i]', '[class*="titleFlex" i] a',
      '[class*="details" i] a', 'h2', 'h3', 'h4'
    ];
    for (const sel of nameSelectors) {
      for (const el of row.querySelectorAll(sel)) {
        const txt = joinText(el);
        if (!txt || TIME_RE.test(txt)) continue;
        if (!/^(info|directions|m-ticket|cancel)$/i.test(txt)) {
          theatreName = txt;
          break;
        }
      }
      if (theatreName) break;
    }
    if (!theatreName) {
      const imgAlt = cleanSpace(row.querySelector('img[alt]')?.getAttribute('alt'));
      const lines = String(row.innerText || joinText(row) || '').split(/\n+/).map(cleanSpace).filter(l => l && !TIME_RE.test(l) && !/^(info|m-ticket|food|cancel)/i.test(l));
      theatreName = lines[0] || imgAlt || '';
    }

    const blockTextCache = new Map();
    const getBlockText = (el) => {
      if (!blockTextCache.has(el)) blockTextCache.set(el, joinText(el));
      return blockTextCache.get(el);
    };

    let timeBlocks = Array.from(row.querySelectorAll('[data-time-selection], [class*="timeblock" i], [class*="showTime" i], [class*="sessionTime" i]'));
    if (timeBlocks.length === 0) {
      timeBlocks = Array.from(row.querySelectorAll('[role="button"], button, a')).filter(el => {
        const txt = getBlockText(el);
        const matches = txt.match(TIME_GLOBAL_RE) || [];
        return matches.length === 1 && /^\d{1,2}:\d{2}\s*(AM|PM)/i.test(txt);
      });
    }
    const singleTimeBlocks = timeBlocks.filter(el => {
      const matches = getBlockText(el).match(TIME_GLOBAL_RE) || [];
      return matches.length === 1;
    });
    const blockSet = new Set(singleTimeBlocks);
    timeBlocks = singleTimeBlocks.filter(el => {
      let cur = el.parentElement;
      while (cur && cur !== row) {
        if (blockSet.has(cur)) return false;
        cur = cur.parentElement;
      }
      return true;
    });

    for (const block of timeBlocks) {
      if (seenBlocks.has(block)) continue;
      seenBlocks.add(block);

      const rawText = getBlockText(block);
      const timeMatch = rawText.match(TIME_RE);
      if (!timeMatch) continue;

      const timeText = timeMatch[1].toUpperCase();
      const rawWithoutTime = dedupeFormatTokens(rawText.replace(timeMatch[0], '').replace(STATUS_NOISE_RE, ''));
      let formatText = rawWithoutTime;
      if (!CORE_FORMAT_RE.test(rawWithoutTime)) {
        const ariaWithoutTime = dedupeFormatTokens((block.getAttribute('aria-label') || '').replace(timeMatch[0], '').replace(STATUS_NOISE_RE, ''));
        if (CORE_FORMAT_RE.test(ariaWithoutTime)) {
          formatText = dedupeFormatTokens(`${ariaWithoutTime} ${rawWithoutTime}`);
        } else {
          const directAttr = cleanSpace(block.getAttribute('data-format') || block.closest('[data-format]')?.getAttribute('data-format'));
          let localHeader = '';
          if (!directAttr) {
            const headers = Array.from(row.querySelectorAll('[class*="format" i], [class*="dimension" i], [class*="screenType" i], h4, h5, span, div, p'))
              .map(el => ({ el, text: joinText(el, 32) }))
              .filter(({ el, text }) => text && !TIME_RE.test(text) && !el.contains(block) && CORE_FORMAT_RE.test(text));
            for (const hdr of headers) {
              if (hdr.el.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING) {
                localHeader = hdr.text;
              }
            }
          }
          const ctxFmt = directAttr || localHeader || activeFormatPill;
          if (ctxFmt) formatText = dedupeFormatTokens(`${ctxFmt} ${rawWithoutTime}`);
        }
      }

      const cls = typeof block.className === 'string' ? block.className : '';
      const style = window.getComputedStyle(block);
      const disabled =
        block.hasAttribute('disabled') ||
        block.getAttribute('aria-disabled') === 'true' ||
        /disable|sold|unavailable|housefull/i.test(cls) ||
        style.pointerEvents === 'none' ||
        style.cursor === 'not-allowed';

      const anchor = block.tagName.toLowerCase() === 'a' ? block : block.querySelector('a[href]');
      pendingTags.push([block, String(showIdx)]);
      candidates.push({
        dom_index: showIdx,
        theatre_name: theatreName,
        time_text: timeText,
        format_text: formatText,
        status_text: rawText,
        is_available: !disabled,
        href: (anchor && anchor.getAttribute('href')) || block.getAttribute('href') || null,
      });
      showIdx++;
    }
  }

  // PASS 2: Batch all attribute writes after reads complete.
  document.querySelectorAll('[data-bot-show-idx]').forEach(el => el.removeAttribute('data-bot-show-idx'));
  for (const [el, val] of pendingTags) {
    el.setAttribute('data-bot-show-idx', val);
  }
  return candidates;
}
""".replace("/*__JOIN_TEXT_JS__*/", _JOIN_TEXT_JS)
)


_DETECT_LOGIN_STATE_JS = r"""
() => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 15 && r.height > 12;
  };
  const interactive = Array.from(document.querySelectorAll('button, a, [role="button"]')).filter(isVisible);
  const loginButtons = interactive.filter(el => {
    const txt = (el.innerText || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim().toLowerCase();
    return /^(login|log in|sign in)(\s*\/\s*(sign up|register))?$/.test(txt);
  });
  const hasLoginBtn = loginButtons.length > 0;
  const hasLoginModal = /log\s*in\s*or\s*sign\s*up/i.test(document.body?.innerText || '');
  let hasAuthStorage = false;
  try {
    const lsKeys = Object.keys(window.localStorage || {});
    hasAuthStorage = lsKeys.some(k => /token|auth|user|session|profile|phone|zomato/i.test(k) && (window.localStorage.getItem(k) || '').length > 4);
  } catch (_) {
    hasAuthStorage = false;
  }
  const hasProfileIndicator = interactive.some(el => /profile|account|logout|sign out|my bookings/i.test((el.innerText || el.getAttribute('aria-label') || '').toLowerCase()));
  const pageHydrated = interactive.length > 0 || hasAuthStorage || hasLoginModal;
  return {
    logged_in: pageHydrated && !hasLoginBtn && !hasLoginModal && (hasAuthStorage || hasProfileIndicator || interactive.length >= 3),
    has_login_button: hasLoginBtn,
    has_login_modal: hasLoginModal,
    has_auth_storage: hasAuthStorage,
    page_hydrated: pageHydrated,
  };
}
"""


@dataclass(slots=True)
class BookingLockResult:
    """Outcome summary returned when a seat is locked or the bot stops."""

    success: bool
    reason: str
    movie: str = ""
    theatre: str = ""
    date_label: str = ""
    showtime: str = ""
    format_label: str = ""
    seat_label: str = ""
    tier_label: str = ""
    checkout_url: str = ""
    screenshot_path: str | None = None
    dry_run: bool = False


async def _launch_firefox_context(
    playwright: Any,
    cfg: BotConfig,
    *,
    headless_override: bool | None = None,
    user_prefs: dict[str, Any] | None = None,
) -> BrowserContext:
    profile_path = cfg.resolve_path(cfg.browser.profile_dir)
    profile_path.mkdir(parents=True, exist_ok=True)
    headless = cfg.browser.headless if headless_override is None else headless_override

    logger.info("Launching Firefox persistent context (profile=%s, headless=%s)", profile_path, headless)
    context = await playwright.firefox.launch_persistent_context(
        user_data_dir=str(profile_path),
        headless=headless,
        slow_mo=cfg.browser.slow_mo_ms,
        viewport={"width": cfg.browser.viewport_width, "height": cfg.browser.viewport_height},
        locale="en-IN",
        timezone_id="Asia/Kolkata",
        **({"firefox_user_prefs": user_prefs} if user_prefs else {}),
    )
    return context


async def _get_primary_page(context: BrowserContext, cfg: BotConfig) -> Page:
    page = context.pages[0] if context.pages else await context.new_page()
    page.set_default_navigation_timeout(cfg.polling.navigation_timeout_ms)
    page.set_default_timeout(cfg.polling.action_timeout_ms)
    return page


async def _save_screenshot(page: Page, cfg: BotConfig, tag: str) -> str | None:
    if not cfg.safety.save_screenshots:
        return None
    shot_dir = cfg.resolve_path(cfg.safety.screenshot_dir)
    shot_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = shot_dir / f"{cfg.mode}_{tag}_{ts}.png"
    try:
        await page.screenshot(path=str(path), full_page=False)
        logger.info("Saved screenshot: %s", path)
        return str(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to capture screenshot %s: %s", path, exc)
        return None


async def extract_checkout_hold_seconds(page: Page) -> int | None:
    """Scan checkout DOM for a visible MM:SS hold countdown (60s..1200s)."""
    try:
        candidates = await page.evaluate(_EXTRACT_HOLD_CANDIDATES_JS)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Checkout hold countdown scan failed: %s", exc)
        return None

    if isinstance(candidates, int):
        return candidates if MIN_DETECTED_HOLD_SECONDS <= candidates <= MAX_DETECTED_HOLD_SECONDS else None
    if isinstance(candidates, str):
        return parse_hold_countdown_seconds(candidates)
    if not isinstance(candidates, list):
        return None

    for snippet in candidates:
        secs = parse_hold_countdown_seconds(str(snippet))
        if secs is not None:
            return secs
    return None


async def _wait_for_dom_event(
    page: Page,
    predicate_body_js: str,
    *,
    arg: Any = None,
    timeout_ms: int = 3500,
    poll_ms: int = 50,
) -> Any:
    """Resolve the instant ``predicate_body_js`` returns truthy via MutationObserver + 50ms polling."""
    if not hasattr(page, "wait_for_function"):
        return None
    eff_poll = max(10, int(poll_ms))
    eff_timeout = max(0, int(timeout_ms))
    script = f"""(payload) => new Promise((resolve) => {{
        const pred = (arg) => {{ {predicate_body_js} }};
        try {{
            const immediate = pred(payload);
            if (immediate) {{ resolve(immediate); return; }}
        }} catch (_) {{}}
        let settled = false;
        let observer = null;
        let intervalId = null;
        let timeoutId = null;
        const finish = (val) => {{
            if (settled) return;
            settled = true;
            if (observer) {{ try {{ observer.disconnect(); }} catch (_) {{}} }}
            if (intervalId !== null) clearInterval(intervalId);
            if (timeoutId !== null) clearTimeout(timeoutId);
            resolve(val);
        }};
        const check = () => {{
            if (settled) return;
            try {{
                const v = pred(payload);
                if (v) finish(v);
            }} catch (_) {{}}
        }};
        if (typeof MutationObserver === 'function') {{
            const target = document.documentElement || document.body;
            if (target) {{
                try {{
                    observer = new MutationObserver(() => check());
                    observer.observe(target, {{
                        childList: true,
                        subtree: true,
                        attributes: true,
                        characterData: true,
                    }});
                }} catch (_) {{
                    observer = null;
                }}
            }}
        }}
        intervalId = setInterval(check, {eff_poll});
        timeoutId = setTimeout(() => {{
            let finalVal = null;
            try {{ finalVal = pred(payload); }} catch (_) {{}}
            finish(finalVal);
        }}, {eff_timeout});
    }})"""
    try:
        return await page.evaluate(script, arg)
    except Exception:  # noqa: BLE001
        return None


async def _soft_refresh_movie_page(page: Page, cfg: BotConfig) -> bool:
    """Attempt an in-page date-tab re-click instead of full page.goto reload."""
    if not is_movie_detail_url(page.url or ""):
        return False
    try:
        date_pills: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    except Exception:  # noqa: BLE001
        return False

    if not date_pills:
        return False

    matched: dict[str, Any] | None = None
    for pill in date_pills:
        if match_date_label(pill["text"], cfg.target.target_date, cfg.target.target_month_hint) or (
            pill["href"] and match_date_label(pill["href"], cfg.target.target_date, cfg.target.target_month_hint)
        ):
            matched = pill
            break

    if matched is not None and not matched["is_active"] and "fromdate=" in (matched.get("href") or ""):
        return False

    target_pill = matched or next((p for p in date_pills if p.get("is_active")), date_pills[-1])
    try:
        prev_sig = ""
        if hasattr(page, "wait_for_function"):
            prev_sig = str(
                await page.evaluate(
                    """() => Array.from(document.querySelectorAll(
                        'li[class*="movieSessions" i], [data-time-selection], [class*="cinemaSession" i]'
                    )).map(el => el.innerText || '').join('|')"""
                )
                or ""
            )
        await page.locator(f'[data-bot-date-idx="{target_pill["dom_idx"]}"]').first.click()
        if hasattr(page, "wait_for_function"):
            if prev_sig:
                await _wait_for_dom_event(
                    page,
                    """const cur = Array.from(document.querySelectorAll(
                        'li[class*="movieSessions" i], [data-time-selection], [class*="cinemaSession" i]'
                    )).map(el => el.innerText || '').join('|');
                    return cur !== arg;""",
                    arg=prev_sig,
                    timeout_ms=500,
                    poll_ms=50,
                )
            await _wait_for_dom_event(
                page,
                'return Boolean(document.querySelector(\'li[class*="movieSessions" i], [data-time-selection], [class*="cinemaSession" i]\'));',
                timeout_ms=2500,
                poll_ms=50,
            )
        else:
            try:
                await page.wait_for_selector(
                    'li[class*="movieSessions" i], [data-time-selection], [class*="cinemaSession" i]',
                    timeout=3500,
                )
            except PlaywrightTimeoutError:
                pass
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("Soft date-tab re-click fallback to full load: %s", exc)
        return False


async def _monitor_checkout_hold(
    page: Page,
    cfg: BotConfig,
    *,
    initial_checkout_url: str,
    hold_deadline_seconds: int,
    meta: dict[str, str],
) -> tuple[str, str, str]:
    """Passively monitor checkout for booking confirmation or hold expiry/failure (NO page reloads)."""
    deadline_mono = time.monotonic() + max(1, int(hold_deadline_seconds))
    logger.info(
        "[HOLD_MONITORING] Monitoring %s (%s) — %s hold window (passive checks every 10-15s, no reloads).",
        meta.get("seat_label", ""),
        meta.get("showtime", ""),
        format_duration_mmss(hold_deadline_seconds),
    )

    while True:
        rem = deadline_mono - time.monotonic()
        if rem <= 0:
            return "EXPIRED", "Seat hold timer deadline expired", page.url

        await asyncio.sleep(min(rem, compute_hold_check_interval_seconds()))
        is_closed = getattr(page, "is_closed", None)
        if callable(is_closed):
            try:
                closed = is_closed()
            except Exception:  # noqa: BLE001
                closed = True
            if closed:
                raise RuntimeError("Target page, context or browser has been closed")
        current_url = page.url or ""
        body_text = ""

        if is_district_or_local_url(current_url):
            await _handle_captcha_if_present(page, cfg)
            try:
                body_text = str(await page.evaluate("() => (document.body?.innerText || document.body?.textContent || '')"))
            except Exception as exc:  # noqa: BLE001
                if is_browser_closed_error(exc, page=page):
                    raise
                logger.debug("Hold check body read skipped during transition: %s", exc)

        state, reason = evaluate_checkout_hold_state(
            url=current_url,
            body_text=body_text,
            now_monotonic=time.monotonic(),
            hold_deadline_monotonic=deadline_mono,
            initial_checkout_url=initial_checkout_url,
        )
        if state in {"BOOKED", "EXPIRED"}:
            return state, reason, current_url

        rem_now = max(0.0, deadline_mono - time.monotonic())
        logger.info(
            "[HOLD_MONITORING] Remaining hold time: %s | state=%s | url=%s",
            format_duration_mmss(rem_now),
            state,
            current_url,
        )


async def detect_captcha_or_block(page: Page) -> str | None:
    """Return challenge description if a CAPTCHA/anti-bot page is active, else None."""
    current_url = (page.url or "").lower()
    if "/cdn-cgi/challenge" in current_url or "cf-chl" in current_url:
        return "Cloudflare challenge URL detected"
    try:
        return await page.evaluate(_CAPTCHA_DETECT_JS)
    except Exception as exc:  # noqa: BLE001
        logger.debug("CAPTCHA probe failed on %s: %s", page.url, exc)
        return None


async def _handle_captcha_if_present(page: Page, cfg: BotConfig, *, http_status: int | None = None) -> bool:
    """Detect CAPTCHA/anti-bot block, notify via ntfy, and pause for manual resolution.

    Never attempts to solve, click through, or bypass any challenge.
    """
    reason = await detect_captcha_or_block(page)
    if not reason and http_status in (403, 429):
        if cfg.browser.headless:
            logger.warning(
                "HTTP %s with no challenge detected on %s in headless mode; deferring to transient backoff/retry.",
                http_status,
                page.url,
            )
            return False
        reason = f"HTTP {http_status} anti-bot / rate-limit block from District"
    if not reason:
        return False

    logger.warning("CAPTCHA / anti-bot pause triggered: %s (url=%s)", reason, page.url)
    await _save_screenshot(page, cfg, "captcha")
    if cfg.notifications.notify_on_captcha:
        await _dispatch_notifications(
            cfg,
            build_captcha_payload(
                cfg.notifications,
                reason=reason,
                page_url=page.url,
                mode=cfg.mode,
            ),
        )

    if cfg.browser.headless:
        raise RuntimeError(
            f"CAPTCHA / verification detected in headless mode ({reason}). "
            "Re-run without --headless to resolve manually in Firefox."
        )

    logger.info("Waiting for manual resolution in Firefox window...")
    while True:
        await asyncio.sleep(3.0)
        still_blocked = await detect_captcha_or_block(page)
        if not still_blocked:
            logger.info("Verification cleared; resuming monitoring.")
            return True


async def check_login_status(page: Page) -> dict[str, Any]:
    """Inspect current page DOM/storage for active District authentication."""
    try:
        return await page.evaluate(_DETECT_LOGIN_STATE_JS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to inspect District login status: %s", exc)
        return {
            "logged_in": False,
            "has_login_button": True,
            "has_login_modal": False,
            "has_auth_storage": False,
            "page_hydrated": False,
        }


async def run_login_flow(cfg: BotConfig) -> bool:
    """Open District.in in persistent Firefox profile, wait for manual OTP login, and verify persistence."""
    profile_path = cfg.resolve_path(cfg.browser.profile_dir)
    async with async_playwright() as p:
        context = await _launch_firefox_context(p, cfg, headless_override=False)
        try:
            page = await _get_primary_page(context, cfg)
            movies_url = f"{cfg.browser.base_url.rstrip('/')}/movies/"
            if not is_district_https_url(movies_url):
                raise ValueError(f"Refusing non-District or insecure URL: {movies_url!r}")
            await page.goto(movies_url, wait_until="domcontentloaded")
            await page.wait_for_timeout(1500)
            await _handle_captcha_if_present(page, cfg)

            initial_state = await check_login_status(page)
            if initial_state.get("logged_in"):
                print("\n[OK] Active District session already present in persistent profile:", profile_path)
            else:
                print(
                    "\nFirefox has opened District.in using isolated profile:\n"
                    f"  {profile_path}\n\n"
                    "1. Click 'Login' in Firefox and sign in with your phone number + OTP.\n"
                    "2. Confirm your profile icon / logged-in state appears in the top bar.\n"
                )

            try:
                await asyncio.to_thread(input, "Press ENTER here once logged in to verify session persistence... ")
            except EOFError:
                logger.info("EOF received on stdin; proceeding directly to session verification.")

            if not page.is_closed():
                try:
                    await page.reload(wait_until="domcontentloaded")
                    await page.wait_for_timeout(1500)
                    await _handle_captcha_if_present(page, cfg)
                    state_after_reload = await check_login_status(page)
                    cookies = await context.cookies()
                    logger.info("Reload login state=%s (cookies=%d)", state_after_reload, len(cookies))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Reload check skipped (%s); verifying persisted profile on disk...", exc)
        finally:
            await context.close()
            await close_shared_http_client()

        # Re-open context briefly to verify session truly persisted on disk in ./ff_profile
        verify_context = await _launch_firefox_context(p, cfg, headless_override=True)
        try:
            verify_page = await _get_primary_page(verify_context, cfg)
            verify_movies_url = f"{cfg.browser.base_url.rstrip('/')}/movies/"
            if not is_district_https_url(verify_movies_url):
                raise ValueError(f"Refusing non-District or insecure URL: {verify_movies_url!r}")
            resp = await verify_page.goto(verify_movies_url, wait_until="domcontentloaded")
            await verify_page.wait_for_timeout(2000)
            verify_block = await detect_captcha_or_block(verify_page)
            if verify_block or (resp and resp.status in (403, 429)):
                logger.warning("Verification page hit anti-bot challenge (%s); cannot confirm login state.", verify_block or resp.status)
                return False
            persisted_state = await check_login_status(verify_page)
            cookies_after = await verify_context.cookies()
        finally:
            await verify_context.close()

    if persisted_state.get("logged_in") and (persisted_state.get("has_auth_storage") or len(cookies_after) > 0):
        print(f"\n[VERIFIED] Session persisted cleanly in {profile_path} ({len(cookies_after)} cookies).")
        return True

    print(
        "\n[WARNING] 'Login' button still visible (or session unconfirmed) after restarting Firefox profile.\n"
        "If you did not complete OTP login yet, run '--login' again."
    )
    return False


async def _discover_movie_url(page: Page, cfg: BotConfig, *, ignore_direct_url: bool = False) -> str | None:
    """Resolve the city-scoped movie URL from direct config or District's movies homepage."""
    city_slug = re.sub(r"[^a-z0-9]+", "-", cfg.target.city.lower()).strip("-")
    if cfg.target.direct_movie_url and not ignore_direct_url:
        return cfg.target.direct_movie_url

    movies_home = f"{cfg.browser.base_url.rstrip('/')}/movies/"
    if not is_district_https_url(movies_home):
        raise ValueError(f"Refusing non-District or insecure movies URL: {movies_home!r}")
    resp = await page.goto(movies_home, wait_until="domcontentloaded")
    await _wait_for_dom_event(
        page,
        'return Boolean(document.querySelector(\'a[href*="/movies/"][href*="-MV"], #cf-challenge-running\'));',
        timeout_ms=2500,
        poll_ms=50,
    )
    await _handle_captcha_if_present(page, cfg, http_status=resp.status if resp else None)

    links: list[dict[str, str]] = await page.evaluate(
        """() => Array.from(document.querySelectorAll('a[href*="/movies/"]')).map(a => ({
            text: [a.innerText, a.getAttribute('aria-label'), a.querySelector('img[alt]')?.getAttribute('alt')].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim(),
            href: a.getAttribute('href') || ''
        }))"""
    )
    anchor_base = page.url if (page.url or "").startswith(("http://", "https://")) else f"{cfg.browser.base_url.rstrip('/')}/"
    for item in links:
        href = item["href"]
        if "-MV" not in href:
            continue
        if match_movie_title(item["text"], cfg.target) or match_movie_title(href.replace("-", " "), cfg.target):
            full = urljoin(anchor_base, href)
            if not is_district_https_url(full):
                logger.warning("Skipping non-District or insecure discovered movie URL: %s", full)
                continue
            if f"-in-{city_slug}-" not in full and "-movie-tickets-MV" in full:
                full = full.replace("-movie-tickets-MV", f"-movie-tickets-in-{city_slug}-MV")
            elif f"-in-{city_slug}-" not in full and "-movie-tickets-in-" in full:
                full = re.sub(r"-movie-tickets-in-[^/]+-MV", f"-movie-tickets-in-{city_slug}-MV", full)
            if not is_district_https_url(full):
                continue
            logger.info("Discovered movie URL: %s", full)
            return full
    return None


async def _ensure_target_date_selected(page: Page, cfg: BotConfig) -> tuple[bool, str]:
    """Verify target date pill exists and select it with zero artificial delay.

    Returns ``(date_open, matched_label)``.
    """
    try:
        await page.wait_for_selector(
            'a[class*="cinemaDates" i], a[href*="fromdate="], a[href*="date="], [class*="movieDateText" i], [data-date]',
            timeout=8000,
        )
    except PlaywrightTimeoutError:
        return False, ""

    date_pills: list[dict[str, Any]] = await page.evaluate(_EXTRACT_DATES_JS)
    matched: dict[str, Any] | None = None
    for pill in date_pills:
        if match_date_label(pill["text"], cfg.target.target_date, cfg.target.target_month_hint) or (
            pill["href"] and match_date_label(pill["href"], cfg.target.target_date, cfg.target.target_month_hint)
        ):
            matched = pill
            break

    if matched is None:
        available_labels = [p["text"] for p in date_pills]
        logger.info("Target date %r not open yet. Currently visible dates: %s", cfg.target.target_date, available_labels)
        return False, ""

    if not matched["is_active"]:
        href = matched.get("href") or ""
        if href and "fromdate=" in href and href not in page.url:
            anchor_base = page.url if (page.url or "").startswith(("http://", "https://")) else f"{cfg.browser.base_url.rstrip('/')}/"
            target_url = urljoin(anchor_base, href)
            if not is_district_https_url(target_url):
                logger.warning("Refusing non-District or insecure date URL: %r", target_url)
                return False, ""
            logger.info("Switching immediately to target date %r -> %s", matched["text"], target_url)
            await page.goto(target_url, wait_until="domcontentloaded")
        else:
            logger.info("Clicking target date pill %r", matched["text"])
            await page.locator(f'[data-bot-date-idx="{matched["dom_idx"]}"]').first.click()
        await page.wait_for_selector('li[class*="movieSessions" i], [data-time-selection], [class*="cinemaSession" i]', timeout=10000)

    return True, matched["text"]


async def _try_activate_format_filter_tab(page: Page, required_format: str | None) -> bool:
    """Click an inactive page-level format filter pill if District hid non-default formats behind tabs."""
    if not required_format or required_format.strip().lower() in {"", "any", "all"}:
        return False

    pills: list[dict[str, Any]] = await page.evaluate(
        """() => {
            const rowSel = 'li[class*="movieSessions" i], [class*="cinemaSession" i], [class*="theatreSession" i]';
            const timeRe = /\\b\\d{1,2}:\\d{2}\\s*(?:AM|PM)\\b/i;
            const fmtRe = /\\b(imax\\s*2d|imax\\s*3d|imax|4dx|mx4d|screenx|ice|pxl|p\\[xl\\]|3d|2d)\\b/i;
            document.querySelectorAll('[data-bot-fmt-idx]').forEach(el => el.removeAttribute('data-bot-fmt-idx'));
            const out = [];
            let idx = 0;
            for (const el of document.querySelectorAll('button, [role="tab"], [role="button"], li, span')) {
                const r = el.getBoundingClientRect();
                if (r.width < 10 || r.height < 10 || el.closest(rowSel)) continue;
                const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                if (!txt || txt.length > 35 || timeRe.test(txt) || !fmtRe.test(txt)) continue;
                const cls = typeof el.className === 'string' ? el.className : '';
                const active = el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true' || /\\b(active|selected)\\b/i.test(cls);
                if (active) continue;
                el.setAttribute('data-bot-fmt-idx', String(idx));
                out.push({ idx, text: txt });
                idx++;
            }
            return out;
        }"""
    )

    for pill in pills:
        if match_format(pill["text"], required_format):
            logger.info("Switching format filter tab to %r for target format %r", pill["text"], required_format)
            prev_sig = ""
            if hasattr(page, "wait_for_function"):
                prev_sig = str(
                    await page.evaluate(
                        """() => Array.from(document.querySelectorAll(
                            'li[class*="movieSessions" i], [class*="cinemaSession" i], [class*="theatreSession" i]'
                        )).map(el => el.innerText || '').join('|')"""
                    )
                    or ""
                )
            await page.locator(f'[data-bot-fmt-idx="{pill["idx"]}"]').first.click()
            await _wait_for_dom_event(
                page,
                """const pillEl = document.querySelector(`[data-bot-fmt-idx="${arg.idx}"]`);
                const cls = pillEl && typeof pillEl.className === 'string' ? pillEl.className : '';
                const active = Boolean(pillEl && (
                    pillEl.getAttribute('aria-selected') === 'true' ||
                    pillEl.getAttribute('aria-pressed') === 'true' ||
                    /\\b(active|selected)\\b/i.test(cls)
                ));
                const curSig = Array.from(document.querySelectorAll(
                    'li[class*="movieSessions" i], [class*="cinemaSession" i], [class*="theatreSession" i]'
                )).map(el => el.innerText || '').join('|');
                if (curSig !== arg.prevSig) return true;
                return active && arg.prevSig === '' ? true : false;""",
                arg={"idx": pill["idx"], "prevSig": prev_sig},
                timeout_ms=600,
                poll_ms=50,
            )
            return True
    return False


async def _find_matching_showtimes(page: Page, cfg: BotConfig) -> list[MatchedShowtime]:
    """Extract all showtimes in one DOM pass and run strict theatre/format/window ranking."""
    try:
        await page.wait_for_selector(
            'li[class*="movieSessions" i], [data-time-selection], [class*="cinemaSession" i]',
            timeout=8000,
        )
    except PlaywrightTimeoutError:
        return []

    def _to_candidates(raw_list: list[dict[str, Any]]) -> list[ShowtimeCandidate]:
        return [
            ShowtimeCandidate(
                time_text=item["time_text"],
                format_text=item["format_text"],
                theatre_name=item["theatre_name"],
                status_text=item["status_text"],
                is_available=bool(item["is_available"]),
                dom_index=int(item["dom_index"]),
                href=item.get("href"),
            )
            for item in raw_list
        ]

    raw_list: list[dict[str, Any]] = await page.evaluate(_EXTRACT_SESSIONS_JS)
    ranked = match_and_rank_showtimes(_to_candidates(raw_list), cfg.target)
    if not ranked and await _try_activate_format_filter_tab(page, cfg.target.format_strict):
        raw_list = await page.evaluate(_EXTRACT_SESSIONS_JS)
        ranked = match_and_rank_showtimes(_to_candidates(raw_list), cfg.target)
    return ranked


async def _handle_optional_seat_count_prompt(page: Page, seat_count: int) -> None:
    """Handle optional seat-quantity modal if District prompts before showing the seat grid."""
    try:
        has_modal = await page.evaluate(
            """() => {
                const promptRe = /how many seats|number of seats|select\\s+(?:no\\.?\\s*of\\s*)?seats/i;
                const dlg = Array.from(document.querySelectorAll('[role="dialog"], [class*="modal" i], [class*="popup" i], [class*="drawer" i]'))
                    .find(el => {
                        const r = el.getBoundingClientRect();
                        return r.width > 50 && r.height > 50 && promptRe.test(el.innerText || '');
                    });
                if (dlg) return true;
                return promptRe.test(document.body?.innerText || '') && !document.querySelector('span.available[role="button"], [aria-label*="seat" i]');
            }"""
        )
        if not has_modal:
            return
        num_btn = page.locator(f'button:text-is("{seat_count}"), [role="button"]:text-is("{seat_count}")').first
        if await num_btn.count() > 0:
            await num_btn.click()
        proceed = page.locator('button:has-text("Select Seats"), button:has-text("Proceed"), button:has-text("Continue")').first
        if await proceed.count() > 0:
            await proceed.click()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Optional seat-count prompt handling skipped: %s", exc)


async def _extract_and_score_seats(page: Page, cfg: BotConfig) -> SeatSelectionResult:
    """Run one single page.evaluate() DOM pass and score seats in Python."""
    if hasattr(page, "wait_for_function"):
        ready = await _wait_for_dom_event(
            page,
            """return Boolean(
                document.querySelector('span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i], [class*="seatDiv" i] > span') ||
                /how many seats|number of seats/i.test(document.body?.innerText || '')
            );""",
            timeout_ms=15000,
            poll_ms=50,
        )
        if not ready:
            raise PlaywrightTimeoutError("Timed out waiting for seat map or seat-count modal")
    await _handle_optional_seat_count_prompt(page, cfg.target.seat_count)
    await page.wait_for_selector(
        'span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i], [class*="seatDiv" i] > span',
        timeout=15000,
    )

    t0 = time.perf_counter()
    snapshot: dict[str, Any] = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
    dom_ms = (time.perf_counter() - t0) * 1000.0

    raw_seats = [
        RawSeat(
            dom_id=s["dom_id"],
            label=s["label"],
            x=float(s["x"]),
            y=float(s["y"]),
            width=float(s["width"]),
            height=float(s["height"]),
            is_available=bool(s["is_available"]),
            row_label=str(s.get("row_label") or ""),
            tier_label=str(s.get("tier_label") or ""),
            semantic_attrs=str(s.get("semantic_attrs") or ""),
        )
        for s in snapshot.get("seats", [])
    ]

    raw_screen = snapshot.get("screen")
    screen = (
        ScreenBounds(
            x=float(raw_screen["x"]),
            y=float(raw_screen["y"]),
            width=float(raw_screen["width"]),
            height=float(raw_screen["height"]),
            position=str(raw_screen.get("position") or "top"),
        )
        if raw_screen
        else None
    )

    t1 = time.perf_counter()
    result = select_best_seat(raw_seats, cfg.seat_selection, screen=screen)
    score_ms = (time.perf_counter() - t1) * 1000.0
    logger.info(
        "Single-pass seat scan complete in %.2fms (DOM %.2fms + score %.2fms) | "
        "total=%d avail=%d excluded_tier=%d excluded_wall=%d screen=%s preferred_rows=%s",
        dom_ms + score_ms,
        dom_ms,
        score_ms,
        result.total_seats_seen,
        result.available_seats_seen,
        result.excluded_tier_count,
        result.excluded_wall_count,
        result.screen_position,
        cfg.seat_selection.preferred_rows,
    )
    return result


async def _proceed_to_checkout_stop(page: Page, cfg: BotConfig) -> tuple[bool, str]:
    """Click Proceed and advance past non-payment modals until Checkout/Payment loads.

    HARD SAFETY RULE: Never click any payment/UPI/card submit button.
    Returns ``(reached_checkout, status_note)``.
    """
    if not cfg.safety.stop_at_checkout:
        raise RuntimeError("Safety invariant violated: stop_at_checkout must be True.")

    find_safe_proceed_body = r"""
        const payRejectRe = /pay|upi|card|wallet|netbanking|confirm\s+payment|place\s+order|₹/i;
        const proceedAllowRe = /\b(proceed|book|continue)\b/i;
        const isVisibleEnabled = (el) => {
            if (!el) return false;
            if (el.disabled || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true' || el.getAttribute('data-disabled') === 'true') {
                return false;
            }
            const style = window.getComputedStyle(el);
            if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
                return false;
            }
            const r = el.getBoundingClientRect();
            return r.width > 4 && r.height > 4;
        };
        const target = Array.from(document.querySelectorAll('button, [role="button"]')).find(el => {
            const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
            if (!txt || !proceedAllowRe.test(txt) || payRejectRe.test(txt)) return false;
            const ancestorBtn = el.parentElement ? el.parentElement.closest('button, [role="button"]') : null;
            if (ancestorBtn) {
                const aTxt = (ancestorBtn.innerText || ancestorBtn.textContent || ancestorBtn.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
                if (payRejectRe.test(aTxt)) return false;
            }
            return isVisibleEnabled(el);
        });
        document.querySelectorAll('[data-bot-proceed]').forEach(el => el.removeAttribute('data-bot-proceed'));
        if (target) {
            target.setAttribute('data-bot-proceed', '1');
            return (target.innerText || target.textContent || target.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
        }
        return null;
    """
    if hasattr(page, "wait_for_function"):
        safe_proceed_text = await _wait_for_dom_event(
            page,
            find_safe_proceed_body,
            timeout_ms=5000,
            poll_ms=50,
        )
    else:
        safe_proceed_text = await page.evaluate(f"() => {{ {find_safe_proceed_body} }}")

    if not safe_proceed_text:
        return False, "No safe non-payment Proceed/Book/Continue button found (payment buttons are never clicked)."

    proceed_loc = page.locator('[data-bot-proceed="1"]').first
    try:
        await proceed_loc.click()

        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            await _handle_captcha_if_present(page, cfg)
            state: dict[str, Any] = await page.evaluate(
                """() => {
                    const url = window.location.href || '';
                    const text = (document.body?.innerText || '').replace(/\\s+/g, ' ').toLowerCase();
                    const hasLoginModal = /log\\s*in\\s*or\\s*sign\\s*up|send otp via/i.test(text);
                    const errMatch = text.match(/(cannot leave a single|single\\s*(?:vacant\\s*)?seat|seats?\\s*(?:are\\s*)?no longer available|already\\s*booked)/i);
                    const isCheckoutUrl = /(?:^|\\/)(?:checkout|payments?|order-summary|booking-summary|review-booking)(?:\\/|$|\\?)/i.test(url) && !/\\/(?:seat-layout|movies)\\//i.test(url);
                    const onSeatLayout = /\\/seat-layout\\//i.test(url);
                    const hasHoldTimer = (() => {
                        const kwRe = /\\b(time|timer|mins?|minutes?|secs?|seconds?|hold|expire[sd]?|expiring|left|complete|remaining|countdown)\\b/i;
                        const mmssRe = /(?<![\\d:])(\\d{1,2}):([0-5]\\d)(?![\\d:])/g;
                        const suffixRe = /^\\s*(?:am|pm|hrs?|hours?)\\b/i;
                        let m;
                        while ((m = mmssRe.exec(text)) !== null) {
                            const fullEnd = m.index + m[0].length;
                            if (suffixRe.test(text.slice(fullEnd, fullEnd + 12))) continue;
                            const totalSecs = parseInt(m[1], 10) * 60 + parseInt(m[2], 10);
                            if (totalSecs < 60 || totalSecs > 1200) continue;
                            const winStart = Math.max(0, m.index - 80);
                            const winEnd = Math.min(text.length, fullEnd + 80);
                            if (kwRe.test(text.slice(winStart, winEnd))) return true;
                        }
                        return false;
                    })();
                    const hasCheckoutUi = /(?:order\\s+summary|payment\\s+options|complete\\s+(?:your\\s+)?booking|pay\\s*₹|proceed\\s+to\\s+pay|time\\s+left\\s+to\\s+complete)/i.test(text) && (!onSeatLayout || hasHoldTimer);
                    const payRejectRe = /pay|upi|card|wallet|netbanking|confirm\\s+payment|place\\s+order|₹/i;
                    const acceptOrSkip = Array.from(document.querySelectorAll('button')).find(b => {
                        if (b.getAttribute('data-bot-clicked') === '1') return false;
                        const r = b.getBoundingClientRect();
                        if (r.width <= 4 || r.height <= 4) return false;
                        const t = (b.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                        if (payRejectRe.test(t)) return false;
                        return /^(accept|i agree|agree|skip|no thanks|skip & continue)$/.test(t);
                    });
                    if (acceptOrSkip) {
                        acceptOrSkip.setAttribute('data-bot-safe-next', '1');
                    }
                    return {
                        url,
                        hasLoginModal,
                        inlineError: errMatch ? errMatch[0] : null,
                        isCheckout: isCheckoutUrl || hasCheckoutUi,
                        hasSafeNext: Boolean(acceptOrSkip),
                        safeNextText: acceptOrSkip ? (acceptOrSkip.innerText || '').trim() : ''
                    };
                }"""
            )
            if state["hasLoginModal"]:
                return False, "District requested OTP login at Proceed (run --login to refresh ./ff_profile)."
            if state["inlineError"] and not state["isCheckout"]:
                return False, f"Seat selection rejected by District: {state['inlineError']}"
            if state["isCheckout"] and not state["hasSafeNext"]:
                return True, "Seat locked at checkout/payment screen."
            if state["hasSafeNext"]:
                btn_text = state["safeNextText"]
                if not re.search(r"pay|upi|card|wallet|netbanking|confirm\s+payment|place\s+order|₹", btn_text, re.IGNORECASE):
                    logger.info("Advancing past intermediate modal button: %r", btn_text)
                    btn = page.locator('[data-bot-safe-next="1"]').first
                    await btn.evaluate("el => { el.setAttribute('data-bot-clicked', '1'); el.removeAttribute('data-bot-safe-next'); }")
                    await btn.click()
                    if hasattr(page, "wait_for_function"):
                        await _wait_for_dom_event(
                            page,
                            """const url = window.location.href || '';
                            const text = (document.body?.innerText || '').toLowerCase();
                            return url !== arg.url ||
                                /(?:order\\s+summary|payment\\s+options|complete\\s+(?:your\\s+)?booking|pay\\s*₹|proceed\\s+to\\s+pay|time\\s+left\\s+to\\s+complete|log\\s*in\\s*or\\s*sign\\s*up)/i.test(text);""",
                            arg={"url": state["url"]},
                            timeout_ms=250,
                            poll_ms=50,
                        )
                    else:
                        await asyncio.sleep(0.05)
                    continue
            if state["isCheckout"]:
                return True, "Seat locked at checkout/payment screen."
            if hasattr(page, "wait_for_function"):
                await _wait_for_dom_event(
                    page,
                    """const url = window.location.href || '';
                    const text = (document.body?.innerText || '').toLowerCase();
                    return url !== arg.url ||
                        /(?:order\\s+summary|payment\\s+options|complete\\s+(?:your\\s+)?booking|pay\\s*₹|proceed\\s+to\\s+pay|time\\s+left\\s+to\\s+complete|log\\s*in\\s*or\\s*sign\\s*up|cannot leave a single|no longer available)/i.test(text);""",
                    arg={"url": state["url"]},
                    timeout_ms=250,
                    poll_ms=50,
                )
            else:
                await asyncio.sleep(0.05)
    except Exception as exc:
        if is_browser_closed_error(exc, page=page, context=getattr(page, "context", None)):
            raise _SeatMayBeHeldCrashError(
                f"Browser crashed after Proceed click; seat may be held: {exc}"
            ) from exc
        raise

    return False, f"Timed out waiting for checkout confirmation (current url={page.url})."


MAX_BROWSER_RELAUNCH_ATTEMPTS = 3


class _SeatMayBeHeldCrashError(RuntimeError):
    """Raised when the browser closes or crashes after Proceed has been clicked."""


def is_browser_closed_error(exc: BaseException, *, page: Any = None, context: Any = None) -> bool:
    """Return True if an exception or page/context state indicates a dead/closed browser."""
    for obj in (page, context):
        if obj is not None:
            is_closed = getattr(obj, "is_closed", None)
            if callable(is_closed):
                try:
                    if is_closed():
                        return True
                except Exception:
                    return True
    msg = str(exc or "").lower()
    return any(
        token in msg
        for token in (
            "target page, context or browser has been closed",
            "target closed",
            "browser has been closed",
            "context has been closed",
            "page has been closed",
            "browser closed",
            "connection closed while reading from the driver",
            "playwright connection closed",
            "page crashed",
            "target crashed",
            "browser crashed",
        )
    )


async def run_booking_loop(
    cfg: BotConfig,
    *,
    dry_run: bool = False,
    once: bool = False,
    wait_on_lock: bool = True,
) -> BookingLockResult:
    """Monitor District.in and lock the best single seat with zero post-detection delay."""
    async with async_playwright() as p:
        context = await _launch_firefox_context(p, cfg)
        try:
            page = await _get_primary_page(context, cfg)
            movie_url = await _discover_movie_url(page, cfg)
            if not movie_url:
                return BookingLockResult(success=False, reason="Could not resolve target movie URL on District.in.")

            attempt = 0
            max_attempts = 1 if once else cfg.polling.max_attempts
            consecutive_errors = 0
            relaunch_failures = 0
            consecutive_browser_crashes = 0
            crash_alert_sent_in_episode = False
            seat_held = False
            last_poll_movie_non_match = False
            last_was_soft_refresh = False

            while True:
                attempt += 1
                cycle_t0 = time.perf_counter()
                use_soft_refresh = (
                    last_poll_movie_non_match
                    and not last_was_soft_refresh
                    and consecutive_errors == 0
                    and is_movie_detail_url(page.url or "")
                )

                try:
                    resp = None
                    if use_soft_refresh:
                        logger.info("[%s] Poll attempt #%d (soft in-page date re-click) -> %s", cfg.mode.upper(), attempt, page.url)
                        soft_ok = await _soft_refresh_movie_page(page, cfg)
                        if not soft_ok:
                            use_soft_refresh = False
                    if not use_soft_refresh:
                        if not is_district_https_url(movie_url):
                            raise ValueError(f"Refusing non-District or insecure movie URL: {movie_url!r}")
                        logger.info("[%s] Poll attempt #%d -> %s", cfg.mode.upper(), attempt, movie_url)
                        resp = await page.goto(movie_url, wait_until="domcontentloaded")
                        if resp and resp.status == 404 and cfg.target.direct_movie_url:
                            logger.warning("Direct movie URL returned 404; attempting dynamic discovery...")
                            discovered_url = await _discover_movie_url(page, cfg, ignore_direct_url=True)
                            if discovered_url and discovered_url != movie_url:
                                if not is_district_https_url(discovered_url):
                                    raise ValueError(f"Refusing non-District or insecure discovered movie URL: {discovered_url!r}")
                                movie_url = discovered_url
                                resp = await page.goto(movie_url, wait_until="domcontentloaded")

                    # Strict CAPTCHA / Turnstile / EdgeSuite check: never bypass — pause & alert immediately
                    http_status = resp.status if resp else None
                    await _handle_captcha_if_present(page, cfg, http_status=http_status)

                    if http_status in (403, 429) or (http_status is not None and http_status >= 500):
                        raise _TransientPollError(f"HTTP {http_status} response from District")

                    probe = await page.evaluate(_PROBE_TRANSIENT_PAGE_JS)
                    if isinstance(probe, dict) and probe.get("rate_limit"):
                        raise _TransientPollError("Rate-limit / HTTP 403/429 page detected")

                    h1_text = await page.evaluate(
                        "() => (document.querySelector('h1')?.innerText || document.title || '').trim()"
                    )
                    if h1_text and not match_movie_title(h1_text, cfg.target) and "district" not in h1_text.lower():
                        logger.warning("Movie heading %r did not match target %s", h1_text, cfg.target.movie_names)

                    date_open, date_label = await _ensure_target_date_selected(page, cfg)
                    if not date_open:
                        post_wait_probe = await page.evaluate(_PROBE_TRANSIENT_PAGE_JS)
                        if isinstance(post_wait_probe, dict) and (
                            post_wait_probe.get("rate_limit") or post_wait_probe.get("empty_hydration")
                        ):
                            raise _TransientPollError("Empty or incomplete page hydration after wait")

                    if date_open:
                        ranked_shows = await _find_matching_showtimes(page, cfg)
                        if ranked_shows:
                            fallback_shows = ranked_shows[:3]
                            selected_cand: ShowtimeCandidate | None = None
                            selected_seat_res: SeatSelectionResult | None = None
                            last_no_seat: tuple[ShowtimeCandidate, str] | None = None

                            for show_idx, matched_show in enumerate(fallback_shows):
                                cand = matched_show.candidate
                                detect_ms = (time.perf_counter() - cycle_t0) * 1000.0
                                logger.info(
                                    "MATCH FOUND (%d/%d) in %.1fms! Theatre=%r | Date=%r | Time=%r (delta=%dm) | Format=%r",
                                    show_idx + 1,
                                    len(fallback_shows),
                                    detect_ms,
                                    cand.theatre_name,
                                    date_label,
                                    cand.time_text,
                                    matched_show.delta_minutes,
                                    cand.format_text,
                                )

                                raw_href = (cand.href or "").strip()
                                has_nav_href = bool(
                                    raw_href
                                    and not raw_href.startswith("#")
                                    and not raw_href.lower().startswith(("javascript:", "data:", "vbscript:"))
                                )
                                if show_idx == 0:
                                    if has_nav_href and not is_district_https_url(urljoin(movie_url, raw_href)):
                                        logger.warning(
                                            "Skipping showtime %s with non-District or insecure href: %r",
                                            cand.time_text,
                                            raw_href,
                                        )
                                        continue
                                    await page.locator(f'[data-bot-show-idx="{cand.dom_index}"]').first.click()
                                    await _handle_captcha_if_present(page, cfg)
                                elif has_nav_href:
                                    target_href = urljoin(movie_url, raw_href)
                                    if not is_district_https_url(target_href):
                                        logger.warning(
                                            "Skipping fallback showtime %s with non-District or insecure href: %r",
                                            cand.time_text,
                                            raw_href,
                                        )
                                        continue
                                    logger.info(
                                        "Trying fallback showtime %d/%d -> %s",
                                        show_idx + 1,
                                        len(fallback_shows),
                                        target_href,
                                    )
                                    fb_resp = await page.goto(target_href, wait_until="domcontentloaded")
                                    fb_status = fb_resp.status if fb_resp else None
                                    await _handle_captcha_if_present(page, cfg, http_status=fb_status)
                                    if fb_status in (403, 429) or (fb_status is not None and fb_status >= 500):
                                        raise _TransientPollError(f"HTTP {fb_status} response from District")
                                else:
                                    if not is_district_https_url(movie_url):
                                        raise ValueError(f"Refusing non-District or insecure movie URL: {movie_url!r}")
                                    logger.info(
                                        "Trying fallback showtime %d/%d via movie page -> %s",
                                        show_idx + 1,
                                        len(fallback_shows),
                                        movie_url,
                                    )
                                    fb_resp = await page.goto(movie_url, wait_until="domcontentloaded")
                                    fb_status = fb_resp.status if fb_resp else None
                                    await _handle_captcha_if_present(page, cfg, http_status=fb_status)
                                    if fb_status in (403, 429) or (fb_status is not None and fb_status >= 500):
                                        raise _TransientPollError(f"HTTP {fb_status} response from District")
                                    fb_date_open, _ = await _ensure_target_date_selected(page, cfg)
                                    if not fb_date_open:
                                        logger.warning("Target date unavailable while reloading for fallback showtime.")
                                        break
                                    refreshed_shows = await _find_matching_showtimes(page, cfg)
                                    match_fb = next(
                                        (
                                            m
                                            for m in refreshed_shows
                                            if m.candidate.theatre_name == cand.theatre_name
                                            and m.candidate.time_text == cand.time_text
                                            and m.candidate.format_text == cand.format_text
                                        ),
                                        None,
                                    )
                                    if match_fb is None:
                                        logger.warning(
                                            "Fallback showtime %s (%s) no longer listed; skipping.",
                                            cand.time_text,
                                            cand.theatre_name,
                                        )
                                        continue
                                    cand = match_fb.candidate
                                    await page.locator(f'[data-bot-show-idx="{cand.dom_index}"]').first.click()
                                    await _handle_captcha_if_present(page, cfg)

                                seat_res = await _extract_and_score_seats(page, cfg)
                                if seat_res.winner is None:
                                    reason = (
                                        f"Showtime {cand.time_text} matched, but no acceptable seats remain "
                                        f"(avail={seat_res.available_seats_seen}, excluded_tier={seat_res.excluded_tier_count}, "
                                        f"excluded_wall={seat_res.excluded_wall_count})."
                                    )
                                    logger.warning(reason)
                                    last_no_seat = (cand, reason)
                                    continue

                                selected_cand = cand
                                selected_seat_res = seat_res
                                break

                            if selected_seat_res is None or selected_cand is None:
                                consecutive_errors = 0
                                if last_no_seat is not None:
                                    last_cand, reason = last_no_seat
                                    shot = await _save_screenshot(page, cfg, "no_acceptable_seat")
                                    if once or (max_attempts is not None and attempt >= max_attempts):
                                        return BookingLockResult(
                                            success=False,
                                            reason=reason,
                                            movie=h1_text or cfg.target.movie_names[0],
                                            theatre=last_cand.theatre_name,
                                            date_label=date_label,
                                            showtime=last_cand.time_text,
                                            format_label=last_cand.format_text or (cfg.target.format_strict or ""),
                                            screenshot_path=shot,
                                            dry_run=dry_run,
                                        )
                            else:
                                cand = selected_cand
                                seat_res = selected_seat_res
                                winner = seat_res.winner
                                logger.info(
                                    "WINNING SEAT: %s | Tier=%s | Zone=%s (tier %d) | row_ratio=%.3f | col_ratio=%.3f | score=%.2f",
                                    winner.seat.label,
                                    winner.seat.tier_label or "STANDARD",
                                    winner.zone_name,
                                    winner.priority_tier,
                                    winner.row_ratio,
                                    winner.col_ratio,
                                    winner.score,
                                )

                                seat_loc = page.locator(f'[data-bot-seat-id="{winner.seat.dom_id}"]').first
                                await seat_loc.scroll_into_view_if_needed()
                                await seat_loc.click()
                                await _wait_for_dom_event(
                                    page,
                                    """const el = document.querySelector(`[data-bot-seat-id="${arg}"]`);
                                    if (!el) return true;
                                    const cls = typeof el.className === 'string' ? el.className : '';
                                    return el.getAttribute('aria-selected') === 'true' ||
                                        el.getAttribute('aria-pressed') === 'true' ||
                                        /selected/i.test(cls);""",
                                    arg=winner.seat.dom_id,
                                    timeout_ms=200,
                                    poll_ms=50,
                                )

                                if dry_run:
                                    shot = await _save_screenshot(page, cfg, "dry_run_seat")
                                    logger.info("DRY RUN complete: seat %s selected; stopping before Proceed/checkout.", winner.seat.label)
                                    return BookingLockResult(
                                        success=True,
                                        reason="Dry run selected best seat without holding at checkout.",
                                        movie=h1_text or cfg.target.movie_names[0],
                                        theatre=cand.theatre_name,
                                        date_label=date_label,
                                        showtime=cand.time_text,
                                        format_label=cand.format_text or (cfg.target.format_strict or ""),
                                        seat_label=winner.seat.label,
                                        tier_label=winner.seat.tier_label,
                                        checkout_url=page.url,
                                        screenshot_path=shot,
                                        dry_run=True,
                                    )

                                locked, checkout_note = await _proceed_to_checkout_stop(page, cfg)
                                if locked:
                                    seat_held = True
                                shot = await _save_screenshot(page, cfg, "checkout_locked" if locked else "checkout_issue")
                                checkout_url = page.url

                                if locked:
                                    consecutive_errors = 0
                                    relaunch_failures = 0
                                    consecutive_browser_crashes = 0
                                    crash_alert_sent_in_episode = False
                                    last_poll_movie_non_match = False
                                    last_was_soft_refresh = False

                                    movie_name = h1_text or cfg.target.movie_names[0]
                                    fmt_label = cand.format_text or (cfg.target.format_strict or "")
                                    detected_hold_secs = await extract_checkout_hold_seconds(page)
                                    hold_total_secs, used_fallback = compute_hold_deadline_seconds(
                                        detected_hold_secs,
                                        cfg.notifications.seat_hold_minutes,
                                    )
                                    effective_hold_mins = (
                                        cfg.notifications.seat_hold_minutes
                                        if used_fallback
                                        else max(1, round((detected_hold_secs or 0) / 60))
                                    )
                                    if used_fallback:
                                        logger.info(
                                            "Hold timer fallback: %dm + 15s buffer (%ds)",
                                            cfg.notifications.seat_hold_minutes,
                                            hold_total_secs,
                                        )
                                    else:
                                        logger.info(
                                            "Live checkout hold countdown detected: %s + 15s buffer (%ds)",
                                            format_duration_mmss(detected_hold_secs or 0),
                                            hold_total_secs,
                                        )

                                    payload = build_seat_locked_payload(
                                        cfg.notifications,
                                        movie=movie_name,
                                        theatre=cand.theatre_name,
                                        showtime=cand.time_text,
                                        seat_label=winner.seat.label,
                                        tier_label=winner.seat.tier_label,
                                        date_label=date_label,
                                        format_label=fmt_label,
                                        checkout_url=checkout_url,
                                        hold_minutes=effective_hold_mins,
                                    )
                                    await _dispatch_notifications(cfg, payload)
                                    logger.info("HARD STOP AT CHECKOUT (payment NOT submitted). %s", checkout_note)

                                    if not wait_on_lock:
                                        return BookingLockResult(
                                            success=True,
                                            reason=checkout_note,
                                            movie=movie_name,
                                            theatre=cand.theatre_name,
                                            date_label=date_label,
                                            showtime=cand.time_text,
                                            format_label=fmt_label,
                                            seat_label=winner.seat.label,
                                            tier_label=winner.seat.tier_label,
                                            checkout_url=checkout_url,
                                            screenshot_path=shot,
                                            dry_run=False,
                                        )

                                    if not cfg.browser.headless:
                                        print(
                                            "\n" + "=" * 72 + "\n"
                                            f"SEAT LOCKED AT CHECKOUT: {winner.seat.label} ({cand.time_text})\n"
                                            f"Theatre: {cand.theatre_name}\n"
                                            f"Checkout URL: {checkout_url}\n"
                                            f"Hold Monitor Active (~{format_duration_mmss(hold_total_secs)}): "
                                            "Complete payment manually in Firefox or District app.\n"
                                            + "=" * 72
                                        )

                                    hold_state, hold_reason, final_url = await _monitor_checkout_hold(
                                        page,
                                        cfg,
                                        initial_checkout_url=checkout_url,
                                        hold_deadline_seconds=hold_total_secs,
                                        meta={
                                            "movie": movie_name,
                                            "theatre": cand.theatre_name,
                                            "showtime": cand.time_text,
                                            "seat_label": winner.seat.label,
                                        },
                                    )
                                    seat_held = False

                                    if hold_state == "BOOKED":
                                        booked_shot = await _save_screenshot(page, cfg, "booking_confirmed")
                                        await _dispatch_notifications(
                                            cfg,
                                            build_booking_confirmed_payload(
                                                cfg.notifications,
                                                movie=movie_name,
                                                theatre=cand.theatre_name,
                                                showtime=cand.time_text,
                                                seat_label=winner.seat.label,
                                                tier_label=winner.seat.tier_label,
                                                date_label=date_label,
                                                format_label=fmt_label,
                                                confirmation_url=final_url,
                                            ),
                                        )
                                        logger.info("BOOKED! %s", hold_reason)
                                        return BookingLockResult(
                                            success=True,
                                            reason=f"Booking confirmed ({hold_reason})",
                                            movie=movie_name,
                                            theatre=cand.theatre_name,
                                            date_label=date_label,
                                            showtime=cand.time_text,
                                            format_label=fmt_label,
                                            seat_label=winner.seat.label,
                                            tier_label=winner.seat.tier_label,
                                            checkout_url=final_url,
                                            screenshot_path=booked_shot or shot,
                                            dry_run=False,
                                        )

                                    expired_shot = await _save_screenshot(page, cfg, "hold_expired")
                                    if cfg.polling.auto_rebook_on_expire and not once:
                                        logger.warning(
                                            "Hold expired or payment failed — cooling down before auto-rebook (%s)",
                                            hold_reason,
                                        )
                                        cooldown_s = compute_rebook_cooldown_seconds()
                                        await _dispatch_notifications(
                                            cfg,
                                            build_hold_expired_payload(
                                                cfg.notifications,
                                                movie=movie_name,
                                                theatre=cand.theatre_name,
                                                showtime=cand.time_text,
                                                seat_label=winner.seat.label,
                                                reason=hold_reason,
                                                auto_rebook=True,
                                                cooldown_seconds=cooldown_s,
                                                resume_url=movie_url,
                                            ),
                                        )
                                        logger.info("Auto-rebook cooldown: sleeping %.1fs before resuming watch loop...", cooldown_s)
                                        await asyncio.sleep(cooldown_s)
                                        if max_attempts is not None:
                                            attempt = 0
                                        continue

                                    logger.warning(
                                        "Hold expired or payment failed — stopped (auto_rebook_on_expire=%s): %s",
                                        cfg.polling.auto_rebook_on_expire,
                                        hold_reason,
                                    )
                                    return BookingLockResult(
                                        success=False,
                                        reason=f"Hold expired: {hold_reason}",
                                        movie=movie_name,
                                        theatre=cand.theatre_name,
                                        date_label=date_label,
                                        showtime=cand.time_text,
                                        format_label=fmt_label,
                                        seat_label=winner.seat.label,
                                        tier_label=winner.seat.tier_label,
                                        checkout_url=final_url,
                                        screenshot_path=expired_shot or shot,
                                        dry_run=False,
                                    )

                                note_lower = checkout_note.lower()
                                is_login_required = "otp login" in note_lower
                                is_seat_taken = "seat selection rejected" in note_lower
                                if is_seat_taken and not once and (max_attempts is None or attempt < max_attempts):
                                    consecutive_errors = 0
                                    last_poll_movie_non_match = False
                                    last_was_soft_refresh = False
                                    retry_sleep = compute_rebook_cooldown_seconds()
                                    logger.warning(
                                        "Seat unavailable/rejected at Proceed; retrying next cycle in %.1fs (%s)",
                                        retry_sleep,
                                        checkout_note,
                                    )
                                    await asyncio.sleep(retry_sleep)
                                    continue
                                if is_login_required:
                                    login_payload = build_status_payload(
                                        cfg.notifications,
                                        title=f"LOGIN REQUIRED ({cfg.mode.upper()})",
                                        message=f"{checkout_note}\nPage: {checkout_url}",
                                        priority="urgent",
                                        tags="warning,key,lock",
                                    )
                                    await _dispatch_notifications(cfg, login_payload)
                                elif not is_seat_taken:
                                    issue_payload = build_status_payload(
                                        cfg.notifications,
                                        title=f"Checkout Issue ({cfg.mode.upper()})",
                                        message=f"{checkout_note}\nPage: {checkout_url}",
                                        priority="high",
                                        tags="warning,ticket",
                                    )
                                    await _dispatch_notifications(cfg, issue_payload)
                                return BookingLockResult(
                                    success=False,
                                    reason=checkout_note,
                                    movie=h1_text or cfg.target.movie_names[0],
                                    theatre=cand.theatre_name,
                                    date_label=date_label,
                                    showtime=cand.time_text,
                                    format_label=cand.format_text or (cfg.target.format_strict or ""),
                                    seat_label=winner.seat.label,
                                    tier_label=winner.seat.tier_label,
                                    checkout_url=checkout_url,
                                    screenshot_path=shot,
                                    dry_run=False,
                                )
                        else:
                            logger.info(
                                "Date %r open, but no available %s show at matching target theatre(s) within window around %s.",
                                date_label,
                                cfg.target.format_strict or "ANY",
                                cfg.target.preferred_time,
                            )

                    consecutive_errors = 0
                    relaunch_failures = 0
                    consecutive_browser_crashes = 0
                    crash_alert_sent_in_episode = False
                    last_poll_movie_non_match = is_movie_detail_url(page.url or "")
                    last_was_soft_refresh = use_soft_refresh

                except (asyncio.CancelledError, KeyboardInterrupt):
                    raise
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc, RuntimeError) and "CAPTCHA / verification detected" in str(exc):
                        raise
                    if isinstance(exc, _SeatMayBeHeldCrashError):
                        await _dispatch_notifications(
                            cfg,
                            build_status_payload(
                                cfg.notifications,
                                title=f"URGENT: Seat may be held, check District now ({cfg.mode.upper()})",
                                message=f"Browser crashed after clicking Proceed; seat may be held, check District now!\nError: {exc}",
                                priority="urgent",
                                tags="rotating_light,warning,ticket",
                            ),
                        )
                        return BookingLockResult(
                            success=False,
                            reason=f"Seat may be held, check District now: {exc}",
                        )
                    if is_browser_closed_error(exc, page=page, context=context):
                        if seat_held:
                            await _dispatch_notifications(
                                cfg,
                                build_status_payload(
                                    cfg.notifications,
                                    title=f"URGENT: Browser crashed during seat hold ({cfg.mode.upper()})",
                                    message=f"Browser closed while a seat was being held. Check District immediately!\nError: {exc}",
                                    priority="urgent",
                                    tags="rotating_light,warning,ticket",
                                ),
                            )
                            return BookingLockResult(
                                success=False,
                                reason=f"Browser crashed while seat was held: {exc}",
                            )
                        consecutive_browser_crashes += 1
                        logger.warning(
                            "Browser closed unexpectedly (%d/%d): %s",
                            consecutive_browser_crashes,
                            MAX_BROWSER_RELAUNCH_ATTEMPTS,
                            exc,
                        )
                        if not crash_alert_sent_in_episode:
                            await _dispatch_notifications(
                                cfg,
                                build_status_payload(
                                    cfg.notifications,
                                    title=f"Browser crashed ({cfg.mode.upper()})",
                                    message=f"Browser/page closed unexpectedly; attempting relaunch.\nError: {exc}",
                                    priority="high",
                                    tags="warning,arrows_counterclockwise",
                                ),
                            )
                            crash_alert_sent_in_episode = True
                        if consecutive_browser_crashes >= MAX_BROWSER_RELAUNCH_ATTEMPTS:
                            logger.error(
                                "Browser crashed %d times in a row without a successful poll; exiting.",
                                consecutive_browser_crashes,
                            )
                            raise SystemExit(1)
                        relaunch_ok = False
                        while relaunch_failures < MAX_BROWSER_RELAUNCH_ATTEMPTS:
                            relaunch_failures += 1
                            backoff_s = compute_backoff_delay_seconds(2.0, relaunch_failures, cap_seconds=60.0)
                            logger.warning(
                                "Browser closed; relaunch attempt %d/%d in %.1fs...",
                                relaunch_failures,
                                MAX_BROWSER_RELAUNCH_ATTEMPTS,
                                backoff_s,
                            )
                            await asyncio.sleep(backoff_s)
                            try:
                                await context.close()
                            except Exception:
                                pass
                            try:
                                context = await _launch_firefox_context(p, cfg)
                                page = await _get_primary_page(context, cfg)
                                relaunch_ok = True
                                break
                            except Exception as relaunch_exc:  # noqa: BLE001
                                logger.error("Browser relaunch attempt %d failed: %s", relaunch_failures, relaunch_exc)
                        if not relaunch_ok:
                            raise SystemExit(1)
                        consecutive_errors = 0
                        last_poll_movie_non_match = False
                        last_was_soft_refresh = False
                        continue
                    consecutive_errors += 1
                    last_poll_movie_non_match = False
                    last_was_soft_refresh = False
                    logger.warning(
                        "Poll #%d transient error (consecutive=%d): %s",
                        attempt,
                        consecutive_errors,
                        exc,
                    )
                    if max_attempts is not None and attempt >= max_attempts:
                        return BookingLockResult(
                            success=False,
                            reason=f"Stopped after {attempt} polling attempt(s); last error: {exc}",
                        )
                    base_sleep_s = compute_triangular_jitter_seconds(
                        cfg.polling.min_interval_seconds,
                        cfg.polling.max_interval_seconds,
                        poll_count=attempt,
                    )
                    backoff_s = compute_backoff_delay_seconds(base_sleep_s, consecutive_errors)
                    logger.info(
                        "Exponential backoff sleeping %.2fs (1.5^%d, cap %.0fs) before retry...",
                        backoff_s,
                        consecutive_errors,
                        BACKOFF_MAX_SECONDS,
                    )
                    await asyncio.sleep(backoff_s)
                    continue

                if max_attempts is not None and attempt >= max_attempts:
                    return BookingLockResult(
                        success=False,
                        reason=f"Stopped after {attempt} polling attempt(s) without matching showtime.",
                    )

                sleep_s = compute_triangular_jitter_seconds(
                    cfg.polling.min_interval_seconds,
                    cfg.polling.max_interval_seconds,
                    poll_count=attempt,
                )
                logger.info(
                    "Sleeping %.2fs (triangular jitter %.1f-%.1fs) before next poll...",
                    sleep_s,
                    cfg.polling.min_interval_seconds,
                    cfg.polling.max_interval_seconds,
                )
                await asyncio.sleep(sleep_s)
        finally:
            await context.close()
            await close_shared_http_client()
