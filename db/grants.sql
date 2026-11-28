-- What the service's login may do (design.md §7): add rows to the three tables and change two columns, nothing
-- more. No DELETE anywhere, no UPDATE of history or of a token's scopes.
--
-- Run by the database's owner after the migrations, with the login's name as a psql variable:
--   python3 migrate.py "<connection string>" --grant <login>
-- or directly:
--   psql "<connection string>" -v ON_ERROR_STOP=1 -v login=<login> -f db/grants.sql
-- It is safe to run again: it first takes back whatever the login held on these tables, so afterwards the login
-- holds exactly these rights. It is one transaction, and without the `login` variable it fails before changing
-- anything.

begin;

select set_config('coffer.grants_login', :'login', true);

-- Refuse a login that would keep wider rights whatever is granted here: a superuser, or the tables' owner.
do $$
declare
  login text := current_setting('coffer.grants_login');
begin
  if not exists (select 1 from pg_roles where rolname = login) then
    raise exception 'grants.sql: there is no role named %', login;
  end if;
  if (select rolsuper from pg_roles where rolname = login) then
    raise exception 'grants.sql: % is a superuser; the service needs a login of its own without wider rights', login;
  end if;
  if exists (select 1 from pg_tables
             where schemaname = current_schema() and tablename in ('collections', 'tokens', 'versions')
               and pg_has_role(login, tableowner, 'USAGE')) then
    raise exception 'grants.sql: % owns the tables (or is a member of their owner); the service needs a login of its own', login;
  end if;
end
$$;

revoke all on collections, tokens, versions from :"login";
grant select, insert on collections, tokens, versions to :"login";
grant update (dropped_at) on collections to :"login";
grant update (revoked_at) on tokens to :"login";

-- Check what the login can do in effect, rights from PUBLIC and from roles it is a member of included (§7: a
-- deployment must not give it wider rights through a group). Any extra right stops the script and undoes it.
do $$
declare
  login text := current_setting('coffer.grants_login');
  t text;
  p text;
  c record;
begin
  foreach t in array array['collections', 'tokens', 'versions'] loop
    foreach p in array array['UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] loop
      if has_table_privilege(login, t, p) then
        raise exception 'grants.sql: % holds % on % through PUBLIC or another role; take that away first', login, p, t;
      end if;
    end loop;
  end loop;
  for c in select table_name, column_name from information_schema.columns
           where table_schema = current_schema() and table_name in ('collections', 'tokens', 'versions')
             and (table_name, column_name) not in (('collections', 'dropped_at'), ('tokens', 'revoked_at')) loop
    if has_column_privilege(login, c.table_name, c.column_name, 'UPDATE') then
      raise exception 'grants.sql: % can update %.% through PUBLIC or another role; take that away first',
        login, c.table_name, c.column_name;
    end if;
  end loop;
end
$$;

commit;
