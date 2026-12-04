-- =====================================================================
-- Personal job alerts on Telegram (supabase/functions/telegram-bot, build/telegram_alerts.py).
--
-- tg_subscribers: one row per Telegram chat that started the bot. We store only the chat number (no name,
--   no phone number) and the search, with the same keys as the website URL:
--   {"q": "python", "city": "Berlin", "german": ["not_required", ...], "remote": [...], "seniority": [...],
--    "tags": [...], "visa": true, "salary": true, "reloc": true, "direct": true, "bluecard": "standard",
--    "years": "3", "desc": true}
--   /stop in the bot deletes the row.
-- tg_links: a search saved for a few minutes so the website's "Get these jobs on Telegram" button can hand it to
--   the bot (t.me/<bot>?start=<token>; Telegram allows only 64 characters there). Old ones are deleted.
-- tg_search: the jobs for one search that were first seen after `p_since`, newest first, through search_jobs
--   (so the bot finds exactly what the website finds).
-- Nothing here is readable with the website's public key: only the bot (service role) uses it.
-- =====================================================================
create table if not exists public.tg_subscribers (
  chat_id      bigint primary key,
  filters      jsonb       not null default '{}'::jsonb,
  frequency    text        not null default 'daily' check (frequency in ('instant', 'daily', 'weekly')),
  paused       boolean     not null default false,
  awaiting     text,                                  -- 'q' or 'city' while the bot waits for a typed answer
  last_sent_at timestamptz not null default now(),    -- jobs first seen after this are "new" for this chat
  created_at   timestamptz not null default now()
);

create table if not exists public.tg_links (
  token      text primary key,
  filters    jsonb       not null,
  created_at timestamptz not null default now()
);

alter table public.tg_subscribers enable row level security;
alter table public.tg_links enable row level security;
revoke all on public.tg_subscribers, public.tg_links from anon, authenticated;

-- A JSON list of strings as a text[] (null when missing or empty), for search_jobs' list filters.
create or replace function public.tg_list(v jsonb)
returns text[]
language sql
immutable
as $$
  select array_agg(x) from jsonb_array_elements_text(case when jsonb_typeof(v) = 'array' then v else '[]'::jsonb end) x
$$;

create or replace function public.tg_search(p_filters jsonb, p_since timestamptz default null, p_limit integer default 10)
returns jsonb
language plpgsql
stable
security definer
set search_path = public
as $$
declare
  f   jsonb := coalesce(p_filters, '{}'::jsonb);
  res jsonb;
begin
  res := public.search_jobs(
    p_q           => nullif(trim(f->>'q'), ''),
    p_tags        => public.tg_list(f->'tags'),
    p_city        => nullif(trim(f->>'city'), ''),
    p_remote      => public.tg_list(f->'remote'),
    p_german      => public.tg_list(f->'german'),
    p_seniority   => public.tg_list(f->'seniority'),
    p_has_salary  => coalesce((f->>'salary')::boolean, false),
    p_min_salary  => case f->>'bluecard' when 'standard' then 50700 when 'reduced' then 45934 end,  -- web/js/config.js
    p_visa        => coalesce((f->>'visa')::boolean, false),
    p_relocation  => coalesce((f->>'reloc')::boolean, false),
    p_direct_only => coalesce((f->>'direct')::boolean, false),
    p_max_years   => nullif(f->>'years', '')::integer,
    p_sort        => 'newest',
    p_limit       => 100,
    p_scope       => case when coalesce((f->>'desc')::boolean, false) then 'all' else 'title' end);
  return (
    with fresh as (
      select x.item, x.n
        from jsonb_array_elements(coalesce(res->'items', '[]'::jsonb)) with ordinality as x(item, n)
       where p_since is null or (x.item->>'first_seen_at')::timestamptz > p_since
    )
    select jsonb_build_object(
      'total', coalesce((res->>'total')::integer, 0),   -- all open jobs for this search
      'new', (select count(*) from fresh),              -- of the newest 100, first seen after p_since
      'items', coalesce((select jsonb_agg(item order by n) from (select * from fresh order by n limit p_limit) s), '[]'::jsonb)));
end;
$$;

revoke all on function public.tg_search(jsonb, timestamptz, integer) from public, anon, authenticated;
grant execute on function public.tg_search(jsonb, timestamptz, integer) to service_role;
