-- Bounded FIFO `(source, conn_id)` correlator for U17 structured text-open
-- (`obs_structured_text_opens_total`), native-open
-- (`obs_structured_native_opens_total`), and failed-dial
-- (`obs_structured_text_dial_errors_total`) accounting.
--
-- Receives a single strictly-ordered FIFO stream containing `text_open`,
-- `structured_conn`, and `text_dial_error` events from `parse_proxy_structured.vrl`:
--   1. `text_open`:
--      - If `conn_id` is absent/empty: pass through with `_corr_emit = "text_open"`
--        (fail-open, symmetric with unkeyed `structured_conn`).
--      - If source bucket overflows `MAX_SOURCES`: record bounded overflow credit
--        and pass through with `_corr_emit = "text_open"` so real shortfall on
--        overflow sources stays visible.
--      - If `(source, conn_id)` is present in the per-source short-TTL `settled`
--        cache (within `SETTLED_TTL_S`): drop (suppresses late duplicate
--        `text_open` lines such as `outbound/vless` double-logging arriving after
--        `structured_conn` or `text_dial_error` already closed that `conn_id`).
--      - If `(source, conn_id)` is present in the per-source short-TTL reverse-order
--        cache `early_conns` (within `EARLY_CONN_TTL_S`): remove it from
--        `early_conns`, record `(source, conn_id)` in `settled`, do NOT insert it
--        into `entries` (preventing any later `text_dial_error` claim), and emit
--        BOTH `_corr_emit = "text_open"` and `_corr_emit = "native_open"`.
--      - Otherwise deduplicate against active `entries` (within `TTL_S`): refresh
--        `(source, conn_id) -> ts_s` in the per-source bounded TTL/LRU map
--        (`entries`, max 16384 entries/source, 15m TTL), and emit
--        `_corr_emit = "text_open"` ONLY when not already active within `TTL_S`.
--   2. `structured_conn`:
--      - If `(source, conn_id)` is present in the active `text_open` table:
--        delete it (preventing any subsequent `text_dial_error` claim), record it
--        in `settled`, and emit with `_corr_emit = "native_open"` regardless of
--        sniffed `dst_name` (handles raw-IP dials whose sniffed TLS SNI / HTTP
--        Host is single-label or `invalid.invalid`).
--      - Otherwise, if `_native_open_countable ~= false`: emit with
--        `_corr_emit = "native_open"` ONLY if `conn_id` is absent/empty, OR the
--        shipper is within startup grace (`<= TTL_S`), OR this source (or
--        source-bucket overflow) has remaining bounded capacity-eviction credits
--        within `[-5, TTL_S]` of `last_evict_ts` (TTL expiry never grants credits).
--      - Otherwise, if `conn_id` is present: insert `(source, conn_id) -> ts_s`
--        into the bounded per-source `early_conns` cache (15s TTL, max 4096) so
--        cross-transport reordering (`_TRANSPORT=journal` arriving before
--        `_TRANSPORT=stdout`) still credits both `text_open` and `native_open`
--        when `text_open` arrives, while unbacked single-label + FQDN-SNI dials
--        expire harmlessly with 0 credits.
--   3. `text_dial_error`: emit with `_corr_emit = "text_dial_error"` ONLY when
--      `(source, conn_id)` is present and within TTL, deleting it at once and
--      recording it in `settled` so each `conn_id` claims at most 1 dial error,
--      late duplicate `text_open` lines stay suppressed, and unbacked failures
--      are dropped.

local MAX_ENTRIES_PER_SOURCE = 16384
local MAX_EARLY_CONNS_PER_SOURCE = 4096
local MAX_SETTLED_PER_SOURCE = 4096
local MAX_SOURCES = 64
local TTL_S = 900
local EARLY_CONN_TTL_S = 15
local SETTLED_TTL_S = 15

local MIN_VALID_TS_S = 1
local MAX_VALID_TS_S = 4102444800

local buckets = {}
local bucket_count = 0
local overflow_last_evict_ts = nil
local overflow_evict_credits = 0
local wall_started_at = os.time()
local first_ts_s = nil
local startup_grace_done = false

local function lru_new()
  return { map = {}, head = nil, tail = nil, size = 0 }
end

local function lru_remove(lru, node)
  if node.prev then
    node.prev.next = node.next
  else
    lru.head = node.next
  end
  if node.next then
    node.next.prev = node.prev
  else
    lru.tail = node.prev
  end
  node.prev = nil
  node.next = nil
  lru.map[node.cid] = nil
  lru.size = lru.size - 1
end

local function lru_push_front(lru, node)
  node.prev = nil
  node.next = lru.head
  if lru.head then
    lru.head.prev = node
  else
    lru.tail = node
  end
  lru.head = node
  lru.map[node.cid] = node
  lru.size = lru.size + 1
end

local function lru_upsert(lru, cid, ts_s)
  local existing = lru.map[cid]
  if existing then
    lru_remove(lru, existing)
    existing.ts_s = ts_s
    lru_push_front(lru, existing)
  else
    lru_push_front(lru, { cid = cid, ts_s = ts_s, prev = nil, next = nil })
  end
end

local function get_bucket(src, create)
  local b = buckets[src]
  if b or not create then
    return b
  end
  if bucket_count >= MAX_SOURCES then
    return nil
  end
  b = {
    entries = lru_new(),
    early_conns = lru_new(),
    settled = lru_new(),
    last_evict_ts = nil,
    evict_credits = 0,
  }
  buckets[src] = b
  bucket_count = bucket_count + 1
  return b
end

local function prune_entries(b, now_s)
  local entries = b.entries
  while entries.tail and (now_s - entries.tail.ts_s) > TTL_S do
    lru_remove(entries, entries.tail)
  end
  local cap_evicted = 0
  while entries.size > MAX_ENTRIES_PER_SOURCE and entries.tail do
    lru_remove(entries, entries.tail)
    cap_evicted = cap_evicted + 1
  end
  if b.last_evict_ts ~= nil and (now_s - b.last_evict_ts) > TTL_S then
    b.evict_credits = 0
  end
  if cap_evicted > 0 then
    b.evict_credits = b.evict_credits + cap_evicted
    if b.evict_credits > MAX_ENTRIES_PER_SOURCE then
      b.evict_credits = MAX_ENTRIES_PER_SOURCE
    end
    if b.last_evict_ts == nil or now_s > b.last_evict_ts then
      b.last_evict_ts = now_s
    end
  end
end

local function prune_early(b, now_s)
  local early = b.early_conns
  while early.tail and (now_s - early.tail.ts_s) > EARLY_CONN_TTL_S do
    lru_remove(early, early.tail)
  end
  while early.size > MAX_EARLY_CONNS_PER_SOURCE and early.tail do
    lru_remove(early, early.tail)
  end
end

local function prune_settled(b, now_s)
  local settled = b.settled
  while settled.tail and (now_s - settled.tail.ts_s) > SETTLED_TTL_S do
    lru_remove(settled, settled.tail)
  end
  while settled.size > MAX_SETTLED_PER_SOURCE and settled.tail do
    lru_remove(settled, settled.tail)
  end
end

local function emit_copy(event, corr_emit, emit)
  local copy = {}
  for k, v in pairs(event.log) do
    copy[k] = v
  end
  copy._corr_emit = corr_emit
  emit({ log = copy })
end

local function active_within_ttl(now_s, open_ts)
  local dt = now_s - open_ts
  return dt >= -EARLY_CONN_TTL_S and dt <= TTL_S
end

function process(event, emit)
  local log = event.log
  if not log then
    return
  end

  local kind = log._proxy_kind
  local src = log._metric_source
  if type(src) ~= "string" or src == "" then
    return
  end

  local cid = log.conn_id
  local has_cid = type(cid) == "string" and cid ~= ""
  local inv = log._inv_id
  local key = cid
  if has_cid and type(inv) == "string" and inv ~= "" then
    key = inv .. "|" .. cid
  end
  local raw_ts = tonumber(log._ts_s)
  local ts_valid = raw_ts ~= nil and raw_ts >= MIN_VALID_TS_S and raw_ts <= MAX_VALID_TS_S
  if not ts_valid then
    -- Never substitute wall-clock os.time() or advance grace/pruning on missing
    -- or out-of-range timestamps (protects historical journal replay and active tables).
    if kind == "text_open" then
      log._corr_emit = "text_open"
      emit(event)
    end
    return
  end
  local ts_s = raw_ts

  if first_ts_s == nil then
    first_ts_s = ts_s
  end
  if not startup_grace_done and ((ts_s - first_ts_s) > TTL_S or (os.time() - wall_started_at) > TTL_S) then
    startup_grace_done = true
  end

  if kind == "text_open" then
    if not has_cid then
      log._corr_emit = "text_open"
      emit(event)
      return
    end
    local b = get_bucket(src, true)
    if not b then
      if overflow_last_evict_ts ~= nil and (ts_s - overflow_last_evict_ts) > TTL_S then
        overflow_evict_credits = 0
      end
      overflow_evict_credits = overflow_evict_credits + 1
      if overflow_evict_credits > MAX_ENTRIES_PER_SOURCE then
        overflow_evict_credits = MAX_ENTRIES_PER_SOURCE
      end
      if overflow_last_evict_ts == nil or ts_s > overflow_last_evict_ts then
        overflow_last_evict_ts = ts_s
      end
      log._corr_emit = "text_open"
      emit(event)
      return
    end
    local settled = b.settled.map[key]
    if settled then
      if math.abs(ts_s - settled.ts_s) <= SETTLED_TTL_S then
        if settled.grace_open then
          settled.grace_open = nil
          prune_settled(b, ts_s)
          log._corr_emit = "text_open"
          emit(event)
          return
        end
        prune_settled(b, ts_s)
        return
      end
      lru_remove(b.settled, settled)
    end
    local early = b.early_conns.map[key]
    if early then
      local early_ts = early.ts_s
      lru_remove(b.early_conns, early)
      if math.abs(ts_s - early_ts) <= EARLY_CONN_TTL_S then
        lru_upsert(b.settled, key, ts_s)
        prune_early(b, ts_s)
        prune_settled(b, ts_s)
        emit_copy(event, "text_open", emit)
        log._corr_emit = "native_open"
        emit(event)
        return
      end
    end
    local existing = b.entries.map[key]
    if existing and (ts_s - existing.ts_s) < -EARLY_CONN_TTL_S then
      -- Excessively old out-of-order open must not overwrite a newer active entry.
      return
    end
    local is_dup = existing ~= nil and active_within_ttl(ts_s, existing.ts_s)
    lru_upsert(b.entries, key, ts_s)
    prune_entries(b, ts_s)
    prune_early(b, ts_s)
    prune_settled(b, ts_s)
    if not is_dup then
      log._corr_emit = "text_open"
      emit(event)
    end
    return
  end

  if kind == "structured_conn" then
    local b = get_bucket(src, false)
    if b and has_cid then
      local settled = b.settled.map[key]
      if settled then
        if math.abs(ts_s - settled.ts_s) <= SETTLED_TTL_S then
          prune_settled(b, ts_s)
          return
        end
        lru_remove(b.settled, settled)
      end
      local existing = b.entries.map[key]
      if existing then
        local open_ts = existing.ts_s
        if active_within_ttl(ts_s, open_ts) then
          lru_remove(b.entries, existing)
          lru_upsert(b.settled, key, ts_s)
          prune_settled(b, ts_s)
          log._corr_emit = "native_open"
          emit(event)
          return
        elseif (ts_s - open_ts) > TTL_S then
          -- Expired entry: evict without consuming capacity credits or polluting early_conns.
          lru_remove(b.entries, existing)
          return
        end
        -- Stale backward native event (< -EARLY_CONN_TTL_S): keep newer active open intact.
        return
      end
    end

    if b ~= nil and b.last_evict_ts ~= nil and (ts_s - b.last_evict_ts) > TTL_S then
      b.evict_credits = 0
    end
    if overflow_last_evict_ts ~= nil and (ts_s - overflow_last_evict_ts) > TTL_S then
      overflow_evict_credits = 0
    end

    if log._native_open_countable ~= false then
      local in_startup_grace = not startup_grace_done
      if (not has_cid) or in_startup_grace then
        if has_cid then
          if not b then
            b = get_bucket(src, true)
          end
          if b then
            lru_upsert(b.settled, key, ts_s)
            local sn = b.settled.map[key]
            if sn then
              sn.grace_open = true
            end
            prune_settled(b, ts_s)
          end
        end
        log._corr_emit = "native_open"
        emit(event)
        return
      end
      local cap_evict_ok = b ~= nil
        and b.evict_credits > 0
        and b.last_evict_ts ~= nil
        and (ts_s - b.last_evict_ts) >= -5
        and (ts_s - b.last_evict_ts) <= TTL_S
      if cap_evict_ok then
        b.evict_credits = b.evict_credits - 1
        log._corr_emit = "native_open"
        emit(event)
        return
      end
      local bucket_overflow_ok = b == nil
        and bucket_count >= MAX_SOURCES
        and overflow_evict_credits > 0
        and overflow_last_evict_ts ~= nil
        and (ts_s - overflow_last_evict_ts) >= -5
        and (ts_s - overflow_last_evict_ts) <= TTL_S
      if bucket_overflow_ok then
        overflow_evict_credits = overflow_evict_credits - 1
        log._corr_emit = "native_open"
        emit(event)
        return
      end
    end

    if has_cid then
      if not b then
        b = get_bucket(src, true)
      end
      if b then
        lru_upsert(b.early_conns, key, ts_s)
        prune_early(b, ts_s)
      end
    end
    return
  end

  if kind == "text_dial_error" or (kind == "rejected" and log._corr_dial_err == true) then
    if not has_cid then
      return
    end
    local b = get_bucket(src, false)
    if not b then
      return
    end
    local existing = b.entries.map[key]
    if not existing then
      return
    end
    local open_ts = existing.ts_s
    if active_within_ttl(ts_s, open_ts) then
      lru_remove(b.entries, existing)
      lru_upsert(b.settled, key, ts_s)
      prune_settled(b, ts_s)
      log._corr_emit = "text_dial_error"
      emit(event)
    elseif (ts_s - open_ts) > TTL_S then
      lru_remove(b.entries, existing)
    end
    return
  end
end
