"""Usage accounting: the counters transaction the accounting queue applies, auxiliary usage, billing route and totals."""


from __future__ import annotations
import time
from typing import Any, Optional
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sessions import _insert_session_row, _is_explicit_branch_session, _own_profile_name, _session_lineage_root_to_tip


_TOKEN_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")


def _token_update_sql(delta: bool) -> str:
    """``UPDATE sessions`` for one usage report: *delta* adds to the stored counters (CLI
    per-call path), otherwise sets them (gateway cumulative path). Cost/route columns
    COALESCE-fill either way (statement text is pinned by the SQL trace harness)."""
    def add(col: str) -> str:  # "col + ?" / "COALESCE(col, 0) + ?" in delta mode, bare "?" otherwise
        return f"{col} + ?" if delta else "?"
    def add0(col: str) -> str:
        return f"COALESCE({col}, 0) + ?" if delta else "?"
    counters = "".join(f"                   {c} = {add(c)},\n" for c in _TOKEN_COUNTERS)
    estimated = "COALESCE(estimated_cost_usd, 0) + COALESCE(?, 0)" if delta else "COALESCE(?, 0)"
    return (
        "UPDATE sessions SET\n" + counters
        + f"""                   estimated_cost_usd = {estimated},
                   actual_cost_usd = CASE
                       WHEN ? IS NULL THEN actual_cost_usd
                       ELSE {add0("actual_cost_usd")}
                   END,
                   cost_status = COALESCE(?, cost_status),
                   cost_source = COALESCE(?, cost_source),
                   pricing_version = COALESCE(?, pricing_version),
                   billing_provider = COALESCE(billing_provider, ?),
                   billing_base_url = COALESCE(billing_base_url, ?),
                   billing_mode = COALESCE(billing_mode, ?),
                   model = COALESCE(model, ?),
                   api_call_count = {add0("api_call_count")}
                   WHERE id = ?"""
    )


_TOKEN_UPDATE_ABSOLUTE_SQL = _token_update_sql(delta=False)


_TOKEN_UPDATE_DELTA_SQL = _token_update_sql(delta=True)
# Rows a compaction or prune archived: the prompt-cache clock's durable context generation.
_ARCHIVED_ROWS_SQL = "SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 0 AND compacted = 1"


_MODEL_USAGE_UPSERT_SQL = """INSERT INTO session_model_usage (
                   session_id, model, billing_provider, billing_base_url, billing_mode,
                   task, api_call_count, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, reasoning_tokens,
                   estimated_cost_usd, actual_cost_usd, cost_status, cost_source,
                   first_seen, last_seen
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(session_id, model, billing_provider, billing_base_url, billing_mode, task)
               DO UPDATE SET
                   api_call_count = api_call_count + excluded.api_call_count,
                   input_tokens = input_tokens + excluded.input_tokens,
                   output_tokens = output_tokens + excluded.output_tokens,
                   cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens,
                   cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens,
                   reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens,
                   estimated_cost_usd = estimated_cost_usd + excluded.estimated_cost_usd,
                   actual_cost_usd = actual_cost_usd + excluded.actual_cost_usd,
                   cost_status = COALESCE(excluded.cost_status, cost_status),
                   cost_source = COALESCE(excluded.cost_source, cost_source),
                   last_seen = excluded.last_seen"""


_MODEL_USAGE_FIELDS = frozenset((
    "model", "billing_provider", "billing_base_url", "billing_mode", "input_tokens", "output_tokens",
    "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "estimated_cost_usd",
    "actual_cost_usd", "cost_status", "cost_source", "api_call_count"))


def update_session_billing_route(
    holder: StoreHolder, session_id: str, *, provider: str, base_url: str, billing_mode: Optional[str] = None,
) -> None:
    """Unconditionally set the billing route (``update_token_counts`` only COALESCE-fills
    NULLs) so the dashboard reflects the latest /model switch.

    Route writers never touch the stored prompt; ``_stored_prompt_matches_runtime`` decides staleness.

    See #48173, #48248.
    """
    # Barrier against queued token deltas — see update_session_model.
    holder.flush_token_counts()

    def _do(conn):
        conn.execute("""UPDATE sessions SET
                   billing_provider = ?,
                   billing_base_url = ?,
                   billing_mode = COALESCE(?, billing_mode)
                   WHERE id = ?""", (provider, base_url, billing_mode, session_id))
    holder._execute_write(_do)


def update_token_counts(
    holder: StoreHolder, session_id: str, input_tokens: int=0, output_tokens: int=0, model: str | None=None, cache_read_tokens: int=0,
    cache_write_tokens: int=0, reasoning_tokens: int=0, estimated_cost_usd: Optional[float]=None,
    actual_cost_usd: Optional[float]=None, cost_status: Optional[str]=None, cost_source: Optional[str]=None,
    pricing_version: Optional[str]=None, billing_provider: Optional[str]=None, billing_base_url: Optional[str]=None,
    billing_mode: Optional[str]=None, api_call_count: int=0, absolute: bool=False,
    source: Optional[str]=None, task: str = "", prompt_cache_clock: Optional[str]=None,
) -> None:
    """Update totals and route attribution, ensuring the legacy missing-row backfill.
    *absolute*=False increments (per-API-call deltas, CLI path); *absolute*=True sets directly
    (gateway path, where the cached agent holds cumulative totals). ``source`` is the session's
    real surface for the row-existence guard; callers that don't know it leave the placeholder.
    ``task`` names a per-turn route (``voice_chat``): its calls count in the session totals and
    land in ``session_model_usage`` under that task, but never become the session's recorded route.
    ``prompt_cache_clock`` (JSON of the latest prompt-cache event) replaces the stored one when given."""
    values = dict(locals())
    values.pop('holder')
    values.pop('session_id')
    values.pop('source')
    # Ensure the row exists: under concurrent load create_session() may have failed on
    # locking, and the UPDATE would silently affect 0 rows. When this guard is the first
    # writer it must carry the agent's real source: the turn lease treats an existing row as
    # proof the create already happened, so the creator never returns to repair an anonymous
    # ``unknown`` placeholder and the session stays a phantom for life (#111999).
    _insert_session_row(holder, session_id, source or "unknown", model=model)
    holder._execute_write(lambda conn: _update_token_counts_in_transaction(holder, conn, session_id, **values))


def _update_token_counts_in_transaction(
    holder: StoreHolder, conn, session_id: str, input_tokens: int=0, output_tokens: int=0, model: str | None=None, cache_read_tokens: int=0,
    cache_write_tokens: int=0, reasoning_tokens: int=0, estimated_cost_usd: Optional[float]=None,
    actual_cost_usd: Optional[float]=None, cost_status: Optional[str]=None, cost_source: Optional[str]=None,
    pricing_version: Optional[str]=None, billing_provider: Optional[str]=None, billing_base_url: Optional[str]=None,
    billing_mode: Optional[str]=None, api_call_count: int=0, absolute: bool=False, task: str="",
    prompt_cache_clock: Optional[str]=None,
) -> None:
    usage = {k: v for k, v in locals().items() if k in _MODEL_USAGE_FIELDS}
    sql = _TOKEN_UPDATE_ABSOLUTE_SQL if absolute else _TOKEN_UPDATE_DELTA_SQL
    has_usage = bool(input_tokens or output_tokens or cache_read_tokens or cache_write_tokens or reasoning_tokens
                     or api_call_count or estimated_cost_usd)
    has_accounted_usage = bool(has_usage or actual_cost_usd)
    params = (
        input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens,
        estimated_cost_usd, actual_cost_usd, actual_cost_usd, cost_status, cost_source, pricing_version,
        billing_provider if has_accounted_usage else None,
        billing_base_url if has_accounted_usage else None,
        billing_mode if has_accounted_usage else None, model if has_accounted_usage else None,
        api_call_count, session_id)
    # Per-model attribution: the sessions row keeps one (model, provider) pair, so a
    # mid-session /model switch would attribute every token to the initial model. Only
    # the incremental path records here — absolute cumulative updates cannot be split
    # back into routes; Insights reconciles the residual instead.
    # ``update_token_counts`` is the single chokepoint every per-API-call delta flows through (CLI,
    # gateway, cron, delegated runs — see conversation_loop / codex_runtime), and each call carries the
    # model/provider *active at the time of that call*. Recording the per-call delta into
    # session_model_usage keyed by the live model preserves an accurate per-model breakdown regardless
    # of how many times the user switches. See #51607.
    record_model_usage = (not absolute) and has_usage

    row = conn.execute(
        "SELECT model, billing_provider, api_call_count FROM sessions WHERE id = ?", (session_id,),
    ).fetchone()
    existing = dict(row) if row is not None else {}
    # create_session records the requested route before any API call. If that fails
    # and fallback succeeds, the first accounted usage is the authoritative route;
    # after that keep the row as is (one row cannot represent mixed usage).
    first_accounted_route = (
        not task and int(existing.get("api_call_count") or 0) == 0 and has_accounted_usage and bool(model)
        and bool(billing_provider)
        and (existing.get("model") != model or existing.get("billing_provider") != billing_provider)
    )
    if first_accounted_route:
        conn.execute("""UPDATE sessions
                   SET model = ?, billing_provider = ?,
                   billing_base_url = ?, billing_mode = ?
                   WHERE id = ?""", (model, billing_provider, billing_base_url, billing_mode, session_id))
    conn.execute(sql, params)
    if prompt_cache_clock is not None:
        conn.execute("UPDATE sessions SET prompt_cache_clock = ? WHERE id = ?", (prompt_cache_clock, session_id))
    if record_model_usage:
        _record_model_usage(holder, conn, session_id, task=task, **usage)


def get_prompt_cache_clock(holder: StoreHolder, session_id: str) -> dict[str, Any]:
    """``{"clock": <stored JSON or None>, "last_assistant_at": <newest assistant row time or None>,
    "generation": prompt_cache_generation}``. ``last_assistant_at`` is the resume fallback for
    sessions stored before the clock existed, and only for sessions whose counters show the cache
    was ever read or written."""
    holder.flush_for_read()
    row = holder._read_one(
        "SELECT s.prompt_cache_clock, CASE WHEN COALESCE(s.cache_read_tokens, 0) + COALESCE(s.cache_write_tokens, 0) > 0"
        " THEN (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id AND m.role = 'assistant'"
        f" AND m.active = 1) END, ({_ARCHIVED_ROWS_SQL}) FROM sessions s WHERE s.id = ?", (session_id, session_id))
    return {"clock": row[0], "last_assistant_at": row[1], "generation": int(row[2])} if row else {}


def prompt_cache_generation(holder: StoreHolder, session_id: str) -> int:
    """Durable context generation of *session_id* for the prompt-cache clock: how many rows a
    compaction, micro-compaction or tool-result prune archived (``active = 0, compacted = 1``).
    Every committed in-place rewrite of what the model sees archives at least one row and none
    is ever un-archived, so it only grows and survives restarts, unlike a compressor's
    in-process ``compression_count``. A rotating compaction moves to a new session id instead."""
    row = holder._read_one(_ARCHIVED_ROWS_SQL, (session_id,))
    return int(row[0]) if row else 0


def _record_model_usage(
    holder: StoreHolder, conn, session_id: str, *, model: Optional[str]=None, billing_provider: Optional[str]=None,
    billing_base_url: Optional[str]=None, billing_mode: Optional[str]=None, input_tokens: int=0,
    output_tokens: int=0, cache_read_tokens: int=0, cache_write_tokens: int=0, reasoning_tokens: int=0,
    estimated_cost_usd: Optional[float]=None, actual_cost_usd: Optional[float]=None,
    cost_status: Optional[str]=None, cost_source: Optional[str]=None, api_call_count: int=0, task: str="",
) -> None:
    """Accumulate a per-API-call usage delta into session_model_usage, inside the caller's
    write txn after the ``sessions`` UPDATE. A missing model/provider falls back to
    the session row — except for aux rows (``task`` set), which must NOT inherit the
    main-loop route (vision on gemini while the main loop runs anthropic): missing
    info stays 'unknown'/empty.

    ``task`` distinguishes what kind of work consumed the tokens: ``''`` (empty) is the main agent loop;
    auxiliary calls record their task name (``vision``, ``compression``, ``title_generation``, ...) via
    :meth:`record_auxiliary_usage` (issue #23270).
    """
    row = conn.execute(
        "SELECT model, billing_provider, billing_base_url, billing_mode FROM sessions WHERE id = ?", (session_id,),
    ).fetchone()
    sess = dict(row) if (row is not None and not task) else {}
    counts = [v or 0 for v in (input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens)]
    now = time.time()
    conn.execute(_MODEL_USAGE_UPSERT_SQL, (
        session_id, model or sess.get("model") or "unknown",
        billing_provider or sess.get("billing_provider") or "",
        billing_base_url or sess.get("billing_base_url") or "",
        billing_mode or sess.get("billing_mode") or "", task or "", api_call_count or 0, *counts,
        float(estimated_cost_usd or 0.0), float(actual_cost_usd or 0.0), cost_status, cost_source, now, now))


def record_auxiliary_usage(
    holder: StoreHolder, session_id: str, task: str, *, model: Optional[str]=None, billing_provider: Optional[str]=None,
    billing_base_url: Optional[str]=None, input_tokens: int=0, output_tokens: int=0, cache_read_tokens: int=0,
    cache_write_tokens: int=0, reasoning_tokens: int=0, estimated_cost_usd: Optional[float]=None,
    api_call_count: int=1,
) -> None:
    """Record an auxiliary LLM call's usage (vision, compression, title generation, ...)
    as a per-(model, provider, task) delta in ``session_model_usage`` WITHOUT touching
    the ``sessions`` summary row. ``api_call_count`` may aggregate N calls. Best-effort.

    That omission is deliberate and load-bearing: the ``sessions`` row keeps one
    (model, provider) pair, so folding an aux call on a different model into it would
    attribute that spend to the session's main model and destroy the per-model breakdown.
    The price is that a session's true total is the counters PLUS the aux rows, and every
    reader that reports a total must add them itself. The readers that do:
    ``oneshot.py`` (``total_including_auxiliary``), ``agent/insights.py`` (overview totals),
    ``web_server_profiles._merge_aux_into_by_model`` and
    ``web_routers/analytics._merge_aux_into_rows``. ``usage_totals`` did not, and the
    sidebar understated by the aux amount until it was fixed. A new total-reporting reader
    has to join ``session_model_usage`` on ``task != ''`` too, or it inherits that bug.

    Do NOT read cost off this table with the store's usual billed-over-estimate idiom.
    ``session_model_usage.actual_cost_usd`` is declared ``REAL NOT NULL DEFAULT 0`` while
    ``sessions.actual_cost_usd`` is nullable, so ``COALESCE(actual_cost_usd,
    estimated_cost_usd, 0)`` returns 0.0 on every ledger row and the estimate behind it is
    invisible: measured fleet-wide, 1,756 rows holding $110.29 of estimated spend all read
    $0.00. Use ``estimated_cost_usd`` directly (or sum the two columns separately, as
    ``call_usage_by_route`` does) until the column is made nullable by a migration.

    See #23270.
    Background-review forks record an aggregate of N fork API calls in one write with
    ``task='background_review'`` (issue #87250).
    """
    usage = {k: v for k, v in locals().items() if k in _MODEL_USAGE_FIELDS}
    if not session_id or not task:
        return
    usage["api_call_count"] = 1 if api_call_count is None else int(api_call_count)
    # FK to sessions.id. A missing row is inserted as the ``unknown`` placeholder, which
    # the creator upsert later replaces. An existing row keeps source and created_source,
    # including a NULL surface update_token_counts can still fill; the UPDATE below only
    # fills a NULL profile_name, without writing ``unknown`` anywhere.
    from persistence.sqlite.conversation._store.worker_lifecycle import insert_session_row_in_transaction

    def _write(conn):
        if conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is None:
            insert_session_row_in_transaction(holder, conn, session_id, "unknown")
        elif own_profile := _own_profile_name(holder):
            conn.execute(
                "UPDATE sessions SET profile_name=? WHERE id=? AND profile_name IS NULL",
                (own_profile, session_id))
        _record_model_usage(holder, conn, session_id, task=task, **usage)
    holder._execute_write(_write, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S)


def auxiliary_usage_by_task(holder: StoreHolder, session_id: str) -> dict[str, dict[str, float]]:
    """Per-task auxiliary usage (``task != ''``: vision, compression, title_generation, ...) summed
    over the session's compression lineage. Aux calls bill to the id the turn STARTED with while
    compression mints child ids mid-turn, so a single-id read misses rows (#112848)."""
    if not session_id:
        return {}
    chain = _session_lineage_root_to_tip(holder, session_id)
    # An explicit ``/branch`` copy owns its spend: cut the walk at the nearest branch node so a
    # resumed branch never absorbs aux rows billed to its source (hermes_state_messages does the same).
    for i in range(len(chain) - 1, -1, -1):
        if _is_explicit_branch_session(holder, chain[i]):
            chain = chain[i:]
            break
    rows = holder._read_all(
        f"""SELECT task,
                       COALESCE(SUM(api_call_count), 0) AS api_calls,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                       COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                       COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0) AS estimated_cost_usd
                  FROM session_model_usage
                 WHERE session_id IN ({','.join('?' * len(chain))}) AND task != ''
                 GROUP BY task""",
        chain,
    )
    return {row["task"]: {k: row[k] for k in row.keys() if k != "task"} for row in rows}


def usage_totals(holder: StoreHolder, *, min_message_count: int = 1, include_archived: bool = False) -> dict[str, float]:
    """Tokens and spend across the whole store (one scan), so the sidebar total does not
    shrink with paging. Spend prefers the billed figure over the estimate.

    The ``sessions`` counters hold the main loop's usage only, by design: ``record_auxiliary_usage``
    deliberately keeps aux calls out of them so a mid-session model switch keeps its per-model
    attribution. Every reader that reports a session's total therefore has to add the aux rows
    itself, and this one did not, so the sidebar understated any session that compressed, titled
    or reviewed anything. Measured on 20261205_224539_a62def: $7.7777 from the counters against
    $10.8727 summed from its own usage rows, the $3.0948 difference being exactly its compression
    ($3.0904), title ($0.0039) and vision ($0.0005) calls. ``oneshot.py`` names the same
    reconciliation ``total_including_auxiliary``.

    The two tables disagree about what ``actual_cost_usd`` means and this function reads both.
    ``sessions.actual_cost_usd`` is nullable, so a plain COALESCE says "the billed figure if we
    have one, otherwise the estimate". ``session_model_usage.actual_cost_usd`` is declared
    ``REAL NOT NULL DEFAULT 0``, so the identical COALESCE reads 0.0 for a row that never had a
    billed figure and hides the estimate behind it: fleet-wide, 1,756 rows holding $110.2892 of
    ``estimated_cost_usd`` summed to $0.00 that way. NULLIF puts the missing distinction back on
    the ledger side only. It is an interim reader-side repair and should go back to a plain
    COALESCE once the column is made nullable, because NULLIF cannot tell a row with no billed
    figure from a genuinely free call that really did cost $0.00; the two coincide today only
    because the free leg's estimate is also zero. Plan:
    ``~/.hermes/patches/0006-nullable-actual-cost.MIGRATION-PLAN.md``.
    """
    def _where(alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        clauses = [f"{prefix}parent_session_id IS NULL", f"{prefix}message_count >= ?"]
        if not include_archived:
            clauses.append(f"COALESCE({prefix}archived, 0) = 0")
        return " AND ".join(clauses)

    session_cost = "COALESCE(actual_cost_usd, estimated_cost_usd, 0)"
    ledger_cost = "COALESCE(NULLIF(u.actual_cost_usd, 0), u.estimated_cost_usd, 0)"
    params: list[Any] = [min_message_count]
    row = holder._read_one(f"""
            SELECT COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0),
                   COALESCE(SUM({session_cost}), 0)
              FROM sessions
             WHERE {_where()}
            """, params)
    aux = holder._read_one(f"""
            SELECT COALESCE(SUM(COALESCE(u.input_tokens, 0) + COALESCE(u.output_tokens, 0)), 0),
                   COALESCE(SUM({ledger_cost}), 0)
              FROM session_model_usage u
              JOIN sessions s ON s.id = u.session_id
             WHERE u.task != '' AND {_where('s')}
            """, params)
    if row is None:
        return {"tokens": 0, "cost_usd": 0.0}
    aux_tokens, aux_cost = (aux or (0, 0.0))[0], (aux or (0, 0.0))[1]
    return {
        "tokens": int((row[0] or 0) + (aux_tokens or 0)),
        "cost_usd": float((row[1] or 0.0) + (aux_cost or 0.0)),
    }
