local urlparse = require("socket.url")
local http = require("socket.http")
local https = require("ssl.https")
local cjson = require("cjson")
local htmlEntities = require("htmlEntities")

local item_dir = os.getenv("item_dir")
local warc_file_base = os.getenv("warc_file_base")
local item_map_raw = os.getenv("item_map") or "{}"
local ok_map, item_map = pcall(cjson.decode, item_map_raw)
if not ok_map or type(item_map) ~= "table" then
  item_map = {}
end

local item_type = nil
local item_value = nil
local item_name = nil

local downloaded = {}
local addedtolist = {}
local abortgrab = false
local killgrab = false
local bad_items = {}
local retry_url = false
local tries = 0

local discovered_outlinks = {}

local function is_internal_host(host)
  if not host or host == "" then
    return true
  end
  host = string.lower(host)
  return host == "atwiki.jp" or string.match(host, "%.atwiki%.jp$")
end

local function extract_outlinks(text)
  if not text or text == "" then
    return
  end
  for u in string.gmatch(text, "https?://[^%s<>\"')%]]+") do
    u = string.gsub(u, [=[[%)%.,;:!%?'" ]+$]=], "")
    local host = string.match(u, "^https?://([^/:]+)")
    if host and not is_internal_host(host) then
      discovered_outlinks[u] = true
    end
  end
end
local current_wiki_id = nil
local url_item = {}
local aborted_items = {}
local url_tries = {}

local SKIP_SEGMENTS = {
  "/pedit/", "/editx/", "/editxx/", "/backupx/", "/diffx/",
  "/attach_backup/", "/child/", "/chmod/", "/chkind/", "/renamex/",
  "/copy", "/copy2/", "/upload", "/areaedit/", "/preview",
  "/page_operate_history/", "/search", "/tagsearch", "/random_page"
}

abort_item = function(item)
  if not item then
    item = item_name
  end
  if item then
    aborted_items[item] = true
    if item == item_name then
      abortgrab = true
    end
    if not bad_items[item] then
      io.stdout:write("Aborting item " .. tostring(item) .. ".\n")
      io.stdout:flush()
      bad_items[item] = true
    end
  end
end

read_file = function(file)
  if file then
    local f = io.open(file, "rb")
    if not f then
      return nil
    end
    local data = f:read("*all")
    f:close()
    return data
  end
  return nil
end

processed = function(url)
  return downloaded[url] or addedtolist[url] or false
end

local function normalize_url(raw, base_url)
  if not raw or raw == "" then
    return nil
  end
  local u = htmlEntities.decode(raw:match("^%s*(.-)%s*$"))
  if string.sub(u, 1, 2) == "//" then
    u = "https:" .. u
  elseif string.sub(u, 1, 1) == "/" then
    u = urlparse.absolute(base_url or "https://w.atwiki.jp", u)
  elseif not string.match(u, "^https?://") then
    return nil
  end
  u = string.gsub(u, "#.*$", "")
  u = string.gsub(u, "^(https?://)www%d+%.atwiki%.jp", "%1w.atwiki.jp")
  return u
end

local function should_skip_path(u)
  for _, seg in ipairs(SKIP_SEGMENTS) do
    if string.find(u, seg, 1, true) then
      return true
    end
  end
  return false
end

find_item = function(url)
  local raw = item_map[url]
  if not raw and string.sub(url, 1, 12) == "item-name://" then
    raw = string.sub(url, 13)
  end
  if raw then
    local wid, pid = string.match(raw, "^page:([A-Za-z0-9_%-]+):(top)$")
    if wid and pid then
      return {["type"] = "page", ["wiki_id"] = wid, ["value"] = wid .. ":" .. pid, ["raw"] = raw}
    end
    wid, pid = string.match(raw, "^page:([A-Za-z0-9_%-]+):(%d+)$")
    if wid and pid then
      return {["type"] = "page", ["wiki_id"] = wid, ["value"] = wid .. ":" .. pid, ["raw"] = raw}
    end
    wid = string.match(raw, "^wiki:([A-Za-z0-9_%-]+)$")
    if wid then
      return {["type"] = "wiki", ["wiki_id"] = wid, ["value"] = wid, ["raw"] = raw}
    end
    wid, pid = string.match(raw, "^https?://[^/]+/([A-Za-z0-9_%-]+)/pages/(%d+)%.html")
    if wid and pid then
      return {["type"] = "page", ["wiki_id"] = wid, ["value"] = wid .. ":" .. pid, ["raw"] = raw}
    end
    wid = string.match(raw, "^https?://[^/]+/([A-Za-z0-9_%-]+)/?$")
    if wid then
      return {["type"] = "wiki", ["wiki_id"] = wid, ["value"] = wid, ["raw"] = raw}
    end
  end
  -- See newsmth: redirect attribution must run for every URL in a batch.
  local wid, pid = string.match(url, "^https?://[%w%-%.]*atwiki%.jp/([A-Za-z0-9_%-]+)/pages/(%d+)%.html")
  if wid and pid then
    return {["type"] = "page", ["wiki_id"] = wid, ["value"] = wid .. ":" .. pid, ["raw"] = "page:" .. wid .. ":" .. pid}
  end
  wid = string.match(url, "^https?://[%w%-%.]*atwiki%.jp/([A-Za-z0-9_%-]+)/?$")
  if wid then
    return {["type"] = "wiki", ["wiki_id"] = wid, ["value"] = wid, ["raw"] = "wiki:" .. wid}
  end
  return nil
end

set_item = function(url)
  if url_item[url] then
    local owner = url_item[url]
    if owner ~= item_name then
      item_name = owner
      abortgrab = (aborted_items[owner] == true)
    end
    return
  end
  local found = find_item(url)
  if found then
    item_type = found["type"]
    item_value = found["value"]
    current_wiki_id = found["wiki_id"]
    url_item[url] = found["raw"]
    if found["raw"] ~= item_name then
      retry_url = false
      tries = 0
      item_name = found["raw"]
      abortgrab = (aborted_items[item_name] == true)
      print("Archiving item " .. item_name)
    end
  end
end

allowed = function(url, parenturl, wid)
  if not url or string.match(url, "^mailto:") or string.match(url, "^javascript:") then
    return false
  end
  local host, path = string.match(url, "^https?://([^/:]+)(.*)$")
  if not host then
    return false
  end
  host = string.lower(host)
  if host == "login.atwiki.jp" or should_skip_path(path or "") then
    return false
  end
  local wiki_id = wid
  if not wiki_id and parenturl then
    wiki_id = string.match(parenturl, "^https?://w%.atwiki%.jp/([A-Za-z0-9_%-]+)")
  end
  if not wiki_id then
    wiki_id = current_wiki_id
  end
  if host == "img.atwiki.jp" and wiki_id then
    return string.sub(path, 1, #wiki_id + 2) == "/" .. wiki_id .. "/"
  end
  if host == "w.atwiki.jp" and wiki_id then
    if string.sub(path, 1, #wiki_id + 2) == "/" .. wiki_id .. "/" then
      return true
    end
    if string.sub(path, 1, 14) == "/common/_skin/" then
      return true
    end
  end
  return false
end

wget.callbacks.download_child_p = function(urlpos, parent, depth, start_url_parsed, iri, verdict, reason)
  return false
end

wget.callbacks.get_urls = function(file, url, is_css, iri)
  local urls = {}
  downloaded[url] = true
  local owner = url_item[url] or item_name
  local wid = string.match(url, "^https?://w%.atwiki%.jp/([A-Za-z0-9_%-]+)") or current_wiki_id
  if (owner and aborted_items[owner]) or not wid then
    return urls
  end

  local html = read_file(file)
  if not html or #html == 0 then
    return urls
  end

  local seen = {}
  local function queue_url(u)
    if not u or seen[u] or processed(u) then
      return
    end
    seen[u] = true
    addedtolist[u] = true
    url_item[u] = owner
    table.insert(urls, {url = u})
  end

  local root_url = "https://w.atwiki.jp/" .. wid .. "/"
  local list_url = "https://w.atwiki.jp/" .. wid .. "/list"

  if url == root_url or url == "https://w.atwiki.jp/" .. wid then
    queue_url("https://w.atwiki.jp/" .. wid .. "/rss10.xml")
    queue_url("https://w.atwiki.jp/" .. wid .. "/taglist")
    queue_url(list_url)
  end

  if url == list_url then
    local last_pp = 1
    for pp in string.gmatch(html, "%?pp=(%d+)") do
      local n = tonumber(pp)
      if n and n > last_pp then
        last_pp = n
      end
    end
    if last_pp > 100 then
      last_pp = 100
    end
    for p = 2, last_pp do
      queue_url(list_url .. "?pp=" .. tostring(p))
    end
  end

  -- Harvest wiki-hosted CSS/images/pub/attach assets and outlinks
  local is_html_page = string.match(url, "%.html$") or url == root_url or url == "https://w.atwiki.jp/" .. wid
  if is_html_page then
    extract_outlinks(html)
    for raw in string.gmatch(html, '[sS][rR][cC]=["\']([^"\']+)["\']') do
      local u = normalize_url(raw, url)
      if u and allowed(u, url, wid) then
        queue_url(u)
      end
    end
    for raw in string.gmatch(html, '[hH][rR][eE][fF]=["\']([^"\']+)["\']') do
      local u = normalize_url(raw, url)
      if u then
        local host, path = string.match(u, "^https?://([^/:]+)(.*)$")
        if host then
          host = string.lower(host)
          local is_asset = (host == "img.atwiki.jp" and string.sub(path, 1, #wid + 2) == "/" .. wid .. "/")
            or (host == "w.atwiki.jp" and (
              string.sub(path, 1, #wid + 6) == "/" .. wid .. "/pub/"
              or string.sub(path, 1, #wid + 9) == "/" .. wid .. "/attach/"
              or string.sub(path, 1, 14) == "/common/_skin/"
            ))
          if is_asset and not should_skip_path(path) then
            queue_url(u)
          end
        end
      end
    end
  end

  return urls
end

wget.callbacks.write_to_warc = function(url, http_stat)
  local status_code = http_stat["statcode"]
  local url_str = url["url"]
  set_item(url_str)
  local owner = url_item[url_str] or item_name
  if not owner then
    abort_item()
    return false
  end
  if aborted_items[owner] then
    return false
  end

  if status_code == 404 or status_code == 410 then
    retry_url = false
    return false
  end
  if status_code == 429 or status_code >= 500 or status_code == 0 then
    retry_url = true
    return false
  end
  if status_code == 401 or status_code == 403 or string.match(url_str, "^https?://login%.atwiki%.jp") then
    retry_url = false
    return true
  end
  if status_code ~= 200 then
    return false
  end

  retry_url = false
  url_tries[url_str] = 0
  return true
end

wget.callbacks.httploop_result = function(url, err, http_stat)
  local status_code = http_stat["statcode"]
  local url_str = url["url"]
  if killgrab then
    return wget.actions.ABORT
  end
  if string.sub(url_str, 1, 12) == "item-name://" then
    set_item(url_str)
    return wget.actions.EXIT
  end
  set_item(url_str)
  local owner = url_item[url_str] or item_name
  if owner and aborted_items[owner] then
    abort_item(owner)
    return wget.actions.EXIT
  end
  if retry_url or status_code == 0 or status_code == 429 or status_code >= 500 then
    retry_url = false
    local t = (url_tries[url_str] or 0) + 1
    url_tries[url_str] = t
    tries = t
    if t > 5 then
      url_tries[url_str] = 0
      tries = 0
      abort_item(owner)
      return wget.actions.EXIT
    end
    local sleep_time = math.max(2, math.random(
      math.floor(math.pow(2, t - 0.5)),
      math.floor(math.pow(2, t))
    ))
    os.execute("sleep " .. sleep_time)
    return wget.actions.CONTINUE
  end
  downloaded[url_str] = true
  url_tries[url_str] = 0
  tries = 0
  return wget.actions.NOTHING
end

wget.callbacks.finish = function(start_time, end_time, wall_time, numurls, total_downloaded_bytes, total_multi_items)
  local bad_items_file = item_dir .. "/" .. warc_file_base .. "_bad-items.txt"
  local f = io.open(bad_items_file, "w")
  if f then
    for k, _ in pairs(bad_items) do
      f:write(k .. "\n")
    end
    f:close()
  end

  local urls_key = os.getenv("URLS_BACKFEED_KEY")
  if not urls_key or urls_key == "" then urls_key = os.getenv("ATWIKI_URLS_BACKFEED_KEY") end
  if urls_key and urls_key ~= "" then
    local payload = nil
    local count = 0
    for item, _ in pairs(discovered_outlinks) do
      payload = payload and (payload .. "\0" .. item) or item
      count = count + 1
      if count == 1000 then
        https.request("https://legacy-api.arpa.li/backfeed/legacy/" .. urls_key, payload .. "\0")
        payload = nil
        count = 0
      end
    end
    if payload then
      https.request("https://legacy-api.arpa.li/backfeed/legacy/" .. urls_key, payload .. "\0")
    end
  end
end

wget.callbacks.before_exit = function(exit_status, exit_status_string)
  if killgrab then
    return wget.exits.IO_FAIL
  end
  return exit_status
end
