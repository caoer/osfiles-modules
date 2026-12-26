-- Per-run monotonic sequence tagger for Vector (modules/obs/contract.md § 3, § 4.13, § 6.1).
-- Sits immediately downstream of outbound_guard.ok and upstream of sinks.store so:
--   1. Rejected events never consume a ship_seq.
--   2. Every shipped event carries (ship_run, ship_seq) with O(#streams) constant memory.
--   3. Every hb carries ship_seqs = [{stream, ship_run, last_seq, oldest_time?}, ...] snapshot,
--      where oldest_time is the minimum _time among rows of that stream numbered since the
--      previous heartbeat of this ship_run (omitted when zero rows were numbered since then).
--   4. A shipper restart generates a new ship_run UUID and starts counters at 1;
--      unacknowledged events re-read from checkpoints keep their identical event_id.

local function generate_run_id()
  local f = io.open("/proc/sys/kernel/random/uuid", "r")
  if f then
    local id = f:read("*l")
    f:close()
    if type(id) == "string" then
      id = id:lower():gsub("%s+", "")
      if id:match("^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$") then
        return id
      end
    end
  end
  error("ship_seq.lua: failed to read UUID from /proc/sys/kernel/random/uuid")
end

-- Normalize RFC 3339 UTC Z timestamp to fixed 9-digit fractional seconds so
-- lexicographical order equals exact chronological order across mixed precisions.
local function utc_sort_key(ts)
  if type(ts) ~= "string" then
    return nil
  end
  local base, frac = ts:match("^(%d%d%d%d%-%d%d%-%d%dT%d%d:%d%d:%d%d)(%.?%d*)Z$")
  if not base or frac == "." then
    return nil
  end
  local digits = frac:sub(2)
  return base .. "." .. (digits .. "000000000"):sub(1, 9)
end

local SHIP_RUN = generate_run_id()
local seqs = {}
local oldest_times = {}

function process(event, emit)
  local log = event.log
  if not log then
    return
  end

  local stream = log.stream
  if type(stream) ~= "string" or stream == "" then
    emit(event)
    return
  end

  local next_seq = (seqs[stream] or 0) + 1
  seqs[stream] = next_seq
  log.ship_run = SHIP_RUN
  log.ship_seq = next_seq

  local ts_raw = log._time
  local ts_key = utc_sort_key(ts_raw)
  if ts_key then
    local cur = oldest_times[stream]
    if not cur or ts_key < cur.key then
      oldest_times[stream] = { key = ts_key, raw = ts_raw }
    end
  end

  if stream == "hb" then
    local names = {}
    for s, _ in pairs(seqs) do
      table.insert(names, s)
    end
    table.sort(names)
    local out = {}
    for _, s in ipairs(names) do
      local entry = {
        stream = s,
        ship_run = SHIP_RUN,
        last_seq = seqs[s],
      }
      if oldest_times[s] then
        entry.oldest_time = oldest_times[s].raw
      end
      table.insert(out, entry)
    end
    log.ship_seqs = out
    oldest_times = {}
  end

  emit(event)
end
