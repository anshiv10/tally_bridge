# Tally Bridge 2

Two-way sync and migration between ERPNext (v15 and v16) and TallyPrime. For every kind of data the user chooses the direction, whether it moves
automatically or only on request, and what happens when both sides changed.

| You choose | Options |
|---|---|
| Direction, per kind of data | Off · ERPNext to Tally · Tally to ERPNext · Both ways |
| When | Automatic (sync) · only when a **Tally Run** is started (migration, back-filling) |
| Create in ERPNext as | Draft · Submitted |
| If both sides changed | Ask me · Keep ERPNext · Keep Tally |
| A run does | **Match only** (links, creates nothing) · **Test** (does everything, then undoes it) · **Run for real** |

**Masters:** Accounts (with groups), Cost Centers, Customers, Suppliers, Units, Item Groups, Warehouses, Items.
**Transactions:** Sales, Credit Note, Purchase, Debit Note, Receipt, Payment, Contra, Journal.
**Migration only:** ledger opening balances (as draft Journal Entries).

Not covered: stock-only vouchers (Stock Journal, Delivery and Receipt Notes, Physical Stock), orders, payroll, budgets, opening stock,
foreign-currency invoices, and sending opening balances or account groups to Tally. A run names every voucher type it left out.

## How it works

```
ERPNext (Frappe Cloud)  <--HTTPS, outgoing only--  Tally Connector (Tally PC)  -->  TallyPrime, port 9000
ERPNext (same network)  ------------------ Direct mode ------------------------->  TallyPrime, port 9000
```

- **Tally Connection**: one per company. What to sync, account mapping, status.
- **Tally Run**: one migration, test or matching. Choose the data and the period.
- **Tally Sync Log**: one line per record, with the reason when something failed, and buttons to retry, link or ignore.
- **Tally Link**: remembers which Tally object is which ERPNext record. This is what prevents duplicates and echoes.
- **Tally vs ERPNext** (report): totals per month and type, and the list of differences.

## Set up

### 1. TallyPrime
1. Load the company. **F1 (Help) > Settings > Connectivity > Client/Server configuration**: act as **Both**, port **9000**. Restart Tally.
2. On the same computer open `http://localhost:9000`. It must say `TallyPrime Server is Running`.
3. If ERPNext will send vouchers: set the voucher types used to **Manual** numbering, or Automatic (Manual Override), so that Tally keeps ERPNext's number.
4. Take a Tally backup.

### 2. ERPNext
1. Install the app, then create a **Tally Connection** for the company. Save.
2. **Setup > Suggest Mapping**, correct the Tally ledger names, save. Use it again after the first *Match only*: it then also suggests the GST ledgers. Tick *Not kept in Tally* for internal stock accounts.
3. Tick **Enabled**, save.

### 3. Connector (when ERPNext is on Frappe Cloud)
1. In the Tally Connection: **Connector > Download Connector**. Put both files in one folder on the Tally computer, for example `C:\TallyConnector`.
2. **Connector > Create Connector Key**. Run `install_connector.bat` and type the three values.
3. It starts at every Windows sign-in. **Test Connection** must then say that the connector is running.

The connector only makes outgoing HTTPS calls. Do not open or forward port 9000 to the internet: Tally's port has no password.

### 4. First use, in this order
1. **Match only**, all masters and all transactions ticked, from the Start Date to today. Nothing is created.
2. Work through *Needs Review* and read the report **Tally vs ERPNext**.
3. **Test** the data you want, correct what failed, repeat until clean.
4. Back up both systems. **Run for real** for one month. Check the report. Then the rest.
5. Only then set directions to *Automatic*.

## Together with taal_inventory
- Drafts from Tally are created even when the medicine has no stock today. Submitting one moves stock and needs a batch, as for any invoice.
- Set *Purchase bills without items* to **Journal Entry**: purchase invoices there accept only items that have a Pharmacy Item.
- Medicine purchases come in as drafts without batch and expiry; fill those in before submitting.
- Stock alerts stay silent while a run is working.

## Rules the app keeps

- A record is linked, never copied, when it already exists: by Tally ID, by the marker ERPNext put into the narration, by the Tally number on the
  document (`custom_tally_voucher_ref`), or by the same party, date and amount when exactly one entry fits. Anything less certain asks.
- An invoice from Tally is kept only if ERPNext arrives at exactly Tally's total.
- A submitted document is never changed or cancelled by the app. Changes in Tally are reported for a person to decide.
- A ledger that exists in Tally keeps its name and group. A voucher that an accountant entered in Tally is never cancelled by ERPNext.
- One bad record never stops or undoes the others.
- If a rate has more decimals than ERPNext stores, the paise go to Round Off so that the bill total stays exact.

## Education Mode
Tally then accepts only the 1st, 2nd and 31st. Tick the option in the connection: every voucher sent is dated the 1st. For demos only.

## Working hours
The app also contains automatic login / logout check-ins (**Activity Tracking Settings**). They are switched off on a new installation.

## Tests
`bench --site <test site> run-tests --module tally_bridge.tests.test_sync` runs against a stand-in for Tally (`tests/fake_tally.py`). Never on a live site.
