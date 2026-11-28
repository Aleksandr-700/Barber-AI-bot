"""Slot validation and PostgreSQL storage for the demo barbershop."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg2

TZ = ZoneInfo("Asia/Omsk")
# weekday -> start/end hours, with the closing hour excluded.
SCHEDULE = {
    "Артём": {day: (10, 18) for day in (0, 2, 4, 5)},
    "Денис": {day: (13, 21) for day in (0, 1, 3, 5)},
    "Игорь": {day: (10, 19) for day in (1, 2, 3, 4, 5)},
}
SERVICES = {
    "Мужская стрижка": 1200,
    "Стрижка машинкой": 800,
    "Моделирование бороды": 700,
    "Стрижка + борода (комплекс)": 1700,
    "Бритьё опасной бритвой": 900,
    "Детская стрижка (до 10 лет)": 700,
}


def slots(now, master=None):
    """Yield one-hour slots on the hour for the next 30 calendar days."""
    for offset in range(30):
        day = now.date() + timedelta(days=offset)
        for hour in range(10, 21):
            start = datetime(day.year, day.month, day.day, hour, tzinfo=TZ)
            if start <= now:
                continue
            for barber, shifts in SCHEDULE.items():
                opening, closing = shifts.get(day.weekday(), (0, 0))
                if (not master or barber == master) and opening <= hour < closing:
                    yield start, barber


class BookingStore:
    def __init__(self, url):
        self.url = url

    def run(self, operation):
        if not self.url:
            raise psycopg2.OperationalError("DATABASE_URL is missing")
        conn = psycopg2.connect(self.url, connect_timeout=5)
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(712805341)")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS public.bookings (
                        code TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        service TEXT NOT NULL,
                        master TEXT NOT NULL,
                        starts_at TIMESTAMPTZ NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        UNIQUE (master, starts_at)
                    )
                """)
                cur.execute("ALTER TABLE public.bookings ENABLE ROW LEVEL SECURITY")
                return operation(cur)
        finally:
            conn.close()

    def available(self, now, master=None):
        def read(cur):
            cur.execute("SELECT starts_at, master FROM public.bookings WHERE starts_at > %s", (now,))
            return set(cur.fetchall())

        occupied = self.run(read)
        return [slot for slot in slots(now, master) if slot not in occupied]

    def book(self, code, name, service, start, master, now):
        def insert(cur):
            cur.execute("SELECT master, starts_at FROM public.bookings WHERE code = %s", (code,))
            existing = cur.fetchone()
            if existing:
                return existing
            for candidate_start, barber in slots(now, master):
                if candidate_start != start:
                    continue
                cur.execute("""
                    INSERT INTO public.bookings (code, name, service, master, starts_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING RETURNING master, starts_at
                """, (code, name, service, barber, start))
                row = cur.fetchone()
                if row:
                    return row
            return None

        return self.run(insert)

    def lookup(self, code):
        def read(cur):
            cur.execute(
                "SELECT service, master, starts_at FROM public.bookings WHERE code = %s",
                (code,),
            )
            return cur.fetchone()

        return self.run(read)
