"""
S3 data loading for the Nous Ergon public site.

The public subset of the console's reader: the paper-portfolio artifacts
(eod_pnl / trades_full / intraday), the research artifacts the per-ticker
views read, and the promotion-decision artifacts behind the Promotion
Record page (alpha-engine-config-I10218). Credentials come from the EC2 IAM
role (no explicit creds needed).
"""

import io
import logging
import os
import re
from typing import TYPE_CHECKING

import boto3
import pandas as pd
import streamlit as st
import yaml
from loaders.cache import cached

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from botocore.client import (  # pyright: ignore[reportMissingTypeStubs]
        BaseClient as S3Client,
    )

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml"
)

_config_cache: dict | None = None


def load_config() -> dict:
    """Load the live app's ``config.yaml`` once per process.

    ``encoding="utf-8"`` is EXPLICIT, not decoration. ``open()`` without it
    decodes with the process's locale encoding, which under the live
    service's environment is ASCII — and this module is not the only thing
    that reads a file from this checkout. ``live/loaders/cache.py``
    (the very next import below) loads the console's ``loaders/cache.py``
    BY FILE PATH, and that file's docstring contains non-ASCII characters.
    When the service's encoding is not UTF-8, the failure surfaces as a
    UnicodeDecodeError during module import rather than as bad data, so the
    error is reported per-module rather than traced back to the locale.
    Pinning the encoding here makes the read independent of who started the
    process. (Same class of fix as alpha-engine-config-I7434's
    producer-side repairs: the condition is the cause, not the symptom.)
    """
    global _config_cache
    if _config_cache is None:
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            _config_cache = yaml.safe_load(f)
    return _config_cache


def _ttl(key: str) -> int:
    return load_config()["cache_ttl"].get(key, 900)


def _trades_bucket() -> str:
    return load_config()["s3"]["trades_bucket"]


# ---------------------------------------------------------------------------
# S3 helpers
# ---------------------------------------------------------------------------


def get_s3_client() -> "S3Client":
    # On Streamlit Cloud, credentials come from st.secrets["aws"]
    # On EC2, boto3 uses the IAM role automatically
    try:
        aws_secrets = st.secrets["aws"]
        return boto3.client(
            "s3",
            aws_access_key_id=aws_secrets["AWS_ACCESS_KEY_ID"],
            aws_secret_access_key=aws_secrets["AWS_SECRET_ACCESS_KEY"],
            region_name=aws_secrets.get("AWS_DEFAULT_REGION", "us-east-1"),
        )
    except (KeyError, FileNotFoundError):
        return boto3.client("s3")


@cached(ttl_key="trades")
def download_s3_csv(bucket: str, key: str) -> pd.DataFrame | None:
    try:
        client = get_s3_client()
        response = client.get_object(Bucket=bucket, Key=key)
        raw = response["Body"].read()
    except Exception as e:
        logger.error("Failed to download CSV %s/%s: %s", bucket, key, e)
        return None
    try:
        return pd.read_csv(io.BytesIO(raw))
    except Exception as e:
        logger.warning("CSV parse failed for %s/%s: %s", bucket, key, e)
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _research_bucket() -> str:
    return load_config()["s3"]["research_bucket"]


@cached(ttl_key="research")
def download_s3_json(bucket: str, key: str) -> dict | None:
    """Download and parse a JSON file from S3. Returns None on failure."""
    import json
    try:
        client = get_s3_client()
        response = client.get_object(Bucket=bucket, Key=key)
        return json.loads(response["Body"].read())
    except Exception as e:
        code = getattr(getattr(e, "response", {}), "get", lambda *a: {})("Error", {}).get("Code", "")
        if code != "NoSuchKey":
            logger.error("Failed to download JSON %s/%s: %s", bucket, key, e)
        return None


def load_eod_pnl() -> pd.DataFrame | None:
    """Load eod_pnl.csv from the executor bucket."""
    cfg = load_config()
    key = cfg["paths"]["eod_pnl"]
    return download_s3_csv(_trades_bucket(), key)


def load_trades_full() -> pd.DataFrame | None:
    """Load trades_full.csv from the executor bucket."""
    cfg = load_config()
    key = cfg["paths"]["trades_full"]
    return download_s3_csv(_trades_bucket(), key)


# ---------------------------------------------------------------------------
# Intraday live artifacts (daemon-published, refreshed each poll tick)
# ---------------------------------------------------------------------------
#
# These power the live intraday header on the Live Portfolio page. A short
# 60s TTL is hardcoded (NOT config-driven): the daemon poll interval is 60s,
# so a fresher cache buys nothing and the host config.yaml doesn't carry an
# `intraday` cache_ttl key. The daemon writes these to its signals_bucket,
# which is the research bucket.

_INTRADAY_TTL = 60


@cached(ttl=_INTRADAY_TTL)
def _download_s3_json_live(bucket: str, key: str) -> dict | None:
    """Short-TTL JSON download for intraday artifacts. Returns None on failure.

    Separate from ``download_s3_json`` (which carries the 1h research TTL) so
    the live header reflects the daemon's per-tick writes, not hour-stale data.
    A missing object (daemon down / pre-open) is an expected state, not an
    error — logged at WARNING only for non-NoSuchKey failures.
    """
    import json
    try:
        client = get_s3_client()
        response = client.get_object(Bucket=bucket, Key=key)
        return json.loads(response["Body"].read())
    except Exception as e:
        code = getattr(getattr(e, "response", {}), "get", lambda *a: {})("Error", {}).get("Code", "")
        if code != "NoSuchKey":
            logger.warning("Failed to download live JSON %s/%s: %s", bucket, key, e)
        return None


def load_intraday_nav() -> dict | None:
    """Load intraday/nav.json — the daemon's live NAV snapshot.

    Returns the raw payload (net_liquidation, total_cash,
    gross_position_value, unrealized_pnl, spy_last, ib_connected, timestamp)
    or None when absent (daemon not running — i.e. outside market hours).
    """
    return _download_s3_json_live(_research_bucket(), "intraday/nav.json")


def load_intraday_working_orders() -> dict | None:
    """Load trades/open_orders/latest.json — the daemon's working-order snapshot.

    Returns the raw payload or None when absent. Powers the live activity
    panel (orders the daemon currently has working at IB).
    """
    return _download_s3_json_live(_research_bucket(), "trades/open_orders/latest.json")


def load_intraday_nav_series(trading_day: str) -> dict | None:
    """Load intraday/nav_series/{trading_day}.json — the daemon's per-day
    series of (NAV, SPY) points.

    Returns the raw payload ({trading_day, updated_at, points: [{t, nav,
    spy}, ...]}) or None when absent. Powers the intraday portfolio-vs-SPY
    curve. ``trading_day`` is the ET date string (YYYY-MM-DD).
    """
    if not trading_day:
        return None
    return _download_s3_json_live(
        _research_bucket(), f"intraday/nav_series/{trading_day}.json"
    )


@cached(ttl=86400)
def load_company_names() -> dict[str, str]:
    """Return ``{TICKER: company_name}`` from SEC ``company_tickers.json``.

    Same institutional source the research RAG pipeline uses
    (`alpha-engine-research` ``run_news_pipeline._load_ticker_name_map``).
    Names are near-static so a 24h TTL is plenty. `requests` is always
    present (streamlit depends on it).

    Fail-soft: any fetch error returns ``{}`` and the caller renders the
    bare ticker — the failure is WARN-logged, never a silent swallow that
    masquerades as "no names exist" (feedback_no_silent_fails: the recording
    surface for this best-effort display lookup is the WARN log).
    """
    import requests

    try:
        resp = requests.get(
            "https://www.sec.gov/files/company_tickers.json",
            headers={"User-Agent": "AlphaEngine dashboard@nousergon.ai"},
            timeout=10,
        )
        resp.raise_for_status()
    except Exception as e:  # best-effort display label — WARN + fall back to ticker
        logger.warning("load_company_names: SEC company_tickers fetch failed: %s", e)
        return {}

    out: dict[str, str] = {}
    try:
        for entry in resp.json().values():
            ticker = (entry.get("ticker") or "").upper()
            name = entry.get("title") or ""
            if ticker and name:
                out[ticker] = name
    except (ValueError, AttributeError) as e:
        logger.warning("load_company_names: malformed SEC payload: %s", e)
        return {}
    return out


@cached(ttl=900)
def load_live_day_return(ticker: str) -> float | None:
    """Today's % change (in percent points) for ``ticker`` from a 15-min
    delayed yfinance quote: ``(last_price / previous_close - 1) * 100``.

    The live site is otherwise EOD-sourced (`positions_snapshot`), whose
    `daily_return_pct` lags a full session until tonight's reconcile runs —
    so the per-ticker modal's "Day return" showed the LAST CLOSED session's
    return, not today's. This gives the modal today's number (yfinance's own
    `previous_close` is the prior-session close, so no snapshot-date
    reconciliation is needed). 15-min TTL matches the delayed feed.

    Fail-soft: missing yfinance, a bad symbol, or any missing field returns
    None and the caller falls back to the snapshot's stored
    `daily_return_pct` (feedback_no_silent_fails — the recording surface for
    this best-effort display lookup is the WARN log)."""
    if not ticker or ticker == "CASH":
        return None
    try:
        import yfinance as yf

        fi = yf.Ticker(ticker).fast_info
        last = getattr(fi, "last_price", None)
        prev = getattr(fi, "previous_close", None)
        if last and prev and prev > 0:
            return (last / prev - 1) * 100
        logger.warning("load_live_day_return(%s): missing last/prev (last=%s prev=%s)", ticker, last, prev)
    except Exception as e:  # best-effort live overlay — WARN + fall back to EOD snapshot
        logger.warning("load_live_day_return(%s) failed: %s", ticker, e)
    return None


# `load_population_json` (`population/latest.json`) deleted here —
# alpha-engine-config-I7177. That artifact has had no producer since
# 2026-07-10 (config-I2515 removed the writing graph from the weekly SF) and
# this loader had ZERO callers in this repo at deletion time. The live
# successor is `universe_membership/latest.json`, whose `cuts` block carries
# the named predictor cut (config-I4818).


@cached(ttl_key="research")
def load_latest_signals() -> dict | None:
    """Return the newest `signals/{date}/signals.json` from the research bucket.

    Scans the `signals/` prefix for date directories, finds the most recent
    one with a `signals.json` blob, and returns the parsed dict. Returns
    None if nothing is found.
    """
    import json
    import re

    client = get_s3_client()
    bucket = _research_bucket()
    date_re = re.compile(r"^signals/(\d{4}-\d{2}-\d{2})/")

    date_keys: set[str] = set()
    continuation: str | None = None
    try:
        while True:
            kwargs = {"Bucket": bucket, "Prefix": "signals/", "Delimiter": "/"}
            if continuation:
                kwargs["ContinuationToken"] = continuation
            resp = client.list_objects_v2(**kwargs)
            for cp in resp.get("CommonPrefixes", []) or []:
                m = date_re.match(cp["Prefix"])
                if m:
                    date_keys.add(m.group(1))
            if not resp.get("IsTruncated"):
                break
            continuation = resp.get("NextContinuationToken")
    except Exception as e:
        logger.warning("list signals/ failed: %s", e)
        return None

    for d in sorted(date_keys, reverse=True):
        key = f"signals/{d}/signals.json"
        try:
            body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
            return json.loads(body)
        except Exception as e:
            code = getattr(getattr(e, "response", {}), "get", lambda *a: {})("Error", {}).get("Code", "")
            if code == "NoSuchKey":
                continue
            logger.warning("load %s failed: %s", key, e)
            continue
    return None


@cached(ttl_key="research")
def load_thesis_summaries(n_recent: int = 5) -> dict[str, str]:
    """Return {ticker: thesis_summary} aggregated across recent signals.json.

    Walks the last `n_recent` `signals/{date}/signals.json` files in reverse
    date order, taking the first non-empty `thesis_summary` per ticker. The
    walkback handles HOLD positions that weren't re-analyzed in the most
    recent cycle — their thesis still lives in an earlier signals.json.
    Empty dict if no signals.json is available.
    """
    import json
    import re

    client = get_s3_client()
    bucket = _research_bucket()
    date_re = re.compile(r"^signals/(\d{4}-\d{2}-\d{2})/")

    date_keys: set[str] = set()
    continuation: str | None = None
    try:
        while True:
            kwargs = {"Bucket": bucket, "Prefix": "signals/", "Delimiter": "/"}
            if continuation:
                kwargs["ContinuationToken"] = continuation
            resp = client.list_objects_v2(**kwargs)
            for cp in resp.get("CommonPrefixes", []) or []:
                m = date_re.match(cp["Prefix"])
                if m:
                    date_keys.add(m.group(1))
            if not resp.get("IsTruncated"):
                break
            continuation = resp.get("NextContinuationToken")
    except Exception as e:
        logger.warning("list signals/ failed: %s", e)
        return {}

    out: dict[str, str] = {}
    for d in sorted(date_keys, reverse=True)[:n_recent]:
        key = f"signals/{d}/signals.json"
        try:
            body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
            data = json.loads(body)
        except Exception as e:
            logger.warning("load %s failed: %s", key, e)
            continue
        universe = data.get("universe") or []
        for entry in universe:
            if not isinstance(entry, dict):
                continue
            ticker = entry.get("ticker")
            summary = entry.get("thesis_summary")
            if ticker and summary and ticker not in out:
                out[ticker] = summary
    return out


@cached(ttl_key="trades")
def load_predictions_json() -> dict | None:
    """Load predictor/predictions/latest.json. Returns dict keyed by ticker."""
    import json
    try:
        client = get_s3_client()
        response = client.get_object(Bucket=_research_bucket(), Key="predictor/predictions/latest.json")
        data = json.loads(response["Body"].read())
        pred_list = data.get("predictions", [])
        return {p["ticker"]: p for p in pred_list if "ticker" in p}
    except Exception:
        return None


@cached(ttl_key="trades")
def load_order_book_summary(date_str: str) -> dict | None:
    """Load order_book_summary.json for a given date."""
    return download_s3_json(_research_bucket(), f"order_books/{date_str}/summary.json")


@cached(ttl_key="research")
def load_universe_archive(ticker: str) -> dict | None:
    """Latest persisted rolling thesis for a ticker.

    Reads ``archive/universe/{TICKER}/thesis.json`` (the rolling per-ticker
    thesis the research arc overwrites each cycle — richer than the
    ``thesis_summary`` snippet on signals.json). Returns the parsed dict, or
    None if the ticker has no persisted archive yet (graceful per
    feedback_no_silent_fails — the modal renders a "no archive yet" fallback
    rather than an empty panel). TTL-cached (research TTL ~1 hr) — the
    archive/universe/ prefix is one of the larger per-ticker stores.

    NOTE: the payload's own ``date`` / ``last_material_change_date`` fields
    are producer-asserted, not measured — a producer that stopped running
    (as the multi-agent research graph did on 2026-07-10, config-I2638)
    leaves that field frozen at its last write and says nothing about how
    old the artifact actually is. Callers that need to know whether this
    thesis is still current MUST pair this with
    ``load_universe_archive_last_modified(ticker)`` below, which reads the
    S3 object's actual ``LastModified`` — the measured recency this class of
    defect requires (config-I2638: rendering a payload without its recency
    reads a five-month-stale thesis as a current one).
    """
    if not ticker:
        return None
    return download_s3_json(
        _research_bucket(), f"archive/universe/{ticker}/thesis.json"
    )


@cached(ttl_key="research")
def get_s3_object_last_modified(bucket: str, key: str) -> str | None:
    """Return an S3 object's ``LastModified`` date (``YYYY-MM-DD``, UTC), or
    None if the object doesn't exist or the request fails.

    The staleness chokepoint for this loader (config-I2638): any artifact
    whose payload may outlive its producer should be paired with this call
    rather than trusting a self-reported date field inside the JSON, which
    freezes silently when the writer stops. Uses ``head_object`` — a
    metadata-only call, no body transfer, safe to call alongside the full
    GET the caller already issues for the payload itself.
    """
    try:
        client = get_s3_client()
        resp = client.head_object(Bucket=bucket, Key=key)
        lm = resp.get("LastModified")
        return lm.date().isoformat() if lm else None
    except Exception as e:
        code = getattr(getattr(e, "response", {}), "get", lambda *a: {})("Error", {}).get("Code", "")
        if code not in ("404", "NoSuchKey"):
            logger.warning("head_object failed for %s/%s: %s", bucket, key, e)
        return None


def load_universe_archive_last_modified(ticker: str) -> str | None:
    """S3 ``LastModified`` date of ``archive/universe/{TICKER}/thesis.json`` —
    the measured write date of the artifact, independent of whatever the
    payload's own ``date`` field claims. Pairs with ``load_universe_archive``;
    None if the ticker has no persisted archive or ``ticker`` is empty."""
    if not ticker:
        return None
    return get_s3_object_last_modified(
        _research_bucket(), f"archive/universe/{ticker}/thesis.json"
    )


@cached(ttl_key="trades")
def load_order_book_rationale() -> dict | None:
    """Load the latest Order-Book Rationale (OBR) decision-chain artifact.

    ``trades/order_book_rationale/latest.json``. The per-ticker decision
    blocks live under ``considered`` (a list of records keyed by ``ticker``).
    Returns the full dict; the modal indexes ``considered`` for the ticker
    and renders the block only if present (OBR is an optional tie-in — the
    list is empty on days with no order-book activity)."""
    return download_s3_json(
        _research_bucket(), "trades/order_book_rationale/latest.json"
    )


@cached(ttl_key="trades")
def load_predictor_metrics() -> dict | None:
    """Load predictor/metrics/latest.json."""
    return download_s3_json(_research_bucket(), "predictor/metrics/latest.json")


# load_latest_grading / load_grade_history deleted RC v3 T1
# (config-I7474, 2026-08-16): both were dead code (no caller anywhere in
# this repo — pages/evaluation.py, the only consumer, was itself deleted
# in the same PR). The v1 letter-grade `grading.json` / `grade_history.json`
# artifacts they read are retired as a rendered surface; v2's
# evaluator/{date}/report_card.json is the one card.


@cached(ttl_key="trades")
def load_uptime_history(max_sessions: int = 20) -> list[dict]:
    """List recent uptime/*.json files and load the most recent `max_sessions`.

    Returns list sorted oldest → newest. Each dict matches the schema written
    by alpha-engine/executor/uptime_tracker.py.

    Bucket fix (L4570e, 2026-06-09): the tracker writes to the RESEARCH
    bucket (s3://alpha-engine-research/uptime/ — current through today);
    this loader read the executor bucket, whose uptime/ prefix is empty,
    so the public Uptime page rendered its empty state in production.
    """
    import json

    client = get_s3_client()
    bucket = _research_bucket()
    try:
        resp = client.list_objects_v2(Bucket=bucket, Prefix="uptime/")
    except Exception as e:
        logger.warning("list uptime/ failed: %s", e)
        return []

    keys = sorted(
        (obj["Key"] for obj in resp.get("Contents", []) if obj["Key"].endswith(".json")),
        reverse=True,
    )[:max_sessions]

    records: list[dict] = []
    for key in keys:
        try:
            body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
            records.append(json.loads(body))
        except Exception as e:
            logger.warning("load %s failed: %s", key, e)
    # Non-trading-day sentinel records have only {"date","skipped"} — drop them.
    records = [r for r in records if "connected_minutes" in r]
    records.sort(key=lambda r: r.get("date", ""))
    return records


# ---------------------------------------------------------------------------
# Promotion-decision artifacts (alpha-engine-config-I10218)
# ---------------------------------------------------------------------------
#
# Ported from the console's top-level ``loaders/s3_loader.py`` rather than
# imported from it: ``live/`` shadows the name ``loaders`` at runtime
# (nous-ergon-live.service roots at ``live/`` — see live/loaders/cache.py),
# so the console module is simply not reachable from this app. The ported
# subset is the read side only, with the console's error-telemetry sink
# (``_record_s3_error``) dropped — that sink feeds an OPS surface, which
# architecture.d/069 point 4 keeps structurally unreachable from the public
# app. Failures here are WARN-logged and surface as an honest absence.

_ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_CHAMPION_POINTER_KEY = "config/producer_champion.json"
_CHAMPION_AUDIT_PREFIX = "config/apply_audit/producer_champion/"
_MODEL_ZOO_LEADERBOARD_PREFIX = "predictor/model_zoo/leaderboard/"


def _list_dated_json_keys(prefix: str) -> list[str]:
    """Sorted ``YYYY-MM-DD`` dates for flat ``{prefix}{date}.json`` keys.

    Returns [] on any listing failure — WARN-logged, never swallowed
    silently. An empty list is rendered by the caller as an explicit
    awaiting-data state naming the missing artifact, never as success.
    """
    bucket = _research_bucket()
    try:
        client = get_s3_client()
        paginator = client.get_paginator("list_objects_v2")
        dates: set[str] = set()
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                stem = obj.get("Key", "")[len(prefix):]
                if stem.endswith(".json") and _ISO_DATE_PATTERN.match(stem[:-5]):
                    dates.add(stem[:-5])
        return sorted(dates)
    except Exception as e:
        logger.warning("Failed to list dated JSON keys under %s: %s", prefix, e)
        return []


@cached(ttl_key="research")
def load_champion_pointer() -> dict | None:
    """The live selection-producer champion pointer.

    ``config/producer_champion.json`` — schema v1 ``{schema_version,
    champion, promoted_at, promotion_source}``. None until the first
    promotion or operator bootstrap write: an honest absence, never guessed
    at here (the executor's own pre-bootstrap default is not restated on a
    public surface as though it were a recorded decision).
    """
    return download_s3_json(_research_bucket(), _CHAMPION_POINTER_KEY)


@cached(ttl_key="research")
def list_champion_audit_dates() -> list[str]:
    """Dates with a weekly champion-promotion audit record.

    Written UNCONDITIONALLY by every Saturday evaluator run regardless of
    outcome, so this listing IS the promotion loop's own freshness signal —
    a correctly-held no-contest week never touches the pointer, so pointer
    mtime alone cannot prove the engine is alive.
    """
    return _list_dated_json_keys(_CHAMPION_AUDIT_PREFIX)


@cached(ttl_key="research")
def load_champion_audit(date: str) -> dict | None:
    """One weekly champion-promotion audit record
    (``producer_champion_audit.schema.json``, currently v2)."""
    if not date:
        return None
    return download_s3_json(_research_bucket(), f"{_CHAMPION_AUDIT_PREFIX}{date}.json")


@cached(ttl_key="research")
def load_champion_audit_latest() -> dict | None:
    """Latest weekly champion-promotion audit record, read at the
    ``latest.json`` mirror key."""
    return download_s3_json(_research_bucket(), f"{_CHAMPION_AUDIT_PREFIX}latest.json")


def champion_audit_last_modified(date: str | None = None) -> str | None:
    """S3 ``LastModified`` date of a champion audit record — the MEASURED
    write date, independent of the payload's self-reported ``date`` field.

    Paired with the loaders above for the same reason
    ``load_universe_archive_last_modified`` exists: a producer that stops
    running leaves its payload's own date frozen, and a frozen date rendered
    without its measured recency reads as current.
    """
    stem = date or "latest"
    return get_s3_object_last_modified(
        _research_bucket(), f"{_CHAMPION_AUDIT_PREFIX}{stem}.json"
    )


@cached(ttl_key="research")
def load_model_zoo_leaderboard(date_str: str | None = None) -> dict:
    """The weekly model-zoo (M-slot) selection leaderboard.

    ``predictor/model_zoo/leaderboard/{date|latest}.json``. Schema:
    ``{date, mode, champion_arch, serving_champion, promotion_baseline_ic,
    margin, candidates: [{spec_id, version_id, cpcv_mean_ic, passes_gate,
    eligible, reason}], winner_version_id, promoted}``. Returns {} on any
    failure — no leaderboard exists until the first Saturday rotation.
    """
    key = f"{_MODEL_ZOO_LEADERBOARD_PREFIX}{date_str or 'latest'}.json"
    data = download_s3_json(_research_bucket(), key)
    return data if isinstance(data, dict) else {}


@cached(ttl_key="research")
def list_model_zoo_leaderboard_dates() -> list[str]:
    """Sorted ISO dates that have a model-zoo leaderboard."""
    return _list_dated_json_keys(_MODEL_ZOO_LEADERBOARD_PREFIX)


def model_zoo_leaderboard_last_modified(date_str: str | None = None) -> str | None:
    """Measured S3 ``LastModified`` date of a model-zoo leaderboard."""
    stem = date_str or "latest"
    return get_s3_object_last_modified(
        _research_bucket(), f"{_MODEL_ZOO_LEADERBOARD_PREFIX}{stem}.json"
    )


@cached(ttl_key="research")
def load_model_zoo_history(limit: int = 12) -> list[dict]:
    """Compact per-cycle promotion summary across the leaderboard archive,
    newest first — the multi-week promotion trajectory.

    Deliberately a SUBSET of the console's same-named loader: the ops-facing
    guardrail telemetry it also extracts (selection PBO, the chasing-noise
    monitor) is omitted here rather than rendered and hidden, so no ops field
    reaches this surface at all (architecture.d/069 point 4). [] when no
    rotation has run yet.
    """
    dates = list_model_zoo_leaderboard_dates()
    if not dates:
        return []
    rows: list[dict] = []
    for d in sorted(dates, reverse=True)[:limit]:
        lb = load_model_zoo_leaderboard(d)
        if not isinstance(lb, dict) or not lb:
            continue
        cands = [c for c in (lb.get("candidates") or []) if isinstance(c, dict)]
        winner_id = lb.get("winner_version_id")
        winner_ic = next(
            (c.get("cpcv_mean_ic") for c in cands if c.get("version_id") == winner_id),
            None,
        )
        rows.append({
            "date": lb.get("date", d),
            "mode": lb.get("mode"),
            "baseline_ic": lb.get("promotion_baseline_ic"),
            "baseline_source": lb.get("promotion_baseline_source"),
            "winner_ic": winner_ic,
            "margin": lb.get("margin"),
            "promoted": lb.get("promoted"),
            "promoted_kind": lb.get("promoted_kind"),
            "reverted_from": lb.get("reverted_from"),
            "n_candidates": len(cands),
            "n_eligible": sum(1 for c in cands if c.get("eligible")),
        })
    return rows
