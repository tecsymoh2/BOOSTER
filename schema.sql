-- Run once in Supabase → SQL Editor
create table if not exists orders (
  id uuid primary key default gen_random_uuid(),
  public_id text unique not null,
  service_id text not null,
  service_name text,
  link text not null,
  quantity int not null,
  amount int not null,
  phone text not null,
  ip text,
  status text not null default 'awaiting_payment',
  pay_id text,
  pay_message text,
  receipt text,
  orbit_order text,
  orbit_status text,
  orbit_error text,
  remains int,
  notes text,
  created_at timestamptz not null default now(),
  paid_at timestamptz,
  updated_at timestamptz not null default now()
);
create index if not exists orders_status_idx on orders(status);
create index if not exists orders_created_idx on orders(created_at desc);
create index if not exists orders_phone_idx on orders(phone);
create index if not exists orders_pay_idx on orders(pay_id);

create table if not exists settings (key text primary key, value text);

-- The site only talks to the database from the server with the service key.
-- Enabling RLS with no policies blocks everyone else (anon key etc.).
alter table orders enable row level security;
alter table settings enable row level security;
