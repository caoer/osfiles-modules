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

-- Bounded connection-open correlation cache (U13 D2): retains first-open
-- identity and fields across proxy_reduce expiry so a late outbound/ fragment
-- reuses the exact first-open `_open_ts_us`/`_time` (same deterministic
-- event_id), while a fresh inbound after completion or TTL starts a new open.
local MAX_CONNS = 16384
local CONN_TTL_S = 300
local conn_entries = {}
local conn_head = nil
local conn_tail = nil
local conn_size = 0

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
  if not bid or not cid or cid == "" then
    return
  end
  local unit = tostring(log._proxy_unit or "")
  local key = unit .. "|" .. tostring(bid) .. "|" .. tostring(cid)
  local existing = conn_entries[key]

  -- Expire stale entries or start a fresh open on genuine conn_id reuse
  -- (a new inbound line after the prior connection already completed outbound).
  local is_inbound = log._has_in == true
  local is_outbound = log._is_out == true or log._has_out == true
  if existing then
    local expired = ts_s and existing.last_ts_s and (ts_s - existing.last_ts_s > CONN_TTL_S)
    local reused = is_inbound and existing.saw_outbound
    if expired or reused then
      conn_remove(existing)
      existing = nil
    end
  end

  if not existing then
    local node = {
      key = key,
      open_ts_us = log._open_ts_us,
      time_utc = log._time,
      last_ts_s = ts_s,
      inbound = log.inbound,
      inbound_user = log.inbound_user,
      src_ip = log.src_ip,
      src_port = log.src_port,
      dst_ip = log.dst_ip,
      dst_port = log.dst_port,
      dst_name = log.dst_name,
      dst_name_source = log.dst_name_source,
      dns_dst_name = log._dns_dst_name,
      process_path = log.process_path,
      os_user = log.os_user,
      profile = log.profile,
      has_in = log._has_in == true,
      has_proc = log._has_proc == true,
      saw_outbound = is_outbound,
    }
    conn_push_front(node)
    while conn_size > MAX_CONNS and conn_tail do
      conn_remove(conn_tail)
    end
    return
  end

  -- Associate fragment with the first open: keep first open's _open_ts_us/_time
  -- and backfill any fields already seen before reduce expiry.
  conn_touch(existing)
  existing.last_ts_s = ts_s or existing.last_ts_s
  if existing.open_ts_us and existing.open_ts_us ~= "" then
    log._open_ts_us = existing.open_ts_us
  end
  if existing.time_utc and existing.time_utc ~= "" then
    log._time = existing.time_utc
  end
  if not log.inbound and existing.inbound then log.inbound = existing.inbound end
  if not log.inbound_user and existing.inbound_user then log.inbound_user = existing.inbound_user end
  if not log.src_ip and existing.src_ip then log.src_ip = existing.src_ip end
  if not log.src_port and existing.src_port then log.src_port = existing.src_port end
  if not log.dst_ip and existing.dst_ip then log.dst_ip = existing.dst_ip end
  if not log.dst_port and existing.dst_port then log.dst_port = existing.dst_port end
  if not log.dst_name and existing.dst_name then log.dst_name = existing.dst_name end
  if not log.dst_name_source and existing.dst_name_source then log.dst_name_source = existing.dst_name_source end
  if not log._dns_dst_name and existing.dns_dst_name then log._dns_dst_name = existing.dns_dst_name end
  if not log.process_path and existing.process_path then log.process_path = existing.process_path end
  if not log.os_user and existing.os_user then log.os_user = existing.os_user end
  if not log.profile and existing.profile then log.profile = existing.profile end
  if existing.has_in then log._has_in = true end
  if existing.has_proc then log._has_proc = true end

  -- Update cache with newly observed fields from this fragment.
  if log.inbound then existing.inbound = log.inbound end
  if log.inbound_user then existing.inbound_user = log.inbound_user end
  if log.src_ip then existing.src_ip = log.src_ip end
  if log.src_port then existing.src_port = log.src_port end
  if log.dst_ip then existing.dst_ip = log.dst_ip end
  if log.dst_port then existing.dst_port = log.dst_port end
  if log.dst_name then existing.dst_name = log.dst_name end
  if log.dst_name_source then existing.dst_name_source = log.dst_name_source end
  if log._dns_dst_name then existing.dns_dst_name = log._dns_dst_name end
  if log.process_path then existing.process_path = log.process_path end
  if log.os_user then existing.os_user = log.os_user end
  if log.profile then existing.profile = log.profile end
  if log._has_in == true then existing.has_in = true end
  if log._has_proc == true then existing.has_proc = true end
  if is_outbound then existing.saw_outbound = true end
end

function process(event, emit)
  local log = event.log
  if not log then
    return
  end

  local kind = log._proxy_kind
  local unit = tostring(log._proxy_unit or "")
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
      put(unit .. "|" .. tostring(ip), fqdn, ts_s + ttl)
    end
    -- Raw DNS lines are dropped after updating the cache.
    return
  end

  if kind == "conn_line" or kind == "structured_conn" then
    local dst_ip = log.dst_ip
    local dst_name = log.dst_name
    local ts_s = tonumber(log._ts_s) or os.time()
    if dst_ip and (not dst_name or dst_name == "") then
      local fqdn = get(unit .. "|" .. tostring(dst_ip), ts_s)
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
