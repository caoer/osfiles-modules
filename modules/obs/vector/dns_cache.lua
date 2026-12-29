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

local function parse_ipv4_octets(s)
  local a, b, c, d = string.match(s, "^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
  if not a then return nil end
  a, b, c, d = tonumber(a), tonumber(b), tonumber(c), tonumber(d)
  if a > 255 or b > 255 or c > 255 or d > 255 then return nil end
  return a, b, c, d
end

local function canon_ip(raw)
  if not raw or raw == "" then return nil end
  local s = string.lower(tostring(raw))
  local a, b, c, d = parse_ipv4_octets(s)
  if a then
    return string.format("%d.%d.%d.%d", a, b, c, d)
  end
  if not string.find(s, ":", 1, true) then
    return s
  end
  -- Expand IPv6 (including embedded IPv4 tail and :: compression) to 8 16-bit groups.
  local groups = {}
  local left_str, right_str = string.match(s, "^(.*)::(.*)$")
  local function split_part(part)
    local out = {}
    if not part or part == "" then return out end
    for tok in string.gmatch(part, "[^:]+") do
      local oa, ob, oc, od = parse_ipv4_octets(tok)
      if oa then
        out[#out + 1] = oa * 256 + ob
        out[#out + 1] = oc * 256 + od
      else
        local v = tonumber(tok, 16)
        if not v or v < 0 or v > 0xffff then return nil end
        out[#out + 1] = v
      end
    end
    return out
  end
  if left_str then
    local lg = split_part(left_str)
    local rg = split_part(right_str)
    if not lg or not rg or (#lg + #rg) > 8 then return s end
    local zeros = 8 - #lg - #rg
    for i = 1, #lg do groups[#groups + 1] = lg[i] end
    for _ = 1, zeros do groups[#groups + 1] = 0 end
    for i = 1, #rg do groups[#groups + 1] = rg[i] end
  else
    local g = split_part(s)
    if not g or #g ~= 8 then return s end
    groups = g
  end
  -- Normalize IPv4-mapped IPv6 (::ffff:a.b.c.d) to dotted IPv4 so A-record and dual-stack sockets join.
  if groups[1] == 0 and groups[2] == 0 and groups[3] == 0 and groups[4] == 0 and groups[5] == 0 and groups[6] == 0xffff then
    return string.format(
      "%d.%d.%d.%d",
      math.floor(groups[7] / 256), groups[7] % 256,
      math.floor(groups[8] / 256), groups[8] % 256
    )
  end
  return string.format(
    "%04x:%04x:%04x:%04x:%04x:%04x:%04x:%04x",
    groups[1], groups[2], groups[3], groups[4],
    groups[5], groups[6], groups[7], groups[8]
  )
end

local function make_dns_key(scope, boot_id, ip)
  local cip = canon_ip(ip)
  if not cip then return nil end
  local s = (scope and scope ~= "") and tostring(scope) or ""
  local b = (boot_id and boot_id ~= "") and tostring(boot_id) or ""
  if s ~= "" or b ~= "" then
    return s .. "|" .. b .. "|" .. cip
  end
  return cip
end

local MAX_VERSIONS_PER_KEY = 4

local function put(cache_key, fqdn, ts_us, exp_us)
  local existing = entries[cache_key]
  local ver = { fqdn = fqdn, ts_us = ts_us, exp_us = exp_us }
  if existing then
    local versions = existing.versions
    -- Retain bounded timestamp-ordered versions (newest first) so a late older
    -- DNS answer never overwrites a newer cached mapping (A27).
    local replaced = false
    for i = 1, #versions do
      if versions[i].ts_us == ts_us then
        versions[i] = ver
        replaced = true
        break
      end
    end
    if not replaced then
      local inserted = false
      for i = 1, #versions do
        if ts_us > versions[i].ts_us then
          table.insert(versions, i, ver)
          inserted = true
          break
        end
      end
      if not inserted then
        versions[#versions + 1] = ver
      end
      while #versions > MAX_VERSIONS_PER_KEY do
        table.remove(versions)
      end
    end
    if existing ~= head then
      remove_node(existing)
      push_front(existing)
    end
    return
  end
  local node = { key = cache_key, versions = { ver }, prev = nil, next = nil }
  push_front(node)
  while size > MAX_ENTRIES and tail do
    remove_node(tail)
  end
end

local function get(cache_key, now_us)
  local node = entries[cache_key]
  if not node then
    return nil
  end
  local versions = node.versions
  local chosen = nil
  if now_us then
    -- Retain bounded versions on an expired miss (LRU bounds total memory) so an
    -- out-of-order connection whose timestamp falls inside an older TTL window
    -- still resolves instead of losing the cached entry to one later lookup.
    for i = 1, #versions do
      local v = versions[i]
      if now_us < v.exp_us and (not v.ts_us or now_us >= v.ts_us) then
        chosen = v.fqdn
        break
      end
    end
    if not chosen then
      return nil
    end
  else
    chosen = versions[1] and versions[1].fqdn or nil
  end
  if chosen and node ~= head then
    remove_node(node)
    push_front(node)
  end
  return chosen
end

-- Bounded in-flight connection-open correlation cache: retains first-open
-- identity and fields across proxy_reduce expiry so a late outbound/ fragment
-- reuses the exact first-open `_open_ts_us`/`_time` (same deterministic
-- event_id), evicts immediately on outbound completion so steady-state size
-- stays at concurrent in-flight conns, isolates generations by unit source and
-- systemd invocation id, avoids caching lone proc-only DNS lines, and replaces
-- process attribution atomically.
local MAX_CONNS = 16384
local CONN_TTL_S = 300
local INBOUND_PAIR_TTL_S = 10
local MAX_BACKWARD_SKEW_S = 5
local conn_entries = {}
local conn_head = nil
local conn_tail = nil
local conn_size = 0

-- Bounded per-connection-key monotonic generation counter so same-microsecond
-- generation splits (`expired`, `reused`, `inbound_conflict`), completed
-- connections, and unanchored orphan fragments (`"orphan:<gen>"`) always carry
-- distinct `_corr_gen` values into `proxy_reduce` while keeping the real
-- opening `_open_ts_us`.
local MAX_CONN_GENS = 16384
local conn_gen_entries = {}
local conn_gen_head = nil
local conn_gen_tail = nil
local conn_gen_size = 0

local function conn_gen_remove(node)
  if node.prev then
    node.prev.next = node.next
  else
    conn_gen_head = node.next
  end
  if node.next then
    node.next.prev = node.prev
  else
    conn_gen_tail = node.prev
  end
  node.prev = nil
  node.next = nil
  conn_gen_entries[node.key] = nil
  conn_gen_size = conn_gen_size - 1
end

local function conn_gen_set(key, gen)
  local node = conn_gen_entries[key]
  if node then
    node.gen = gen
    if node ~= conn_gen_head then
      conn_gen_remove(node)
      node.next = conn_gen_head
      if conn_gen_head then
        conn_gen_head.prev = node
      else
        conn_gen_tail = node
      end
      conn_gen_head = node
      conn_gen_entries[key] = node
      conn_gen_size = conn_gen_size + 1
    end
    return
  end
  node = { key = key, gen = gen, prev = nil, next = conn_gen_head }
  if conn_gen_head then
    conn_gen_head.prev = node
  else
    conn_gen_tail = node
  end
  conn_gen_head = node
  conn_gen_entries[key] = node
  conn_gen_size = conn_gen_size + 1
  while conn_gen_size > MAX_CONN_GENS and conn_gen_tail do
    conn_gen_remove(conn_gen_tail)
  end
end

local function conn_gen_get(key)
  local node = conn_gen_entries[key]
  return node and node.gen or nil
end

local OPEN_META_FIELDS = {
  { "inbound", "inbound" },
  { "inbound_user", "inbound_user" },
  { "src_ip", "src_ip" },
  { "src_port", "src_port" },
}

local DST_TUPLE_FIELDS = {
  { "dst_ip", "dst_ip" },
  { "_dst_ip_canon", "dst_ip_canon" },
  { "dst_port", "dst_port" },
  { "dst_name", "dst_name" },
  { "dst_name_source", "dst_name_source" },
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
    log._corr_gen = "0"
    return
  end
  local src = tostring(log._metric_source or "")
  local inv_id = tostring(log._inv_id or "")
  local key = tostring(bid) .. "|" .. src .. "|" .. inv_id .. "|" .. tostring(cid)
  local existing = conn_entries[key]
  local split_gen = nil

  local is_inbound = log._has_in == true
  local is_outbound = log._is_out == true or log._has_out == true
  local is_proc = log._has_proc == true

  -- Expire stale entries, reject backward-skewed non-inbound lines from inheriting
  -- a future opener, or start a fresh generation on conn_id reuse after an
  -- aborted/completed connection.
  if existing then
    local expired = ts_s and existing.last_ts_s and (ts_s - existing.last_ts_s > CONN_TTL_S)
    local backward_skew = ts_s and existing.open_ts_s and (ts_s - existing.open_ts_s < -MAX_BACKWARD_SKEW_S)
    if backward_skew and not is_inbound then
      if is_proc then
        log.process_path = (log.process_path and log.process_path ~= "") and log.process_path or ""
        log.os_user = (log.os_user and log.os_user ~= "") and log.os_user or ""
        log.profile = (log.profile and log.profile ~= "") and log.profile or ""
        log._standalone_os_user = ""
      end
      log._corr_gen = "skew"
      return nil
    end
    local reused = false
    if is_in_from then
      reused = true
    elseif is_in_to then
      local pair_stale = ts_s and existing.last_ts_s and ((ts_s - existing.last_ts_s > INBOUND_PAIR_TTL_S) or (ts_s - existing.last_ts_s < -MAX_BACKWARD_SKEW_S))
      if existing.has_in_to or existing.has_proc or existing.has_packet_open or pair_stale then
        reused = true
      end
    elseif is_uot_open then
      local pair_stale = ts_s and existing.last_ts_s and ((ts_s - existing.last_ts_s > INBOUND_PAIR_TTL_S) or (ts_s - existing.last_ts_s < -MAX_BACKWARD_SKEW_S))
      if existing.has_in_to or existing.has_proc or existing.has_uot_open or existing.has_packet_open or pair_stale then
        reused = true
      end
    elseif is_packet_open then
      local pair_stale = ts_s and existing.last_ts_s and ((ts_s - existing.last_ts_s > INBOUND_PAIR_TTL_S) or (ts_s - existing.last_ts_s < -MAX_BACKWARD_SKEW_S))
      if existing.has_in_to or existing.has_proc or existing.has_packet_open or pair_stale then
        reused = true
      end
    elseif is_outbound and existing.has_packet_open then
      local pair_stale = ts_s and existing.last_ts_s and ((ts_s - existing.last_ts_s > INBOUND_PAIR_TTL_S) or (ts_s - existing.last_ts_s < -MAX_BACKWARD_SKEW_S))
      if pair_stale then
        reused = true
      end
    elseif is_inbound and (existing.has_proc or backward_skew) then
      reused = true
    end
    local inbound_conflict = false
    if not expired and not reused and is_inbound then
      local ex_in = (existing.inbound and existing.inbound ~= "") and existing.inbound or nil
      local log_in = (log.inbound and log.inbound ~= "") and log.inbound or nil
      local ex_iu = (existing.inbound_user and existing.inbound_user ~= "") and existing.inbound_user or nil
      local log_iu = (log.inbound_user and log.inbound_user ~= "") and log.inbound_user or nil
      if (ex_in ~= nil and log_in ~= nil and ex_in ~= log_in) or
         (ex_iu ~= nil and log_iu ~= nil and ex_iu ~= log_iu) then
        inbound_conflict = true
        reused = true
      end
    end
    if expired or reused then
      split_gen = (existing.corr_gen or 0) + 1
      local prev_tracked = conn_gen_get(key)
      if prev_tracked and prev_tracked >= split_gen then
        split_gen = prev_tracked + 1
      end
      conn_gen_set(key, split_gen)
      conn_remove(existing)
      existing = nil
      if inbound_conflict then
        log.partial = true
      end
    end
  end

  if not existing then
    -- Even without a cached inbound open (orphan/partial group), emit explicit
    -- empty-string sentinels for absent process fields on `is_proc` lines so
    -- proxy_reduce (`retain`) replaces the full process tuple atomically.
    if is_proc then
      log.process_path = (log.process_path and log.process_path ~= "") and log.process_path or ""
      log.os_user = (log.os_user and log.os_user ~= "") and log.os_user or ""
      log.profile = (log.profile and log.profile ~= "") and log.profile or ""
      log._standalone_os_user = ""
    end
    local prev_gen = conn_gen_get(key)
    -- Only cache genuine inbound connection opens: completed outbound lines
    -- need no entry, and lone proc/user-only DNS lines must not populate the
    -- cache or contaminate future connections reusing conn_id. Unanchored
    -- fragments always carry an `"orphan:<gen>"` generation disjoint from
    -- inbound opener generations (`"0"`, `"1"`, ...) so a preceding orphan
    -- fragment at the same microsecond never merges into a new opener.
    if is_outbound or not is_inbound then
      log._corr_gen = "orphan:" .. tostring(split_gen or prev_gen or 0)
      return nil
    end
    local gen
    if split_gen then
      gen = split_gen
    elseif prev_gen then
      gen = prev_gen + 1
      conn_gen_set(key, gen)
    else
      gen = 0
    end
    log._corr_gen = tostring(gen)
    if is_in_from then log._has_in_from = true end
    if is_in_to then log._has_in_to = true end
    if is_packet_open then log._has_packet_open = true end
    local node = {
      key = key,
      corr_gen = gen,
      open_ts_us = log._open_ts_us,
      open_ts_s = ts_s,
      time_utc = log._time,
      last_ts_s = ts_s,
      has_in = true,
      has_in_from = is_in_from,
      has_in_to = is_in_to,
      has_uot_open = is_uot_open,
      has_packet_open = is_packet_open,
      has_proc = false,
      partial = log.partial == true,
    }
    for i = 1, #OPEN_META_FIELDS do
      local pair = OPEN_META_FIELDS[i]
      node[pair[2]] = log[pair[1]]
    end
    for i = 1, #DST_TUPLE_FIELDS do
      local pair = DST_TUPLE_FIELDS[i]
      node[pair[2]] = log[pair[1]]
    end
    conn_push_front(node)
    while conn_size > MAX_CONNS and conn_tail do
      conn_remove(conn_tail)
    end
    return node
  end

  -- Associate fragment with the first open: keep first open's _open_ts_us/_time
  -- and enforce first-seen opening metadata coherently across both in-window
  -- reduce and post-expiry split-flush. When a later fragment carries a
  -- conflicting destination target (port, IP, or domain disagreement with the
  -- opening inbound target), preserve the opening inbound tuple without
  -- attaching the conflicting fragment's dst_name/dst_ip and mark partial=true.
  conn_touch(existing)
  log._corr_gen = tostring(existing.corr_gen or 0)
  if ts_s and (not existing.last_ts_s or ts_s > existing.last_ts_s) then
    existing.last_ts_s = ts_s
  end
  if existing.open_ts_us and existing.open_ts_us ~= "" then
    log._open_ts_us = existing.open_ts_us
  end
  if existing.time_utc and existing.time_utc ~= "" then
    log._time = existing.time_utc
  end
  for i = 1, #OPEN_META_FIELDS do
    local log_k = OPEN_META_FIELDS[i][1]
    local node_k = OPEN_META_FIELDS[i][2]
    if existing[node_k] ~= nil and existing[node_k] ~= "" then
      log[log_k] = existing[node_k]
    elseif log[log_k] ~= nil and log[log_k] ~= "" then
      existing[node_k] = log[log_k]
    end
  end

  local ex_ip = (existing.dst_ip_canon and existing.dst_ip_canon ~= "") and existing.dst_ip_canon or nil
  local ex_port = (existing.dst_port and existing.dst_port ~= "") and existing.dst_port or nil
  local ex_name = (existing.dst_name and existing.dst_name ~= "") and existing.dst_name or nil
  local log_ip = (log._dst_ip_canon and log._dst_ip_canon ~= "") and log._dst_ip_canon or nil
  local log_port = (log.dst_port and log.dst_port ~= "") and log.dst_port or nil
  local log_name = (log.dst_name and log.dst_name ~= "") and log.dst_name or nil
  local target_mismatch = (ex_port ~= nil and log_port ~= nil and ex_port ~= log_port)
    or (ex_ip ~= nil and log_ip ~= nil and ex_ip ~= log_ip)
    or (ex_name ~= nil and log_name ~= nil and ex_name ~= log_name)

  if target_mismatch then
    existing.partial = true
    log.partial = true
    log.dst_ip = existing.dst_ip
    log._dst_ip_canon = existing.dst_ip_canon
    log.dst_port = existing.dst_port
    log.dst_name = existing.dst_name
    log.dst_name_source = existing.dst_name_source
  else
    if existing.dst_ip ~= nil and existing.dst_ip ~= "" then
      log.dst_ip = existing.dst_ip
      log._dst_ip_canon = existing.dst_ip_canon
    elseif log.dst_ip ~= nil and log.dst_ip ~= "" then
      existing.dst_ip = log.dst_ip
      existing.dst_ip_canon = log._dst_ip_canon
    end
    if existing.dst_port ~= nil and existing.dst_port ~= "" then
      log.dst_port = existing.dst_port
    elseif log.dst_port ~= nil and log.dst_port ~= "" then
      existing.dst_port = log.dst_port
    end
    if existing.dst_name ~= nil and existing.dst_name ~= "" then
      log.dst_name = existing.dst_name
      log.dst_name_source = existing.dst_name_source
    elseif log.dst_name ~= nil and log.dst_name ~= "" then
      existing.dst_name = log.dst_name
      existing.dst_name_source = log.dst_name_source
    end
  end
  if existing.dns_dst_name and existing.dns_lookup_ip then
    if not log._dst_ip_canon or log._dst_ip_canon == existing.dns_lookup_ip then
      log._dns_dst_name = existing.dns_dst_name
      log._dns_lookup_ip = existing.dns_lookup_ip
    end
  end

  -- Replace process attribution atomically rather than mixing fields across
  -- conflicting process lines; emit explicit empty-string sentinels for absent
  -- process fields so Vector `reduce` (`retain`) clears any earlier path/profile/user.
  -- Keep the last complete `(process_path, os_user)` pair and last `process_path`
  -- independently of intervening UID-only fragments so any conflicting complete pair
  -- or `process_path` change across fragments marks `partial = true` (contract § 4.1).
  -- Standalone `found user:` lines (`_standalone_os_user`) supplement os_user
  -- ONLY when no paired `os_user` is present; if a standalone user disagrees
  -- with an already-paired `os_user` (or another standalone user), keep the
  -- paired/first user and mark `partial = true`.
  if is_proc then
    local had_proc = existing.has_proc
    local prev_pp = existing.last_process_path
    local prev_complete_pp = existing.complete_process_path
    local prev_complete_ou = existing.complete_os_user
    local prev_ou = existing.os_user
    local prev_su = existing.standalone_os_user
    local pp = (log.process_path and log.process_path ~= "") and log.process_path or nil
    local ou = (log.os_user and log.os_user ~= "") and log.os_user or nil
    local pf = (log.profile and log.profile ~= "") and log.profile or nil
    local same_path = (prev_pp ~= nil and pp ~= nil and prev_pp == pp)
    existing.process_path = pp
    existing.profile = pf
    existing.has_proc = true
    if pp then
      existing.last_process_path = pp
    end
    log.process_path = pp or ""
    log.profile = pf or ""
    if had_proc then
      if (prev_pp and pp and prev_pp ~= pp) or
         (prev_complete_pp and prev_complete_ou and pp and ou and (prev_complete_pp ~= pp or prev_complete_ou ~= ou)) or
         (prev_ou and ou and prev_ou ~= ou) or
         (prev_su and ou and prev_su ~= ou) then
        existing.partial = true
        log.partial = true
      end
      if ou then
        existing.os_user = ou
        existing.standalone_os_user = nil
        log.os_user = ou
        log._standalone_os_user = ""
      elseif same_path then
        -- Preserve paired (or prior standalone) os_user when a subsequent UID-only
        -- fragment repeats the exact same process_path (contract § 4.1).
        if existing.os_user then
          existing.standalone_os_user = nil
          log.os_user = existing.os_user
          log._standalone_os_user = ""
        elseif existing.standalone_os_user then
          log.os_user = ""
          log._standalone_os_user = existing.standalone_os_user
        else
          log.os_user = ""
          log._standalone_os_user = ""
        end
      else
        existing.os_user = nil
        existing.standalone_os_user = nil
        log.os_user = ""
        log._standalone_os_user = ""
      end
    elseif ou then
      if existing.standalone_os_user and existing.standalone_os_user ~= ou then
        existing.partial = true
        log.partial = true
      end
      existing.os_user = ou
      existing.standalone_os_user = nil
      log.os_user = ou
      log._standalone_os_user = ""
    else
      if existing.standalone_os_user then
        log._standalone_os_user = existing.standalone_os_user
      end
    end
    if pp and ou then
      existing.complete_process_path = pp
      existing.complete_os_user = ou
    end
  else
    if (not log.process_path or log.process_path == "") and existing.process_path then
      log.process_path = existing.process_path
    end
    if (not log.profile or log.profile == "") and existing.profile then
      log.profile = existing.profile
    end
    local su = (log._standalone_os_user and log._standalone_os_user ~= "") and log._standalone_os_user or nil
    local paired_ou = existing.os_user or (existing.complete_os_user and existing.process_path == existing.complete_process_path and existing.complete_os_user or nil)
    if su then
      if paired_ou then
        if su ~= paired_ou then
          existing.partial = true
          log.partial = true
        end
        log.os_user = paired_ou
        log._standalone_os_user = ""
      elseif existing.complete_os_user and su ~= existing.complete_os_user then
        existing.partial = true
        log.partial = true
        if existing.standalone_os_user then
          log._standalone_os_user = existing.standalone_os_user
        else
          existing.standalone_os_user = su
          log._standalone_os_user = su
        end
      elseif existing.standalone_os_user then
        if su ~= existing.standalone_os_user then
          existing.partial = true
          log.partial = true
        end
        log._standalone_os_user = existing.standalone_os_user
      else
        existing.standalone_os_user = su
        log._standalone_os_user = su
      end
    else
      if existing.os_user then
        log.os_user = existing.os_user
      elseif existing.standalone_os_user then
        log._standalone_os_user = existing.standalone_os_user
      end
    end
  end

  if log.partial == true then
    existing.partial = true
  end
  if existing.partial then
    log.partial = true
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
  -- currently in-flight connections, and advance conn_gen so any subsequent
  -- same-microsecond orphan or opener gets a fresh generation.
  if is_outbound then
    local done_gen = (existing.corr_gen or 0) + 1
    local prev_tracked = conn_gen_get(key)
    if prev_tracked and prev_tracked >= done_gen then
      done_gen = prev_tracked + 1
    end
    conn_gen_set(key, done_gen)
    conn_remove(existing)
    return nil
  end
  return existing
end

function process(event, emit)
  local log = event.log
  if not log then
    return
  end

  local kind = log._proxy_kind
  local scope = log._metric_source or ""
  local boot_id = log.boot_id or ""
  if kind == "dns_answer" then
    local ip = log._dns_ip
    local fqdn = log._dns_fqdn
    local ttl = tonumber(log._dns_ttl) or 300
    local ts_us = tonumber(log._dns_ts_us) or (tonumber(log._dns_ts_s) and (tonumber(log._dns_ts_s) * 1000000)) or (os.time() * 1000000)
    if ttl < 60 then
      ttl = 60
    elseif ttl > 3600 then
      ttl = 3600
    end
    local cache_key = make_dns_key(scope, boot_id, ip)
    if cache_key and fqdn then
      put(cache_key, fqdn, ts_us, ts_us + ttl * 1000000)
    end
    -- Raw DNS lines are dropped after updating the cache (contract § 5.2).
    return
  end

  if kind == "conn_line" or kind == "structured_conn" then
    local ts_s = tonumber(log._ts_s) or os.time()
    local raw_dst_ip = log.dst_ip
    if raw_dst_ip and raw_dst_ip ~= "" then
      log._dst_ip_canon = canon_ip(raw_dst_ip)
    end
    local corr_node = nil
    if kind == "conn_line" then
      corr_node = correlate_conn_line(log, ts_s)
      if log.dst_name and log.dst_name ~= "" and log.dst_port then
        log._dst_name_port = tostring(log.dst_port)
      else
        log._dst_name_port = nil
      end
    end
    local dst_ip = log.dst_ip
    local dst_name = log.dst_name
    local dst_ip_canon = log._dst_ip_canon or (dst_ip and canon_ip(dst_ip) or nil)
    if dst_ip_canon then
      log._dst_ip_canon = dst_ip_canon
    end
    -- DNS eligibility is evaluated at the connection opening instant (`_open_ts_us`,
    -- matching `_time`; contract § 5.2), never a later fragment timestamp, and carries
    -- `_dns_lookup_ip` so `finalize_conn.vrl` enforces equality with the selected `dst_ip`.
    local now_us = tonumber(log._open_ts_us) or tonumber(log._ts_us) or (ts_s * 1000000)
    if dst_ip_canon and (not dst_name or dst_name == "" or dst_name == "invalid.invalid") then
      if not log._dns_dst_name then
        local cache_key = make_dns_key(scope, boot_id, dst_ip_canon)
        local fqdn = cache_key and get(cache_key, now_us) or nil
        if fqdn then
          log._dns_dst_name = fqdn
          log._dns_lookup_ip = dst_ip_canon
        end
      end
    end
    if corr_node and log._dns_dst_name and log._dns_lookup_ip and not corr_node.dns_dst_name then
      if not corr_node.dst_ip_canon or corr_node.dst_ip_canon == log._dns_lookup_ip then
        corr_node.dns_dst_name = log._dns_dst_name
        corr_node.dns_lookup_ip = log._dns_lookup_ip
      end
    end
    emit(event)
  end
end
