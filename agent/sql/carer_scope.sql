-- Carer-scoped read-only access for Klarra's carer help desk.
--
-- klarra_carer_query(q, nurse_id) runs ONE SELECT as role klarra_carer_reader, which can
-- read nothing but the views in schema carer_scope. Each view shows only:
--   * rows about participants the carer has a shift with from 30 days ago to 30 days ahead
--     (app.shifts and public.shifts, not cancelled),
--   * the carer's own rows,
--   * a few reference tables (sites, price lists, notices, saved answers, policies).
-- The scope is written by the outer function (owner postgres) into klarra_private.scope,
-- keyed by the current transaction id; the reader role has no access to that table, so a
-- query can't change whose data it sees. Views are security_barrier so filters can't be
-- bypassed with leaky functions.

create schema if not exists klarra_private;
revoke all on schema klarra_private from public;

create table if not exists klarra_private.scope (
  txid bigint primary key,
  nurse_id bigint,
  app_carer uuid,
  phone text,
  participants uuid[] not null default '{}',          -- app.users ids
  participant_bubbles text[] not null default '{}',   -- Bubble ids (public tables)
  public_participants bigint[] not null default '{}', -- public.participants ids
  created_at timestamptz not null default now()
);
revoke all on klarra_private.scope from public;

do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'klarra_carer_reader') then
    create role klarra_carer_reader nologin;
  end if;
end $$;
grant klarra_carer_reader to postgres;

create schema if not exists carer_scope;
revoke all on schema carer_scope from public;
grant usage on schema carer_scope to klarra_carer_reader;

-- Build the views.
do $$
declare
  r record;
  s text := '(select %s from klarra_private.scope where txid = txid_current())';
  -- Never shown: carers' own sensitive records, and anything about invoicing or funding.
  excluded text[] := array['bank_details','tfn_declarations','superannuation','identity_documents',
                           'sms_outbox','text_log','account_nags','doc_recheck',
                           'invoices','ndis_quarters','support_arrangements','service_agreements',
                           'uninvoiced_shifts','uninvoiced_travel','ndis_price_items','residential_prices',
                           'wintringham_reports'];
  -- Invoicing / funding columns removed from every view.
  banned text[] := array['rate','revenue','revenue_rate','ndis_pricing','invoice','invoiced','needs_invoice',
                         'invoiced_through_date','super_cost','workcover_cost','overhead_cost','total_cost',
                         'payroll_tax_cost','rate_split','plan_start','plan_end','plan_manager','ndis_funding',
                         'tax_file_number','csv'];
  cols text;
  reference text[] := array['locations','option_values',
                            'carer_notices','videos','review_tags','doc_examples'];
begin
  for r in select table_name from information_schema.tables where table_schema = 'carer_scope' loop
    execute format('drop view if exists carer_scope.%I', r.table_name);
  end loop;

  for r in
    select t.table_name,
           bool_or(c.column_name = 'participant') as has_p,
           bool_or(c.column_name = 'carer') as has_c
    from information_schema.tables t
    join information_schema.columns c on c.table_schema = t.table_schema and c.table_name = t.table_name
    where t.table_schema = 'app'
    group by t.table_name
  loop
    if r.table_name = any(excluded) then
      continue;
    end if;
    select string_agg(quote_ident(column_name), ', ' order by ordinal_position) into cols
    from information_schema.columns
    where table_schema = 'app' and table_name = r.table_name and column_name <> all(banned);
    if r.table_name is null then
      continue;
    elsif r.table_name = 'users' then
      execute format(
        'create view carer_scope.app_users with (security_barrier) as select %s from app.users '
        'where id = %s or id = any(%s)', cols, format(s, 'app_carer'), format(s, 'participants') || '::uuid[]');
    elsif r.has_p then
      execute format(
        'create view carer_scope.%I with (security_barrier) as select %s from app.%I '
        'where participant = any(%s)%s',
        'app_' || r.table_name, cols, r.table_name, format(s, 'participants') || '::uuid[]',
        case when r.has_c then format(' or (participant is null and carer = %s)', format(s, 'app_carer')) else '' end);
    elsif r.has_c then
      execute format(
        'create view carer_scope.%I with (security_barrier) as select %s from app.%I where carer = %s',
        'app_' || r.table_name, cols, r.table_name, format(s, 'app_carer'));
    elsif r.table_name = any(reference) then
      execute format('create view carer_scope.%I with (security_barrier) as select %s from app.%I',
                     'app_' || r.table_name, cols, r.table_name);
    end if;
  end loop;

  -- Klarra's own (public) tables.
  execute format('create view carer_scope.nurses with (security_barrier) as '
    'select id, first_name, last_name, phone, role, active from public.nurses where id = %s', format(s, 'nurse_id'));
  execute format('create view carer_scope.availability with (security_barrier) as '
    'select * from public.availability where nurse_id = %s', format(s, 'nurse_id'));
  execute format('create view carer_scope.shifts with (security_barrier) as '
    'select * from public.shifts where nurse_id = %s or participant_id = any(%s)',
    format(s, 'nurse_id'), format(s, 'public_participants') || '::bigint[]');
  execute format('create view carer_scope.recurring_shift_templates with (security_barrier) as '
    'select id, participant_id, nurse_id, role, day_of_week, start_time, end_time, active, created_at, '
    'coordinator_bubble_id, hours, participant_address, wage, end_crosses_midnight, start_crosses_midnight, frequency '
    'from public.recurring_shift_templates where nurse_id = %s or participant_id = any(%s)',
    format(s, 'nurse_id'), format(s, 'public_participants') || '::bigint[]');
  execute format('create view carer_scope.participants with (security_barrier) as '
    'select * from public.participants where id = any(%s)', format(s, 'public_participants') || '::bigint[]');
  execute format('create view carer_scope.health_profile with (security_barrier) as '
    'select * from public.health_profile where participant_bubble_id = any(%s)', format(s, 'participant_bubbles') || '::text[]');
  execute format('create view carer_scope.risk_assessment with (security_barrier) as '
    'select * from public.risk_assessment where participant_bubble_id = any(%s)', format(s, 'participant_bubbles') || '::text[]');
  execute format('create view carer_scope.daily_living with (security_barrier) as '
    'select * from public.daily_living where participant_bubble_id = any(%s)', format(s, 'participant_bubbles') || '::text[]');
  execute format('create view carer_scope.home_safety with (security_barrier) as '
    'select * from public.home_safety where participant_bubble_id = any(%s)', format(s, 'participant_bubbles') || '::text[]');
  execute format('create view carer_scope.progress_notes_search with (security_barrier) as '
    'select id, bubble_note_id, bubble_shift_id, note_date, created_date, progress_note, summary, ai_summary, '
    'activities_of_daily_living, food_intake, fluid_intake, general_mood, housework, maintenance, '
    'medical_appointments, outings, allied_health, best_day, participant_name, participant_bubble_id, '
    'participant_ndis_number, participant_dob, participant_room, carer_name, carer_bubble_id, coordinator_name, '
    'location_name, shift_hours, shift_start_time, shift_end_time '
    'from public.progress_notes_search where participant_bubble_id = any(%s)', format(s, 'participant_bubbles') || '::text[]');
  execute format('create view carer_scope.helpdesk_messages with (security_barrier) as '
    'select direction, body, source, channel, created_at from public.helpdesk_messages where phone = %s',
    format(s, 'phone'));
  execute 'create view carer_scope.facilities with (security_barrier) as select * from public.facilities';
  execute 'create view carer_scope.helpdesk_kb with (security_barrier) as '
          'select id, question, answer, topic from public.helpdesk_kb where active';
  execute 'create view carer_scope.policy_chunks with (security_barrier) as select * from public.policy_chunks';
  execute 'create view carer_scope.knowledge_base with (security_barrier) as select * from public.knowledge_base';
end $$;

-- Hide embedding columns from the reader by not selecting them is handled client-side;
-- the reader may select only from these views.
grant select on all tables in schema carer_scope to klarra_carer_reader;

-- Inner runner: executes the query as klarra_carer_reader (its owner).
create or replace function carer_scope.run_query(q text)
returns jsonb
language plpgsql
security definer
set search_path to 'carer_scope'
set statement_timeout to '8s'
as $fn$
declare
  result jsonb;
  clean text;
begin
  clean := regexp_replace(coalesce(q, ''), '^\s+|[\s;]+$', '', 'g');
  if clean !~* '^(select|with)\s' then
    raise exception 'Only SELECT queries are allowed';
  end if;
  if position(';' in clean) > 0 then
    raise exception 'One statement only';
  end if;
  execute format(
    'select coalesce(jsonb_agg(t), ''[]''::jsonb) from (select * from (%s) s limit 100) t', clean
  ) into result;
  return result;
end
$fn$;
grant create on schema carer_scope to klarra_carer_reader;
alter function carer_scope.run_query(text) owner to klarra_carer_reader;
revoke create on schema carer_scope from klarra_carer_reader;
revoke all on function carer_scope.run_query(text) from public;

-- Outer entry point (called by Klarra with the service key).
create or replace function public.klarra_carer_query(q text, p_nurse_id bigint)
returns jsonb
language plpgsql
security definer
set search_path to 'public'
as $fn$
declare
  n record;
  me uuid;
  parts uuid[];
  bubbles text[];
  pub bigint[];
  result jsonb;
begin
  select id, phone, bubble_user_id into n from public.nurses where id = p_nurse_id;
  if n.id is null then
    raise exception 'Unknown carer';
  end if;

  select u.id into me from app.users u where u.bubble_id = n.bubble_user_id limit 1;
  if me is null and n.phone is not null then
    select u.id into me from app.users u
    where regexp_replace(coalesce(u.phone_number, ''), '\D', '', 'g') <> ''
      and right(regexp_replace(u.phone_number, '\D', '', 'g'), 9) = right(regexp_replace(n.phone, '\D', '', 'g'), 9)
    limit 1;
  end if;

  select coalesce(array_agg(distinct p), '{}') into parts from (
    select s.participant as p from app.shifts s
    where me is not null and s.carer = me and s.participant is not null
      and coalesce(s.cancelled, false) = false
      and s.date >= now() - interval '30 days' and s.date < now() + interval '31 days'
    union
    select u.id from public.shifts ps
    join public.participants pp on pp.id = ps.participant_id
    join app.users u on u.bubble_id = pp.bubble_id
    where ps.nurse_id = n.id
      and ps.start_time >= now() - interval '30 days' and ps.start_time < now() + interval '31 days'
      and coalesce(ps.status, '') not ilike 'cancel%'
  ) x;

  select coalesce(array_agg(bubble_id) filter (where bubble_id is not null), '{}') into bubbles
  from app.users where id = any(parts);
  select coalesce(array_agg(id), '{}') into pub from public.participants where bubble_id = any(bubbles);

  delete from klarra_private.scope where txid = txid_current() or created_at < now() - interval '1 hour';
  insert into klarra_private.scope (txid, nurse_id, app_carer, phone, participants, participant_bubbles, public_participants)
  values (txid_current(), n.id, me, n.phone, parts, bubbles, pub);

  result := carer_scope.run_query(q);

  delete from klarra_private.scope where txid = txid_current();
  return result;
end
$fn$;
revoke all on function public.klarra_carer_query(text, bigint) from public, anon, authenticated;
grant execute on function public.klarra_carer_query(text, bigint) to service_role;
grant execute on function carer_scope.run_query(text) to postgres;
