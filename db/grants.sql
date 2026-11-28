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

-- Refuse a login that could reach wider rights whatever is granted here. Ownership gives every right on what is
-- owned (the database's owner owns the schema public through pg_database_owner, so it can drop the tables). A member
-- of any role can SET ROLE to it even when it does not inherit its rights, so the login may be a member of none.
-- A role that can create roles can grant itself memberships, and a superuser can do anything.
do $$
declare
  login text := current_setting('coffer.grants_login');
  r pg_roles;
begin
  select * into r from pg_roles where rolname = login;
  if not found then
    raise exception 'grants.sql: there is no role named %', login;
  end if;
  if r.rolsuper then
    raise exception 'grants.sql: % is a superuser; the service needs a login of its own without wider rights', login;
  end if;
  if r.rolcreaterole then
    raise exception 'grants.sql: % can create roles; the service needs a login without CREATEROLE', login;
  end if;
  if exists (select 1 from pg_auth_members where member = r.oid) then
    raise exception 'grants.sql: % is a member of another role (it could SET ROLE to it); the service needs a login '
                    'that belongs to no role', login;
  end if;
  if pg_has_role(login, (select datdba from pg_database where datname = current_database()), 'MEMBER') then
    raise exception 'grants.sql: % owns the database; the service needs a login of its own', login;
  end if;
  if pg_has_role(login, (select nspowner from pg_namespace where nspname = current_schema()), 'MEMBER') then
    raise exception 'grants.sql: % owns the schema %; the service needs a login of its own', login, current_schema();
  end if;
  if exists (select 1 from pg_tables
             where schemaname = current_schema() and tablename in ('collections', 'tokens', 'versions')
               and pg_has_role(login, tableowner, 'MEMBER')) then
    raise exception 'grants.sql: % owns a table of Coffer; the service needs a login of its own', login;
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
