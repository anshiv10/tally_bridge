# Tally Bridge

ERPNext app that:

1. Sends submitted **Sales Invoices, Purchase Invoices, Payment Entries** (and optionally Journal Entries) to **TallyPrime** as vouchers, one way, automatically. Every attempt is kept in **Tally Sync Log**.
2. Records **working hours automatically**: login = IN, logout = OUT, no activity for N minutes = OUT at the last activity time, a day-end safety close. It saves standard **Employee Checkin** records, so HRMS Auto Attendance can mark **Attendance**.

Works with Frappe/ERPNext/HRMS v15. TallyPrime can be licensed or in Education Mode.

---

## Part A: Set up TallyPrime (Windows)

1. Open TallyPrime → **Work in Educational Mode**.
2. Create the company: **Create Company** → Name e.g. `Sample Industries`, State e.g. `Kerala`, Financial year beginning `1-Apr-2026`, Books beginning `1-Apr-2026`. Save.
3. Switch on Tally's XML port: **F1 (Help) → Settings → Connectivity → Client/Server configuration**
   - TallyPrime acts as: **Both** (or Server)
   - Enable ODBC: **Yes**
   - Port: **9000**
   - Accept, then close and reopen TallyPrime if asked.
4. **Keep the company open.** Tally only accepts data for a company that is loaded.
5. (Optional) Voucher numbering. To keep the ERPNext number as the Tally voucher number: Alter **Sales**, **Receipt**, **Purchase** and **Payment** voucher types → Method of voucher numbering = **Manual** (or Automatic (Manual Override)).
6. Test from Windows: open `http://localhost:9000` in a browser. You should see `TallyPrime Server is Running`.

**Education Mode rule:** Tally accepts only the **1st, 2nd and 31st** of a month. In Tally Settings tick **Tally is in Education Mode**: each voucher is then dated the 1st of its month in Tally. Make sure that month falls inside the Tally company's financial year.

## Part B: Let ERPNext (WSL Ubuntu) reach Tally (Windows)

ERPNext runs inside WSL and Tally runs on Windows, so they are two different network addresses.

**Option 1 (Windows 11, simplest): mirrored networking.** Then `http://127.0.0.1:9000` works from WSL.

```powershell
# PowerShell on Windows
notepad $env:USERPROFILE\.wslconfig
```
Put this in the file and save:
```
[wsl2]
networkingMode=mirrored
```
Then run `wsl --shutdown` in PowerShell and open Ubuntu again.

**Option 2: use the Windows IP.**

```bash
# in Ubuntu (WSL)
ip route show | grep -i default | awk '{print $3}'   # e.g. 172.28.160.1
```
Allow port 9000 through Windows Firewall (PowerShell **as Administrator**):
```powershell
New-NetFirewallRule -DisplayName "TallyPrime 9000" -Direction Inbound -Protocol TCP -LocalPort 9000 -Action Allow
```
This IP can change after a reboot. Check it again before a demo.

**Test from WSL (must pass before going further):**
```bash
curl http://127.0.0.1:9000          # Option 1
curl http://172.28.160.1:9000       # Option 2, your IP
```
Expected: `<RESPONSE>TallyPrime Server is Running</RESPONSE>`

## Part C: Install the app on ERPNext

```bash
cd ~/frappe/frappe-bench                      # your bench folder
bench --site harshiv list-apps                # need frappe, erpnext, hrms
# if hrms is missing:
# bench get-app hrms --branch version-15 && bench --site harshiv install-app hrms

bench get-app /path/to/tally_bridge           # folder you unzipped (or your private Git repo URL)
bench --site harshiv install-app tally_bridge
bench --site harshiv migrate
bench build --app tally_bridge
bench --site harshiv enable-scheduler
bench start                                   # keep running; it runs the web, worker and scheduler
```

## Part D: Configure (once)

**Tally Settings** (search "Tally Settings"):
1. Tally Server URL: `http://127.0.0.1:9000` (Option 1) or `http://<Windows IP>:9000`.
2. Company Name in Tally: exactly as in TallyPrime.
3. ERPNext Company: your demo company. Sync From Date: e.g. `01-04-2026`.
4. Tick **Tally is in Education Mode**.
5. **Setup → Suggest Mapping**, check the names, **Save**.
6. **Setup → Create Mapped Ledgers in Tally**. This creates Sales Account, Round Off, GST and bank ledgers in Tally.
7. **Test Connection** → "Tally is reachable". Tick **Enable Tally Sync** → **Save**.

**Activity Tracking Settings** (for a live demo): ping every **1** minute, idle **2** minutes. (Real use: 5 and 30.)

**Employees:** each employee must have **User ID** set (Employee → User ID). Optional: give them a Default Shift with **Enable Auto Attendance** on the Shift Type.

## Part E: Demo script

1. **Sales Invoice** → customer, item, taxes → Submit (keep *Update Stock* unticked). Within seconds the form shows **Tally: Synced**. In Tally: **Day Book** → **F2** to 1st of the month → voucher is there.
2. **Create → Payment** → Submit → Receipt voucher in Tally.
3. **Tally Sync Log** shows every entry, with the exact XML sent and Tally's reply.
4. **Tally closed test:** close TallyPrime → submit an invoice → it shows **Queued**. Reopen Tally (load the company) → within 2 minutes it becomes **Synced** (or Tally Settings → Setup → Send Waiting Entries Now).
5. **Cancel** a synced invoice → the voucher is cancelled in Tally.
6. **Working hours:** in a private window log in as an employee user → **Employee Checkin** IN appears. Leave it idle 2–3 minutes → OUT at the last activity time. Move the mouse → new IN. Click Logout → OUT. See **Work Session** for the reasons and minutes.

## Troubleshooting

| What you see | Fix |
|---|---|
| Log says "Tally not reachable" | Tally closed, wrong URL, or firewall. Run the `curl` test in Part B. |
| `Ledger '...' does not exist` | Map the account or create the ledger in Tally, then **Retry** on the log. |
| "Map these accounts ..." | An account in the entry has no mapping. Add it in Tally Settings → Retry. |
| Voucher date rejected | Education Mode is on in Tally: tick it in Tally Settings, and check the Tally company's financial year. |
| Log stays Queued while Tally is open | Is `bench start` running? Is the scheduler on (`bench --site harshiv enable-scheduler`)? |
| No Employee Checkin | Employee has no User ID, or user is Administrator, or Activity Tracking is disabled. |

Raven: the activity ping runs on ERPNext desk pages. People who work only inside Raven need the same ping added to Raven's frontend.
