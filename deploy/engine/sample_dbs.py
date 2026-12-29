"""Creates and seeds local SQLite sample databases on first run."""

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path


SAMPLE_DATABASES = {
    "ecommerce": {
        "id": "ecommerce",
        "name": "Retail Store (Orders & Products)",
        "filename": "ecommerce.db",
        "description": "Customers, products, orders, line items, and product reviews (2024-2026).",
        "starter_prompts": [
            "Show top 5 customers by total spending in 2025",
            "Find expensive Electronics products",
            "Total revenue by category for delivered orders",
            "Which customers spent over $1500?",
            "Average rating per product category",
            "Monthly order count in 2025",
        ],
    },
    "healthcare": {
        "id": "healthcare",
        "name": "City Clinic (Visits & Billing)",
        "filename": "healthcare.db",
        "description": "Hospital departments, doctors, patients, appointments, and billing records.",
        "starter_prompts": [
            "Show top 5 doctors by appointment count",
            "Find patients with billing amount over $1200",
            "Average consultation fee by department",
            "Count completed appointments in Cardiology",
            "List senior doctors with experience over 10 years",
        ],
    },
    "university": {
        "id": "university",
        "name": "College Academics",
        "filename": "university.db",
        "description": "Academic departments, courses, students, and semester enrollments.",
        "starter_prompts": [
            "Show top 5 students by GPA",
            "Average grade points by department",
            "Count students enrolled in Computer Science",
            "Find courses with credits over 3",
            "List honor roll students with GPA above 3.7",
        ],
    },
}


def ensure_sample_databases(db_dir: Path) -> dict[str, Path]:
    db_dir.mkdir(parents=True, exist_ok=True)
    builders = {
        "ecommerce": _seed_ecommerce,
        "healthcare": _seed_healthcare,
        "university": _seed_university,
    }
    paths: dict[str, Path] = {}
    for db_id, meta in SAMPLE_DATABASES.items():
        path = db_dir / meta["filename"]
        if not path.exists():
            builders[db_id](path)
        paths[db_id] = path
    return paths


def _seed_ecommerce(path: Path) -> None:
    rng = random.Random(42)
    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute("PRAGMA foreign_keys = ON;")

    cur.executescript(
        """
        CREATE TABLE customers (
            customer_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            city TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            signup_date TEXT NOT NULL
        );

        CREATE TABLE products (
            product_id INTEGER PRIMARY KEY,
            product_name TEXT NOT NULL,
            category TEXT NOT NULL,
            price REAL NOT NULL,
            stock_qty INTEGER NOT NULL,
            supplier TEXT NOT NULL
        );

        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL,
            order_date TEXT NOT NULL,
            status TEXT NOT NULL,
            payment_method TEXT NOT NULL,
            total_amount REAL NOT NULL,
            FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
        );

        CREATE TABLE order_items (
            item_id INTEGER PRIMARY KEY,
            order_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(order_id),
            FOREIGN KEY (product_id) REFERENCES products(product_id)
        );

        CREATE TABLE reviews (
            review_id INTEGER PRIMARY KEY,
            product_id INTEGER NOT NULL,
            customer_id INTEGER NOT NULL,
            rating INTEGER NOT NULL,
            review_date TEXT NOT NULL,
            comment TEXT NOT NULL,
            FOREIGN KEY (product_id) REFERENCES products(product_id),
            FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
        );
        """
    )

    first_names = [
        "Alice", "Bob", "Carol", "David", "Elena", "Farhan", "Grace", "Hector",
        "Isha", "Julian", "Kavya", "Liam", "Maya", "Noah", "Olivia", "Pranav",
        "Quinn", "Riya", "Samuel", "Tara", "Umar", "Vikram", "Wendy", "Xavier",
        "Yara", "Zane", "Aarav", "Bella", "Cyrus", "Diya",
    ]
    last_names = [
        "Chen", "Patel", "Johnson", "Martinez", "Kim", "Nair", "Thompson", "Garcia",
        "Reddy", "Brooks", "Sharma", "OConnor", "Lopez", "Singh", "Wright", "Mehta",
        "Foster", "Kapoor", "Hughes", "Verma", "Khan", "Rao", "Bennett", "Diaz",
        "Malik", "Cooper", "Joshi", "Ross", "Iyer", "Das",
    ]
    cities = [
        ("New York", "USA"), ("San Francisco", "USA"), ("Austin", "USA"),
        ("Seattle", "USA"), ("London", "UK"), ("Toronto", "Canada"),
        ("Bengaluru", "India"), ("Singapore", "Singapore"), ("Berlin", "Germany"),
    ]
    tiers = ["Bronze", "Silver", "Gold", "Platinum"]

    customers = []
    start_signup = date(2023, 1, 15)
    for idx in range(1, 31):
        fn, ln = first_names[idx - 1], last_names[idx - 1]
        city, country = cities[idx % len(cities)]
        tier = tiers[(idx + rng.randint(0, 2)) % len(tiers)]
        signup = (start_signup + timedelta(days=rng.randint(0, 650))).isoformat()
        customers.append((idx, f"{fn} {ln}", f"{fn.lower()}.{ln.lower()}@mail.test", city, country, tier, signup))

    cur.executemany("INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?, ?)", customers)

    products = [
        (1, "ThinkBook 15 Laptop", "Electronics", 1299.00, 18, "Northstar Tech"),
        (2, "Series 8 Sport Watch", "Electronics", 449.00, 42, "Northstar Tech"),
        (3, "QuietStudio Headphones", "Electronics", 299.00, 55, "AudioCraft"),
        (4, "Mirrorless 4K Camera", "Electronics", 899.00, 12, "LensWorks"),
        (5, "100W USB-C Charger", "Electronics", 79.00, 120, "AudioCraft"),
        (6, "11-inch OLED Tablet", "Electronics", 649.00, 25, "Northstar Tech"),
        (7, "Espresso Machine", "Home & Kitchen", 529.00, 14, "Roast & Co"),
        (8, "HEPA Air Purifier", "Home & Kitchen", 219.00, 38, "HomeGoods"),
        (9, "8-Piece Steel Knife Set", "Home & Kitchen", 159.00, 60, "Roast & Co"),
        (10, "Gooseneck Electric Kettle", "Home & Kitchen", 89.00, 95, "HomeGoods"),
        (11, "Cotton Percale Duvet", "Home & Kitchen", 139.00, 48, "HomeGoods"),
        (12, "Merino Rain Jacket", "Apparel", 189.00, 40, "Mill & Thread"),
        (13, "Road Running Shoes", "Apparel", 145.00, 75, "Mill & Thread"),
        (14, "Selvedge Denim Shirt", "Apparel", 74.00, 110, "Mill & Thread"),
        (15, "Wool Knit Scarf", "Apparel", 95.00, 50, "Nordic Basics"),
        (16, "Carbon Trekking Poles", "Sports", 129.00, 33, "Trailhead"),
        (17, "Cork Yoga Mat", "Sports", 68.00, 88, "Trailhead"),
        (18, "Stationary Spin Bike", "Sports", 799.00, 9, "Trailhead"),
        (19, "Cast Iron Kettlebell 16kg", "Sports", 84.00, 46, "Trailhead"),
        (20, "Designing Data-Intensive Apps", "Books", 54.00, 140, "TechPress"),
        (21, "SQL Performance Explained", "Books", 42.00, 165, "TechPress"),
        (22, "Hands-On Machine Learning", "Books", 58.00, 115, "TechPress"),
        (23, "Clean Architecture", "Books", 48.00, 90, "TechPress"),
        (24, "Mechanical Keyboard TKL", "Electronics", 179.00, 64, "AudioCraft"),
    ]
    cur.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?, ?)", products)

    prod_price = {p[0]: p[3] for p in products}
    statuses = ["delivered", "delivered", "delivered", "shipped", "pending", "cancelled"]
    pay_methods = ["Credit Card", "UPI", "PayPal", "Debit Card"]

    orders = []
    order_items = []
    item_id = 1
    start_order = date(2024, 2, 1)

    for order_id in range(1, 131):
        cust_id = rng.randint(1, 8) if order_id <= 20 else rng.randint(1, 30)
        odate = (start_order + timedelta(days=rng.randint(0, 950))).isoformat()
        status = rng.choice(statuses)
        pay = rng.choice(pay_methods)

        n_items = rng.randint(1, 3)
        chosen = rng.sample(range(1, 25), n_items)
        total = 0.0
        for pid in chosen:
            qty = rng.randint(1, 3)
            uprice = prod_price[pid]
            total += qty * uprice
            order_items.append((item_id, order_id, pid, qty, uprice))
            item_id += 1
        orders.append((order_id, cust_id, odate, status, pay, round(total, 2)))

    cur.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)", orders)
    cur.executemany("INSERT INTO order_items VALUES (?, ?, ?, ?, ?)", order_items)

    good_notes = [
        "Solid build quality and works as advertised.",
        "Arrived quickly, no issues after two weeks of use.",
        "Good value compared to similar items.",
        "Easy setup right out of the box.",
    ]
    mid_notes = [
        "Okay overall, battery life could be slightly better.",
        "Decent item, though shipping box was dented.",
    ]
    reviews = []
    for rid in range(1, 81):
        pid = rng.randint(1, 24)
        cid = rng.randint(1, 30)
        rating = rng.choices([5, 4, 3, 2, 1], weights=[40, 32, 16, 8, 4])[0]
        rdate = (date(2024, 4, 1) + timedelta(days=rng.randint(0, 880))).isoformat()
        comment = rng.choice(good_notes if rating >= 4 else mid_notes)
        reviews.append((rid, pid, cid, rating, rdate, comment))

    cur.executemany("INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?)", reviews)
    conn.commit()
    conn.close()


def _seed_healthcare(path: Path) -> None:
    rng = random.Random(101)
    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute("PRAGMA foreign_keys = ON;")

    cur.executescript(
        """
        CREATE TABLE departments (
            department_id INTEGER PRIMARY KEY,
            department_name TEXT NOT NULL,
            floor_number INTEGER NOT NULL,
            head_doctor TEXT NOT NULL
        );

        CREATE TABLE doctors (
            doctor_id INTEGER PRIMARY KEY,
            doctor_name TEXT NOT NULL,
            department_id INTEGER NOT NULL,
            years_experience INTEGER NOT NULL,
            consultation_fee REAL NOT NULL,
            FOREIGN KEY (department_id) REFERENCES departments(department_id)
        );

        CREATE TABLE patients (
            patient_id INTEGER PRIMARY KEY,
            patient_name TEXT NOT NULL,
            age INTEGER NOT NULL,
            gender TEXT NOT NULL,
            city TEXT NOT NULL,
            insurance_provider TEXT NOT NULL
        );

        CREATE TABLE appointments (
            appointment_id INTEGER PRIMARY KEY,
            patient_id INTEGER NOT NULL,
            doctor_id INTEGER NOT NULL,
            appointment_date TEXT NOT NULL,
            status TEXT NOT NULL,
            diagnosis TEXT NOT NULL,
            FOREIGN KEY (patient_id) REFERENCES patients(patient_id),
            FOREIGN KEY (doctor_id) REFERENCES doctors(doctor_id)
        );

        CREATE TABLE billing (
            bill_id INTEGER PRIMARY KEY,
            appointment_id INTEGER NOT NULL,
            patient_id INTEGER NOT NULL,
            amount REAL NOT NULL,
            payment_status TEXT NOT NULL,
            billed_date TEXT NOT NULL,
            FOREIGN KEY (appointment_id) REFERENCES appointments(appointment_id),
            FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
        );
        """
    )

    depts = [
        (1, "Cardiology", 3, "Dr. Meera Rao"),
        (2, "Neurology", 4, "Dr. Alan Grant"),
        (3, "Orthopedics", 2, "Dr. Sofia Morales"),
        (4, "Pediatrics", 1, "Dr. Kevin Wu"),
        (5, "Dermatology", 2, "Dr. Hannah Lee"),
        (6, "Oncology", 5, "Dr. Victor Reed"),
    ]
    cur.executemany("INSERT INTO departments VALUES (?, ?, ?, ?)", depts)

    doctors = [
        (1, "Dr. Meera Rao", 1, 16, 220.0),
        (2, "Dr. Arjun Sen", 1, 9, 175.0),
        (3, "Dr. Alan Grant", 2, 18, 240.0),
        (4, "Dr. Nina Petrov", 2, 7, 165.0),
        (5, "Dr. Sofia Morales", 3, 14, 195.0),
        (6, "Dr. Marcus Cole", 3, 6, 140.0),
        (7, "Dr. Kevin Wu", 4, 12, 150.0),
        (8, "Dr. Priya Menon", 4, 5, 120.0),
        (9, "Dr. Hannah Lee", 5, 11, 160.0),
        (10, "Dr. Lucas Meyer", 5, 4, 115.0),
        (11, "Dr. Victor Reed", 6, 21, 260.0),
        (12, "Dr. Chloe Adams", 6, 10, 200.0),
    ]
    cur.executemany("INSERT INTO doctors VALUES (?, ?, ?, ?, ?)", doctors)

    insurers = ["BlueCross", "Aetna", "UnitedHealth", "MediCare", "Self-Pay"]
    cities = ["Boston", "Chicago", "Seattle", "Denver", "Austin"]
    p_names = [
        "Liam Turner", "Emma Stone", "Noah Vance", "Olivia Park", "Ethan Hunt",
        "Ava Miller", "Sophia Khan", "Mason Clark", "Mia Rivera", "Logan Scott",
        "Amelia Price", "Lucas Foster", "Harper Ross", "Elijah Wood", "Evelyn Ward",
        "Jameson Bell", "Abigail Cruz", "Benjamin Cole", "Emily Gomez", "Henry Hayes",
        "Charlotte Long", "Alexander Reed", "Scarlett Ford", "Daniel Kim", "Grace Ortiz",
    ]
    patients = [
        (pid, pname, rng.randint(8, 78), rng.choice(["Female", "Male"]), rng.choice(cities), rng.choice(insurers))
        for pid, pname in enumerate(p_names, start=1)
    ]
    cur.executemany("INSERT INTO patients VALUES (?, ?, ?, ?, ?, ?)", patients)

    diagnoses = ["Hypertension", "Migraine", "Fracture Follow-up", "Annual Checkup", "Eczema", "Arrhythmia", "Back Pain"]
    appts, bills = [], []
    start = date(2025, 1, 5)
    for aid in range(1, 91):
        pid = rng.randint(1, 25)
        did = rng.randint(1, 12)
        adate = (start + timedelta(days=rng.randint(0, 620))).isoformat()
        status = rng.choices(["completed", "scheduled", "cancelled"], weights=[70, 20, 10])[0]
        appts.append((aid, pid, did, adate, status, rng.choice(diagnoses)))
        fee = doctors[did - 1][4]
        amt = round(fee + rng.choice([0, 120, 350, 750, 1100]), 2)
        pstatus = "paid" if status == "completed" and rng.random() > 0.2 else ("waived" if status == "cancelled" else "pending")
        bills.append((aid, aid, pid, amt, pstatus, adate))

    cur.executemany("INSERT INTO appointments VALUES (?, ?, ?, ?, ?, ?)", appts)
    cur.executemany("INSERT INTO billing VALUES (?, ?, ?, ?, ?, ?)", bills)
    conn.commit()
    conn.close()


def _seed_university(path: Path) -> None:
    rng = random.Random(77)
    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute("PRAGMA foreign_keys = ON;")

    cur.executescript(
        """
        CREATE TABLE departments (
            department_id INTEGER PRIMARY KEY,
            department_name TEXT NOT NULL,
            building TEXT NOT NULL
        );

        CREATE TABLE courses (
            course_id INTEGER PRIMARY KEY,
            course_code TEXT NOT NULL,
            course_title TEXT NOT NULL,
            department_id INTEGER NOT NULL,
            credits INTEGER NOT NULL,
            FOREIGN KEY (department_id) REFERENCES departments(department_id)
        );

        CREATE TABLE students (
            student_id INTEGER PRIMARY KEY,
            student_name TEXT NOT NULL,
            department_id INTEGER NOT NULL,
            enrollment_year INTEGER NOT NULL,
            gpa REAL NOT NULL,
            scholarship_tier TEXT NOT NULL,
            FOREIGN KEY (department_id) REFERENCES departments(department_id)
        );

        CREATE TABLE enrollments (
            enrollment_id INTEGER PRIMARY KEY,
            student_id INTEGER NOT NULL,
            course_id INTEGER NOT NULL,
            semester TEXT NOT NULL,
            grade_points REAL NOT NULL,
            attendance_pct REAL NOT NULL,
            FOREIGN KEY (student_id) REFERENCES students(student_id),
            FOREIGN KEY (course_id) REFERENCES courses(course_id)
        );
        """
    )

    depts = [
        (1, "Computer Science", "Turing Hall"),
        (2, "Data Science", "Bayes Center"),
        (3, "Electrical Engineering", "Maxwell Wing"),
        (4, "Economics", "Keynes Building"),
        (5, "Mechanical Engineering", "Newton Hall"),
    ]
    cur.executemany("INSERT INTO departments VALUES (?, ?, ?)", depts)

    courses = [
        (1, "CS301", "Database Systems", 1, 4),
        (2, "CS401", "Distributed Computing", 1, 4),
        (3, "CS210", "Algorithms & Data Structures", 1, 4),
        (4, "DS310", "Machine Learning Foundations", 2, 4),
        (5, "DS320", "Statistical Inference", 2, 3),
        (6, "DS410", "Natural Language Processing", 2, 4),
        (7, "EE220", "Digital Signal Processing", 3, 3),
        (8, "EE340", "Embedded Systems", 3, 4),
        (9, "EC201", "Microeconomic Theory", 4, 3),
        (10, "EC305", "Econometrics", 4, 4),
        (11, "ME210", "Thermodynamics", 5, 3),
        (12, "ME330", "Robotics & Control", 5, 4),
    ]
    cur.executemany("INSERT INTO courses VALUES (?, ?, ?, ?, ?)", courses)

    s_names = [
        "Aanya Verma", "Rohan Kulkarni", "Maya Lin", "Ethan Brooks", "Zoya Khan",
        "Nikhil Rao", "Chloe Bennett", "Siddharth Jain", "Hannah Park", "Owen Carter",
        "Tanya Bose", "Leo Martinez", "Anika Sharma", "Caleb Wright", "Neha Gupta",
        "Julian Reed", "Diya Nair", "Ryan Mitchell", "Sana Ali", "Gavin Hayes",
        "Kriti Das", "Isaac Diaz", "Meera Krishnan", "Lucas Foster", "Aria Patel",
    ]
    students = []
    for sid, sname in enumerate(s_names, start=1):
        did = ((sid - 1) % 5) + 1
        year = rng.choice([2022, 2023, 2024, 2025])
        gpa = round(rng.uniform(2.65, 3.98), 2)
        tier = "Merit" if gpa >= 3.7 else ("Partial" if gpa >= 3.3 else "None")
        students.append((sid, sname, did, year, gpa, tier))
    cur.executemany("INSERT INTO students VALUES (?, ?, ?, ?, ?, ?)", students)

    semesters = ["Fall 2024", "Spring 2025", "Fall 2025", "Spring 2026"]
    enrollments = []
    eid = 1
    for sid in range(1, 26):
        for cid in rng.sample(range(1, 13), 4):
            gp = round(rng.uniform(2.5, 4.0), 2)
            att = round(rng.uniform(72.0, 99.5), 1)
            enrollments.append((eid, sid, cid, rng.choice(semesters), gp, att))
            eid += 1
    cur.executemany("INSERT INTO enrollments VALUES (?, ?, ?, ?, ?, ?)", enrollments)
    conn.commit()
    conn.close()
