"""What Voltaro sells, and who buys it: item descriptions and customers (WORLD_SPEC §1, §13.2)."""

import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from faker import Faker

# (item, lowest price, highest price) in whole rupees
CATALOGUE = (
    ("USB-C charging cable", 199, 599),
    ("Electric kettle 1.5 L", 699, 1999),
    ("Wireless mouse", 399, 1499),
    ("Power bank 20000 mAh", 999, 2499),
    ("Wireless earbuds", 1199, 4999),
    ("Smart fitness band", 1499, 3999),
    ("Bluetooth speaker", 1499, 7999),
    ("Mixer grinder 750 W", 2499, 5999),
    ("Air fryer 4 L", 3999, 9999),
    ("Smartwatch", 2999, 24999),
    ("Microwave oven 25 L", 6999, 15999),
    ("Smartphone 128 GB", 9999, 34999),
    ("32-inch LED TV", 10999, 17999),
    ("43-inch 4K smart TV", 22999, 44999),
    ("Laptop 14-inch", 29999, 89999),
    ("Front-load washing machine 7 kg", 24999, 44999),
    ("Double-door refrigerator 260 L", 24999, 39999),
    ("Split AC 1.5 ton", 29999, 54999),
    ("55-inch OLED TV", 89999, 150000),
)
ACCESSORIES = ("USB-C charging cable", "Screen guard", "Extended warranty card", "Wall mount kit")

DELHI_NCR = ("Delhi", "New Delhi", "Gurugram", "Noida", "Ghaziabad", "Faridabad")
OTHER_CITIES = (
    "Mumbai",
    "Bengaluru",
    "Hyderabad",
    "Chennai",
    "Kolkata",
    "Pune",
    "Jaipur",
    "Lucknow",
    "Chandigarh",
    "Ahmedabad",
    "Indore",
    "Bhopal",
    "Kochi",
    "Dehradun",
)
DELHI_NCR_SHARE = 0.45  # WORLD_SPEC §1: about 45% of customers are in Delhi NCR


def items_for(paid_paise: int, rng: random.Random) -> str:
    """A believable description for an order of this value, e.g. 'Air fryer 4 L + Screen guard'."""
    rupees = paid_paise // 100
    fitting = [name for name, low, high in CATALOGUE if low <= rupees <= high]
    if fitting:
        main = rng.choice(fitting)
    else:  # cheaper than everything or between price bands: the dearest item it can cover
        affordable = [name for name, low, _ in CATALOGUE if low <= rupees]
        main = affordable[-1] if affordable else CATALOGUE[0][0]
    if rng.random() < 0.3:
        return f"{main} + {rng.choice(ACCESSORIES)}"
    return main


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    email: str
    city: str
    created_at: str


def make_customer(customer_id: str, created_at: datetime, fake: Faker, rng: random.Random) -> Customer:
    name = fake.name()
    handle = "".join(ch for ch in name.lower() if ch.isalpha())
    number = customer_id.removeprefix("CUST-")
    city = rng.choice(DELHI_NCR) if rng.random() < DELHI_NCR_SHARE else rng.choice(OTHER_CITIES)
    # example.com is reserved for documentation, so these can never be real people's addresses
    email = f"{handle}{number}@example.com"
    return Customer(customer_id, name, email, city, created_at.isoformat(timespec="seconds"))


def insert_customers(conn: sqlite3.Connection, customers: list[Customer]) -> None:
    with conn:
        conn.executemany(
            "INSERT INTO customers VALUES (?, ?, ?, ?, ?)",
            [(c.customer_id, c.name, c.email, c.city, c.created_at) for c in customers],
        )
