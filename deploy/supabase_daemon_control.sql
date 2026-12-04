-- Run this once in the Supabase SQL Editor for project cohupetijvykzmeliubg
-- Enables secure HTTPS Web Portal <-> Cloud VPS Daemon remote controls & live telemetry.

create table if not exists public.daemon_control (
    id text primary key,
    host_mode text,
    hostname text,
    platform text,
    public_ip text,
    status text,
    yield_reason text,
    paused boolean default false,
    autopilot_enabled boolean default false,
    autopilot_source text,
    iteration integer default 0,
    last_heartbeat_utc text,
    last_cycle_ist text,
    dhan_connected boolean default false,
    dhan_available_balance numeric,
    dhan_token_status text,
    command text,
    command_id text,
    command_status text,
    last_command text,
    last_command_id text,
    last_command_ack_ist text,
    recent_logs jsonb default '[]'::jsonb,
    updated_at timestamptz default now()
);

alter table public.daemon_control enable row level security;

-- Allow the dashboard to display live daemon telemetry (no secrets are stored in this table).
drop policy if exists "daemon_control_read_all" on public.daemon_control;
create policy "daemon_control_read_all"
    on public.daemon_control
    for select
    using (true);

-- Restrict remote commands and telemetry writes exclusively to the admin account.
-- Note: The VPS daemon uses SUPABASE_SERVICE_ROLE_KEY in .env (bypasses RLS automatically).
drop policy if exists "daemon_control_admin_write" on public.daemon_control;
create policy "daemon_control_admin_write"
    on public.daemon_control
    for all
    to authenticated
    using ((auth.jwt() ->> 'email') = 'venu.photos1@gmail.com')
    with check ((auth.jwt() ->> 'email') = 'venu.photos1@gmail.com');

insert into public.daemon_control (id, status, command_status)
values ('primary', 'UNKNOWN', 'IDLE')
on conflict (id) do nothing;
