-- What the service's login may do (design.md §7): add rows to the three tables and change two columns, nothing
-- more. No DELETE anywhere, no UPDATE of history or of a token's scopes.
--
-- Run by the database's owner after the migrations, with the login's name as a psql variable:
--   python3 migrate.py "<connection string>" --grant <login>
-- or directly:
--   psql "<connection string>" -v ON_ERROR_STOP=1 -v login=<login> -f db/grants.sql
-- It is safe to run again: it first takes back whatever the login held on these tables, so afterwards the login
-- holds exactly these rights. It is one transaction: if the login could still reach wider rights by another route
-- (public.coffer_login_problems lists them), it stops and changes nothing. Without the `login` variable it fails.

-- First the check of the schema public (design.md §7): nothing below runs unless every object there belongs to the
-- role running this or to a superuser, and no other role can create there.
\ir public_check.sql

begin;

-- Names below are written in full; this keeps anything another role created out of the way while the owner runs it.
set local search_path = pg_catalog, pg_temp;
set local lock_timeout = '30s';

-- The login check below is called as the owner, so it must be the one the migrations made: the function with exactly
-- this signature, owned by the role running this, checked in this transaction (design.md §7). Anything else under that
-- name (a superuser's, or one committed after the check of public) is not called. The three tables granted on must be
-- the owner's tables too.
do $own$
declare
  t text;
begin
  if coalesce((select p.proowner from pg_proc p
               where p.oid = to_regprocedure('public.coffer_login_problems(name)')), 0) <> current_user::regrole::oid then
    raise exception 'public.coffer_login_problems(name) is not the owner''s: it must exist and belong to %, which the '
                    'migrations make it; run them first, as %', current_user, current_user;
  end if;
  foreach t in array array['collections', 'tokens', 'versions'] loop
    if (select c.relkind = 'r' and c.relowner = current_user::regrole::oid
          from pg_class c where c.oid = to_regclass('public.' || t)) is not true then
      raise exception 'public.% is not a table of %: run the migrations first, as %', t, current_user, current_user;
    end if;
  end loop;
end
$own$;

revoke all on public.collections, public.tokens, public.versions from :"login";
grant select, insert on public.collections, public.tokens, public.versions to :"login";
grant update (dropped_at) on public.collections to :"login";
grant update (revoked_at) on public.tokens to :"login";
grant execute on function public.coffer_login_problems(name) to :"login";

select set_config('coffer.grants_login', :'login', true);

do $$
declare
  login text := current_setting('coffer.grants_login');
  problems text := (select string_agg(problem, '; ') from public.coffer_login_problems(login::name) as problem);
begin
  if problems is not null then
    raise exception 'grants.sql: % cannot be the service login: %', login, problems;
  end if;
end
$$;

commit;
