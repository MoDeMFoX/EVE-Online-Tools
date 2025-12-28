import requests
import sqlite3
import json
import time
from datetime import datetime, timedelta
import sys
import os
from auth_manager import get_access_token
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Configuration
ZKILL_BASE_URL = "https://zkillboard.com/api"
DB_PATH = ".cache/eve_data.db"
RETENTION_DAYS = 30
MIN_GANK_COUNT = 4
GANKER_STANDING = -5.0
GANKER_LABEL_NAME = "Known Ganker"
ESI_BASE_URL = "https://esi.evetech.net/latest"

# NPC Starter Corporations (to be excluded from corp-level tagging)
NPC_CORP_IDS = {
    1000001, 1000044, 1000045, 1000077, 1000115, 1000165, 
    1000166, 1000167, 1000168, 1000169, 1000170, 1000171, 1000172
}

# Performance Settings
MAX_WORKERS = 100  # High concurrency for ESI/zKill
CONNECTION_POOL_SIZE = 100

# Cache for ship group IDs
SHIP_GROUP_CACHE = {}

def create_session():
    """Creates a high-performance session with connection pooling."""
    session = requests.Session()
    # Retry strategy to handle occasional hiccups
    retries = Retry(total=3, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])
    adapter = HTTPAdapter(pool_connections=CONNECTION_POOL_SIZE, pool_maxsize=CONNECTION_POOL_SIZE, max_retries=retries)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": "GankerCop/1.3 (Optimized); Mercurius Project",
        "Accept-Encoding": "gzip, deflate"
    })
    return session

# Global Session and Maps
SESSION = create_session()
UNIVERSE_MAP = {}
if os.path.exists(".cache/universe_map.json"):
    with open(".cache/universe_map.json", "r") as f:
        UNIVERSE_MAP = json.load(f)

_cached_token = None
_token_expiry = 0

def get_auth_headers():
    global _cached_token, _token_expiry
    # Simple internal cache to avoid refreshing token every 5 seconds in a single run
    if not _cached_token or time.time() > _token_expiry:
        _cached_token = get_access_token()
        _token_expiry = time.time() + 1000 # Tokens usually last 20 mins
    return {"Authorization": f"Bearer {_cached_token}"}

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''CREATE TABLE IF NOT EXISTS ganker_intel (
                        entity_id INTEGER PRIMARY KEY,
                        entity_type TEXT,
                        name TEXT,
                        last_gank_date TIMESTAMP,
                        first_added_date TIMESTAMP,
                        gank_count INTEGER DEFAULT 1
                    )''')
    conn.commit()
    return conn

def get_character_id(headers):
    verify = SESSION.get("https://login.eveonline.com/oauth/verify", headers=headers).json()
    return verify['CharacterID']

def get_or_create_label_id(char_id, headers):
    resp = SESSION.get(f"{ESI_BASE_URL}/characters/{char_id}/contacts/labels/", headers=headers)
    resp.raise_for_status()
    labels = resp.json()
    for label in labels:
        # Case-insensitive and whitespace-stripped match to be robust
        if label['label_name'].strip().lower() == GANKER_LABEL_NAME.lower():
            return label['label_id']
            
    print(f"CRITICAL ERROR: Label '{GANKER_LABEL_NAME}' not found in your EVE contact labels.")
    print(f"Available labels: {[l['label_name'] for l in labels]}")
    return None

def fetch_url(url):
    """Simple wrapper for threaded fetching."""
    try:
        resp = SESSION.get(url, timeout=10)
        if resp.status_code == 200:
            return resp.json()
        elif resp.status_code == 404:
            return None
    except:
        pass
    return None

def fetch_full_killmail(kid, khash):
    """Fetches full killmail data from ESI."""
    url = f"{ESI_BASE_URL}/killmails/{kid}/{khash}/"
    return fetch_url(url)

def fetch_zkill_history_parallel():
    print("Performing Parallel Deep Scan (30 Days)...")
    
    # Target Groups: Freighters(513), JFs(902), Industrials(28), Transports(380), Barges(463), Exhumers(543), Marauders(900)
    target_groups = [513, 902, 28, 380, 463, 543, 900]
    pages_per_group = 5 
    
    # 1. Build Task List
    tasks = []
    for gid in target_groups:
        for page in range(1, pages_per_group + 1):
            url = f"{ZKILL_BASE_URL}/groupID/{gid}/highsec/page/{page}/"
            tasks.append(url)
            
    id_hash_pairs = []
    
    print(f"  Launching {len(tasks)} concurrent zKill scrapers...")
    with ThreadPoolExecutor(max_workers=20) as executor:
        future_to_url = {executor.submit(fetch_url, url): url for url in tasks}
        
        for future in as_completed(future_to_url):
            data = future.result()
            if data:
                for k in data:
                    if 'killmail_id' in k and 'zkb' in k:
                        id_hash_pairs.append((k['killmail_id'], k['zkb']['hash']))

    # Deduplicate
    id_hash_pairs = list(set(id_hash_pairs))
    total_to_fetch = len(id_hash_pairs)
    print(f"  Found {total_to_fetch} potential ganks. Syncing details from ESI...")
    
    # 2. Parallel ESI Fetch
    full_kills = []
    cutoff_date = datetime.now() - timedelta(days=30)
    
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(fetch_full_killmail, kid, khash) for kid, khash in id_hash_pairs]
        
        done = 0
        for future in as_completed(futures):
            res = future.result()
            done += 1
            if done % 500 == 0:
                print(f"    Progress: {done}/{total_to_fetch}...")
                
            if res:
                kt_str = res.get('killmail_time', "").replace('Z', '').replace(' ', 'T')
                if kt_str:
                    try:
                        kt = datetime.fromisoformat(kt_str)
                        if kt >= cutoff_date:
                            full_kills.append(res)
                    except:
                        pass
                        
    return full_kills

def get_ship_group_id(type_id, conn):
    if type_id in SHIP_GROUP_CACHE:
        return SHIP_GROUP_CACHE[type_id]
        
    cursor = conn.cursor()
    cursor.execute("SELECT group_id FROM items WHERE type_id = ?", (type_id,))
    row = cursor.fetchone()
    if row and row[0]: 
        SHIP_GROUP_CACHE[type_id] = row[0]
        return row[0]
    
    # ESI fallback
    data = fetch_url(f"{ESI_BASE_URL}/universe/types/{type_id}/")
    gid = data.get('group_id') if data else 0
    if gid:
        SHIP_GROUP_CACHE[type_id] = gid
    return gid

def is_gank(killmail, conn):
    # 0. STRICT Highsec Check
    system_id = str(killmail.get('solar_system_id'))
    if system_id in UNIVERSE_MAP:
        security = UNIVERSE_MAP[system_id].get('s', 0)
        if security < 0.45: # Highsec is 0.5 to 1.0 (True sec can be 0.45+)
            return False
    
    victim = killmail.get('victim', {})
    attackers = killmail.get('attackers', [])
    player_attackers = [a for a in attackers if a.get('character_id')]
    
    if not player_attackers: return False

    # 1. STRICT Victim Check (Civilian/Hauler)
    victim_ship_id = victim.get('ship_type_id')
    if victim_ship_id:
        gid = get_ship_group_id(victim_ship_id, conn)
        # 28:Industrial, 513:Freighter, 543:Exhumer, 463:Barge, 380:Transport, 902:JF, 941:Industrial Command, 1283:Expedition Frig, 900:Marauder
        civilian_groups = {28, 513, 543, 463, 380, 902, 941, 1283, 900}
        if gid in civilian_groups:
            # Highsec check (solar_system_id) - zKill already filtered highsec, but let's be sure if we change source
            return True

    # 2. HEURISTIC Attacker Check (Common Gank Ships)
    # Catalyst: 671, Coercer: 16240, Thrasher: 16242, Tornado: 29990, Talos: 33156
    gank_hulls = {671, 16240, 16242, 29990, 4307, 16236, 16238, 32872, 32874, 32876, 32878, 33156}
    attacker_hulls = set(a.get('ship_type_id') for a in player_attackers)
    if attacker_hulls.intersection(gank_hulls): return True
    if len(player_attackers) >= 3: return True
        
    return False

def extract_all_entities(killmail):
    attackers = killmail.get('attackers', [])
    entities = {} # Use dict to store entity_id -> entity_type
    
    for a in attackers:
        char_id = a.get('character_id')
        if not char_id: continue 
        
        # Determine the single best entity to track for this specific attacker
        # Prioritize: Alliance > Corp > Character
        corp_id = a.get('corporation_id')
        
        if a.get('alliance_id'):
            target_id = a['alliance_id']
            target_type = 'alliance'
        elif corp_id and corp_id > 2000000 and corp_id not in NPC_CORP_IDS:
            target_id = corp_id
            target_type = 'corporation'
        else:
            target_id = char_id
            target_type = 'character'
            
        # Add to the mapping (if multiple attackers are in the same corp, it just overwrites with same type)
        entities[target_id] = target_type
            
    return entities.items()

def update_contacts(char_id, label_id, entities_to_add):
    if not entities_to_add: return True
    if label_id is None:
        print("  Aborting contact sync: Valid label ID required.")
        return False
        
    headers = get_auth_headers()
    
    # ESI POST /contacts/ can be finicky with label_ids in the query string.
    # We pass it as a single value which requests will format as label_ids=X.
    ids = sorted(list(set([e[0] for e in entities_to_add])))
    chunk_size = 100
    print(f"  Syncing {len(ids)} gankers to EVE Server (Using Label ID: {label_id})...")
    
    total_success = 0
    for i in range(0, len(ids), chunk_size):
        chunk = ids[i:i+chunk_size]
        params = {
            "standing": float(GANKER_STANDING), 
            "watched": "false", 
            "label_ids": label_id  # Passing as single int for label_ids=X
        }
        
        try:
            resp = SESSION.post(f"{ESI_BASE_URL}/characters/{char_id}/contacts/", headers=headers, json=chunk, params=params)
            if resp.status_code in [200, 201]:
                total_success += len(chunk)
            elif resp.status_code == 520 and "ContactsAddFull" in resp.text:
                print("  Warning: EVE Contact list is FULL. Cannot add more gankers.")
                return False
            else:
                print(f"    Warning: Chunk sync returned {resp.status_code}: {resp.text}")
        except Exception as e:
            print(f"    Sync error: {e}")
        
        time.sleep(0.5)
        
    print(f"  Successfully verified/updated {total_success} contacts with labels.")
    return True

def prune_old_gankers(char_id, conn):
    print("Performing Deep Sync Prune...")
    headers = get_auth_headers()
    
    # 1. Get all contacts from EVE (Handling pagination)
    all_contacts = []
    page = 1
    while True:
        resp = SESSION.get(f"{ESI_BASE_URL}/characters/{char_id}/contacts/", headers=headers, params={"page": page})
        if resp.status_code != 200: break
        data = resp.json()
        if not data: break
        all_contacts.extend(data)
        page += 1
        
    if not all_contacts: return

    # 2. Identify contacts with the "Known Ganker" label
    label_id = get_or_create_label_id(char_id, headers)
    
    if label_id is None:
        print("  Skipping contact pruning: 'Known Ganker' label not found.")
    else:
        ganker_contacts = []
        for c in all_contacts:
            labels = c.get('label_ids', [])
            if label_id in labels:
                 ganker_contacts.append(c['contact_id'])

        if ganker_contacts:
            # 3. Check database for who SHOULD be kept (within 30 days AND >= MIN_GANK_COUNT)
            cutoff = (datetime.now() - timedelta(days=RETENTION_DAYS)).isoformat()
            cursor = conn.cursor()
            cursor.execute("SELECT entity_id FROM ganker_intel WHERE last_gank_date >= ? AND gank_count >= ?", 
                           (cutoff, MIN_GANK_COUNT))
            valid_ids = set(row[0] for row in cursor.fetchall())
            
            # 4. Find entities in EVE that are NOT valid according to our DB
            to_remove = [cid for cid in ganker_contacts if cid not in valid_ids]
            
            if to_remove:
                print(f"  Pruning {len(to_remove)} unauthorized/old gankers from EVE...")
                chunk_size = 20
                for i in range(0, len(to_remove), chunk_size):
                    chunk = to_remove[i:i+chunk_size]
                    try:
                        SESSION.delete(f"{ESI_BASE_URL}/characters/{char_id}/contacts/", headers=headers, params={"contact_ids": chunk})
                    except Exception as e:
                        print(f"    Delete error: {e}")
                    time.sleep(0.5)
            else:
                print("  EVE Contact list is already in sync with database.")
        else:
            print("  No ganker contacts found to prune.")

    # 5. Clean up the database itself (Always happens)
    cutoff = (datetime.now() - timedelta(days=RETENTION_DAYS)).isoformat()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM ganker_intel WHERE last_gank_date < ?", (cutoff,))
    conn.commit()
    print("  Deep Sync Complete.")

def main():
    print("--- Ganker Cop v1.3 (Highly Optimized) ---")
    start_time = time.time()
    
    try:
        headers = get_auth_headers()
    except Exception as e:
        print(f"Auth failed: {e}. Run Dispatcher first.")
        return

    char_id = get_character_id(headers)
    print(f"Operating for Character ID: {char_id}")
    label_id = get_or_create_label_id(char_id, headers)
    
    if not os.path.exists(DB_PATH):
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        
    conn = init_db()
    
    # 1. High-Performance Fetch
    kills = fetch_zkill_history_parallel()
    print(f"Analyzed {len(kills)} verified recent kills.")
    
    new_threats = []
    cursor = conn.cursor()
    now_str = datetime.now().isoformat()
    
    # 2. Optimized Analysis
    print("Processing intel...")
    gank_count_total = 0
    
    # Track sightings in CURRENT batch to catch repeat offenders in one run
    # Format: { eid: {"count": X, "type": Y} }
    current_run_intel = {}
    
    for kill in kills:
        if is_gank(kill, conn):
            gank_count_total += 1
            involved = extract_all_entities(kill)
            for eid, etype in involved:
                if eid not in current_run_intel:
                    current_run_intel[eid] = {"count": 0, "type": etype}
                current_run_intel[eid]["count"] += 1
    
    # Batch Update Database and identify new targets for ESI sync
    for eid, info in current_run_intel.items():
        sightings = info["count"]
        etype = info["type"]
        
        # Check existing stats
        cursor.execute("SELECT gank_count FROM ganker_intel WHERE entity_id = ?", (eid,))
        row = cursor.fetchone()
        
        if row:
            old_count = row[0]
            new_total = old_count + sightings
            cursor.execute("UPDATE ganker_intel SET last_gank_date = ?, gank_count = ?, entity_type = ? WHERE entity_id = ?", 
                           (now_str, new_total, etype, eid))
            # If they just crossed the threshold, add to sync list
            if old_count < MIN_GANK_COUNT and new_total >= MIN_GANK_COUNT:
                new_threats.append((eid, etype))
        else:
            # First time seeing them
            cursor.execute("INSERT INTO ganker_intel VALUES (?, ?, ?, ?, ?, ?)",
                           (eid, etype, "Unknown", now_str, now_str, sightings))
            if sightings >= MIN_GANK_COUNT:
                print(f"  [TARGET] {eid} ({etype}) Sightings: {sightings}")
                new_threats.append((eid, etype))
    
    conn.commit()
    print(f"Analysis complete. Identified {gank_count_total} gank events in this scan.")
    
    # 2. Maintenance (Prune stale gankers using updated intel)
    prune_old_gankers(char_id, conn)
    
    # 3. Comprehensive Sync (Repairs missing labels and adds new threats)
    if label_id is not None:
        cursor.execute("SELECT entity_id, entity_type FROM ganker_intel WHERE gank_count >= ?", (MIN_GANK_COUNT,))
        all_active_gankers = cursor.fetchall()
        
        if all_active_gankers:
            success = update_contacts(char_id, label_id, all_active_gankers)
            if success:
                print(f"Sync complete. {len(all_active_gankers)} gankers verified/updated in EVE.")
        else:
            print("No gankers meeting the minimum gank count threshold.")
    else:
        print("SKIPPING SYNC: 'Known Ganker' label not found. Please create it in-game.")
        
    conn.close()
    
    elapsed = time.time() - start_time
    print(f"Cycle complete in {elapsed:.1f}s.")

if __name__ == "__main__":
    main()
