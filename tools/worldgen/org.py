"""World generator, part 1: Voltaro's people and suppliers (WORLD_SPEC §2).

The structure (who reports to whom, roles, delegations, the 8 fixed vendors) is fixed by
the spec. Only names and the 52 background vendors are random, and that randomness is
seeded, so the same seed always produces exactly the same company.
"""

import random
import sqlite3
from dataclasses import dataclass

from faker import Faker


@dataclass(frozen=True)
class Employee:
    emp_id: str
    name: str
    dept: str
    role: str
    manager_id: str | None


@dataclass(frozen=True)
class Delegation:
    delegation_id: str
    delegator_id: str
    delegate_id: str
    scope: str
    start_date: str
    end_date: str


@dataclass(frozen=True)
class Vendor:
    vendor_id: str
    name: str
    category: str
    invoice_format: str


@dataclass(frozen=True)
class Org:
    employees: tuple[Employee, ...]
    delegations: tuple[Delegation, ...]
    vendors: tuple[Vendor, ...]


# --- WORLD_SPEC §2.1: (number, dept, role, manager number) for the two support functions
_CENTRAL = [
    (1, "FIN", "finance_controller", None),
    (2, "FIN", "refund_manager", 1),
    (3, "FIN", "refund_manager", 1),
    (4, "FIN", "support_lead", 1),
    (5, "FIN", "support_agent", 4),
    (6, "FIN", "support_agent", 4),
    (7, "PRC", "head_of_procurement", None),
    (8, "PRC", "procurement_officer", 7),
]

# The four operational departments share one shape: a head, two team leads, five staff.
_DEPARTMENTS = {  # dept: (head, {team lead: [staff]})
    "OPS": (9, {10: [12, 13, 14], 11: [15, 16]}),
    "FAC": (17, {18: [20, 21, 22], 19: [23, 24]}),
    "IT": (25, {26: [28, 29, 30], 27: [31, 32]}),
    "MKT": (33, {34: [36, 37, 38], 35: [39, 40]}),
}

# --- WORLD_SPEC §2.3
DELEGATIONS = (
    Delegation("D-1", "EMP-10", "EMP-12", "PO_L1", "2026-07-06", "2026-07-17"),
    Delegation("D-2", "EMP-18", "EMP-22", "PO_L1", "2026-11-16", "2026-11-27"),
    Delegation("D-3", "EMP-26", "EMP-27", "PO_L1", "2026-08-10", "2026-08-21"),
    Delegation("D-4", "EMP-34", "EMP-36", "PO_L1", "2026-09-14", "2026-09-25"),
)

# --- WORLD_SPEC §2.4
FIXED_VENDORS = {
    7: ("Larkspur Office Interiors", "Furniture", "LOI-NNNN"),
    12: ("Northpeak IT Solutions", "IT hardware", "NP/NNNN"),
    19: ("Suncrest Stationers", "Stationery", "INV-NNNN"),
    23: ("Ravi Print & Signage", "Printing", "RPS-NNNN"),
    27: ("Coastal Cleaning Co", "Housekeeping", "CCC-NNNN"),
    31: ("Brightwater Logistics", "Logistics", "BWL-NNNN"),
    35: ("Tarang Electricals", "Electrical", "TE-NNNN"),
    44: ("Meridian Facility Services", "Facility services", "MFS/YYYY/NNNN"),
}
_CATEGORY_SUFFIX = {
    "IT hardware": "Infotech",
    "Stationery": "Stationers",
    "Housekeeping": "Housekeeping Services",
    "Logistics": "Logistics",
    "Printing": "Printers",
    "Electrical": "Electricals",
    "Furniture": "Furnishers",
    "Facility services": "Facility Management",
    "Catering": "Caterers",
    "Security services": "Security Services",
    "Telecom": "Telecom",
    "Marketing services": "Media & Marketing",
}
_INVOICE_PATTERNS = ("{p}-NNNN", "{p}/NNNN", "{p}NNNN", "{p}/YYYY/NNNN")
VENDOR_COUNT = 60


def build_org(seed: int) -> Org:
    """The whole organisation for one seed. Pure function: no database, no global state."""
    fake = Faker("en_IN")
    fake.seed_instance(seed)
    rng = random.Random(seed)
    return Org(_employees(fake), DELEGATIONS, _vendors(fake, rng))


def _employees(fake: Faker) -> tuple[Employee, ...]:
    rows = list(_CENTRAL)
    for dept, (head, teams) in _DEPARTMENTS.items():
        rows.append((head, dept, "dept_head", None))
        for lead, staff in teams.items():
            rows.append((lead, dept, "team_lead", head))
            rows.extend((member, dept, "staff", lead) for member in staff)
    rows.sort()  # by employee number, so every manager is created before their team
    return tuple(
        Employee(f"EMP-{n}", fake.name(), dept, role, f"EMP-{manager}" if manager else None)
        for n, dept, role, manager in rows
    )


def _vendors(fake: Faker, rng: random.Random) -> tuple[Vendor, ...]:
    used_names = {name for name, _, _ in FIXED_VENDORS.values()}
    vendors = []
    for n in range(1, VENDOR_COUNT + 1):
        if n in FIXED_VENDORS:
            name, category, invoice_format = FIXED_VENDORS[n]
        else:
            category = rng.choice(sorted(_CATEGORY_SUFFIX))
            name = f"{fake.last_name()} {_CATEGORY_SUFFIX[category]}"
            while name in used_names:  # vendor names must be unique
                name = f"{fake.last_name()} {_CATEGORY_SUFFIX[category]}"
            prefix = "".join(word[0] for word in name.split() if word[0].isalpha()).upper()
            invoice_format = rng.choice(_INVOICE_PATTERNS).format(p=prefix)
        used_names.add(name)
        vendors.append(Vendor(f"VEN-{n}", name, category, invoice_format))
    return tuple(vendors)


def insert_org(conn: sqlite3.Connection, org: Org) -> None:
    """Write the organisation into an empty Voltaro database."""
    with conn:
        conn.executemany(
            "INSERT INTO employees VALUES (?, ?, ?, ?, ?)",
            [(e.emp_id, e.name, e.dept, e.role, e.manager_id) for e in org.employees],
        )
        conn.executemany(
            "INSERT INTO delegations VALUES (?, ?, ?, ?, ?, ?)",
            [
                (d.delegation_id, d.delegator_id, d.delegate_id, d.scope, d.start_date, d.end_date)
                for d in org.delegations
            ],
        )
        conn.executemany(
            "INSERT INTO vendors VALUES (?, ?, ?, ?)",
            [(v.vendor_id, v.name, v.category, v.invoice_format) for v in org.vendors],
        )
