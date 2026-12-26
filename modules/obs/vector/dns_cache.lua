-- In-line synchronous DNS LRU cache for Vector (modules/obs/contract.md § 5.2).
-- Sits in strict FIFO order ahead of conn reduce so DNS answer lines populate
-- ip -> (lowercase_fqdn, expires_at) before the subsequent connection lines
-- arrive, eliminating async channel races and enforcing exact LRU eviction.
--
-- Contract parameters:
--   max_entries = 16384
--   effective TTL = clamp(record_ttl_s, 60, 3600)

local MAX_ENTRIES = 16384
local entries = {} -- ip -> { key, fqdn, exp, prev, next }
local head = nil   -- most recently used
local tail = nil   -- least recently used
local size = 0

local function remove_node(node)
  if node.prev then
    node.prev.next = node.next
  else
    head = node.next
  end
  if node.next then
    node.next.prev = node.prev
  else
    tail = node.prev
  end
  node.prev = nil
  node.next = nil
  entries[node.key] = nil
  size = size - 1
end

local function push_front(node)
  node.prev = nil
  node.next = head
  if head then
    head.prev = node
  else
    tail = node
  end
  head = node
  entries[node.key] = node
  size = size + 1
end

local function put(ip, fqdn, exp)
  local existing = entries[ip]
  if existing then
    remove_node(existing)
  end
  local node = { key = ip, fqdn = fqdn, exp = exp, prev = nil, next = nil }
  push_front(node)
  while size > MAX_ENTRIES and tail do
    remove_node(tail)
  end
end

local function get(ip, now_s)
  local node = entries[ip]
  if not node then
    return nil
  end
  if now_s and node.exp < now_s then
    remove_node(node)
    return nil
  end
  if node ~= head then
    remove_node(node)
    push_front(node)
  end
  return node.fqdn
end

-- Bounded in-flight connection-open correlation cache (U13 D2, R3-12): retains
-- first-open identity and fields across proxy_reduce expiry so a late outbound/
-- fragment reuses the exact first-open `_open_ts_us`/`_time` (same deterministic
-- event_id), evicts immediately on outbound completion so steady-state size
-- stays at concurrent in-flight conns, isolates generations by systemd
-- invocation id, avoids caching lone proc-only DNS lines, and replaces process
-- attribution atomically.
local MAX_CONNS = 16384
local CONN_TTL_S = 300
local INBOUND_PAIR_TTL_S = 10
local conn_entries = {}
local conn_head = nil
local conn_tail = nil
local conn_size = 0

local NON_PROC_FIELDS = {
  { "inbound", "inbound" },
  { "inbound_user", "inbound_user" },
  { "src_ip", "src_ip" },
  { "src_port", "src_port" },
  { "dst_ip", "dst_ip" },
  { "dst_port", "dst_port" },
  { "dst_name", "dst_name" },
  { "dst_name_source", "dst_name_source" },
  { "_dns_dst_name", "dns_dst_name" },
}

local function conn_remove(node)
  if node.prev then
    node.prev.next = node.next
  else
    conn_head = node.next
  end
  if node.next then
    node.next.prev = node.prev
  else
    conn_tail = node.prev
  end
  node.prev = nil
  node.next = nil
  conn_entries[node.key] = nil
  conn_size = conn_size - 1
end

local function conn_push_front(node)
  node.prev = nil
  node.next = conn_head
  if conn_head then
    conn_head.prev = node
  else
    conn_tail = node
  end
  conn_head = node
  conn_entries[node.key] = node
  conn_size = conn_size + 1
end

local function conn_touch(node)
  if node ~= conn_head then
    conn_remove(node)
    conn_push_front(node)
  end
end

local function correlate_conn_line(log, ts_s)
  local bid = log.boot_id
  local cid = log.conn_id
  local is_in_from = log._is_in_from == true
  local is_in_to = log._is_in_to == true
  local is_uot_open = log._is_uot_open == true
  local is_packet_open = log._is_packet_open == true
  log._is_in_from = nil
  log._is_in_to = nil
  log._is_uot_open = nil
  log._is_packet_open = nil
  if not bid or not cid or cid == "" then
    return
  end
  local unit = tostring(log._proxy_unit or "")
  local inv_id = tostring(log._inv_id or "")
  local key = unit .. "|" .. tostring(bid) .. "|" .. inv_id .. "|" .. tostring(cid)
  local existing = conn_entries[key]

  local is_inbound = log._has_in == true
  local is_outbound = log._is_out == true or log._has_out == true
  local is_proc = log._has_proc == true

  -- Expire stale entries or start a fresh generation on conn_id reuse after an
  -- aborted/completed connection.
  if existing then
    local expired = ts_s and existing.last_ts_s and (ts_s - existing.last_ts_s > CONN_TTL_S)
    local reused = false
    if is_in_from then
      reused = true
    elseif is_in_to then
      local pair_stale = ts_s and existing.last_ts_s and (ts_s - existing.last_ts_s > INBOUND_PAIR_TTL_S)
      if existing.has_in_to or existing.has_proc or existing.has_packet_open or pair_stale then
        reused = true
      end
    elseif is_uot_open then
      local pair_stale = ts_s and existing.last_ts_s and (ts_s - existing.last_ts_s > INBOUND_PAIR_TTL_S)
      if existing.has_in_to or existing.has_proc or existing.has_uot_open or existing.has_packet_open or pair_stale then
        reused = true
      end
    elseif is_packet_open then
      local pair_stale = ts_s and existing.last_ts_s and (ts_s - existing.last_ts_s > INBOUND_PAIR_TTL_S)
      if existing.has_in_to or existing.has_proc or existing.has_packet_open or pair_stale then
        reused = true
      end
    elseif is_outbound and existing.has_packet_open then
      local pair_stale = ts_s and existing.last_ts_s and (ts_s - existing.last_ts_s > INBOUND_PAIR_TTL_S)
      if pair_stale then
        reused = true
      end
    elseif is_inbound and existing.has_proc then
      reused = true
    end
    if expired or reused then
      conn_remove(existing)
      existing = nil
    end
  end

  if not existing then
    -- Only cache genuine inbound connection opens: completed outbound lines
    -- need no entry, and lone proc/user-only DNS lines must not populate the
    -- cache or contaminate future connections reusing conn_id.
    if is_outbound or not is_inbound then
      return
    end
    if is_in_from then log._has_in_from = true end
    if is_in_to then log._has_in_to = true end
    if is_packet_open then log._has_packet_open = true end
    local node = {
      key = key,
      open_ts_us = log._open_ts_us,
      time_utc = log._time,
      last_ts_s = ts_s,
      has_in = true,
      has_in_from = is_in_from,
      has_in_to = is_in_to,
      has_uot_open = is_uot_open,
      has_packet_open = is_packet_open,
      has_proc = false,
    }
    for i = 1, #NON_PROC_FIELDS do
      local pair = NON_PROC_FIELDS[i]
      node[pair[2]] = log[pair[1]]
    end
    conn_push_front(node)
    while conn_size > MAX_CONNS and conn_tail do
      conn_remove(conn_tail)
    end
    return
  end

  -- Associate fragment with the first open: keep first open's _open_ts_us/_time
  -- and backfill any non-process fields already seen before reduce expiry.
  conn_touch(existing)
  existing.last_ts_s = ts_s or existing.last_ts_s
  if existing.open_ts_us and existing.open_ts_us ~= "" then
    log._open_ts_us = existing.open_ts_us
  end
  if existing.time_utc and existing.time_utc ~= "" then
    log._time = existing.time_utc
  end
  for i = 1, #NON_PROC_FIELDS do
    local log_k = NON_PROC_FIELDS[i][1]
    local node_k = NON_PROC_FIELDS[i][2]
    if not log[log_k] and existing[node_k] then
      log[log_k] = existing[node_k]
    elseif log[log_k] then
      existing[node_k] = log[log_k]
    end
  end

  -- Replace process attribution atomically rather than mixing fields across
  -- conflicting process lines; standalone `found user:` lines supplement os_user.
  if is_proc then
    local had_proc = existing.has_proc
    existing.process_path = log.process_path
    existing.os_user = log.os_user
    existing.profile = log.profile
    existing.has_proc = true
    if had_proc then
      log.os_user = log.os_user or ""
      log.profile = log.profile or ""
    end
  else
    if not log.process_path and existing.process_path then
      log.process_path = existing.process_path
    end
    if not log.profile and existing.profile then
      log.profile = existing.profile
    end
    if log.os_user then
      existing.os_user = log.os_user
    elseif existing.os_user then
      log.os_user = existing.os_user
    end
  end

  if existing.has_in then log._has_in = true end
  if existing.has_proc then log._has_proc = true end
  if is_in_from then existing.has_in_from = true end
  if is_in_to then existing.has_in_to = true end
  if is_uot_open then existing.has_uot_open = true end
  if is_packet_open then existing.has_packet_open = true end
  if existing.has_in_from then log._has_in_from = true end
  if existing.has_in_to then log._has_in_to = true end
  if existing.has_packet_open then log._has_packet_open = true end

  -- Evict immediately on outbound completion so conn_entries holds only
  -- currently in-flight connections (R3-12).
  if is_outbound then
    conn_remove(existing)
  end
end

function process(event, emit)
  local log = event.log
  if not log then
    return
  end

  local kind = log._proxy_kind
  if kind == "dns_answer" then
    local ip = log._dns_ip
    local fqdn = log._dns_fqdn
    local ttl = tonumber(log._dns_ttl) or 300
    local ts_s = tonumber(log._dns_ts_s) or os.time()
    if ttl < 60 then
      ttl = 60
    elseif ttl > 3600 then
      ttl = 3600
    end
    if ip and fqdn then
      put(ip, fqdn, ts_s + ttl)
    end
    -- Raw DNS lines are dropped after updating the cache (contract § 5.2).
    return
  end

  if kind == "conn_line" or kind == "structured_conn" then
    local dst_ip = log.dst_ip
    local dst_name = log.dst_name
    local ts_s = tonumber(log._ts_s) or os.time()
    if dst_ip and (not dst_name or dst_name == "") then
      local fqdn = get(dst_ip, ts_s)
      if fqdn then
        log._dns_dst_name = fqdn
      end
    end
    if kind == "conn_line" then
      correlate_conn_line(log, ts_s)
    end
    emit(event)
  end
end
