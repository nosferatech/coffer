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
