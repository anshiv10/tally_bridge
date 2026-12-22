"""Names shared by the whole sync engine. Pure data, no Frappe imports."""

TO_TALLY = "ERPNext to Tally"
TO_ERP = "Tally to ERPNext"
BOTH = "Both ways"
OFF = "Off"

# Order matters: what others depend on comes first.
MASTERS = ["Accounts", "Cost Centers", "Customers", "Suppliers", "Units", "Item Groups", "Warehouses", "Items"]
VOUCHERS = ["Sales", "Credit Note", "Purchase", "Debit Note", "Receipt", "Payment", "Contra", "Journal"]
ALL_TYPES = MASTERS + VOUCHERS
ORDER = {t: i for i, t in enumerate(ALL_TYPES)}

MASTER_DOCTYPE = {
    "Accounts": "Account",
    "Cost Centers": "Cost Center",
    "Customers": "Customer",
    "Suppliers": "Supplier",
    "Units": "UOM",
    "Item Groups": "Item Group",
    "Warehouses": "Warehouse",
    "Items": "Item",
}
DOCTYPE_MASTER = {v: k for k, v in MASTER_DOCTYPE.items()}

# ERPNext doctype -> object kind in Tally
KIND = {
    "Customer": "Ledger",
    "Supplier": "Ledger",
    "Account": "Ledger",
    "Cost Center": "Cost Centre",
    "UOM": "Unit",
    "Item Group": "Stock Group",
    "Warehouse": "Godown",
    "Item": "Stock Item",
}
VOUCHER_DOCTYPES = ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry")

# The 28 groups every Tally company starts with:
# name -> (root type, parent group in Tally or "", likely ERPNext group names, account type)
TALLY_GROUPS = {
    "Capital Account": ("Equity", "", ["Capital Account", "Equity", "Capital Stock"], ""),
    "Reserves & Surplus": ("Equity", "Capital Account", ["Reserves and Surplus"], ""),
    "Current Assets": ("Asset", "", ["Current Assets"], ""),
    "Bank Accounts": ("Asset", "Current Assets", ["Bank Accounts"], "Bank"),
    "Cash-in-Hand": ("Asset", "Current Assets", ["Cash In Hand", "Cash-in-Hand"], "Cash"),
    "Deposits (Asset)": ("Asset", "Current Assets", ["Securities and Deposits", "Deposits"], ""),
    "Loans & Advances (Asset)": ("Asset", "Current Assets", ["Loans and Advances (Assets)", "Loans and Advances"], ""),
    "Stock-in-Hand": ("Asset", "Current Assets", ["Stock Assets"], "Stock"),
    "Sundry Debtors": ("Asset", "Current Assets", ["Accounts Receivable"], "Receivable"),
    "Current Liabilities": ("Liability", "", ["Current Liabilities"], ""),
    "Duties & Taxes": ("Liability", "Current Liabilities", ["Duties and Taxes"], "Tax"),
    "Provisions": ("Liability", "Current Liabilities", ["Provisions"], ""),
    "Sundry Creditors": ("Liability", "Current Liabilities", ["Accounts Payable"], "Payable"),
    "Fixed Assets": ("Asset", "", ["Fixed Assets"], ""),
    "Investments": ("Asset", "", ["Investments"], ""),
    "Loans (Liability)": ("Liability", "", ["Loans (Liabilities)"], ""),
    "Bank OD A/c": ("Liability", "Loans (Liability)", ["Bank Overdraft Account", "Loans (Liabilities)"], ""),
    "Bank OCC A/c": ("Liability", "Loans (Liability)", ["Loans (Liabilities)"], ""),
    "Secured Loans": ("Liability", "Loans (Liability)", ["Loans (Liabilities)"], ""),
    "Unsecured Loans": ("Liability", "Loans (Liability)", ["Loans (Liabilities)"], ""),
    "Misc. Expenses (ASSET)": ("Asset", "", ["Miscellaneous Expenses (Asset)"], ""),
    "Suspense A/c": ("Liability", "", ["Current Liabilities"], ""),
    "Branch / Divisions": ("Liability", "", ["Branch / Divisions"], ""),
    "Sales Accounts": ("Income", "", ["Direct Income", "Sales Accounts"], "Income Account"),
    "Purchase Accounts": ("Expense", "", ["Direct Expenses", "Purchase Accounts"], "Expense Account"),
    "Direct Incomes": ("Income", "", ["Direct Income"], "Income Account"),
    "Direct Expenses": ("Expense", "", ["Direct Expenses"], "Expense Account"),
    "Indirect Incomes": ("Income", "", ["Indirect Income"], "Income Account"),
    "Indirect Expenses": ("Expense", "", ["Indirect Expenses"], "Expense Account"),
}
