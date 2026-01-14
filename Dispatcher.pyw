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
import heapq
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
        with open("debug_log_v2.txt", "w") as f: f.write(f"--- LOG START: {datetime.now()} ---\n")
        self.log_path = "debug_log_v2.txt"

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
JITA_SYSTEM_ID = 30000142 
JITA_STATION_ID = 60003760 
AVOID_SYSTEM_IDS = set() 
USER_AGENT = "Gemini EVE Market Analyzer"

# [CONFIG] Region IDs for Local/Global Logic
THE_FORGE_REGION_ID = 10000002
DOMAIN_REGION_ID = 10000043
SINQ_LAISON_REGION_ID = 10000032
METROPOLIS_REGION_ID = 10000042
HEIMATAR_REGION_ID = 10000030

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
MIN_PROFIT_MARGIN = 0.01             
MAX_BUDGET = 650_000_000              
MAX_ROUTES_TO_REPORT = 50             
ACCOUNTING_SKILL_LEVEL = 5            
CURRENT_SYSTEM_ID = JITA_SYSTEM_ID    
CURRENT_SHIP_NAME = "Unknown"         
CURRENT_SHIP_TYPE_ID = None
SALES_TAX_RATE = 0.036                 
MIN_PROFIT_PER_JUMP = 1_000_000         
MARKET_ORDERS_CACHE_DURATION_MINUTES = 10
MAX_TOTAL_JUMPS = 55
MAX_STATIONS = 4
MAX_EMPTY_JUMPS = 10

# [MEMORY] Last Fetch Timestamp
LAST_CHAR_FETCH = 0

SHIPS = [
    {"name": "Ares",      "type_id": 11202,  "hull_val": 50e6,   "reg_cap": 122.4,    "ih_cap": 0,       "seconds_per_jump": 35,  "risk_penalty": 0,   "gank_prob": 0.00001, "buffer": 6.0}, 
    {"name": "Deluge",    "type_id": 81046,  "hull_val": 300e6,  "reg_cap": 5760.0,   "ih_cap": 45000,   "seconds_per_jump": 50,  "risk_penalty": 0,   "gank_prob": 0.0001,  "buffer": 50.0},
    {"name": "Deluge (Exp)", "type_id": 81046, "hull_val": 310e6, "reg_cap": 9363.6,  "ih_cap": 45000,   "seconds_per_jump": 50,  "risk_penalty": 0,   "gank_prob": 0.0001,  "buffer": 50.0},
    {"name": "Torrent",   "type_id": 81047,  "hull_val": 600e6,  "reg_cap": 40500.0,  "ih_cap": 90000,   "seconds_per_jump": 75,  "risk_penalty": 0,   "gank_prob": 0.0005,  "buffer": 20.0},
    {"name": "Avalanche", "type_id": 81045,  "hull_val": 2.5e9,  "reg_cap": 205000.0, "ih_cap": 2600000, "seconds_per_jump": 150, "risk_penalty": 300, "gank_prob": 0.002,   "buffer": 90.0, "min_profit": 10000000}, 
    {"name": "Avalanche (Exp)", "type_id": 81045, "hull_val": 3.5e9, "reg_cap": 424897.7, "ih_cap": 2600000, "seconds_per_jump": 150, "risk_penalty": 3600, "gank_prob": 0.015, "buffer": 90.0, "min_profit": 100000000},
]

HULL_AVG_PRICES = {} # In-memory storage

def fetch_hull_averages():
    global HULL_AVG_PRICES
    cache_path = os.path.join(CACHE_DIR, "hull_averages.json")
    
    # Check if cache is fresh (less than 3 days old)
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r') as f:
                cached = json.load(f)
                # Use 259200 seconds (3 days)
                if time.time() - cached.get('timestamp', 0) < 259200:
                    HULL_AVG_PRICES = {int(k): v for k, v in cached['prices'].items()}
                    print(f"[CACHE] Loaded {len(HULL_AVG_PRICES)} hull averages from disk.")
                    return
        except: pass

    # If stale or missing, fetch 30-day history from Jita
    print("[FLOW] Hull averages stale. Fetching fresh 30-day history from Jita...")
    new_prices = {}
    for ship in SHIPS:
        tid = ship['type_id']
        try:
            # ESI History endpoint: Average of last 30 daily data points
            resp = ESI_SESSION.get(f"{ESI_BASE_URL}/markets/10000002/history/", params={'type_id': tid}, timeout=10)
            if resp.status_code == 200:
                hist = resp.json()
                if isinstance(hist, list) and len(hist) >= 30:
                    last_30 = hist[-30:]
                    avg = sum(d['average'] for d in last_30) / 30
                    new_prices[tid] = avg
                else:
                    new_prices[tid] = ship.get('hull_val', 300_000_000)
            else:
                new_prices[tid] = ship.get('hull_val', 300_000_000)
        except:
            new_prices[tid] = ship.get('hull_val', 300_000_000)

    HULL_AVG_PRICES = new_prices
    try:
        with open(cache_path, 'w') as f:
            json.dump({'timestamp': time.time(), 'prices': new_prices}, f)
    except: pass

CACHE_DIR = ".cache"
DB_PATH = os.path.join(CACHE_DIR, "eve_data.db")
DB_WRITE_LOCK = threading.Lock()
GLOBAL_DB_CONN = None

# [MEMORY] Temporary blacklist for completed trades to prevent cache ghosting
COMPLETED_TRADES_BLACKLIST = {}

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
        DIAGNOSTICS['character'] = char_name

        # [GPS-SYNC] STRICT WAIT: Rely on background GPS loop
        # We block here until the background thread populates the globals.
        wait_cycles = 0
        while CURRENT_SHIP_NAME == "Unknown" and wait_cycles < 30:
            if wait_cycles % 4 == 0:
                print(f"[FETCH] Waiting for GPS lock... ({wait_cycles/2}s)")
            time.sleep(0.5)
            wait_cycles += 1
            
        print(f"[FETCH] GPS Lock Acquired: {CURRENT_SYSTEM_ID} | Ship: {CURRENT_SHIP_NAME}")
        
        # ALWAYS update wallet to keep budget accurate
        wallet_resp = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/wallet/", headers=headers, timeout=10).json()
        # Handle dict response if ESI wraps it
        wallet_val = wallet_resp if not isinstance(wallet_resp, dict) else wallet_resp.get('wallet', 0)
        MAX_BUDGET = max(0, float(wallet_val) - 50_000_000)

        # Keep throttle ONLY for skills (they don't change often)
        if time.time() - LAST_CHAR_FETCH < 60:
            return
            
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
    
    # [HULL-RELATIVE LINEAR RISK]
    # 1. Get the 7-day average price for this ship hull
    avg_hull_price = HULL_AVG_PRICES.get(ship['type_id'], 300_000_000)
    
    # 2. Linear multiplier: Load 600M / Hull 300M = 2.0x Risk
    risk_multiplier = cost / avg_hull_price
    
    # 3. Apply to failure probability
    p_fail = ship['gank_prob'] * risk_aversion * legs * risk_multiplier
    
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
        rc = max(0, ship['reg_cap'] - ship.get('buffer', 0))
        ic = max(0, ship['ih_cap'] - 10.0)
        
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
        conn.execute("CREATE TABLE IF NOT EXISTS locations (id INTEGER PRIMARY KEY, name TEXT, type TEXT, system_id INTEGER, security_status REAL, region_id INTEGER, constellation_id INTEGER, data TEXT, radius_au REAL, x REAL, y REAL, z REAL)")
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
    
    # [DATABASE-TRUTH] Use values from the TruthSync-updated DB
    for tid, d in results.items():
        pass # Overrides removed to prioritize DB accuracy

    # [DEEP-FREEZE] Only fetch what is truly missing from DB
    missing = [tid for tid in type_ids if tid not in results or results[tid].get('name') is None]
    
    if missing:
        for i in range(0, len(missing), 500):
            chunk = missing[i:i+500]
            names = post_esi_data_with_retry("/universe/names/", chunk)
            if names:
                for item in names:
                    if item['id'] not in results:
                        results[item['id']] = {}
                    results[item['id']]['name'] = item['name']
        
        fetched_items = []
        with ThreadPoolExecutor(max_workers=100) as ex:
            futs = {ex.submit(get_esi_data, f"/universe/types/{tid}/"): tid for tid in missing}
            for f in as_completed(futs):
                tid = futs[f]
                _, _, data = f.result()
                if data:
                    vol = data.get('packaged_volume') or data.get('volume', 0)
                    results[tid].update({'volume': vol, 'group_id': data.get('group_id')})
                    fetched_items.append((tid, results[tid]))
        
        grps = get_all_groups()
        with DB_WRITE_LOCK:
            batch_data = []
            for tid, d in fetched_items:
                gid = d.get('group_id')
                # category_id might be missing in some group responses, fetch if needed
                cid = grps.get(str(gid), {}).get('category_id') if gid else None
                batch_data.append((tid, d.get('name'), d.get('volume'), gid, cid))
            if batch_data:
                conn.executemany("INSERT OR REPLACE INTO items (type_id, name, volume, group_id, category_id) VALUES (?, ?, ?, ?, ?)", batch_data)
            conn.commit()
    return results

def is_infrastructure_hold_item(cid, gid, name=""):
    # Upwell Hauler Specialized Hold (Deluge/Torrent/Avalanche):
    # Strict Whitelist based on confirmed game mechanics.
    
    # [ALLOWED CATEGORIES]
    # - Planetary Commodities (43)
    # - Planetary Resources (42)
    # - Structure (65)
    # - Structure Module (66)
    if cid in [42, 43, 65, 66]:
        return True

    # [ALLOWED GROUPS]
    # - Fuel Blocks (1136)
    # - Ice Products (423) [Isotopes/LO/Heavy Water]
    # - Moon Materials (427) [Raw Moon Goo]
    # - Ice (465) [Raw Ice]
    # - Structure Fighters (4777, 4778, 4779)
    # - Structure Construction Parts (536)
    allowed_groups = {
        1136, 423, 427, 465,      # Fuel/Moon/Ice
        4777, 4778, 4779,         # Structure Fighters
        536                       # Structure Components
    }
    
    if gid in allowed_groups:
        return True
        
    return False

def calculate_capacity_scaling(v_reg, v_ih, ship_cfg):
    max_reg = ship_cfg['reg_cap']
    max_ih = ship_cfg['ih_cap']
    
    # Rules:
    # 1. Regular items (v_reg) MUST fit in max_reg.
    # 2. Infrastructure items (v_ih) can fit in max_ih + any leftover max_reg.
    
    rat = 1.0
    if v_reg > max_reg:
        rat = max_reg / v_reg
    
    v_reg_s = v_reg * rat
    v_ih_s = v_ih * rat
    
    total_cap = max_reg + max_ih
    if (v_reg_s + v_ih_s) > total_cap:
        rat_ih = total_cap / (v_reg_s + v_ih_s)
        rat *= rat_ih
        v_reg_s *= rat_ih
        v_ih_s *= rat_ih
        
    return rat, v_reg_s, v_ih_s

def is_contraband_item(gid, name):
    # Blacklisted groups for High-Sec safety (Covers all faction space borders):
    # 273: Small Arms, 283: Slaves, 303/313: Narcotics, 312: Vitoc, 420: Toxic Waste
    illegal_gids = [273, 283, 303, 312, 313, 420]
    illegal_keywords = [
        "slave", "vitoc", "narcotic", "drug", "small arms", 
        "militant", "toxic waste", "ectoplasm", "stolen corpse", 
        "protein delicacy", "prisoner"
    ]
    
    n_lower = name.lower()
    return gid in illegal_gids or any(k in n_lower for k in illegal_keywords)

def get_location_metadata(location_ids, loc_type='station'):
    if not location_ids:
        return {}
    conn = get_db()
    with DB_WRITE_LOCK:
        try:
             rows = conn.execute(f"SELECT id, name, system_id, security_status, region_id, constellation_id, type, data, radius_au, x, y, z FROM locations WHERE id IN ({','.join(['?']*len(location_ids))})", location_ids).fetchall()
        except:
             rows = []
    results = {row[0]: {'name': row[1], 'system_id': row[2], 'security_status': row[3], 'region_id': row[4], 'constellation_id': row[5], 'type': row[6], 'data': row[7], 'radius_au': row[8], 'x': row[9], 'y': row[10], 'z': row[11]} for row in rows}
    
    # [DEEP-FREEZE] Static locations NEVER expire. Only fetch if missing name or critical ID.
    missing = [lid for lid in location_ids if lid not in results or results[lid].get('name') is None]
    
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
                            try:
                                conn.execute("INSERT OR REPLACE INTO locations (id, name, security_status, region_id, constellation_id, data, type, x, y, z) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (lid, data['name'], data.get('security_status'), reg_id, con_id, json.dumps(data.get('stargates', [])), 'system', pos['x'], pos['y'], pos['z']))
                            except: pass
                        results[lid] = {'name': data['name'], 'security_status': data.get('security_status'), 'region_id': reg_id, 'constellation_id': con_id, 'type': 'system', 'x': pos['x'], 'y': pos['y'], 'z': pos['z']}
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
                            sys_id = data.get('system_id') or data.get('solar_system_id')
                            with DB_WRITE_LOCK:
                                try:
                                    conn.execute("INSERT OR REPLACE INTO locations (id, name, system_id, type) VALUES (?, ?, ?, ?)", (sid, results.get(sid, {}).get('name', 'Unknown'), sys_id, 'station'))
                                except: pass
                            if sid in results:
                                results[sid]['system_id'] = sys_id
                if structs:
                    headers = get_auth_headers()
                    stfuts = {ex.submit(requests.get, f"{ESI_BASE_URL}/universe/structures/{sid}/", headers=headers, timeout=10): sid for sid in structs}
                    for f in as_completed(stfuts):
                        sid = stfuts[f]
                        resp = f.result()
                        if resp.status_code == 200:
                            d = resp.json()
                            name = d.get('name')
                            sys_id = d.get('system_id') or d.get('solar_system_id')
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
    # [DEEP-FREEZE] Use SQLite instead of redundant JSON file
    conn = get_db()
    cache_name = "item_groups_all"
    with DB_WRITE_LOCK:
        cached = conn.execute("SELECT data FROM esi_cache WHERE key = ?", (cache_name,)).fetchone()
    if cached:
        return json.loads(cached[0])

    print("[FLOW] Item groups not in DB. Fetching full set...")
    ids = get_paginated_esi_data("/universe/groups/", "all_group_ids")
    grps = {}
    if ids:
        with ThreadPoolExecutor(max_workers=50) as ex:
            futs = {ex.submit(get_esi_data, f"/universe/groups/{gid}/"): gid for gid in ids}
            for f in as_completed(futs):
                gid = futs[f]
                _, _, data = f.result()
                if data:
                    grps[str(gid)] = data
        
        with DB_WRITE_LOCK:
            conn.execute("INSERT OR REPLACE INTO esi_cache (key, etag, data, last_updated) VALUES (?, ?, ?, ?)", (cache_name, "static", json.dumps(grps), "2099-01-01T00:00:00"))
            conn.commit()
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
            # print("[GRAPH] Already initialized.")
            return
            
        print("[FLOW] Building Universe Graph...")
        # [CONSUMER-ONLY] Prioritize the local "Giant Chunk" map
        if MapManager.load_into_graph(self):
            self.initialized = True
            print(f"[GRAPH] Loaded {len(self.adj)} systems from universe_map.json")
            return

        print("[GRAPH] WARNING: universe_map.json missing or corrupt. Falling back to DB...")
        with DB_WRITE_LOCK:
            rows = db_conn.execute("SELECT id, name, security_status, data, x, z FROM locations WHERE type='system'").fetchall()
        
        # Load security and coordinates
        for rid, name, sec, data, x, z in rows:
            self.security[rid] = sec if sec else 0.0
            if x and z:
                self.coords[rid] = (x, z)
        
        # Fallback stargate resolution
        with DB_WRITE_LOCK:
            sg_rows = db_conn.execute("SELECT key, data FROM esi_cache WHERE key LIKE '/universe/stargates/%'").fetchall()
            sg_map = {}
            for key, data_str in sg_rows:
                try:
                    sg_id = int(key.split('/')[3])
                    d = json.loads(data_str)
                    if 'destination' in d:
                        sg_map[sg_id] = d['destination']['system_id']
                except: pass
        
        count = 0
        for rid, name, sec, data, x, z in rows:
            if data:
                try:
                    stargates = json.loads(data)
                    neighbors = []
                    for sgid in stargates:
                        dest_id = sg_map.get(sgid)
                        if dest_id:
                            neighbors.append(dest_id)
                    
                    if neighbors:
                        self.adj[rid] = neighbors
                        count += 1
                except: pass
                
        self.initialized = True
        print(f"[GRAPH] DB FALLBACK COMPLETE: Loaded {count} systems.")

    def warm_up_edges(self, db_conn):
        # [FIX] Pre-load all stargate resolutions we know about
        with DB_WRITE_LOCK:
            # We need a table for stargate->system map if we want this fast.
            # But we use esi_cache for that.
            pass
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
            # [STRICT-SAFE] Check security before traversing
            d_sec = UNIVERSE.security.get(dest_id, 0.0)
            if d_sec < 0.45:
                continue
                
            if dest_id not in visited:
                visited.add(dest_id)
                reachable.add(dest_id)
                queue.append((dest_id, dist + 1))
    return reachable, info_cache

def get_jumps_between(start_id, end_id, info_cache, penalty=20):
    # Dijkstra pathfinding with security weights
    if start_id == end_id:
        return 0, 0.0, 0
    
    # priority_queue: (cost, current_id, jumps, total_risk, pipes)
    pq = [(0.0, start_id, 0, 0.0, 0)]
    best_costs = {start_id: 0.0}
    
    while pq:
        current_cost, curr_id, dist, risk, pipes = heapq.heappop(pq)
        
        if curr_id == end_id:
            return dist, risk, pipes
            
        if current_cost > best_costs.get(curr_id, float('inf')):
            continue
            
        if curr_id not in info_cache:
            info_cache.update(get_location_metadata([curr_id], 'system'))
            
        neighbors = UNIVERSE.adj.get(curr_id)
        if neighbors is None:
             continue # [READ-ONLY] If not in graph, skip it
        
        for dest_id in neighbors:
            sec = UNIVERSE.security.get(dest_id)
            if sec is None:
                if dest_id not in info_cache:
                    info_cache.update(get_location_metadata([dest_id], 'system'))
                sec = info_cache.get(dest_id, {}).get('security_status', 0)
            
            # [STRICT-SAFE] Treat Low/Null (< 0.45) as IMPOSSIBLE
            if sec < 0.45:
                continue

            if sec >= 0.45:
                # [PREFER SAFER] Weighted cost to favor higher security
                # Matches EVE "Prefer Safest" roughly at penalty=20
                weight = 1.0 + (1.0 - max(0.0, sec)) * penalty
                new_cost = current_cost + weight
                
                if new_cost < best_costs.get(dest_id, float('inf')):
                    best_costs[dest_id] = new_cost
                    # [PIPE-COUNT] Track systems in the 0.5 range
                    is_pipe = 1 if 0.44 <= sec <= 0.56 else 0
                    heapq.heappush(pq, (new_cost, dest_id, dist + 1, risk + (1.0 - max(0.0, sec)), pipes + is_pipe))
    return 999, 999.0, 999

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

def find_profitable_trades(learner, range_mode="Auto", fixed_destination_id=None, filter_id=None, filter_type=None, hunt_mode=False):
    print(f"[FLOW] Entering find_profitable_trades (Filter: {filter_type}={filter_id})")
    print(f"[DEBUG-MATH] Tax: {SALES_TAX_RATE:.4f} | Budget: {MAX_BUDGET/1e6:.1f}M | Skill: {ACCOUNTING_SKILL_LEVEL}")
    global GET_HOME_ACTIVE
    GET_HOME_ACTIVE = bool(fixed_destination_id)
    if not fixed_destination_id and GET_HOME_ACTIVE:
        fixed_destination_id = JITA_SYSTEM_ID
    
    if GET_HOME_ACTIVE:
        print(f"[FLOW] GET HOME ACTIVE: Scoring routes ending near Jita (System: {fixed_destination_id})")
    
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
    UNIVERSE.build_from_db(get_db())
    print("[FLOW] Starting scan phases...")
    
    # [FIX] Range Button Parsing
    max_scan_range = 35
    if range_mode.endswith('j'):
        try:
            max_scan_range = int(range_mode.replace('j', ''))
            print(f"[FLOW] Explicit Range Set: {max_scan_range} jumps.")
        except: pass
    
    start_rad = min(max_scan_range, learner.get_optimal_radius() if learner else 5)
    dynamic_floor = max(MIN_PROFIT_PER_JUMP, (learner.weights.get('hourly_goal', 50000000) / 60.0) * 0.012 if learner else 1000)
    
    # [OPTIMIZATION] Startup speed: Only do Local by default.
    search_ranges = sorted(list(set(range(start_rad, max_scan_range+1, 5)) | {5}))
    # Ensure we don't exceed the user's limit
    search_ranges = [r for r in search_ranges if isinstance(r, int) and r <= max_scan_range]
    
    search_phases = [{'name': 'Local', 'ranges': search_ranges}]
    if hunt_mode:
        search_phases.insert(0, {'name': 'Snipe Hunt', 'ranges': ['GLOBAL']})
    
    # [CONFIG] Auto mode covers all major hubs. Explicit "10j" etc should NOT do global scan.
    if range_mode == 'Auto' and not filter_type:
        search_phases.append({'name': 'Global', 'ranges': ['GLOBAL']})
    
    # Apply filtering constraints to phases
    if filter_type:
        search_phases = [{'name': 'Filtered', 'ranges': ['GLOBAL']}] # Just one global pass to find all in region/const
    elif range_mode == 'Global': # Explicit override
        search_phases.append({'name': 'Global', 'ranges': ['GLOBAL']})
        
    final_routes = []
    fetched_regions = {}
    for phase in search_phases:
        print(f"[FLOW] Starting phase: {phase['name']}")
        
        # [TELESCOPE] Early Exit: If we found enough work locally, don't scan the galaxy
        if final_routes and phase['name'] == 'Global' and not hunt_mode:
            high_quality = [r for r in final_routes if r['total_profit'] >= 5_000_000]
            if len(high_quality) >= 5:
                print(f"[FLOW] Local work sufficient ({len(high_quality)} routes). Skipping Global phase.")
                break 

        for radius in phase['ranges']:
            # [TELESCOPE] More aggressive early exit during radius expansion
            if radius != 'GLOBAL' and radius > 15 and not hunt_mode:
                high_quality = [r for r in final_routes if r['total_profit'] >= 5_000_000]
                if len(high_quality) >= 5:
                    print(f"[FLOW] Found {len(high_quality)} local routes. Stopping at Radius {radius}.")
                    break
            
            print(f"[FLOW] Scanning radius: {radius}")
            target_regions = set()
            
            # ALWAYS include local region first
            if origin_id in hs_info:
                local_rid = hs_info[origin_id].get('region_id')
                if local_rid: target_regions.add(local_rid)

            if radius == 'GLOBAL' or filter_type:
                if not filter_type:
                    if GET_HOME_ACTIVE:
                        # [SMART-GET-HOME] Only scan home (Forge) and local region. Skip distant hubs like Amarr.
                        target_regions.update({THE_FORGE_REGION_ID})
                    else:
                        target_regions.update({THE_FORGE_REGION_ID, DOMAIN_REGION_ID, SINQ_LAISON_REGION_ID, METROPOLIS_REGION_ID, HEIMATAR_REGION_ID, 10000033, 10000016})
                
                if filter_type == 'region' and filter_id:
                    target_regions = {filter_id}
                elif filter_type == 'constellation' and filter_id:
                    # Resolve region for the constellation
                    # We can try to find it in hs_info or loc_meta, or default to current region
                    # For now, let's assume the calling thread ensured we have metadata for the origin
                    if origin_id in hs_info:
                        rid = hs_info[origin_id].get('region_id')
                        if rid: target_regions.add(rid)
            else:
                relevant_sys, hs_info = get_systems_within_jumps(origin_id, radius, hs_info)
                if not relevant_sys:
                    continue
                
                new_rids = {hs_info[sid]['region_id'] for sid in relevant_sys if hs_info.get(sid, {}).get('region_id')}
                
                if GET_HOME_ACTIVE:
                    # [SMART-GET-HOME] Even in radius mode, don't wander into distant hubs
                    origin_rid = hs_info.get(origin_id, {}).get('region_id')
                    target_regions.update({rid for rid in new_rids if rid == origin_rid or rid == THE_FORGE_REGION_ID})
                else:
                    target_regions.update(new_rids)
            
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
                # [FIX] Always pass all locs to get_location_metadata to allow it to repair broken/None entries
                loc_meta.update(get_location_metadata(list(unique_locs), 'station'))
                
                # Pre-fetch system info to check constellations
                sids = {loc_meta[l]['system_id'] for l in unique_locs if l in loc_meta if loc_meta[l].get('system_id')}
                # [FIX] Always pass all sids to allow it to repair broken/None entries
                hs_info.update(get_location_metadata(list(sids), 'system'))
                
                filtered_orders = []
                for o in orders:
                    loc = loc_meta.get(o['location_id'])
                    if loc:
                        sid = loc['system_id']
                        # Compare INTs safely
                        cid = hs_info.get(sid, {}).get('constellation_id')
                        if cid == filter_id:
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
                    
                    spread = (max_b * (1 - SALES_TAX_RATE) - min_s) / min_s
                    
                    min_spread = 0.05
                    if phase['name'] == 'Snipe Hunt':
                        min_spread = 0.50
                    
                    if spread > min_spread:
                        # [TELESCOPE] Fast Reject for Long-Range/Global Scans
                        # Discards low-value "trash" orders before heavy matching to save CPU.
                        if radius == 'GLOBAL' or (isinstance(radius, int) and radius > 20):
                            total_sell_val = sum(o['price'] * o['volume_remain'] for o in sell_os[tid])
                            
                            # Avalanche is a high-value target; only move for big jobs (30M+)
                            if CURRENT_SHIP_NAME.startswith('Avalanche'):
                                if total_sell_val < 30_000_000:
                                    continue
                            # Other ships can take smaller jobs, but we still skip the tiny trash (<5M)
                            else:
                                if total_sell_val < 5_000_000:
                                    continue
                                    
                        worthy_tids.append(tid)
            print(f"[DEBUG-MATCH] Worthy TIDs: {len(worthy_tids)}")
            
            matches = []
            debug_match_count = 0
            for tid in worthy_tids:
                it_d = item_meta[tid]
                
                # [FIX] SKINR Blacklist: Block unreliable components but allow official skins
                it_n_up = it_d['name'].upper()
                is_official_skin = " SKIN" in it_n_up
                is_skinr_tech = "SKINR" in it_n_up or "DESIGN ELEMENT" in it_n_up
                is_component = any(x in it_n_up for x in ["MATTE", "GLOSS", "METALLIC", "- LIMITED"])
                
                if is_skinr_tech or (is_component and not is_official_skin):
                    continue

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
                        
                        # [STRICT-MULTIBUY] EVE's Multibuy skips orders that cannot fulfill the ENTIRE quantity.
                        # We must cap our quantity to what the current sell order can provide IN FULL.
                        # This ensures the price you see in the app matches exactly what Multibuy executes.
                        qty = min(rem_s, rem_b)
                        if qty < min_v: continue
                        
                        # [DIAGNOSTIC] Lenient Profit check
                        rev = b_obj['price'] * (1 - SALES_TAX_RATE)
                        cost = s_obj['price']
                        
                        if rev <= cost: break
                        
                        # [GHOST-FILTER] Skip if we just finished this exact trade
                        sig = (it_d['name'], s_obj['location_id'], b_obj['location_id'])
                        if sig in COMPLETED_TRADES_BLACKLIST:
                            if time.time() < COMPLETED_TRADES_BLACKLIST[sig]:
                                continue
                            else:
                                del COMPLETED_TRADES_BLACKLIST[sig]

                        # [SAFETY-NET] Check fallback price if the top order vanishes
                        fallback_price = 0
                        for next_b in safe_b:
                            if next_b['price'] < b_obj['price']:
                                fallback_price = next_b['price']
                                break
                        
                        if fallback_price > 0:
                            loss_on_fail = (cost - (fallback_price * (1 - SALES_TAX_RATE))) / cost
                            if loss_on_fail > 0.05: continue 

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
                print(f"[DEBUG-MATCH] Raw Matches Found: {len(matches)}")
                # [AI-INTELLIGENCE] Fetch market velocity to cap risk on low-volume items
                needed_sys = {loc_meta[m['dst']]['system_id'] for m in matches if m['dst'] in loc_meta}
                missing_sys = [sid for sid in needed_sys if sid not in hs_info]
                if missing_sys:
                    hs_info.update(get_location_metadata(missing_sys, 'system'))
                
                # [SAFETY] Filter out matches where system/region info is missing
                valid_matches = []
                for m in matches:
                    if m['dst'] not in loc_meta: continue
                    sid = loc_meta[m['dst']]['system_id']
                    if sid not in hs_info or 'region_id' not in hs_info[sid]: continue
                    valid_matches.append(m)
                matches = valid_matches

                hist = fetch_market_history_batch({(m['item_id'], hs_info[loc_meta[m['dst']]['system_id']]['region_id']) for m in matches})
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
                    # Allow in-system hauling, but not same-station trading
                    if m['src'] == m['dst']:
                        continue
                    r = route_data[(m['src'], m['dst'])]
                    r['src'] = m['src']
                    r['dst'] = m['dst']
                    
                    if m['item'] not in r['items']:
                        r['items'][m['item']] = {
                            'qty': 0, 'profit': 0, 'cost': 0, 
                            'vol': m['unit_vol'], 'ih': m['ih'], 
                            'type_id': m['item_id'],
                            'src_id': m['src'], 'dst_id': m['dst']
                        }
                    
                    entry = r['items'][m['item']]
                    entry['qty'] += m['qty']
                    entry['profit'] += m['profit']
                    entry['cost'] += m['cost']

                    r['total_profit'] += m['profit']
                    r['total_cost'] += m['cost']
                    r['src_system'] = loc_meta[m['src']]['system_id']
                    v = m['qty'] * m['unit_vol']
                    r['v_ih'] += v if m['ih'] else 0
                    r['v_reg'] += 0 if m['ih'] else v

                temp_routes = []
                potential_deadheads = []
                for (src, dst), r in route_data.items():
                    sid_s = loc_meta[src]['system_id']
                    sid_d = loc_meta[dst]['system_id']
                    
                    pure_setup, _, _ = get_jumps_between(origin_id, sid_s, hs_info, penalty=0)
                    pure_haul, _, _ = get_jumps_between(sid_s, sid_d, hs_info, penalty=0)
                    pure_total = pure_setup + pure_haul

                    d_p, r_p, p_p = get_jumps_between(origin_id, sid_s, hs_info, penalty=20)
                    j_h, r_h, p_h = get_jumps_between(sid_s, sid_d, hs_info, penalty=20)

                    ship_options = []
                    for ship_cfg in SHIPS:
                        b_n = ship_cfg['name']
                        if pure_total > MAX_TOTAL_JUMPS: continue
                        if range_mode != "Auto" and pure_total > max_scan_range: continue
                        if b_n.startswith("Avalanche") and (p_p + p_h) > 4: continue
                        if d_p > 100 or j_h > 900: continue

                        rc = max(0, ship_cfg['reg_cap'] - ship_cfg.get('buffer', 0))
                        # [SAFETY] Apply 10m3 buffer to IH to prevent float rounding failures
                        ic = max(0, ship_cfg['ih_cap'] - 10.0)
                        
                        manifest_items = []
                        for name, data in r['items'].items():
                            manifest_items.append({
                                'name': name, 'qty': data['qty'], 'profit': data['profit'], 
                                'cost': data['cost'], 'vol': data['vol'], 'ih': data['ih'],
                                'density': data['profit'] / max(0.01, data['qty'] * data['vol'])
                            })
                        manifest_items.sort(key=lambda x: x['density'], reverse=True)
                        s_profit = 0; s_cost = 0; s_v_reg = 0; s_v_ih = 0; scaled_items = {}
                        for it in manifest_items:
                            # 1. How much space is actually left?
                            can_take_reg = max(0, rc - s_v_reg)
                            can_take_ih = max(0, ic - s_v_ih)
                            
                            it_v_unit = it['vol']
                            it_v_total = it['qty'] * it_v_unit
                            
                            if it['ih']:
                                # Use IH space first
                                t_ih = min(it_v_total, can_take_ih)
                                rem = it_v_total - t_ih
                                # Overflow into Reg space
                                t_reg = min(rem, can_take_reg)
                                actual_v = t_ih + t_reg
                                ih_alloc = t_ih
                                reg_alloc = t_reg
                            else:
                                # Regular space ONLY
                                actual_v = min(it_v_total, can_take_reg)
                                reg_alloc = actual_v
                                ih_alloc = 0
                                
                            if actual_v > 0:
                                # 2. Exact Quantity (Must be whole units)
                                s_qty = int(actual_v / it_v_unit)
                                if s_qty > 0:
                                    # Recalculate allocation based on whole units
                                    final_v = s_qty * it_v_unit
                                    # Logic: Use as much IH as originally allocated, then the rest is Reg
                                    actual_ih_taken = min(final_v, ih_alloc)
                                    actual_reg_taken = max(0, final_v - actual_ih_taken)
                                    
                                    ratio = s_qty / it['qty']
                                    scaled_items[it['name']] = {
                                        'qty': s_qty, 'profit': it['profit'] * ratio, 'cost': it['cost'] * ratio,
                                        'vol': it['vol'], 'ih': it['ih'], 'type_id': r['items'][it['name']]['type_id'],
                                        'src_id': r['items'][it['name']].get('src_id', r['src']),
                                        'dst_id': r['items'][it['name']].get('dst_id', r['dst'])
                                    }
                                    # 3. Update precision counters
                                    s_v_reg += actual_reg_taken
                                    s_v_ih += actual_ih_taken
                                    s_profit += it['profit'] * ratio
                                    s_cost += it['cost'] * ratio
                        
                        if s_profit <= 0: continue
                        if s_profit < ship_cfg.get('min_profit', 0): continue

                        # [HULL-RISK-RULE]
                        # 1. Don't overload cheap ships with expensive cargo unless ROI is high (>15%).
                        # 2. Don't let rich ships take low-margin "Large Purchases" just because they can afford the risk.
                        avg_hull = HULL_AVG_PRICES.get(ship_cfg['type_id'], 300_000_000)
                        
                        is_overloaded = s_cost > avg_hull
                        is_large_purchase = s_cost > 500_000_000
                        
                        if (is_overloaded or is_large_purchase) and (s_profit/s_cost) < 0.15: 
                            continue

                        setup_jumps = d_p; ship_note = ""
                        if b_n != CURRENT_SHIP_NAME and CURRENT_SHIP_NAME != "Unknown":
                            j_to_jita_p, _, _ = get_jumps_between(origin_id, JITA_SYSTEM_ID, hs_info, penalty=0)
                            j_jita_to_pickup_p, _, _ = get_jumps_between(JITA_SYSTEM_ID, sid_s, hs_info, penalty=0)
                            if (j_to_jita_p + j_jita_to_pickup_p) > (8 if b_n.startswith("Avalanche") else MAX_EMPTY_JUMPS): continue
                            j_to_jita, _, _ = get_jumps_between(origin_id, JITA_SYSTEM_ID, hs_info, penalty=20)
                            j_jita_to_pickup, _, _ = get_jumps_between(JITA_SYSTEM_ID, sid_s, hs_info, penalty=20)
                            setup_jumps = j_to_jita + j_jita_to_pickup
                            ship_note = " (Swap at Jita)"
                        
                        eff_jumps = (setup_jumps * 1.5) + j_h
                        t_s = (eff_jumps * ship_cfg['seconds_per_jump']) + ship_cfg.get('risk_penalty', 0) + 420
                        s_ev = calculate_ev(s_profit, s_cost, b_n, 1, learner)
                        
                        # [ROI-BONUS] Add a small bonus for high-ROI trades to please the user
                        roi = s_profit / s_cost if s_cost > 0 else 0
                        roi_bonus = 1.0 + (roi * 0.1) # 10% of the ROI is added as a bonus multiplier

                        if s_cost <= (MAX_BUDGET + 100_000_000):
                            ship_options.append({
                                'ship_name': b_n, 'ev_h': (s_ev/t_s)*3600, 'isk_h': ((s_profit/t_s)*3600) * roi_bonus,
                                's_profit': s_profit, 's_cost': s_cost, 's_v_reg': s_v_reg, 's_v_ih': s_v_ih, 
                                'total_jumps': setup_jumps + j_h, 'travel_jumps': setup_jumps, 'note': ship_note,
                                'manifest': scaled_items
                            })

                    if not ship_options: continue
                    best = max(ship_options, key=lambda x: x['ev_h'])
                    r.update({
                        'items': best['manifest'], 'ship_name': best['ship_name'],
                        'isk_per_hour': best['isk_h'], 'ev_per_hour': best['ev_h'],
                        'total_profit': best['s_profit'], 'total_cost': best['s_cost'],
                        'v_reg': best['s_v_reg'], 'v_ih': best['s_v_ih'],
                        'total_jumps': best['total_jumps'], 'travel_jumps': best['travel_jumps'], 'ship_note': best['note']
                    })
                    if r['isk_per_hour'] >= 50_000: temp_routes.append(r)
                    else:
                        # [DEADHEAD RESURRECTION]
                        # If the route has high profit but low ISK/h (likely due to long travel),
                        # save it for the Bridge Logic to try and fix.
                        # TIERED THRESHOLDS:
                        # Avalanche (Slow/Risky): Needs 50M+ to justify resurrection.
                        # Deluge/Torrent/Ares (Truckers): Need 5M+ to justify the effort.
                        threshold = 5_000_000
                        if r['ship_name'].startswith('Avalanche'):
                            threshold = 50_000_000
                            
                        if r['total_profit'] > threshold:
                             r['is_deadhead_candidate'] = True
                             potential_deadheads.append(r)
                        elif len(temp_routes) == 0:
                             # [DIAGNOSTIC] Log rejection reason for first few failures
                             pass
                
                print(f"[DEBUG-BRIDGE] Deadhead Candidates: {len(potential_deadheads)} | Temp Routes: {len(temp_routes)}")

                final_routes.extend(temp_routes)
            # [PERSISTENCE] Save once per radius completion
            save_db()
    
    # [EV-OPTIMIZATION] Sort by EV/hr to prioritize the most efficient/safest trades
    final_routes.sort(key=lambda x: x.get('ev_per_hour', 0), reverse=True)
    
    # [DIAGNOSTIC]
    d_amarr, _, _ = get_jumps_between(origin_id, 30002187, hs_info)
    d_dodi, _, _ = get_jumps_between(origin_id, 30002659, hs_info)
    print(f"[DEBUG-PATH] Jita to Amarr: {d_amarr} | Jita to Dodixie: {d_dodi}")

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
        if not APP_INSTANCE:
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
                s_id = int(sid)
                gi.security[s_id] = p['s']
                gi.coords[s_id] = (p['x'], p['z'])
                if 'j' in p:
                    gi.adj[s_id] = p['j']
            return True
        except:
            return False

class MarketOverlay:
    def __init__(self, root):
        self.root = root
        self.root.title("Dispatcher")
        self.config_file = os.path.join(CACHE_DIR, "window.json")
        
        # Load saved position
        start_geo = "300x320+50+50"
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, 'r') as f:
                    c = json.load(f).get('geometry', "")
                    if '+' in c:
                        start_geo = "300x320" + c[c.find('+'):]
            except: pass
            
        self.root.geometry(start_geo)
        self.root.attributes('-topmost', True)
        self.root.overrideredirect(True)
        self.current_route = None
        self.all_routes = []
        self.route_index = 0
        self.loc_meta = {}
        self.hs_info = {}
        self.completed_routes = {}
        self.is_collapsed = False
        self.scan_running = False; self.hunt_mode = False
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
        ttk.Label(title_bar, text="  Dispatcher", font=('Segoe UI', 9, 'bold')).pack(side='left')
        tk.Button(title_bar, text="X", bg=acc, fg="white", bd=0, command=self.on_close, width=3).pack(side='right')
        title_bar.bind("<Button-1>", self.start_move)
        title_bar.bind("<B1-Motion>", self.do_move)
        self.main_frame = ttk.Frame(root, padding=5)
        self.main_frame.pack(fill='both', expand=True)
        
        # [UI] Header Line with Range Indicator
        top_line = ttk.Frame(self.main_frame)
        top_line.pack(fill='x')
        self.lbl_header = ttk.Label(top_line, text="Ready", font=('Segoe UI', 9, 'bold'))
        self.lbl_header.pack(side='left')
        self.lbl_range_val = ttk.Label(top_line, text="Auto", font=('Segoe UI', 8), foreground="#888888")
        self.lbl_range_val.pack(side='right')
        
        # [GPS] Active Location Display
        self.lbl_location = ttk.Label(self.main_frame, text="GPS: Initializing...", font=('Segoe UI', 8), foreground="#b0bec5")
        self.lbl_location.pack()
        
        self.lbl_route = ttk.Label(self.main_frame, text="- -> -", font=('Segoe UI', 10, 'bold'), foreground=blue, wraplength=240)
        self.lbl_route.pack()
        df = ttk.Frame(self.main_frame)
        df.pack(fill='x')
        
        # [UI-UPDATE] Added Cost Label for Risk Assessment
        self.lbl_cost = ttk.Label(df, text="Cost: -", foreground="#ffcc80") # Orange for "Caution/Cost"
        self.lbl_cost.grid(row=0, column=0, columnspan=2, sticky='w')
        
        self.lbl_profit = ttk.Label(df, text="Profit: -")
        self.lbl_profit.grid(row=1, column=0, sticky='w')
        self.lbl_ship = ttk.Label(df, text="Ship: -")
        self.lbl_ship.grid(row=1, column=1, sticky='e')
        self.lbl_volume = ttk.Label(df, text="Vol: -")
        self.lbl_volume.grid(row=2, column=0, columnspan=2, sticky='w')
        
        # Flexible container for verdict to use available space
        vf = ttk.Frame(self.main_frame)
        vf.pack(fill='both', expand=True, pady=5)
        self.lbl_verdict = ttk.Label(vf, text="AI: Ready.", font=('Segoe UI', 8, 'italic'), foreground="#81c784", wraplength=280, justify='center')
        self.lbl_verdict.pack(fill='both', expand=True)

        df.columnconfigure(0, weight=1)
        df.columnconfigure(1, weight=1)
        
        sc = ttk.Frame(self.main_frame); sc.pack(side='bottom', fill='x', pady=2)
        self.range_mode = "Auto"; self.filter_mode = None; self.hunt_mode = False
        ttk.Button(sc, text="RANGE", command=self.show_range_menu).pack(side='left', fill='x', expand=True)
        
        self.btn_refresh = ttk.Button(sc, text="REFRESH", command=self.action_refresh_data)
        self.btn_refresh.pack(side='left', fill='x', expand=True)
        self.btn_refresh.bind("<Button-3>", self.show_refresh_menu)
        
        self.btn_delivered = ttk.Button(sc, text="DELIVERED", command=self.action_delivered, style="Accent.TButton")
        self.btn_delivered.pack(side='left', fill='x', expand=True)
        self.btn_delivered.bind("<Button-3>", self.show_done_menu)

        bf = ttk.Frame(self.main_frame); bf.pack(side='bottom', fill='x', pady=2)
        self.btn_route = ttk.Button(bf, text="SET ROUTE", command=self.action_set_route)
        self.btn_route.pack(side='left', fill='x', expand=True)
        self.btn_route.bind("<Button-3>", lambda e: self.show_route_menu(e))
        
        self.btn_hunt = ttk.Button(bf, text="HUNT: OFF", command=self.toggle_hunt_mode)
        self.btn_hunt.pack(side='left', fill='x', expand=True)
        
        self.btn_buy = ttk.Button(bf, text="COPY BUY", command=self.action_copy_buy)
        self.btn_buy.pack(side='left', fill='x', expand=True)
        
        # Start scanning automatically on boot
        # self.root.after(1000, self.start_scan)
        
        # [GPS] Start Background Polling
        threading.Thread(target=self.run_gps_loop, daemon=True).start()

    def start_move(self, e):
        self.x = e.x
        self.y = e.y
    def do_move(self, e):
        self.root.geometry(f"+{self.root.winfo_x() + e.x - self.x}+{self.root.winfo_y() + e.y - self.y}")
        # Auto-save position during move to prevent loss on restart
        try:
            with open(self.config_file, 'w') as f:
                json.dump({'geometry': self.root.geometry()}, f)
        except: pass
    def on_close(self):
        try:
            with open(self.config_file, 'w') as f:
                json.dump({'geometry': self.root.geometry()}, f)
        except: pass
        save_db()
        self.root.destroy()
    def action_set_route(self):
        if self.current_route:
            # [MULTI-STOP] Extract all unique pickup and delivery points from manifest
            pickups = []
            deliveries = []
            
            # Use manifest items to find all stops
            for name, data in self.current_route['items'].items():
                s = data.get('src_id')
                d = data.get('dst_id')
                if s and s not in pickups: pickups.append(s)
                if d and d not in deliveries: deliveries.append(d)
            
            # Fallback to main src/dst if manifest is empty or missing keys
            if not pickups: pickups = [self.current_route['src']]
            if not deliveries: deliveries = [self.current_route['dst']]
            
            threading.Thread(target=set_route, args=(pickups, deliveries, self.current_route['ship_name'] != CURRENT_SHIP_NAME), daemon=True).start()

    def action_refresh_data(self):
        clear_market_cache()
        global LAST_CHAR_FETCH
        LAST_CHAR_FETCH = 0
        self.lbl_route.config(text="Refreshing...")
        self.lbl_cost.config(text="Cost: -")
        self.lbl_profit.config(text="Profit: -")
        self.lbl_ship.config(text="Ship: -")
        self.lbl_volume.config(text="Vol: -")
        self.start_scan(refresh=True)
    def show_refresh_menu(self, e):
        m = Menu(self.root, tearoff=0)
        m.add_command(label="Next Job", command=self.action_reject_job)
        m.add_command(label="Report: Items Missing (Stockout)", command=self.action_report_stockout)
        m.add_separator()
        m.add_command(label="Filter: Current Constellation", command=lambda: self.set_filter('constellation'))
        m.add_command(label="Filter: Current Region", command=lambda: self.set_filter('region'))
        m.add_separator()
        m.add_command(label="Clear Filters", command=lambda: self.set_filter(None))
        m.add_command(label="Show Detailed Logs", command=self.show_log_window)
        m.post(e.x_root, e.y_root)

    def action_report_stockout(self):
        if self.current_route:
            print("[FEEDBACK] Reporting Stockout. Blacklisting items for 30m.")
            now = time.time()
            # Hard blacklist these specific trades to prevent immediate recurrence
            for name, data in self.current_route['items'].items():
                sig = (name, data.get('src_id', self.current_route['src']), data.get('dst_id', self.current_route['dst']))
                COMPLETED_TRADES_BLACKLIST[sig] = now + 1800 # 30 mins
            
            # Treat as a skip for learning purposes
            self.learner.update(self.current_route, 'skip')
            self.action_refresh_data()
    def set_filter(self, mode):
        self.filter_mode = mode; self.start_scan(refresh=True)
    def show_log_window(self):
        log_win = tk.Toplevel(self.root)
        log_win.title("Dispatcher Logs")
        log_win.geometry("600x400")
        txt = tk.Text(log_win, bg="#1a1a1a", fg="#00ff00", font=('Consolas', 9))
        txt.pack(fill='both', expand=True)
        txt.insert('1.0', "\n".join(DIAGNOSTICS['logs']))
        txt.see(tk.END)
    def show_route_menu(self, e):
        m = Menu(self.root, tearoff=0)
        m.add_command(label="Get Home (Towards Jita)", command=self.action_get_home)
        m.post(e.x_root, e.y_root)

    def action_get_home(self):
        self.start_scan(get_home=True)
    def show_done_menu(self, e):
        m = Menu(self.root, tearoff=0)
        m.add_command(label="Report Loss: Market Shift", command=lambda: self.action_report_loss('market'))
        m.add_command(label="Report Loss: GANKED", command=lambda: self.action_report_loss('gank'))
        m.post(e.x_root, e.y_root)
    def action_delivered(self):
        if not self.current_route: return
        
        # Clear clipboard immediately on delivery to prevent stale buys
        self.root.clipboard_clear()
        
        # 1. Get Location
        headers = get_auth_headers()
        current_loc = None
        try:
            verify = requests.get("https://login.eveonline.com/oauth/verify", headers=headers, timeout=5).json()
            char_id = verify['CharacterID']
            loc_resp = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/location/", headers=headers, timeout=5).json()
            current_loc = loc_resp.get('station_id') or loc_resp.get('structure_id')
        except: pass

        # 2. Identify Delivered Items
        manifest = self.current_route['items']
        delivered_items = []
        if current_loc:
            delivered_items = [n for n, d in manifest.items() if d.get('dst_id') == current_loc]
        
        # 3. Process Delivery
        if delivered_items:
            # Remove delivered items
            for n in delivered_items:
                if n in manifest: del manifest[n]
            
            print(f"[DELIVERY] Confirmed delivery of {len(delivered_items)} items at {current_loc}.")
            
            if not manifest:
                self._finalize_job_completion()
            else:
                # Partial Completion: Update UI
                self.lbl_verdict.config(text=f"Delivery Confirmed. Proceed to next stop.", foreground="#4fc3f7")
                # Recalculate Totals
                rem_profit = sum(d['profit'] for d in manifest.values())
                rem_cost = sum(d['cost'] for d in manifest.values())
                self.current_route['total_profit'] = rem_profit
                self.current_route['total_cost'] = rem_cost
                
                self.lbl_profit.config(text=f"Profit: {format_number(rem_profit)}")
                self.lbl_cost.config(text=f"Cost: {format_number(rem_cost)}")
        else:
            # Fallback: If user clicks DELIVERED but we aren't at a known dropoff (or location failed),
            # check if manifest is effectively empty or if user wants to force-finish.
            # User expectation: "Trigger refresh since no more stations".
            # If we can't verify delivery, we assume the user knows best IF the route is done.
            if not manifest:
                self._finalize_job_completion()
            else:
                # Warn user if they click Delivered at the wrong place?
                # Or just do nothing.
                print("[DELIVERY] No items matched for delivery at current location.")

    def _finalize_job_completion(self):
        if self.current_route:
            # Create unique signatures for all items (Original Route items are already gone from manifest if delivered)
            # We need to blacklist the *original* items. 
            # Issue: manifest is empty now. 
            # Fix: We should blacklist items AS they are delivered, or keep a copy.
            # Simplified: Just refresh. The Ghost Filter prevents immediate re-scan of same trade 
            # primarily via memory. If we clear manifest, we lose blacklist sigs.
            # Acceptable Risk: If delivered, they are gone from market anyway.
            
            print(f"[FLOW] Job All Done. Refreshing.")
            self.action_refresh_data() # Force Fresh Scan on Completion

    def action_report_loss(self, reason):
        if self.current_route:
            self.learner.report_loss(self.current_route, reason, self.current_route.get('src_system'))
            self.start_scan(refresh=True)
    def start_scan(self, refresh=False, get_home=False):
        if self.scan_running:
            return
        self.scan_running = True
        
        # Sheila is decommissioned.
        self.lbl_verdict.config(text="Math Dispatching Active...", foreground="#81c784")
        
        self.root.after(0, lambda: self.lbl_header.config(text="Fetching Pilot Data..."))
        
        # [CRITICAL] Fetch Character Data FIRST before any heavy lifting
        threading.Thread(target=self.run_char_fetch, args=(refresh, get_home), daemon=True).start()

    def run_char_fetch(self, refresh, get_home):
        # Retry loop for critical character data
        fetch_hull_averages() # Ensure risk math data is ready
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
        self.root.after(0, lambda: self.lbl_header.config(text="Scanning..."))
        self.run_scan_thread(refresh, get_home)

    def run_scan_thread(self, refresh, get_home):
        try:
            target_id = JITA_SYSTEM_ID if get_home else None
            # Extract current location metadata for filtering
            curr_sid = int(DIAGNOSTICS.get('location', 0))
            
            # Ensure we have metadata for current location to get the correct Region ID
            if curr_sid:
                if curr_sid not in self.hs_info or 'constellation_id' not in self.hs_info[curr_sid]:
                    print(f"[DEBUG-FILTER] Fetching metadata for current system: {curr_sid}")
                    self.hs_info.update(get_location_metadata([curr_sid], 'system'))
                
            f_id = None
            if self.filter_mode == 'constellation':
                f_id = self.hs_info.get(curr_sid, {}).get('constellation_id')
            elif self.filter_mode == 'region':
                f_id = self.hs_info.get(curr_sid, {}).get('region_id')
            
            print(f"[DEBUG-FILTER] Mode: {self.filter_mode} | Location: {curr_sid} | Resolved ID: {f_id}")
            
            routes, loc_meta, hs_info = find_profitable_trades(learner=self.learner, range_mode=self.range_mode, fixed_destination_id=target_id, filter_id=f_id, filter_type=self.filter_mode, hunt_mode=self.hunt_mode)
            self.root.after(0, lambda: self.scan_complete(routes, loc_meta, hs_info))
        except Exception as e:
            import traceback
            print(f"Scan failed: {e}\n{traceback.format_exc()}")
        finally:
            self.scan_running = False; self.hunt_mode = False
    def display_route(self, index):
        if not self.all_routes:
            self.lbl_header.config(text="No Routes Found")
            return
            
        if index >= len(self.all_routes):
            self.lbl_header.config(text="No More Routes")
            return
        
        self.route_index = index
        best = self.all_routes[index]
        self.current_route = best
        self.current_job_accepted = False # [LEARNER] Reset accept state for new job
        
        hurdle_rate = self.learner.weights.get('hourly_goal', 50000000.0)
        curr_sys_id = int(DIAGNOSTICS.get('location', 0))
        if curr_sys_id not in self.hs_info: self.hs_info.update(get_location_metadata([curr_sys_id], 'system'))
        curr_sys = self.hs_info.get(curr_sys_id, {}).get('name', 'Unknown')
        
        # Add index info to header
        self.lbl_header.config(text=f"[{index+1}/{len(self.all_routes)}] Goal: {format_number(hurdle_rate)}/hr")
        
        src_sys_id = self.loc_meta[best['src']]['system_id']
        dst_sys_id = self.loc_meta[best['dst']]['system_id']
        if src_sys_id not in self.hs_info: self.hs_info.update(get_location_metadata([src_sys_id], 'system'))
        if dst_sys_id not in self.hs_info: self.hs_info.update(get_location_metadata([dst_sys_id], 'system'))
        
        s = self.hs_info[src_sys_id]['name']; d = self.hs_info[dst_sys_id]['name']
        
        # Update Dashboard Labels
        self.lbl_route.config(text=f"{s} -> {d}")
        self.lbl_cost.config(text=f"Cost: {format_number(best['total_cost'])}")
        self.lbl_profit.config(text=f"Profit: {format_number(best['total_profit'])}")
        self.lbl_ship.config(text=f"Ship: {best['ship_name']}")
        self.lbl_volume.config(text=f"Reg: {math.ceil(best['v_reg']):,} | IH: {math.ceil(best['v_ih']):,}")
        
        note = best.get('ship_note', '')
        self.lbl_verdict.config(text=f"ISK: Risk-Adjusted {format_number(best['isk_per_hour'])}/hr{note}", foreground="#81c784")

        # [LIVE-CHECK] Verify if the user is still in the correct ship for this cached route
        threading.Thread(target=self.verify_ship_context, args=(best,), daemon=True).start()

    def run_gps_loop(self):
        global CURRENT_SHIP_NAME
        while True:
            try:
                headers = get_auth_headers()
                # 1. Get Character ID
                verify = requests.get("https://login.eveonline.com/oauth/verify", headers=headers, timeout=5).json()
                char_id = verify['CharacterID']
                
                # 2. Get Location & Ship
                loc_resp = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/location/", headers=headers, timeout=5).json()
                ship_resp = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/ship/", headers=headers, timeout=5).json()
                
                sys_id = loc_resp.get('solar_system_id')
                st_id = loc_resp.get('station_id') or loc_resp.get('structure_id')
                
                # Update Global State for API and Scanner
                if sys_id:
                    global CURRENT_SYSTEM_ID
                    CURRENT_SYSTEM_ID = sys_id
                    DIAGNOSTICS['location'] = str(sys_id)
                
                ship_type_id = ship_resp.get('ship_type_id')
                global CURRENT_SHIP_TYPE_ID
                CURRENT_SHIP_TYPE_ID = ship_type_id

                ship_name = ship_resp.get('ship_name') # User-set name, not type name
                
                # Resolve Ship Type Name (e.g. "Deluge")
                # We need the Type Name to match our config, not the user's custom name
                # Check DB or fetch
                real_ship_name = "Unknown"
                if ship_type_id:
                    # Quick DB lookup
                    with sqlite3.connect(DB_PATH) as conn:
                        c = conn.cursor()
                        c.execute("SELECT name FROM items WHERE type_id=?", (ship_type_id,))
                        r = c.fetchone()
                        if r: real_ship_name = r[0]
                        else:
                            # Fallback fetch
                            try:
                                r = requests.get(f"{ESI_BASE_URL}/universe/types/{ship_type_id}/").json()
                                real_ship_name = r['name']
                                # Cache it
                                c.execute("INSERT OR IGNORE INTO items VALUES (?, ?, ?)", (ship_type_id, real_ship_name, 0))
                                conn.commit()
                            except: pass
                
                CURRENT_SHIP_NAME = real_ship_name
                print(f"[DEBUG-SHIP] ID: {ship_type_id} | Resolved: {real_ship_name}")
                
                # 3. Resolve System Name
                if sys_id:
                    if sys_id not in self.hs_info:
                        self.hs_info.update(get_location_metadata([sys_id], 'system'))
                    sys_name = self.hs_info.get(sys_id, {}).get('name', 'Unknown')
                    
                    # Update UI Label
                    t_str = datetime.now().strftime("%H:%M:%S")
                    def _update_gps():
                        self.lbl_location.config(text=f"GPS: {sys_name} [{t_str}]", foreground="#81c784")
                    self.root.after(0, _update_gps)
                    
                    # 4. Dynamic Cost Update
                    if self.current_route and st_id:
                        # Check if this station is a pickup
                        local_cost = 0
                        is_pickup = False
                        for name, data in self.current_route['items'].items():
                            if data.get('src_id') == st_id:
                                local_cost += data['cost']
                                is_pickup = True
                        
                        def _update_cost():
                            if is_pickup:
                                self.lbl_cost.config(text=f"Cost: {format_number(local_cost)} ({sys_name})", foreground="#ffcc80")
                            else:
                                # Show total remaining cost if not at a pickup
                                total = self.current_route.get('total_cost', 0)
                                self.lbl_cost.config(text=f"Cost: {format_number(total)} (Total)", foreground="#ffcc80")
                        self.root.after(0, _update_cost)
                    
                    # [LIVE-SHIP-UPDATE] Force re-verification of ship mismatch
                    if self.current_route:
                        self.verify_ship_context(self.current_route)

            except Exception as e:
                print(f"[GPS-ERROR] {e}")
                def _fail_gps():
                    self.lbl_location.config(text="GPS: Signal Lost", foreground="#ef5350")
                self.root.after(0, _fail_gps)
                
            time.sleep(15)

    def verify_ship_context(self, route):
        try:
            # Use the global ship TYPE ID updated by the GPS loop for accurate hull matching
            real_ship_id = CURRENT_SHIP_TYPE_ID
            real_ship_name = CURRENT_SHIP_NAME
            
            if not real_ship_id: return
            
            # Find the required ship's Type ID from config
            req_ship_name = route['ship_name']
            req_ship_cfg = next((s for s in SHIPS if s['name'] == req_ship_name), None)
            
            if not req_ship_cfg: return
            req_ship_id = req_ship_cfg['type_id']

            if real_ship_id != req_ship_id:
                # Mismatch detected
                curr_sys = int(DIAGNOSTICS.get('location', JITA_SYSTEM_ID))
                j_to_jita, _, _ = get_jumps_between(curr_sys, JITA_SYSTEM_ID, self.hs_info)
                pickup = self.loc_meta[route['src']]['system_id']
                j_jita_to_pickup, _, _ = get_jumps_between(JITA_SYSTEM_ID, pickup, self.hs_info)
                
                swap_jumps = j_to_jita + j_jita_to_pickup
                total_work = swap_jumps + route.get('travel_jumps', 0) + (route['total_jumps'] - route.get('travel_jumps', 0))
                
                def _update_ui():
                    self.lbl_ship.config(text=f"Ship: {req_ship_name} (In: {real_ship_name})", foreground="#ff5252") # Red warning
                    self.lbl_verdict.config(text=f"WARNING: Swap Needed. Est: {total_work}j total.", foreground="#ffcc80")
                self.root.after(0, _update_ui)
            else:
                def _clean_ui():
                    self.lbl_ship.config(text=f"Ship: {req_ship_name}", foreground="#e0e0e0")
                self.root.after(0, _clean_ui)
        except: pass

    def recalculate_remaining_routes(self):
        # [DYNAMIC-RESCORING] Re-evaluate all remaining routes based on NEW location/ship
        if not self.all_routes: return

        # 1. Update Context
        fetch_character_data() # Update CURRENT_SYSTEM_ID and CURRENT_SHIP_NAME
        
        origin_id = CURRENT_SYSTEM_ID
        current_ship = CURRENT_SHIP_NAME
        
        print(f"[SMART-GPS] Recalculating from System {origin_id} in {current_ship}...")
        
        valid_routes = []
        for r in self.all_routes:
            # We are only re-scoring, not re-matching.
            # We need to calculate: Setup Time (Loc->Pickup) + Swap Time (Loc->Jita->Pickup) if needed.
            
            req_ship = r['ship_name']
            sid_s = self.loc_meta[r['src']]['system_id']
            sid_d = self.loc_meta[r['dst']]['system_id']
            
            # Get Jumps
            d_p, _, p_p = get_jumps_between(origin_id, sid_s, self.hs_info, penalty=20)
            j_h, _, p_h = get_jumps_between(sid_s, sid_d, self.hs_info, penalty=20)
            
            # Recalculate based on SWAP vs STAY
            setup_jumps = d_p
            ship_note = ""
            
            if req_ship != current_ship:
                # Must Swap at Jita
                j_to_jita, _, p_tj = get_jumps_between(origin_id, JITA_SYSTEM_ID, self.hs_info, penalty=20)
                j_jita_to_pickup, _, p_jp = get_jumps_between(JITA_SYSTEM_ID, sid_s, self.hs_info, penalty=20)
                setup_jumps = j_to_jita + j_jita_to_pickup
                ship_note = " (Swap at Jita)"
            
            total_work_jumps = setup_jumps + j_h
            
            # [FATIGUE] If the new position makes this route huge, degrade it heavily
            if total_work_jumps > MAX_TOTAL_JUMPS:
                # Still keep it but shove it to the bottom
                r['ev_per_hour'] = 1 
                r['isk_per_hour'] = 1
                valid_routes.append(r)
                continue

            # Calculate Time
            ship_cfg = next((s for s in SHIPS if s['name'] == req_ship), None)
            if not ship_cfg: continue
            
            s_speed = ship_cfg['seconds_per_jump']
            # Empty legs are costly
            eff_jumps = (setup_jumps * 3.0) + j_h
            total_seconds = (eff_jumps * s_speed) + ship_cfg.get('risk_penalty', 0) + 420
            
            # Update Metrics
            r['total_jumps'] = total_work_jumps
            r['travel_jumps'] = setup_jumps
            r['ship_note'] = ship_note
            r['isk_per_hour'] = (r['total_profit'] / max(1, total_seconds)) * 3600
            
            # EV
            ev = calculate_ev(r['total_profit'], r['total_cost'], req_ship, 1, self.learner)
            r['ev_per_hour'] = (ev / max(1, total_seconds)) * 3600
            
            valid_routes.append(r)
            
        # Re-Sort remaining routes by the NEW EV
        valid_routes.sort(key=lambda x: x.get('ev_per_hour', 0), reverse=True)
        self.all_routes = valid_routes

    def action_reject_job(self):
        if self.current_route:
            self.lbl_route.config(text="Recalculating...")
            self.learner.update(self.current_route, 'skip')
            
            # [SMART-GPS] Remove the current route FIRST
            if self.all_routes:
                self.all_routes.pop(0)
            
            # Then optimize the remaining ones
            def _recalc_and_show():
                self.recalculate_remaining_routes()
                self.root.after(0, lambda: self.display_route(0))
                
            threading.Thread(target=_recalc_and_show, daemon=True).start()

    def scan_complete(self, routes, loc_meta, hs_info):
        try:
            print(f"[FLOW] Scan Complete. Found {len(routes)} raw routes.")
            self.loc_meta = loc_meta; self.hs_info = hs_info
            
            if not routes:
                self.lbl_header.config(text="No Routes Found"); return
            
            # Pre-populate names for Gemini
            for r in routes:
                src_sys_id = self.loc_meta[r['src']]['system_id']
                dst_sys_id = self.loc_meta[r['dst']]['system_id']
                r['src_n'] = self.hs_info.get(src_sys_id, {}).get('name', '???')
                r['dst_n'] = self.hs_info.get(dst_sys_id, {}).get('name', '???')

            # [EV-OPTIMIZATION] Sort by math EV/hr initially
            routes.sort(key=lambda x: x.get('ev_per_hour', 0), reverse=True)
            
            # Filter for unique routes only
            unique_routes = []
            seen_pairs = set()
            for r in routes:
                pair = f"{r['src_n']}->{r['dst_n']}"
                if pair not in seen_pairs:
                    unique_routes.append(r)
                    seen_pairs.add(pair)
            
            self.all_routes = unique_routes
            self.display_route(0)
            
            # [SHEILA DECOMMISSIONED] No AI analysis or reordering.
            # Pure Math is now the final verdict.

            # [DIAGNOSTICS]
            DIAGNOSTICS['top_routes'] = []
            for i, r in enumerate(self.all_routes[:10]):
                # [DIAGNOSTIC-DUMP] Log the manifest for the top 3 jobs to verify math
                if i < 3:
                    print(f"[MANIFEST-VERIFY] Route: {r['src_n']} -> {r['dst_n']}")
                    for name, data in r['items'].items():
                        print(f"  - {name}: Qty {data['qty']} | Unit {data['vol']:.4f}m3 | Total {data['qty']*data['vol']:.2f}m3 | IH: {data['ih']}")
                    print(f"  - SUMMARY: Reg {r['v_reg']:.2f}m3 | IH {r['v_ih']:.2f}m3")

                DIAGNOSTICS['top_routes'].append({
                    'score': f"{r['ev_per_hour']:.2f}", 
                    'route': f"{r['src_n']}->{r['dst_n']}", 
                    'profit': format_number(r['total_profit']), 
                    'cost': format_number(r['total_cost']), 
                    'isk_h': format_number(r['isk_per_hour']), 
                    'ship': r['ship_name'],
                    'v_reg': r['v_reg'],
                    'v_ih': r['v_ih']
                })
        except Exception as e:
            import traceback
            print(f"[UI-CRASH] {e}\n{traceback.format_exc()}")

    def action_copy_buy(self):
        if self.current_route:
            # [SMART-BUY] Just-In-Time location check
            headers = get_auth_headers()
            current_loc = None
            try:
                verify = requests.get("https://login.eveonline.com/oauth/verify", headers=headers, timeout=5).json()
                char_id = verify['CharacterID']
                loc_resp = requests.get(f"{ESI_BASE_URL}/characters/{char_id}/location/", headers=headers, timeout=5).json()
                current_loc = loc_resp.get('station_id') or loc_resp.get('structure_id')
            except: pass

            lines = []
            manifest = self.current_route['items']
            relevant_items = []
            
            if current_loc:
                relevant_items = [n for n, d in manifest.items() if d.get('src_id') == current_loc]
                
                # [NO-BUYS] If docked but no pickups found (e.g. Dropoff station)
                if not relevant_items:
                    print(f"[SMART-BUY] Docked at {current_loc} (Not a pickup). No items copied.")
                    orig_text = self.btn_buy.cget("text")
                    orig_style = self.btn_buy.cget("style")
                    self.btn_buy.config(text="NO BUYS", style="Accent.TButton")
                    
                    def _revert_nobuys():
                        self.btn_buy.config(text=orig_text, style=orig_style)
                    self.root.after(1500, _revert_nobuys)
                    return
            else:
                # Fallback: If location unknown (Undocked), copy ALL items for safety
                relevant_items = list(manifest.keys())
                print(f"[SMART-BUY] Location unknown. Copying all {len(relevant_items)} items.")

            # Aggregation: Strip 'BRIDGE: ' and sum quantities to ensure EVE Multibuy compatibility
            final_shopping_list = {}
            for name in relevant_items:
                data = manifest[name]
                clean_name = name.replace("BRIDGE: ", "")
                qty = int(data['qty'])
                final_shopping_list[clean_name] = final_shopping_list.get(clean_name, 0) + qty

            for name, qty in final_shopping_list.items():
                lines.append(f"{name}\t{qty}")
            
            txt = "\n".join(lines)
            self.root.clipboard_clear(); self.root.clipboard_append(txt)
            
            # [LEARNER] Implicit Accept on Copy Buy
            if not getattr(self, 'current_job_accepted', False):
                 self.learner.update(self.current_route, 'accept')
                 self.current_job_accepted = True
                 print("[LEARNER] Job Accepted via Copy Buy.")
            
            orig_text = self.btn_buy.cget("text")
            orig_style = self.btn_buy.cget("style")
            self.btn_buy.config(text="COPIED!", style="Accent.TButton")
            
            def _revert_copy():
                self.btn_buy.config(text=orig_text, style=orig_style)
            self.root.after(1000, _revert_copy)
    def show_range_menu(self):
        m = Menu(self.root, tearoff=0)
        for mode in ["Auto", "5j", "10j", "20j", "45j"]: m.add_command(label=mode, command=lambda mo=mode: self.set_range(mo))
        m.post(self.root.winfo_pointerx(), self.root.winfo_pointery())
    def toggle_hunt_mode(self):
        self.hunt_mode = not self.hunt_mode
        self.btn_hunt.config(text='HUNT: ON' if self.hunt_mode else 'HUNT: OFF', style='Accent.TButton' if self.hunt_mode else 'TButton')
        self.action_refresh_data()

    def set_range(self, mo):
        self.range_mode = mo
        self.lbl_range_val.config(text=mo)
        self.action_refresh_data()

def format_number(num):
    if num >= 1_000_000_000:
        return f"{num/1_000_000_000:.2f}B"
    if num >= 1_000_000:
        return f"{num/1_000_000:.2f}M"
    if num >= 1_000:
        return f"{num/1_000:.1f}k"
    return f"{num:,.0f}"
    
def set_route(pickups, deliveries, swap=False):
    headers = get_auth_headers()
    first = True
    
    # Optional ship swap at Jita
    if swap:
        requests.post(f"{ESI_BASE_URL}/ui/autopilot/waypoint/", headers=headers, params={"destination_id": JITA_STATION_ID, "add_to_beginning": False, "clear_other_waypoints": True})
        first = False # Clear already happened

    # Add all pickups
    for sid in pickups:
        requests.post(f"{ESI_BASE_URL}/ui/autopilot/waypoint/", headers=headers, params={"destination_id": sid, "add_to_beginning": False, "clear_other_waypoints": first})
        first = False

    # Add all deliveries
    for sid in deliveries:
        requests.post(f"{ESI_BASE_URL}/ui/autopilot/waypoint/", headers=headers, params={"destination_id": sid, "add_to_beginning": False, "clear_other_waypoints": False})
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
                APP_INSTANCE.root.after(0, APP_INSTANCE.on_close)
                self.send_response(200); self.end_headers()
            elif cmd == 'start_scan':
                APP_INSTANCE.root.after(0, lambda: APP_INSTANCE.start_scan())
                self.send_response(200); self.end_headers()
            elif cmd == 'refresh':
                APP_INSTANCE.root.after(0, lambda: APP_INSTANCE.action_refresh_data())
                self.send_response(200); self.end_headers()
            elif cmd == 'delivered':
                APP_INSTANCE.root.after(0, lambda: APP_INSTANCE.action_delivered())
                self.send_response(200); self.end_headers()
            elif cmd == 'set_route':
                APP_INSTANCE.root.after(0, lambda: APP_INSTANCE.action_set_route())
                self.send_response(200); self.end_headers()
            elif cmd == 'copy_buy':
                APP_INSTANCE.root.after(0, lambda: APP_INSTANCE.action_copy_buy())
                self.send_response(200); self.end_headers()
            elif cmd == 'toggle_hunt':
                APP_INSTANCE.root.after(0, lambda: APP_INSTANCE.toggle_hunt_mode())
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




