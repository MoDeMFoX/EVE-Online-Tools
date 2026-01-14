# Mercurius Dispatcher - Production Log

## DEVELOPMENT RULES
1. **DO NOT EDIT ANYTHING WITHOUT EXPLAINING IT AND ASKING FOR PERMISSION.**
2. **DO NOT EDIT ANYTHING BEFORE MAKING A BACKUP.**
3. **DO NOT EDIT ANYTHING BEFORE LOGGING PROGRESS.**

## 2026-01-10

### [14:55] Fix Ares Ship ID
- **Why:** The application was using the deprecated or incorrect Type ID for the Ares (603, which is actually the Merlin). This caused a persistent "Ship Mismatch" warning (Red Text) even when the user was correctly piloting an Ares.
- **What:** Updated `SHIPS` list in `Mercurius.pyw` to use Type ID `11202` for the Ares.
- **Backup:** `backups/Mercurius_Fix_AresID.pyw`

## 2026-01-02

### [11:20] Deluge Variant Split
- **Why:** To support both standard and cargo-expanded fit options for the Deluge, matching the flexibility of the Avalanche configuration.
- **What:** Split the `Deluge` entry in `SHIPS` list:
    - **Deluge:** Standard configuration (Reg Cap: 5,760 m3).
    - **Deluge (Exp):** Renamed previous entry (Reg Cap: 9,363.6 m3).
- **Backup:** `backups/Mercurius_Deluge_Split.pyw`

### [11:10] Volume Display "Safe-Ceiling"
- **Why:** The UI was using standard rounding (nearest integer) for cargo volumes. A load of `27181.2 m3` was displayed as `27181`, which is technically insufficient space.
- **What:** Modified `display_route` in `Mercurius.pyw` to use `math.ceil()`. All cargo volumes are now rounded UP to the next whole number (e.g., `27181.2` -> `27182`), ensuring the displayed requirement is always safe.
- **Backup:** `backups/Mercurius_Fix_Rounding.pyw`

### [10:30] Infrastructure Hold Logic Fix
- **Why:** The application was incorrectly identifying general materials (like Minerals) as "Infrastructure Hold" compatible, causing the Multibuy clipboard export to overflow the actual ship capacity in-game.
- **What:** Refined `is_infrastructure_hold_item` in `Mercurius.pyw` to use a strict whitelist.
    - Removed broad "Category 4 (Material)" and "Category 87 (Fighter)" allowances.
    - Added specific whitelisted groups: Fuel Blocks, Ice Products, Moon Materials, Raw Ice, Structure Fighters, and Structure Components.
- **Backup:** `backups/Mercurius_Fix_Cargo.pyw`

---

## 2025-12-31

### [14:48] Strict GPS Synchronization
- **Why:** The scanner was occasionally pulling stale location data from ESI before the background GPS loop had established a lock, causing it to scan from the wrong system (e.g., Jita instead of Stacmon).
- **What:** Modified `fetch_character_data` in `Dispatcher_v2.pyw` to implement a strict wait loop. The main thread now blocks (up to 15s) until the background GPS thread confirms a valid ship and system ID.
- **Backup:** `backups/Dispatcher_v2_gps_wait.pyw`

### [14:40] Codebase Cleanup & Logic Consolidation
- **Why:** The file contained duplicate definitions of `run_gps_loop` and `verify_ship_context`, creating ambiguity about which version was running and causing potential race conditions.
- **What:** Removed the redundant, simpler versions of these methods, ensuring the application relies solely on the robust, background-threaded implementation.
- **Backup:** `backups/Dispatcher_v2_pre_cleanup.pyw`

### [14:55] Decommissioned AI Removal
- **Why:** The "Sheila" AI module and Google GenAI integration were decommissioned in favor of pure math-based dispatching. The code remained as dead weight.
- **What:** Removed `google.genai` imports, API key initialization, and `GENAI_CLIENT` logic from `Dispatcher_v2.pyw`.
- **Backup:** `backups/Dispatcher_v2_final_cleanup.pyw`

### [15:10] Final Renaming: Mercurius
- **Why:** The application is considered feature-complete and stable.
- **What:** Renamed `Dispatcher_v2.pyw` to `Mercurius.pyw`.

### [16:05] Global High-Value ROI Floor
- **Why:** To prevent expensive ships (like the Avalanche) from bypassing the risk/ROI rule simply because their hull value is massive. Previously, a 700M load on an Avalanche didn't trigger the "Load > Hull" rule, allowing low-margin trades that smaller ships correctly rejected.
- **What:** Modified the `[HULL-RISK-RULE]` in `Mercurius.pyw`. Now, if the cargo cost exceeds `avg_hull` **OR** `500,000,000 ISK`, a minimum 15% ROI is enforced (Increased from 10%). This ensures all "Large Purchases" respect the income rule regardless of the ship used.
- **Backup:** `backups/Mercurius_v1_ROI_Fix.pyw`

---

## 2025-12-30 (Golden State Baseline)

### HUNT Mode & Risk Logic Integration
- **Why:** To enable high-value "Snipe" trades while protecting the ship from ganks and ensuring efficient cargo usage.
- **What:** 
    - Integrated "Snipe Hunt" logic (Global scan >50% ROI).
    - Implemented linear hull-risk multiplier (`Load Cost / Avg Hull Price`).
    - Fixed cargo fitting logic to strictly respect the 45,000m3 Infrastructure Hold limit.
    - Integrated Contraband filtering.
- **Backup:** `backups/Dispatcher_v2_sovereign_gps.pyw` (Approximate baseline)
