import tkinter as tk
from tkinter import ttk, messagebox
import requests
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

ESI_BASE_URL = "https://esi.evetech.net/latest"
JITA_44_ID = 60003760
THE_FORGE_ID = 10000002

class JitaPriceChecker:
    def __init__(self, root):
        self.root = root
        self.root.title("Jita Buy Appraisal Tool")
        self.root.geometry("600x700")
        
        # Style
        style = ttk.Style()
        style.theme_use('clam')
        style.configure("TLabel", font=('Segoe UI', 9))
        style.configure("TButton", font=('Segoe UI', 9, 'bold'))
        style.configure("Treeview.Heading", font=('Segoe UI', 9, 'bold'))
        
        # Main Layout
        main_frame = ttk.Frame(root, padding=10)
        main_frame.pack(fill='both', expand=True)
        
        # Input Area
        lbl_instr = ttk.Label(main_frame, text="Paste Item List (One per line):")
        lbl_instr.pack(anchor='w', pady=(0, 5))
        
        self.txt_input = tk.Text(main_frame, height=10, width=50, font=('Consolas', 9))
        self.txt_input.pack(fill='x', pady=(0, 10))

        # Context Menu for Paste
        self.context_menu = tk.Menu(root, tearoff=0)
        self.context_menu.add_command(label="Paste", command=lambda: self.txt_input.event_generate("<<Paste>>"))
        self.context_menu.add_command(label="Clear", command=lambda: self.txt_input.delete("1.0", tk.END))
        
        def show_context_menu(event):
            self.context_menu.post(event.x_root, event.y_root)
            
        self.txt_input.bind("<Button-3>", show_context_menu)
        
        # Actions
        btn_frame = ttk.Frame(main_frame)
        btn_frame.pack(fill='x', pady=(0, 10))
        
        self.btn_check = ttk.Button(btn_frame, text="Check Jita Buy Prices", command=self.start_check)
        self.btn_check.pack(side='left', fill='x', expand=True, padx=(0, 5))
        
        self.btn_clear = ttk.Button(btn_frame, text="Clear", command=lambda: self.txt_input.delete("1.0", tk.END))
        self.btn_clear.pack(side='right', padx=(5, 0))
        
        # Results Area
        results_frame = ttk.Frame(main_frame)
        results_frame.pack(fill='both', expand=True)

        cols = ("Item", "Qty", "Buy Price", "Sell Price", "Total Buy")
        self.tree = ttk.Treeview(results_frame, columns=cols, show='headings')
        self.tree.heading("Item", text="Item Name")
        self.tree.heading("Qty", text="Qty")
        self.tree.heading("Buy Price", text="Jita Buy (Unit)")
        self.tree.heading("Sell Price", text="Jita Sell (Low)")
        self.tree.heading("Total Buy", text="Total Buy Value")
        
        self.tree.column("Item", width=220)
        self.tree.column("Qty", width=40, anchor='center')
        self.tree.column("Buy Price", width=100, anchor='e')
        self.tree.column("Sell Price", width=100, anchor='e')
        self.tree.column("Total Buy", width=120, anchor='e')
        
        # Scrollbar
        scrollbar = ttk.Scrollbar(results_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscroll=scrollbar.set)
        
        scrollbar.pack(side='right', fill='y')
        self.tree.pack(side='left', fill='both', expand=True)

        # Status
        self.lbl_status = ttk.Label(main_frame, text="Ready", foreground="gray")
        self.lbl_status.pack(anchor='w', pady=(5, 0))
        
        # Totals
        self.lbl_grand_total = ttk.Label(main_frame, text="Grand Total (Buy): 0 ISK", font=('Segoe UI', 11, 'bold'))
        self.lbl_grand_total.pack(anchor='e', pady=(5, 0))

    def start_check(self):
        raw_text = self.txt_input.get("1.0", tk.END).strip()
        if not raw_text: return
        
        self.btn_check.state(['disabled'])
        self.lbl_status.config(text="Processing...")
        
        # Run in thread
        import threading
        threading.Thread(target=self.process_list, args=(raw_text,), daemon=True).start()

    def process_list(self, raw_text):
        lines = raw_text.split('\n')
        parsed_items = [] # (Clean Name, Qty)
        
        # 1. Parse Input
        for line in lines:
            line = line.strip()
            if not line: continue
            
            # Heuristic Parsing for EVE Lists (Tabs or multiple spaces)
            parts = [p.strip() for p in re.split(r'\t| {2,}', line) if p.strip()]
            
            qty = 1
            clean_name = line
            
            if len(parts) >= 2:
                # Common EVE Tab-Separated format: [Name] [Group] [Slot] [Qty]
                # OR [Name] [Qty]
                # Heuristic: Check if last part is a number.
                last_part = parts[-1].replace(',', '')
                if last_part.isdigit():
                    qty = int(last_part)
                    clean_name = parts[0]
                else:
                    # Check if first part is a quantity (e.g. "10 Tritanium")
                    first_part = parts[0].replace(',', '')
                    if first_part.isdigit():
                        qty = int(first_part)
                        clean_name = " ".join(parts[1:])
                    else:
                        # Fallback to name only
                        clean_name = parts[0]
            else:
                # Single part: Check for "10x Item" or "Item x10"
                match_leading = re.match(r'^([\d,]+)[x\s]+(.+)$', line, re.IGNORECASE)
                if match_leading:
                    qty = int(match_leading.group(1).replace(',', ''))
                    clean_name = match_leading.group(2).strip()
                else:
                    match_trailing = re.match(r'^(.+)\s+x([\d,]+)$', line, re.IGNORECASE)
                    if match_trailing:
                        qty = int(match_trailing.group(2).replace(',', ''))
                        clean_name = match_trailing.group(1).strip()
                    
            parsed_items.append({"name": clean_name, "qty": qty})

        if not parsed_items:
            self.finish_processing([])
            return

        # 2. Resolve IDs
        unique_names = list(set(p['name'] for p in parsed_items))
        name_to_id = self.resolve_ids(unique_names)
        
        # 3. Fetch Prices
        results = []
        grand_total = 0
        
        # Filter out unresolved
        resolved_items = [p for p in parsed_items if p['name'] in name_to_id]
        
        # Helper for threading
        def fetch_price(item_def):
            tid = name_to_id[item_def['name']]
            buy_price, sell_price = self.get_jita_prices(tid)
            return item_def, buy_price, sell_price

        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(fetch_price, item) for item in resolved_items]
            for f in as_completed(futures):
                item, buy_price, sell_price = f.result()
                total = buy_price * item['qty']
                results.append({
                    "name": item['name'],
                    "qty": item['qty'],
                    "buy": buy_price,
                    "sell": sell_price,
                    "total": total
                })
                grand_total += total
        
        # Add unresolved
        for item in parsed_items:
            if item['name'] not in name_to_id:
                 results.append({
                    "name": f"[Unknown] {item['name']}",
                    "qty": item['qty'],
                    "buy": 0,
                    "sell": 0,
                    "total": 0
                })
                
        self.root.after(0, self.finish_processing, results, grand_total)

    def resolve_ids(self, names):
        # ESI /universe/ids/
        mapping = {}
        # Bulk in chunks of 500
        for i in range(0, len(names), 500):
            chunk = names[i:i+500]
            try:
                resp = requests.post(
                    f"{ESI_BASE_URL}/universe/ids/",
                    json=chunk,
                    headers={"Accept": "application/json", "User-Agent": "Gemini Price Check"}
                )
                if resp.status_code == 200:
                    data = resp.json()
                    # Inventory types
                    for item in data.get('inventory_types', []):
                        mapping[item['name']] = item['id']
            except Exception as e:
                print(f"ID Resolve Error: {e}")
        return mapping

    def get_jita_prices(self, type_id):
        # Fetch Orders for Type in The Forge
        # Returns (max_buy, min_sell)
        try:
            url = f"{ESI_BASE_URL}/markets/{THE_FORGE_ID}/orders/"
            params = {"order_type": "all", "type_id": type_id}
            resp = requests.get(url, params=params)
            if resp.status_code == 200:
                orders = resp.json()
                # Filter for Jita 4-4 (60003760)
                jita_buy = [o for o in orders if o['location_id'] == JITA_44_ID and o['is_buy_order']]
                jita_sell = [o for o in orders if o['location_id'] == JITA_44_ID and not o['is_buy_order']]
                
                max_buy = max(o['price'] for o in jita_buy) if jita_buy else 0.0
                min_sell = min(o['price'] for o in jita_sell) if jita_sell else 0.0
                return max_buy, min_sell
        except:
            pass
        return 0.0, 0.0

    def finish_processing(self, results, grand_total=0):
        # Clear tree
        for item in self.tree.get_children():
            self.tree.delete(item)
            
        # Sort by Total Value desc
        results.sort(key=lambda x: x['total'], reverse=True)
        
        for r in results:
            self.tree.insert("", "end", values=(
                r['name'],
                r['qty'],
                f"{r['buy']:,.2f}",
                f"{r['sell']:,.2f}",
                f"{r['total']:,.2f}"
            ))
            
        self.lbl_grand_total.config(text=f"Grand Total (Buy): {grand_total:,.2f} ISK")
        self.lbl_status.config(text="Done.")
        self.btn_check.state(['!disabled'])

if __name__ == "__main__":
    root = tk.Tk()
    app = JitaPriceChecker(root)
    root.mainloop()