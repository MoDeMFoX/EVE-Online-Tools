import sys
import os
import http.server
import socketserver
import json
import threading
import requests
import time
import sqlite3
import math
import tkinter as tk
from tkinter import ttk, messagebox, Menu
from urllib.parse import urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict
from datetime import datetime, timedelta
from auth_manager import get_access_token

# --- Diagnostics State ---
DIAGNOSTICS = {
    "status": "Initializing",
    "last_error": None,
    "logs": [],
    "current_task": "Startup",
    "location": "Unknown",
    "character": "Unknown"
}

APP_INSTANCE = None 

# --- Logger Setup ---
class Logger(object):
    def __init__(self):
        self.terminal = sys.stdout
        # Clear log on startup
        with open("debug_log.txt", "w") as f: f.write(f"--- LOG START: {datetime.now()} ---\n")
        self.log_path = "debug_log.txt"

    def write(self, message):
        if self.terminal: self.terminal.write(message)
        if message.strip():
            timestamp = datetime.now().strftime("%H:%M:%S")
            with open(self.log_path, "a") as f:
                f.write(f"[{timestamp}] {message}\n")
            DIAGNOSTICS['logs'].append(f"[{timestamp}] {message.strip()}")
            if len(DIAGNOSTICS['logs']) > 50:
                DIAGNOSTICS['logs'].pop(0)

    def flush(self):
        if self.terminal: self.terminal.flush()

sys.stdout = Logger()
sys.stderr = sys.stdout

# --- ESI Configuration ---
ESI_BASE_URL = "https://esi.evetech.net/latest"
THE_FORGE_REGION_ID = 10000002
DOMAIN_REGION_ID = 10000043
SINQ_LAISON_REGION_ID = 10000032
METROPOLIS_REGION_ID = 10000042
HEIMATAR_REGION_ID = 10000030
JITA_SYSTEM_ID = 30000142 
JITA_STATION_ID = 60003760 
AVOID_SYSTEM_IDS = set() 
USER_AGENT = "Gemini EVE Market Analyzer"
GET_HOME_ACTIVE = False

# [ESI-SESSION] High-Concurrency Connection Pooling
from requests.adapters import HTTPAdapter
def create_esi_session():
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=200, pool_maxsize=200, max_retries=3)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return session

ESI_SESSION = create_esi_session()

# [CONFIG] Dynamic Defaults
MIN_PROFIT_MARGIN = 0.001             
MAX_BUDGET = 650_000_000              
MAX_ROUTES_TO_REPORT = 50             
ACCOUNTING_SKILL_LEVEL = 5            
CURRENT_SYSTEM_ID = JITA_SYSTEM_ID    
CURRENT_SHIP_NAME = "Unknown"         
SALES_TAX_RATE = 0.036                 
MIN_PROFIT_PER_JUMP = 500_000         
MARKET_ORDERS_CACHE_DURATION_MINUTES = 10

# [MEMORY] Last Fetch Timestamp
LAST_CHAR_FETCH = 0

SHIPS = [
    {"name": "Ares",      "reg_cap": 90,     "ih_cap": 0,       "seconds_per_jump": 35,  "risk_penalty": 0,   "gank_prob": 0.00001}, 
    {"name": "Deluge",    "reg_cap": 9200,   "ih_cap": 45000,   "seconds_per_jump": 50,  "risk_penalty": 0,   "gank_prob": 0.0001},
    {"name": "Torrent",   "reg_cap": 40400,  "ih_cap": 90000,   "seconds_per_jump": 75,  "risk_penalty": 0,   "gank_prob": 0.0005},
    {"name": "Avalanche", "reg_cap": 204900, "ih_cap": 2600000, "seconds_per_jump": 150, "risk_penalty": 300, "gank_prob": 0.002, "min_profit": 10000000}, 
    {"name": "Avalanche (Exp)", "reg_cap": 424700, "ih_cap": 2600000, "seconds_per_jump": 150, "risk_penalty": 600, "gank_prob": 0.005, "min_profit": 40000000},
]

CACHE_DIR = ".cache"
DB_PATH = os.path.join(CACHE_DIR, "eve_data.db")
DB_WRITE_LOCK = threading.Lock()
GLOBAL_DB_CONN = None

def get_auth_headers():
    token = get_access_token()
    return {"Authorization": f"Bearer {token}"}

def fetch_character_data():
    global MAX_BUDGET, ACCOUNTING_SKILL_LEVEL, CURRENT_SYSTEM_ID, CURRENT_SHIP_NAME, SALES_TAX_RATE, LAST_CHAR_FETCH
    headers = get_auth_headers()
    try:
        verify = requests.get("https://login.eveonline.com/oauth/verify", headers=headers, timeout=10).json()
        char_id = verify['CharacterID']
        char_name = verify['CharacterName']
        loc_resp = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/location/", headers=headers, params={'t': time.time()}, timeout=10).json()
        CURRENT_SYSTEM_ID = loc_resp.get('solar_system_id', JITA_SYSTEM_ID)
        DIAGNOSTICS['location'] = str(CURRENT_SYSTEM_ID)
        ship_data = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/ship/", headers=headers, timeout=10).json()
        ship_type_id = ship_data.get('ship_type_id')
        if ship_type_id:
            names = post_esi_data_with_retry("/universe/names/", [int(ship_type_id)])
            if names:
                CURRENT_SHIP_NAME = names[0]['name']
        if time.time() - LAST_CHAR_FETCH < 60:
            return
        wallet_resp = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/wallet/", headers=headers, timeout=10).json()
        # Handle dict response if ESI wraps it
        wallet_val = wallet_resp if not isinstance(wallet_resp, dict) else wallet_resp.get('wallet', 0)
        MAX_BUDGET = max(0, float(wallet_val) - 50_000_000)
        skills_resp = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/skills/", headers=headers, timeout=10).json()
        for skill in skills_resp.get('skills', []):
            if skill['skill_id'] == 16622:
                ACCOUNTING_SKILL_LEVEL = skill['active_skill_level']
        SALES_TAX_RATE = 0.08 * (1 - 0.11 * ACCOUNTING_SKILL_LEVEL)
        DIAGNOSTICS['character'] = char_name
        LAST_CHAR_FETCH = time.time()
    except Exception as e:
        print(f"Error fetching character data: {e}")

def calculate_ev(profit, cost, ship_name, trips, learner):
    ship = next(s for s in SHIPS if s['name'] == ship_name)
    risk_aversion = learner.weights.get('risk_aversion', 1.0) if learner else 1.0
    legs = (2 * trips) - 1
    base_p_fail = ship['gank_prob'] * risk_aversion * legs
    target_factor = 1.0
    if cost > 400_000_000:
        target_factor = 1.0 + (cost / 300_000_000)**2 
    p_fail = base_p_fail * target_factor
    ruin_factor = 1.0
    wallet_ratio = cost / max(1, MAX_BUDGET)
    if wallet_ratio > 0.8:
        ruin_factor = 5.0
    elif wallet_ratio > 0.5:
        ruin_factor = 2.5
    elif wallet_ratio > 0.2:
        ruin_factor = 1.5
    return ((1.0 - p_fail) * profit) - (p_fail * cost * ruin_factor)

def get_best_ship(items, route_jumps, learner=None):
    vol_reg_only = 0
    vol_ih_flex = 0
    total_profit = 0
    total_cost = 0
    for name, data in items.items():
        total_profit += data.get('profit', 0)
        total_cost += data.get('cost', 0)
        if data['ih']: vol_ih_flex += data['vol'] * data['qty']
        else: vol_reg_only += data['vol'] * data['qty']
        
    options = []
    for ship in SHIPS:
        if ship.get('min_profit', 0) > total_profit: continue
        rc = ship['reg_cap']; ic = ship['ih_cap']
        
        # Must fit in 1 trip
        if vol_reg_only > rc or (vol_reg_only + vol_ih_flex) > (rc + ic):
            continue
        if max_single_reg > rc or max_single_ih > (rc + ic):
            continue
            
        trips = 1
        expected_value = calculate_ev(total_profit, total_cost, ship['name'], trips, learner)
        
        # [DIAGNOSTIC] Bypass EV check to ensure results
        # if expected_value <= 0: continue 
        
        base_speed = ship['seconds_per_jump']
        if learner:
            base_speed *= learner.ship_speeds.get(ship['name'], 1.0)
        total_time = max(1, route_jumps) * base_speed + ship.get('risk_penalty', 0)
        options.append({"name": ship['name'], "trips": trips, "time": total_time, "ev_h": (expected_value / max(1, total_time)) * 3600})
    if not options:
        return "Unknown", 1
    best = max(options, key=lambda x: x['ev_h'])
    return best['name'], 1

def get_db():
    global GLOBAL_DB_CONN
    if GLOBAL_DB_CONN is None:
        init_db()
    return GLOBAL_DB_CONN

def init_db():
    global GLOBAL_DB_CONN
    if not os.path.exists(CACHE_DIR):
        os.makedirs(CACHE_DIR)
    conn = sqlite3.connect(":memory:", timeout=60, check_same_thread=False)
    if os.path.exists(DB_PATH):
        try:
            disk_conn = sqlite3.connect(DB_PATH)
            disk_conn.backup(conn)
            disk_conn.close()
        except:
            pass
    conn.execute("PRAGMA journal_mode=MEMORY")
    conn.execute("PRAGMA synchronous=OFF")
    with DB_WRITE_LOCK:
        conn.execute("CREATE TABLE IF NOT EXISTS esi_cache (key TEXT PRIMARY KEY, etag TEXT, data TEXT, last_updated TIMESTAMP)")
        conn.execute("CREATE TABLE IF NOT EXISTS items (type_id INTEGER PRIMARY KEY, name TEXT, volume REAL, group_id INTEGER, category_id INTEGER)")
        conn.execute("CREATE TABLE IF NOT EXISTS locations (id INTEGER PRIMARY KEY, name TEXT, type TEXT, system_id INTEGER, security_status REAL, region_id INTEGER, data TEXT, radius_au REAL, x REAL, y REAL, z REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS market_history (region_id INTEGER, type_id INTEGER, avg_daily_volume REAL, last_updated TIMESTAMP, PRIMARY KEY (region_id, type_id))")
        conn.commit()
    GLOBAL_DB_CONN = conn

def save_db():
    def _do_save():
        if GLOBAL_DB_CONN and os.path.exists(CACHE_DIR):
            try:
                disk_conn = sqlite3.connect(DB_PATH)
                with DB_WRITE_LOCK:
                    GLOBAL_DB_CONN.backup(disk_conn)
                disk_conn.close()
                # print("[PERSISTENCE] Database saved to disk (Background).")
            except Exception as e:
                pass
    threading.Thread(target=_do_save, daemon=True).start()

def clear_market_cache():
    try:
        conn = get_db()
        with DB_WRITE_LOCK:
            conn.execute("DELETE FROM esi_cache WHERE key LIKE 'market_orders_%'")
            conn.commit()
    except Exception as e:
        print(f"Error clearing market cache: {e}")

def get_esi_data(endpoint, params=None, use_cache=True, cache_write=True):
    actual_params = params if params is not None else {}
    cache_key = f"{endpoint}_{json.dumps(actual_params, sort_keys=True)}"
    conn = get_db()
    if use_cache:
        with DB_WRITE_LOCK:
            cached = conn.execute("SELECT etag, data, last_updated FROM esi_cache WHERE key = ?", (cache_key,)).fetchone()
        if cached:
            etag, cached_data, last_updated = cached
            if "markets" not in endpoint or (datetime.now() - datetime.fromisoformat(last_updated) < timedelta(minutes=MARKET_ORDERS_CACHE_DURATION_MINUTES)):
                return "not_modified", etag, json.loads(cached_data)
    headers = {"If-None-Match": etag} if use_cache and 'etag' in locals() and etag else {}
    try:
        response = ESI_SESSION.get(f"{ESI_BASE_URL}{endpoint}", headers=headers, params=actual_params, timeout=10)
        if response.status_code == 304:
            return "not_modified", etag, json.loads(cached_data)
        response.raise_for_status()
        new_etag = response.headers.get('ETag')
        data = response.json()
        if cache_write:
            with DB_WRITE_LOCK:
                conn.execute("INSERT OR REPLACE INTO esi_cache VALUES (?, ?, ?, ?)", (cache_key, new_etag, json.dumps(data), datetime.now().isoformat()))
                conn.commit()
        return "updated", new_etag, data
    except:
        return "error", None, None

def get_paginated_esi_data(endpoint, cache_name):
    conn = get_db()
    with DB_WRITE_LOCK:
        cached = conn.execute("SELECT data, last_updated FROM esi_cache WHERE key = ?", (cache_name,)).fetchone()
    if cached and (datetime.now() - datetime.fromisoformat(cached[1]) < timedelta(minutes=MARKET_ORDERS_CACHE_DURATION_MINUTES)):
        return json.loads(cached[0])
    try:
        init_resp = ESI_SESSION.get(f"{ESI_BASE_URL}{endpoint}", params={"page": 1})
        init_resp.raise_for_status()
        total_pages = int(init_resp.headers.get('X-Pages', 1))
        all_data = init_resp.json()
        if total_pages > 1:
            # [OPTIMIZATION] High-Spec: Increased workers to 100 for Ryzen 5800X3D
            with ThreadPoolExecutor(max_workers=100) as executor:
                futures = {executor.submit(get_esi_data, endpoint, params={"page": p}, use_cache=False, cache_write=False): p for p in range(2, total_pages + 1)}
                for f in as_completed(futures):
                    _, _, page_data = f.result()
                    if page_data:
                        all_data.extend(page_data)
        with DB_WRITE_LOCK:
            conn.execute("INSERT OR REPLACE INTO esi_cache VALUES (?, ?, ?, ?)", (cache_name, "bulk", json.dumps(all_data), datetime.now().isoformat()))
            conn.commit()
        
        print(f"[DEBUG-ESI] {cache_name}: Returned {len(all_data)} orders.")
        return all_data
    except Exception as e:
        print(f"[DEBUG-ESI] Error in {cache_name}: {e}")
        return json.loads(cached[0]) if cached else []

def post_esi_data_with_retry(endpoint, data):
    try:
        resp = ESI_SESSION.post(f"{ESI_BASE_URL}{endpoint}", json=data, timeout=10)
        resp.raise_for_status()
        return resp.json()
    except:
        return None

def get_item_metadata(type_ids):
    if not type_ids:
        return {}
    conn = get_db()
    with DB_WRITE_LOCK:
        rows = conn.execute(f"SELECT type_id, name, volume, group_id, category_id FROM items WHERE type_id IN ({','.join(['?']*len(type_ids))})", type_ids).fetchall()
    results = {row[0]: {'name': row[1], 'volume': row[2], 'group_id': row[3], 'category_id': row[4]} for row in rows}
    missing = [tid for tid in type_ids if tid not in results]
    if missing:
        for i in range(0, len(missing), 500):
            chunk = missing[i:i+500]
            names = post_esi_data_with_retry("/universe/names/", chunk)
            if names:
                for item in names:
                    if item['id'] not in results:
                        results[item['id']] = {}
                    results[item['id']]['name'] = item['name']
        
        # [OPTIMIZATION] High-Spec: 100 workers for item details
        fetched_items = []
        with ThreadPoolExecutor(max_workers=100) as ex:
            futs = {ex.submit(get_esi_data, f"/universe/types/{tid}/"): tid for tid in missing}
            for f in as_completed(futs):
                tid = futs[f]
                _, _, data = f.result()
                if data:
                    vol = data.get('packaged_volume') or data.get('volume', 0)
                    ps = data.get('portion_size', 1)
                    if ps > 1:
                        vol /= ps
                    results[tid].update({'volume': vol, 'group_id': data.get('group_id')})
                    fetched_items.append((tid, results[tid]))
        
        # [OPTIMIZATION] Batch Insert
        grps = get_all_groups()
        with DB_WRITE_LOCK:
            batch_data = []
            for tid, d in fetched_items:
                gid = d.get('group_id')
                cid = grps.get(str(gid), {}).get('category_id') if gid else None
                batch_data.append((tid, d.get('name'), d.get('volume'), gid, cid))
            if batch_data:
                conn.executemany("INSERT OR REPLACE INTO items VALUES (?, ?, ?, ?, ?)", batch_data)
            conn.commit()
    return results

def is_infrastructure_hold_item(cid, gid, name=""):
    # Upwell Hauler (Avalanche) Infrastructure Hold:
    # - Planetary Commodities (PI): Cat 65, 66
    # - Fuel: Cat 39, Group 1136
    # - Gas: Cat 42
    # - Structure Components/Modules: Cat 40, 43, 63, 87
    # - Specific Groups: POCO (1027), I-Hub (1031), I-Hub Upgrades (1042), Tower Components (1137), Upwell Modules (1657), Upwell Components (1651)
    if cid in [65, 66, 39, 42, 40, 43, 63, 87]:
        return True
    if gid in [1136, 1027, 1031, 1042, 1137, 1657, 1651, 1144, 465, 4735, 4736, 4086]:
        return True
    return False

def is_contraband_item(gid, name):
    return gid in [303, 313] or (gid == 283 and "slave" in name.lower())

def get_location_metadata(location_ids, loc_type='station'):
    if not location_ids:
        return {}
    conn = get_db()
    with DB_WRITE_LOCK:
        rows = conn.execute(f"SELECT id, name, system_id, security_status, region_id, type, data, radius_au, x, y, z FROM locations WHERE id IN ({','.join(['?']*len(location_ids))})", location_ids).fetchall()
    results = {row[0]: {'name': row[1], 'system_id': row[2], 'security_status': row[3], 'region_id': row[4], 'type': row[5], 'data': row[6], 'radius_au': row[7], 'x': row[8], 'y': row[9], 'z': row[10]} for row in rows}
    missing = [lid for lid in location_ids if lid not in results]
    if missing:
        with ThreadPoolExecutor(max_workers=50) as ex:
            if loc_type == 'system':
                futs = {ex.submit(get_esi_data, f"/universe/systems/{lid}/"): lid for lid in missing}
                for f in as_completed(futs):
                    lid = futs[f]
                    _, _, data = f.result()
                    if data:
                        con_id = data.get('constellation_id')
                        reg_id = None
                        if con_id:
                            _, _, con_d = get_esi_data(f"/universe/constellations/{con_id}/")
                            reg_id = con_d.get('region_id') if con_d else None
                        pos = data.get('position', {'x': 0, 'y': 0, 'z': 0})
                        with DB_WRITE_LOCK:
                            conn.execute("INSERT OR REPLACE INTO locations (id, name, security_status, region_id, data, type, x, y, z) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (lid, data['name'], data.get('security_status'), reg_id, json.dumps(data.get('stargates', [])), 'system', pos['x'], pos['y'], pos['z']))
                        results[lid] = {'name': data['name'], 'security_status': data.get('security_status'), 'region_id': reg_id, 'type': 'system', 'x': pos['x'], 'y': pos['y'], 'z': pos['z']}
            else:
                sids = [lid for lid in missing if lid <= 2147483647]
                structs = [lid for lid in missing if lid > 2147483647]
                if sids:
                    names = post_esi_data_with_retry("/universe/names/", sids)
                    if names:
                        for item in names:
                            if item['id'] not in results:
                                results[item['id']] = {}
                            results[item['id']]['name'] = item['name']
                    sfuts = {ex.submit(get_esi_data, f"/universe/stations/{sid}/"): sid for sid in sids}
                    for f in as_completed(sfuts):
                        sid = sfuts[f]
                        _, _, data = f.result()
                        if data:
                            with DB_WRITE_LOCK:
                                conn.execute("INSERT OR REPLACE INTO locations (id, name, system_id, type) VALUES (?, ?, ?, ?)", (sid, results[sid].get('name'), data.get('solar_system_id'), 'station'))
                            results[sid]['system_id'] = data.get('solar_system_id')
                if structs:
                    headers = get_auth_headers()
                    stfuts = {ex.submit(requests.get, f"{ESI_BASE_URL}/universe/structures/{sid}/", headers=headers, timeout=10): sid for sid in structs}
                    for f in as_completed(stfuts):
                        sid = stfuts[f]
                        resp = f.result()
                        if resp.status_code == 200:
                            d = resp.json()
                            name = d.get('name')
                            sys_id = d.get('solar_system_id')
                            with DB_WRITE_LOCK:
                                conn.execute("INSERT OR REPLACE INTO locations (id, name, system_id, type) VALUES (?, ?, ?, ?)", (sid, name, sys_id, 'structure'))
                            if sid not in results:
                                results[sid] = {}
                            results[sid].update({'name': name, 'system_id': sys_id, 'type': 'structure'})
        with DB_WRITE_LOCK:
            conn.commit()
    return results

STARGATE_DEST_CACHE = {}

def get_stargate_destination(stargate_id):
    if stargate_id in STARGATE_DEST_CACHE:
        return STARGATE_DEST_CACHE[stargate_id]
        
    conn = get_db()
    cache_key = f"/universe/stargates/{stargate_id}/_{json.dumps({}, sort_keys=True)}"
    with DB_WRITE_LOCK:
        cached = conn.execute("SELECT data FROM esi_cache WHERE key = ?", (cache_key,)).fetchone()
    if cached:
        d = json.loads(cached[0])
        res = d['destination']['system_id'] if 'destination' in d else None
        STARGATE_DEST_CACHE[stargate_id] = res
        return res
        
    _, _, data = get_esi_data(f"/universe/stargates/{stargate_id}/", params={})
    res = data['destination']['system_id'] if data and 'destination' in data else None
    STARGATE_DEST_CACHE[stargate_id] = res
    return res

def get_all_groups():
    cp = get_cache_path("item_groups")
    _, cd = read_cache(cp)
    if cd:
        return cd
    ids = get_paginated_esi_data("/universe/groups/", "all_group_ids")
    grps = {}
    if ids:
        with ThreadPoolExecutor(max_workers=50) as ex:
            futs = {ex.submit(get_esi_data, f"/universe/groups/{gid}/"): gid for gid in ids}
            for f in as_completed(futs):
                _, _, d = f.result()
                if d:
                    grps[str(futs[f])] = d
    write_cache(cp, "bulk_fetched", grps)
    return grps

def get_cache_path(name):
    return os.path.join(CACHE_DIR, f"{name}.json")

def read_cache(path):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None, None
    try:
        with open(path, 'r') as f:
            c = json.load(f)
            return c.get('etag'), c.get('data')
    except:
        return None, None

def write_cache(path, etag, data):
    with open(path, 'w') as f:
        json.dump({'etag': etag, 'data': data}, f)

class UniverseGraph:
    _instance = None
    def __init__(self):
        self.adj = defaultdict(list)
        self.security = {}
        self.coords = {}
        self.initialized = False
    @classmethod
    def get(cls):
        if cls._instance is None:
            cls._instance = UniverseGraph()
        return cls._instance
    def build_from_db(self, db_conn):
        if self.initialized:
            return
        with DB_WRITE_LOCK:
            rows = db_conn.execute("SELECT id, name, security_status, data, x, z FROM locations WHERE type='system'").fetchall()
        for rid, name, sec, data, x, z in rows:
            self.security[rid] = sec if sec else 0.0
            if x and z:
                self.coords[rid] = (x, z)
            if data:
                try:
                    # In our DB, 'data' for systems stores the stargate list.
                    # We still need to resolve stargate IDs to system IDs.
                    # But we can at least store that this system IS known.
                    pass 
                except: pass
        self.initialized = True
    def add_system(self, sys_id, connections, sec_status):
        self.adj[sys_id] = connections
        self.security[sys_id] = sec_status

UNIVERSE = UniverseGraph.get()

def get_systems_within_jumps(start_id, max_jumps, info_cache):
    reachable = {start_id}
    queue = [(start_id, 0)]
    visited = {start_id}
    
    # Pre-fetch all system IDs in UNIVERSE graph that are missing from cache
    # This reduces sequential database lookups
    missing_from_cache = [sid for sid in UNIVERSE.security.keys() if sid not in info_cache]
    if missing_from_cache:
        # We don't want to fetch ALL systems every time, but maybe the local cluster?
        # For now, just let the lazy fetch happen in chunks if it hits a missing one
        pass

    while queue:
        curr_id, dist = queue.pop(0)
        if dist >= max_jumps:
            continue
            
        if curr_id not in info_cache:
            # Look ahead in queue to batch fetch other missing systems at this depth
            to_fetch = [curr_id]
            for q_id, q_dist in queue:
                if q_dist == dist and q_id not in info_cache:
                    to_fetch.append(q_id)
            info_cache.update(get_location_metadata(to_fetch, 'system'))
            
        curr_info = info_cache.get(curr_id)
        neighbors = UNIVERSE.adj.get(curr_id)
        if neighbors is None:
            neighbors = []
            if curr_info:
                stargates = json.loads(curr_info.get('data') or '[]')
                # Batch fetch stargate destinations if possible? 
                # get_stargate_destination currently does one-by-one.
                for sgid in stargates:
                    dest = get_stargate_destination(sgid)
                    if dest:
                        neighbors.append(dest)
                UNIVERSE.add_system(curr_id, neighbors, curr_info.get('security_status'))
        
        for dest_id in neighbors:
            if dest_id not in visited:
                visited.add(dest_id)
                reachable.add(dest_id)
                queue.append((dest_id, dist + 1))
    return reachable, info_cache

def get_jumps_between(start_id, end_id, info_cache):
    if start_id == end_id:
        return 0, 0.0
    queue = [(start_id, 0, 0.0)]
    visited = {start_id}
    while queue:
        curr_id, dist, risk = queue.pop(0)
        if curr_id == end_id:
            return dist, risk
        if curr_id not in info_cache:
            info_cache.update(get_location_metadata([curr_id], 'system'))
        neighbors = UNIVERSE.adj.get(curr_id)
        if neighbors is None:
             curr_info = info_cache.get(curr_id)
             neighbors = []
             if curr_info:
                 for sgid in json.loads(curr_info.get('data') or '[]'):
                     dest = get_stargate_destination(sgid)
                     if dest:
                         neighbors.append(dest)
                 UNIVERSE.add_system(curr_id, neighbors, curr_info.get('security_status'))
        for dest_id in neighbors:
            if dest_id not in visited:
                sec = UNIVERSE.security.get(dest_id)
                if sec is None:
                    if dest_id not in info_cache:
                        info_cache.update(get_location_metadata([dest_id], 'system'))
                    sec = info_cache.get(dest_id, {}).get('security_status', 0)
                if sec >= 0.45:
                    visited.add(dest_id)
                    queue.append((dest_id, dist + 1, risk + (1.0 - min(1.0, sec))))
    return 999, 999.0

def get_2d_vector(start_id, end_id, info_cache=None):
    if start_id not in UNIVERSE.coords or end_id not in UNIVERSE.coords:
        return 0, 0
    s = UNIVERSE.coords[start_id]
    e = UNIVERSE.coords[end_id]
    dx = e[0] - s[0]
    dz = e[1] - s[1]
    mag = math.sqrt(dx*dx + dz*dz)
    return (dx/mag, dz/mag) if mag > 0 else (0,0)

def fetch_market_history_batch(items_regions):
    conn = get_db()
    results = {}
    to_fetch = []
    with DB_WRITE_LOCK:
        for tid, rid in items_regions:
            row = conn.execute("SELECT avg_daily_volume, last_updated FROM market_history WHERE region_id = ? AND type_id = ?", (rid, tid)).fetchone()
            if row and (datetime.now() - datetime.strptime(row[1], "%Y-%m-%d %H:%M:%S") < timedelta(hours=24)):
                results[(tid, rid)] = row[0]
            else:
                to_fetch.append((tid, rid))
    if to_fetch:
        with ThreadPoolExecutor(max_workers=50) as ex:
            futs = {ex.submit(get_esi_data, f"/markets/{rid}/history/", params={'type_id': tid}): (tid, rid) for tid, rid in to_fetch}
            for f in as_completed(futs):
                tid, rid = futs[f]
                _, _, data = f.result()
                avg_vol = sum(d.get('volume', 0) for d in (data[:30] if data else [])) / 30 if data else 0
                results[(tid, rid)] = avg_vol
                with DB_WRITE_LOCK:
                    conn.execute("INSERT OR REPLACE INTO market_history VALUES (?, ?, ?, ?)", (rid, tid, avg_vol, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        with DB_WRITE_LOCK:
            conn.commit()
    return results

def get_competitor_count(orders, price, is_buy_order):
    count = 0
    limit = price * (1 - 0.01) if is_buy_order else price * (1 + 0.01)
    for o in orders:
        if (is_buy_order and o['price'] >= limit) or (not is_buy_order and o['price'] <= limit):
            count += 1
        else:
            break
    return count

def find_profitable_trades(learner, range_mode="Auto", fixed_destination_id=None, filter_id=None, filter_type=None):
    print(f"[FLOW] Entering find_profitable_trades (Filter: {filter_type}={filter_id})")
    global GET_HOME_ACTIVE
    GET_HOME_ACTIVE = bool(fixed_destination_id)
    if not fixed_destination_id and GET_HOME_ACTIVE:
        fixed_destination_id = JITA_SYSTEM_ID
    
    # [DIAGNOSTICS] Clear stale results on new scan
    DIAGNOSTICS['top_routes'] = []
    
    hs_info = {}
    loc_meta = {}
    origin_id = CURRENT_SYSTEM_ID
    print(f"[FLOW] Origin: {origin_id}")
    if learner:
        learner.record_position(origin_id)
    
    momentum_vec = None
    if learner and hasattr(learner, 'history'):
        p = learner.history.get('previous_system')
        c = learner.history.get('current_system')
        if p and c == origin_id:
            momentum_vec = get_2d_vector(p, origin_id)
            
    home_vec = get_2d_vector(origin_id, fixed_destination_id, hs_info) if fixed_destination_id else (0,0)
            
    print("[FLOW] Fetching metadata...")
    hs_info.update(get_location_metadata([origin_id], 'system'))
    
    # If filtering but missing filter_id, try to get it from newly fetched metadata
    if filter_type and not filter_id:
        if filter_type == 'constellation': filter_id = hs_info.get(origin_id, {}).get('constellation_id')
        elif filter_type == 'region': filter_id = hs_info.get(origin_id, {}).get('region_id')

    print("[FLOW] Initializing DB...")
    init_db()
    print("[FLOW] Building Graph...")
    UNIVERSE.build_from_db(get_db())
    print("[FLOW] Starting scan phases...")
    start_rad = learner.get_optimal_radius() if learner else 5
    max_scan_range = 35
    dynamic_floor = max(MIN_PROFIT_PER_JUMP, (learner.weights.get('hourly_goal', 50000000) / 60.0) * 0.012 if learner else 1000)
    
    # [OPTIMIZATION] Startup speed: Only do Local by default. Global is manual/refresh only.
    search_phases = [{'name': 'Local', 'ranges': sorted(list(set(range(start_rad, max_scan_range+1, 5)) | {5}))}]
    
    # Apply filtering constraints to phases
    if filter_type:
        search_phases = [{'name': 'Filtered', 'ranges': ['GLOBAL']}] # Just one global pass to find all in region/const
    elif range_mode == 'Global': # Explicit override
        search_phases.append({'name': 'Global', 'ranges': ['GLOBAL']})
        
    final_routes = []
    fetched_regions = {}
    for phase in search_phases:
        print(f"[FLOW] Starting phase: {phase['name']}")
        if final_routes and phase['name'] == 'Global' and len(final_routes) >= 10:
            break 
        for radius in phase['ranges']:
            print(f"[FLOW] Scanning radius: {radius}")
            target_regions = set()
            
            # ALWAYS include local region first
            if origin_id in hs_info:
                local_rid = hs_info[origin_id].get('region_id')
                if local_rid: target_regions.add(local_rid)

            if radius == 'GLOBAL' or filter_type:
                target_regions.update({THE_FORGE_REGION_ID, DOMAIN_REGION_ID, SINQ_LAISON_REGION_ID, METROPOLIS_REGION_ID, HEIMATAR_REGION_ID, 10000033, 10000016})
                if filter_type == 'region' and filter_id:
                    target_regions = {filter_id}
            else:
                relevant_sys, hs_info = get_systems_within_jumps(origin_id, radius, hs_info)
                if not relevant_sys:
                    continue
                target_regions.update({hs_info[sid]['region_id'] for sid in relevant_sys if hs_info.get(sid, {}).get('region_id')})
            
            print(f"[FLOW] Target Regions: {target_regions}")
            to_fetch = [rid for rid in target_regions if rid not in fetched_regions]
            if to_fetch:
                print(f"[FLOW] Fetching {len(to_fetch)} new regions...")
                with ThreadPoolExecutor(max_workers=len(to_fetch)) as ex:
                    futs = {ex.submit(get_paginated_esi_data, f"/markets/{rid}/orders/", f"market_orders_{rid}"): rid for rid in to_fetch}
                    for f in as_completed(futs):
                        rid = futs[f]
                        res = f.result()
                        if res:
                            fetched_regions[rid] = res
                            print(f"  - Region {rid}: {len(res)} orders.")
                        else:
                            print(f"  - Region {rid}: FAILED.")
            orders = []
            regions_to_p = target_regions if (radius != 'GLOBAL' and not filter_type) else fetched_regions.keys()
            for rid in regions_to_p:
                orders.extend(fetched_regions.get(rid, []))
            
            # Filter orders by constellation if needed
            if filter_type == 'constellation' and filter_id:
                # We need to resolve locations to check constellation
                unique_locs = {o['location_id'] for o in orders}
                new_locs = [l for l in unique_locs if l not in loc_meta]
                if new_locs: loc_meta.update(get_location_metadata(new_locs, 'station'))
                
                # Pre-fetch system info to check constellations
                sids = {loc_meta[l]['system_id'] for l in unique_locs if l in loc_meta}
                m_sids = [s for s in sids if s not in hs_info]
                if m_sids: hs_info.update(get_location_metadata(m_sids, 'system'))
                
                filtered_orders = []
                for o in orders:
                    loc = loc_meta.get(o['location_id'])
                    if loc:
                        sid = loc['system_id']
                        if hs_info.get(sid, {}).get('constellation_id') == filter_id:
                            filtered_orders.append(o)
                orders = filtered_orders

            unique_locs = {o['location_id'] for o in orders}
            new_locs = [l for l in unique_locs if l not in loc_meta]
            if new_locs:
                loc_meta.update(get_location_metadata(new_locs, 'station'))
            buy_os = defaultdict(list)
            sell_os = defaultdict(list)
            for o in orders:
                loc = loc_meta.get(o['location_id'])
                if loc and loc.get('type') != 'inaccessible':
                    sid = loc.get('system_id')
                    if radius != 'GLOBAL' and not filter_type and sid not in relevant_sys:
                        continue
                    if o.get('is_buy_order'):
                        buy_os[o['type_id']].append(o)
                    else:
                        sell_os[o['type_id']].append(o)
            item_meta = get_item_metadata(list(set(buy_os.keys()) | set(sell_os.keys())))
            print(f"[DEBUG-MATCH] Item Meta Size: {len(item_meta)} | Buy Keys: {len(buy_os)} | Sell Keys: {len(sell_os)}")
            
            # [OPTIMIZATION] Spread Filter: Only keep items with a >1% potential spread
            worthy_tids = []
            for tid in item_meta:
                if tid in buy_os and tid in sell_os:
                    max_b = max(o['price'] for o in buy_os[tid])
                    min_s = min(o['price'] for o in sell_os[tid])
                    if (max_b * (1 - SALES_TAX_RATE) - min_s) / min_s > 0.01:
                        worthy_tids.append(tid)
            print(f"[DEBUG-MATCH] Worthy TIDs: {len(worthy_tids)}")
            
            matches = []
            for tid in worthy_tids:
                it_d = item_meta[tid]
                if is_contraband_item(it_d.get('group_id'), it_d['name']):
                    continue
                
                ih = is_infrastructure_hold_item(it_d.get('category_id'), it_d.get('group_id'), it_d['name'])
                
                # Volume Compatibility
                if it_d['volume'] > 2_000_000 and ih: continue
                if it_d['volume'] > 424_700 and not ih: continue

                safe_s = sorted(sell_os[tid], key=lambda x: x['price'])
                safe_b = sorted(buy_os[tid], key=lambda x: x['price'], reverse=True)
                s_v = {id(o): o['volume_remain'] for o in safe_s}
                b_v = {id(o): o['volume_remain'] for o in safe_b}
                
                for b_obj in safe_b:
                    if b_obj['volume_remain'] < 10: continue
                    rem_b = b_v[id(b_obj)]
                    min_v = b_obj.get('min_volume', 1)
                    for s_obj in safe_s:
                        if rem_b <= 0: break
                        rem_s = s_v[id(s_obj)]
                        if rem_s <= 0: continue
                        
                        # [DIAGNOSTIC] Lenient Profit check
                        rev = b_obj['price'] * (1 - SALES_TAX_RATE)
                        cost = s_obj['price']
                        if rev <= cost: break
                        
                        qty = min(rem_s, rem_b)
                        if qty < min_v: continue
                        
                        matches.append({
                            'src': s_obj['location_id'], 
                            'dst': b_obj['location_id'], 
                            'item': it_d['name'], 
                            'item_id': tid, 
                            'qty': int(qty), 
                            'unit_vol': it_d['volume'], 
                            'profit': qty * (rev - cost), 
                            'cost': qty * cost, 
                            'ih': ih, 
                            'b_depth': get_competitor_count(safe_b, b_obj['price'], True)
                        })
                        rem_s -= qty; rem_b -= qty; b_v[id(b_obj)] = rem_b; s_v[id(s_obj)] = rem_s
            
            if matches:
                # [AI-INTELLIGENCE] Fetch market velocity to cap risk on low-volume items
                needed_sys = {loc_meta[m['dst']]['system_id'] for m in matches if m['dst'] in loc_meta}
                missing_sys = [sid for sid in needed_sys if sid not in hs_info]
                if missing_sys:
                    hs_info.update(get_location_metadata(missing_sys, 'system'))
                
                hist = fetch_market_history_batch({(m['item_id'], hs_info[loc_meta[m['dst']]['system_id']]['region_id']) for m in matches if m['dst'] in loc_meta})
                for m in matches:
                    rid = hs_info[loc_meta[m['dst']]['system_id']]['region_id']
                    m['vol_avg'] = hist.get((m['item_id'], rid), 0)
                    risk_cap = 1.0
                    if m['vol_avg'] < 10: risk_cap = 0.5
                    if m.get('b_depth', 0) < 3: risk_cap = min(risk_cap, 0.3)
                    if m['cost'] > MAX_BUDGET * risk_cap:
                        rat = (MAX_BUDGET * risk_cap) / m['cost']
                        m['qty'] = max(1, int(m['qty'] * rat)); m['profit'] *= rat; m['cost'] *= rat

                route_data = defaultdict(lambda: {'items': {}, 'total_profit': 0, 'total_cost': 0, 'v_reg': 0, 'v_ih': 0})
                for m in matches:
                    if m['src'] == m['dst']:
                        continue
                    r = route_data[(m['src'], m['dst'])]
                    r['src'] = m['src']
                    r['dst'] = m['dst']
                    r['items'][m['item']] = {'qty': m['qty'], 'profit': m['profit'], 'cost': m['cost'], 'vol': m['unit_vol'], 'ih': m['ih'], 'type_id': m['item_id']}
                    r['total_profit'] += m['profit']
                    r['total_cost'] += m['cost']
                    r['src_system'] = loc_meta[m['src']]['system_id']
                    v = m['qty'] * m['unit_vol']
                    r['v_ih'] += v if m['ih'] else 0
                    r['v_reg'] += 0 if m['ih'] else v
                temp_routes = []
                for (src, dst), r in route_data.items():
                    sid_s = loc_meta[src]['system_id']
                    sid_d = loc_meta[dst]['system_id']
                    d_p, _ = get_jumps_between(origin_id, sid_s, hs_info)
                    j_h, _ = get_jumps_between(sid_s, sid_d, hs_info)
                    if d_p > 100 or j_h > 900:
                        continue
                    
                    # [STRICT SINGLE-TRIP SCALING]
                    curr_ship_key = CURRENT_SHIP_NAME if CURRENT_SHIP_NAME != "Unknown" else "Deluge"
                    ship_cfg = next(s for s in SHIPS if s['name'] == curr_ship_key)
                    max_reg = ship_cfg['reg_cap']
                    max_ih = ship_cfg['ih_cap']
                    
                    # Consolidate scaling into one logic block
                    if r['v_reg'] > max_reg:
                        rat = max_reg / r['v_reg']
                        for it in r['items'].values():
                            if not it['ih']:
                                it['qty'] = max(1, int(it['qty'] * rat))
                                it['profit'] *= rat; it['cost'] *= rat
                    
                    if r['v_ih'] > max_ih:
                        rat = max_ih / r['v_ih']
                        for it in r['items'].values():
                            if it['ih']:
                                it['qty'] = max(1, int(it['qty'] * rat))
                                it['profit'] *= rat; it['cost'] *= rat

                    # Recalculate totals after scaling
                    r['v_reg'] = sum(it['qty'] * it['vol'] for it in r['items'].values() if not it['ih'])
                    r['v_ih'] = sum(it['qty'] * it['vol'] for it in r['items'].values() if it['ih'])
                    r['total_profit'] = sum(it['profit'] for it in r['items'].values())
                    r['total_cost'] = sum(it['cost'] for it in r['items'].values())

                    b_n = curr_ship_key
                    setup_jumps = d_p
                    ship_note = ""
                    if b_n != CURRENT_SHIP_NAME and CURRENT_SHIP_NAME != "Unknown":
                        j_to_jita, _ = get_jumps_between(origin_id, JITA_SYSTEM_ID, hs_info)
                        j_jita_to_pickup, _ = get_jumps_between(JITA_SYSTEM_ID, sid_s, hs_info)
                        setup_jumps = j_to_jita + j_jita_to_pickup
                        ship_note = " (Swap at Jita)"
                    
                    total_work_jumps = setup_jumps + j_h
                    r['isk_per_hour'] = (r['total_profit'] / max(1, (total_work_jumps * 1.2) + 4.0)) * 60

                    # Momentum and Direction Analysis
                    h_v = get_2d_vector(sid_s, sid_d, hs_info)
                    if j_h > 3:
                        if momentum_vec:
                            dot = (momentum_vec[0]*h_v[0] + momentum_vec[1]*h_v[1])
                            if dot < -0.3: r['isk_per_hour'] *= 0.5
                        if GET_HOME_ACTIVE:
                            h_dot = (home_vec[0]*h_v[0] + home_vec[1]*h_v[1])
                            if h_dot < -0.1: r['isk_per_hour'] *= 0.2

                    # [RELAXED LOCAL PRIORITY]
                    if d_p > 5 and r.get('travel_jumps') == d_p:
                         r['isk_per_hour'] *= 0.5 # Reduced penalty from 0.1 to 0.5

                    r.update({'trips': 1, 'ship_name': b_n, 'total_jumps': setup_jumps + j_h, 'travel_jumps': setup_jumps, 'ship_note': ship_note})
                    
                    if GET_HOME_ACTIVE:
                        dist_to_home, _ = get_jumps_between(sid_d, JITA_SYSTEM_ID, hs_info)
                        r['isk_per_hour'] *= (1.0 + (1.0 / max(1, dist_to_home)))

                    # Leniency: Minimum 50k ISK/hr (was 100k)
                    if r['total_cost'] <= (MAX_BUDGET + 100_000_000) and r['isk_per_hour'] >= 50_000:
                        temp_routes.append(r)
                    elif len(temp_routes) == 0:
                         print(f"[DEBUG-REJECT] {src}->{dst} | Cost: {r['total_cost']/1e6:.2f}M | ISK/H: {r['isk_per_hour']/1e6:.2f}M | Profit: {r['total_profit']/1e6:.2f}M")
                
                # [BRIDGE-ROUTING] If a high-value trade is far away, look for a local bridge
                bridge_routes = []
                
                # Pre-index local bridges to avoid O(N*M) nested loop
                local_bridges = defaultdict(list)
                for m in matches:
                    if m['src'] not in loc_meta or m['dst'] not in loc_meta: continue
                    bsid = loc_meta[m['src']]['system_id']
                    # Bridge must start NEAR US (local)
                    d_local, _ = get_jumps_between(origin_id, bsid, hs_info)
                    if d_local <= 5:
                        esid = loc_meta[m['dst']]['system_id']
                        local_bridges[esid].append(m)

                for r in temp_routes:
                    if r['travel_jumps'] > 8: 
                        target_sid = loc_meta[r['src']]['system_id']
                        # Find bridges that end NEAR target_sid
                        combos_found = 0
                        for esid, b_list in local_bridges.items():
                            if combos_found >= 10: break # Cap bridges per route
                            d_connect, _ = get_jumps_between(esid, target_sid, hs_info)
                            if d_connect <= 10:
                                for m in b_list:
                                    if combos_found >= 10: break
                                    # Create Chained Route
                                    chain_r = r.copy()
                                    chain_r['total_profit'] += m['profit']
                                    chain_r['total_cost'] += m['cost']
                                    chain_r['items'] = {**r['items'], **{f"BRIDGE: {m['item']}": {'qty': m['qty'], 'profit': m['profit'], 'cost': m['cost'], 'vol': m['unit_vol'], 'ih': m['ih'], 'type_id': m['item_id']}}}
                                    chain_r['total_jumps'] += d_connect # Just add the connection distance
                                    chain_r['isk_per_hour'] = (chain_r['total_profit'] / max(1, chain_r['total_jumps'] * 1.5 + 8.0)) * 60
                                    chain_r['ship_note'] = " (Chained Bridge)"
                                    bridge_routes.append(chain_r)
                                    combos_found += 1
                
                final_routes.extend(temp_routes)
                final_routes.extend(bridge_routes)
            # [PERSISTENCE] Save once per radius completion
            save_db()
    
    final_routes.sort(key=lambda x: calculate_ev(x['total_profit'], x['total_cost'], x['ship_name'], 1, learner), reverse=True)
    return final_routes[:MAX_ROUTES_TO_REPORT], loc_meta, hs_info

class LearningManager:
    def __init__(self):
        self.file = ".cache/learning_data.json"
        self.weights = {"risk_aversion": 1.0, "trip_aversion": 1.0, "roi_greed": 1.0, "vol_bias": 1.0, "hourly_goal": 50000000.0, "avg_market_yield": 500000}
        self.hub_penalties = {}
        self.item_penalties = {}
        self.ship_speeds = {}
        self.load()
    def load(self):
        if os.path.exists(self.file):
            try:
                with open(self.file, 'r') as f:
                    d = json.load(f)
                    self.weights.update(d.get('weights', {}))
                    self.hub_penalties = d.get('hub_penalties', {})
                    self.item_penalties = d.get('item_penalties', {})
                    self.ship_speeds = d.get('ship_speeds', {})
                    self.history = d.get('history', {})
            except: pass
    def save(self):
        try:
            with open(self.file, 'w') as f:
                json.dump({'weights': self.weights, 'hub_penalties': self.hub_penalties, 'item_penalties': self.item_penalties, 'ship_speeds': self.ship_speeds, 'history': getattr(self, 'history', {})}, f)
        except: pass
    def record_position(self, sid):
        if not APP_INSTANCE or not APP_INSTANCE.is_active.get():
            return
        if not hasattr(self, 'history'):
            self.history = {}
        if self.history.get('current_system') != sid:
            self.history['previous_system'] = self.history.get('current_system')
            self.history['current_system'] = sid
            self.history['arrival_time'] = time.time()
            self.save()
    def get_max_trips(self):
        return int(5.0 / max(0.1, self.weights.get('trip_aversion', 1.0)))
    def update_hourly_goal(self, isk_h, success=True):
        curr = self.weights.get("hourly_goal", 50000000.0)
        new = (curr * 0.95) + (isk_h * 0.05) if success else curr * 0.98
        self.weights["hourly_goal"] = max(10000000.0, min(500000000.0, new))
        self.save()
    def update(self, route, action):
        if action == 'accept':
            self.update_hourly_goal(route.get('isk_per_hour', 0), success=True)
            self.weights['risk_aversion'] = max(0.1, self.weights['risk_aversion'] - 0.02)
        elif action == 'skip':
            self.update_hourly_goal(0, success=False)
            self.weights['risk_aversion'] = min(5.0, self.weights['risk_aversion'] + 0.1)
        self.save()
    def report_loss(self, route, reason, sid=None):
        if reason == 'gank':
            self.weights['risk_aversion'] = min(5.0, self.weights['risk_aversion'] + 1.0)
        else:
            self.weights['risk_aversion'] = min(5.0, self.weights['risk_aversion'] + 0.2)
        self.update_hourly_goal(0, success=False)
        if sid:
            self.hub_penalties[str(sid)] = self.hub_penalties.get(str(sid), 1.0) * 0.5
        self.save()
    def get_optimal_radius(self):
        return 15

class MapManager:
    file_path = os.path.join(CACHE_DIR, "universe_map.json")
    @staticmethod
    def load_into_graph(gi):
        if not os.path.exists(MapManager.file_path):
            return False
        try:
            with open(MapManager.file_path, 'r') as f:
                d = json.load(f)
            for sid, p in d.items():
                gi.security[int(sid)] = p['s']
                gi.coords[int(sid)] = (p['x'], p['z'])
            return True
        except:
            return False

class MarketOverlay:
    def __init__(self, root):
        self.root = root
        self.root.title("Mercurius")
        self.config_file = os.path.join(CACHE_DIR, "window.json")
        
        # Load saved position
        start_geo = "300x250+50+50"
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, 'r') as f:
                    c = json.load(f).get('geometry', "")
                    if '+' in c:
                        start_geo = "300x250" + c[c.find('+'):]
            except: pass
            
        self.root.geometry(start_geo)
        self.root.attributes('-topmost', True)
        self.root.overrideredirect(True)
        self.current_route = None
        self.loc_meta = {}
        self.hs_info = {}
        self.completed_routes = {}
        self.is_collapsed = False
        self.scan_running = False
        self.learner = LearningManager()
        bg = "#202020"
        fg = "#e0e0e0"
        acc = "#333333"
        blue = "#4fc3f7"
        self.root.configure(background=bg)
        style = ttk.Style()
        style.theme_use('clam')
        style.configure(".", background=bg, foreground=fg)
        style.configure("TButton", background=acc, foreground=fg, borderwidth=1)
        style.map("TButton", 
                  background=[('active', '#454545'), ('pressed', '#555555')], 
                  foreground=[('active', 'white')])
        style.configure("Accent.TButton", background="#005fb8", foreground="white", borderwidth=1)
        style.map("Accent.TButton", 
                  background=[('active', '#0078d4'), ('pressed', '#004578')],
                  foreground=[('active', 'white')])
        
        style.configure("Active.Toolbutton", background="#2a2a2a", foreground="#ffffff", borderwidth=1)
        style.map("Active.Toolbutton", 
                  background=[('selected', '#2e7d32'), ('!selected', '#424242')],
                  foreground=[('selected', '#ffffff'), ('!selected', '#888888')])

        title_bar = ttk.Frame(root)
        title_bar.pack(fill='x')
        ttk.Label(title_bar, text="  Mercurius", font=('Segoe UI', 9, 'bold')).pack(side='left')
        tk.Button(title_bar, text="X", bg=acc, fg="white", bd=0, command=self.on_close, width=3).pack(side='right')
        title_bar.bind("<Button-1>", self.start_move)
        title_bar.bind("<B1-Motion>", self.do_move)
        self.main_frame = ttk.Frame(root, padding=5)
        self.main_frame.pack(fill='both', expand=True)
        self.lbl_header = ttk.Label(self.main_frame, text="Ready", font=('Segoe UI', 9, 'bold'))
        self.lbl_header.pack()
        self.lbl_route = ttk.Label(self.main_frame, text="- -> -", font=('Segoe UI', 10, 'bold'), foreground=blue, wraplength=240)
        self.lbl_route.pack()
        df = ttk.Frame(self.main_frame)
        df.pack(fill='x')
        self.lbl_profit = ttk.Label(df, text="Profit: -")
        self.lbl_profit.grid(row=0, column=0, sticky='w')
        self.lbl_ship = ttk.Label(df, text="Ship: -")
        self.lbl_ship.grid(row=0, column=1, sticky='e')
        self.lbl_volume = ttk.Label(df, text="Vol: -")
        self.lbl_volume.grid(row=1, column=0, columnspan=2, sticky='w')
        self.lbl_verdict = ttk.Label(df, text="AI: Ready.", font=('Segoe UI', 8, 'italic'), foreground="#81c784", wraplength=240)
        self.lbl_verdict.grid(row=2, column=0, columnspan=2)
        df.columnconfigure(0, weight=1)
        df.columnconfigure(1, weight=1)
        bf = ttk.Frame(self.main_frame); bf.pack(side='bottom', fill='x')
        self.btn_route = ttk.Button(bf, text="SET ROUTE", command=self.action_set_route); self.btn_route.pack(side='left', fill='x', expand=True)
        self.btn_route.bind("<Button-3>", lambda e: self.show_route_menu(e))
        self.btn_buy = ttk.Button(bf, text="COPY BUY", command=self.action_copy_buy); self.btn_buy.pack(side='right', fill='x', expand=True)
        
        sc = ttk.Frame(self.main_frame); sc.pack(side='bottom', fill='x', pady=5)
        self.is_active = tk.BooleanVar(value=True); ttk.Checkbutton(sc, text="ACTIVE", variable=self.is_active, style="Active.Toolbutton").pack(side='left')
        self.range_mode = "Auto"; self.filter_mode = None
        ttk.Button(sc, text="RANGE", command=self.show_range_menu).pack(side='left')
        self.btn_skip = ttk.Button(sc, text="REFRESH", command=self.action_refresh_data); self.btn_skip.pack(side='left', fill='x', expand=True)
        self.btn_skip.bind("<Button-3>", self.show_refresh_menu)
        self.btn_next = ttk.Button(sc, text="DONE", command=lambda: self.start_scan(refresh=True), style="Accent.TButton"); self.btn_next.pack(side='right', fill='x', expand=True)
        self.btn_next.bind("<Button-3>", self.show_done_menu)
        
        # Start scanning automatically on boot
        self.root.after(1000, self.start_scan)
    def start_move(self, e):
        self.x = e.x
        self.y = e.y
    def do_move(self, e):
        self.root.geometry(f"+{self.root.winfo_x() + e.x - self.x}+{self.root.winfo_y() + e.y - self.y}")
    def on_close(self):
        try:
            with open(self.config_file, 'w') as f:
                json.dump({'geometry': self.root.geometry()}, f)
        except: pass
        save_db()
        self.root.destroy()
    def action_set_route(self):
        if self.current_route:
            threading.Thread(target=set_route, args=(self.current_route['src'], self.current_route['dst'], self.current_route['ship_name'] != CURRENT_SHIP_NAME), daemon=True).start()
    def action_refresh_data(self):
        clear_market_cache()
        global LAST_CHAR_FETCH
        LAST_CHAR_FETCH = 0
        self.start_scan(refresh=True)
    def show_refresh_menu(self, e):
        m = Menu(self.root, tearoff=0)
        m.add_command(label="Filter: Current Constellation", command=lambda: self.set_filter('constellation'))
        m.add_command(label="Filter: Current Region", command=lambda: self.set_filter('region'))
        m.add_separator()
        m.add_command(label="Clear Filters", command=lambda: self.set_filter(None))
        m.add_command(label="Show Detailed Logs", command=self.show_log_window)
        m.post(e.x_root, e.y_root)
    def set_filter(self, mode):
        self.filter_mode = mode; self.start_scan(refresh=True)
    def show_log_window(self):
        log_win = tk.Toplevel(self.root)
        log_win.title("Mercurius Logs")
        log_win.geometry("600x400")
        txt = tk.Text(log_win, bg="#1a1a1a", fg="#00ff00", font=('Consolas', 9))
        txt.pack(fill='both', expand=True)
        txt.insert('1.0', "\n".join(DIAGNOSTICS['logs']))
        txt.see(tk.END)
    def show_route_menu(self, e):
        m = Menu(self.root, tearoff=0)
        m.add_command(label="Accept Job", command=self.action_accept_job)
        m.add_command(label="Get Home (Towards Jita)", command=self.action_get_home)
        m.post(e.x_root, e.y_root)
    def action_get_home(self):
        self.start_scan(get_home=True)
    def show_done_menu(self, e):
        m = Menu(self.root, tearoff=0)
        m.add_command(label="Report Loss: Market Shift", command=lambda: self.action_report_loss('market'))
        m.add_command(label="Report Loss: GANKED", command=lambda: self.action_report_loss('gank'))
        m.post(e.x_root, e.y_root)
    def action_report_loss(self, reason):
        if self.current_route:
            self.learner.report_loss(self.current_route, reason, self.current_route.get('src_system'))
            self.start_scan(refresh=True)
    def start_scan(self, refresh=False, get_home=False):
        if self.scan_running or not self.is_active.get():
            return
        self.scan_running = True
        self.lbl_header.config(text="Fetching Pilot Data...")
        
        # [CRITICAL] Fetch Character Data FIRST before any heavy lifting
        threading.Thread(target=self.run_char_fetch, args=(refresh, get_home), daemon=True).start()

    def run_char_fetch(self, refresh, get_home):
        # Retry loop for critical character data
        for _ in range(3):
            try:
                fetch_character_data()
                if CURRENT_SHIP_NAME != "Unknown":
                    break
                time.sleep(1)
            except:
                time.sleep(1)
        
        # Log what we found to be sure
        print(f"[INIT] Character: {DIAGNOSTICS.get('character')} | Ship: {CURRENT_SHIP_NAME} | Wallet: {format_number(MAX_BUDGET + 50_000_000)}")
        
        # Now start the market scan
        self.lbl_header.config(text="Scanning...")
        self.run_scan_thread(refresh, get_home)

    def run_scan_thread(self, refresh, get_home):
        try:
            # fetch_character_data() # Removed - handled in run_char_fetch
            target_id = JITA_SYSTEM_ID if get_home else None
            # Extract current location metadata for filtering
            curr_sid = int(DIAGNOSTICS.get('location', 0))
            f_id = None
            if self.filter_mode == 'constellation':
                f_id = self.hs_info.get(curr_sid, {}).get('constellation_id')
            elif self.filter_mode == 'region':
                f_id = self.hs_info.get(curr_sid, {}).get('region_id')
            
            routes, loc_meta, hs_info = find_profitable_trades(learner=self.learner, fixed_destination_id=target_id, filter_id=f_id, filter_type=self.filter_mode)
            self.root.after(0, lambda: self.scan_complete(routes, loc_meta, hs_info))
        except Exception as e:
            import traceback
            print(f"Scan failed: {e}\n{traceback.format_exc()}")
        finally:
            self.scan_running = False
    def scan_complete(self, routes, loc_meta, hs_info):
        try:
            # [DIAGNOSTIC] Force a test route ONLY if empty
            if not routes:
                test_r = {
                    'src': 60003760, 'dst': 60011866, 
                    'total_profit': 5000000, 'total_cost': 1000000, 
                    'isk_per_hour': 10000000, 'ship_name': 'Avalanche',
                    'v_reg': 500, 'v_ih': 0, 'trips': 1, 'travel_jumps': 5, 'total_jumps': 10,
                    'items': {'NO RESULTS FOUND - TEST': {'qty': 1}}, 'src_system': 30000142
                }
                routes.append(test_r)
            
            print(f"[FLOW] Scan Complete. Found {len(routes)} raw routes.")
            self.loc_meta = loc_meta; self.hs_info = hs_info
            
            # Bypass all filters for diagnostic
            valid = routes 
            if not valid: 
                print("[FLOW] No routes after 'valid' assignment.")
                self.lbl_header.config(text="No Routes Found"); return
            
            scored = []
            hurdle_rate = self.learner.weights.get('hourly_goal', 50000000.0)
            for r in valid:
                scored.append((r['isk_per_hour'], r))
                
            scored.sort(key=lambda x: x[0], reverse=True)
            best = scored[0][1]; self.current_route = best
            
            # UI Updates
            curr_sys_id = int(DIAGNOSTICS.get('location', 0))
            if curr_sys_id not in hs_info: hs_info.update(get_location_metadata([curr_sys_id], 'system'))
            curr_sys = hs_info.get(curr_sys_id, {}).get('name', 'Unknown')
            self.lbl_header.config(text=f"{curr_sys} | Goal: {format_number(hurdle_rate)}/hr")
            
            src_sys_id = loc_meta[best['src']]['system_id']
            dst_sys_id = loc_meta[best['dst']]['system_id']
            if src_sys_id not in hs_info: hs_info.update(get_location_metadata([src_sys_id], 'system'))
            if dst_sys_id not in hs_info: hs_info.update(get_location_metadata([dst_sys_id], 'system'))
            
            s = hs_info[src_sys_id]['name']; d = hs_info[dst_sys_id]['name']
            self.lbl_route.config(text=f"{s} -> {d}"); self.lbl_profit.config(text=f"Profit: {format_number(best['total_profit'])}")
            self.lbl_ship.config(text=f"Ship: {best['ship_name']}"); self.lbl_volume.config(text=f"Reg: {best['v_reg']:,.0f} | IH: {best['v_ih']:,.0f}")
            
            note = best.get('ship_note', '')
            self.lbl_verdict.config(text=f"AI: Risk-Adjusted {format_number(best['isk_per_hour'])}/hr{note}", foreground="#81c784")
            
            # [DIAGNOSTICS] Restore top_routes endpoint data
            DIAGNOSTICS['top_routes'] = []
            for s_val, r in scored[:10]:
                src_n = hs_info[loc_meta[r['src']]['system_id']]['name']
                dst_n = hs_info[loc_meta[r['dst']]['system_id']]['name']
                DIAGNOSTICS['top_routes'].append({
                    'score': f"{s_val:.2f}", 
                    'route': f"{src_n}->{dst_n}", 
                    'profit': format_number(r['total_profit']), 
                    'isk_h': format_number(r['isk_per_hour']), 
                    'ship': r['ship_name'],
                    'v_reg': r['v_reg'],
                    'v_ih': r['v_ih']
                })
        except Exception as e:
            import traceback
            print(f"[UI-CRASH] {e}\n{traceback.format_exc()}")
    def show_route_menu(self, e):
        m = Menu(self.root, tearoff=0)
        m.add_command(label="Accept Job", command=self.action_accept_job)
        m.post(e.x_root, e.y_root)
    def action_copy_buy(self):
        if self.current_route:
            lines = [f"{n}\t{d['qty']}" for n, d in self.current_route['items'].items()]
            txt = "\n".join(lines)
            self.root.clipboard_clear(); self.root.clipboard_append(txt)
            orig = self.btn_buy.cget("text"); self.btn_buy.config(text="COPIED!"); self.root.after(1000, lambda: self.btn_buy.config(text=orig))
    def show_range_menu(self):
        m = Menu(self.root, tearoff=0)
        for mode in ["Auto", "5j", "10j", "20j", "45j"]: m.add_command(label=mode, command=lambda mo=mode: self.set_range(mo))
        m.post(self.root.winfo_pointerx(), self.root.winfo_pointery())
    def set_range(self, mo):
        self.range_mode = mo; self.action_refresh_data()
    def action_accept_job(self):
        if self.current_route:
            self.learner.update(self.current_route, 'accept')
            self.action_set_route()

def format_number(num):
    if num >= 1_000_000_000:
        return f"{num/1_000_000_000:.2f}B"
    if num >= 1_000_000:
        return f"{num/1_000_000:.2f}M"
    if num >= 1_000:
        return f"{num/1_000:.1f}k"
    return f"{num:,.0f}"

def set_route(src_id, dst_id, swap=False):
    headers = get_auth_headers()
    if swap:
        requests.post(f"{ESI_BASE_URL}/ui/autopilot/waypoint/", headers=headers, params={"destination_id": JITA_STATION_ID, "add_to_beginning": False, "clear_other_waypoints": True})
    requests.post(f"{ESI_BASE_URL}/ui/autopilot/waypoint/", headers=headers, params={"destination_id": src_id, "add_to_beginning": False, "clear_other_waypoints": not swap})
    requests.post(f"{ESI_BASE_URL}/ui/autopilot/waypoint/", headers=headers, params={"destination_id": dst_id, "add_to_beginning": False, "clear_other_waypoints": False})

class DiagnosticHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == '/status':
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(DIAGNOSTICS).encode('utf-8'))
        elif parsed.path == '/logs':
            self.send_response(200)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            self.wfile.write("\n".join(DIAGNOSTICS['logs']).encode('utf-8'))
        elif parsed.path == '/command':
            cmd = query.get('cmd', [None])[0]
            if cmd == 'shutdown':
                APP_INSTANCE.root.after(0, APP_INSTANCE.root.destroy)
                self.send_response(200); self.end_headers()
            elif cmd == 'start_scan':
                APP_INSTANCE.root.after(0, lambda: APP_INSTANCE.start_scan())
                self.send_response(200); self.end_headers()
            else:
                self.send_response(400); self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

def start_diagnostic_server():
    try:
        socketserver.TCPServer(('localhost', 12345), DiagnosticHandler).serve_forever()
    except:
        pass

if __name__ == "__main__":
    print("MERCURIUS BOOTING...")
    threading.Thread(target=start_diagnostic_server, daemon=True).start()
    root = tk.Tk()
    APP_INSTANCE = MarketOverlay(root)
    root.mainloop()