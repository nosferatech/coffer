-- The one statement of the rule for the service's login (design.md §7): what is wrong with a login, as a list of
-- sentences, empty when nothing is. db/grants.sql calls it after granting and stops if the list is not empty; the
-- service calls it for itself when it starts and refuses to start if the list is not empty.
--
-- It runs with the rights of whoever calls it (SECURITY INVOKER) and with a fixed search_path, so no object another
-- role created can stand in for the catalog functions it uses. Coffer's tables are in the schema public, and every
-- name there is written in full (the migration runs with the search_path pg_catalog, pg_temp).

create function public.coffer_login_problems(login name) returns setof text
  language plpgsql stable security invoker
  set search_path = pg_catalog, pg_temp
as $$
declare
  r pg_roles;
  t text;
  p text;
  c name;
begin
  select * into r from pg_roles where rolname = login;
  if not found then
    return next format('there is no role named %s', login);
    return;
  end if;

  -- Attributes beyond LOGIN.
  if r.rolsuper then return next 'it is a superuser'; end if;
  if r.rolcreaterole then return next 'it can create roles (CREATEROLE)'; end if;
  if r.rolcreatedb then return next 'it can create databases (CREATEDB)'; end if;
  if r.rolreplication then return next 'it can replicate (REPLICATION)'; end if;
  if r.rolbypassrls then return next 'it bypasses row security (BYPASSRLS)'; end if;

  -- A member of a role can SET ROLE to it, whether or not it inherits the role's rights.
  if exists (select 1 from pg_auth_members where member = r.oid) then
    return next 'it is a member of another role, so it could SET ROLE to it';
  end if;
  -- And the other way round: a role that is a member of the login can SET ROLE to it, and so read and write
  -- Coffer's tables with the login's rights.
  select string_agg(pg_get_userbyid(m.member), ', ' order by pg_get_userbyid(m.member)) into t
    from pg_auth_members m where m.roleid = r.oid;
  if t is not null then
    return next format('another role is a member of it (%s), so it could SET ROLE to it', t);
  end if;

  -- An owner holds every right on what it owns. The database's owner owns the schema public through
  -- pg_database_owner.
  if pg_has_role(login, (select datdba from pg_database where datname = current_database()), 'MEMBER') then
    return next 'it owns the database';
  end if;
  if pg_has_role(login, (select nspowner from pg_namespace where nspname = 'public'), 'MEMBER') then
    return next 'it owns the schema public';
  end if;
  foreach t in array array['collections', 'tokens', 'versions'] loop
    if pg_has_role(login, (select relowner from pg_class where oid = ('public.' || t)::regclass), 'MEMBER') then
      return next format('it owns the table %s', t);
    end if;
  end loop;
  if pg_has_role(login, (select proowner from pg_proc
                         where oid = 'public.coffer_login_problems(name)'::regprocedure), 'MEMBER') then
    return next 'it owns the function coffer_login_problems';
  end if;

  -- The right to create objects lets it plant one that a more privileged role's unqualified name finds: a
  -- function in public that matches better than the catalog's, or a schema named like a role, which the default
  -- search_path ("$user", public) reads first. These count rights granted to PUBLIC.
  if has_database_privilege(login, current_database(), 'CREATE') then
    return next 'it can create schemas in the database';
  end if;
  if has_schema_privilege(login, 'public', 'CREATE') then
    return next 'it can create objects in the schema public';
  end if;
  if exists (select 1 from pg_namespace where nspname = login) then
    return next format('there is a schema named like it (%s), which "$user" in a search_path would read', login);
  end if;

  -- Objects in public that belong to another role than the owner of Coffer's tables or a superuser: one of them could
  -- be picked by an unqualified name in SQL the owner runs (the check db/public_check.sql makes before the owner
  -- runs anything; the service reports it here too).
  declare
    owner_oid oid := (select relowner from pg_class where oid = 'public.tokens'::regclass);
    trusted oid[] := array(select oid from pg_roles where rolsuper or oid = owner_oid);
    stray text;
  begin
    if (select datdba from pg_database where datname = current_database()) = any (trusted) then
      trusted := trusted || 'pg_database_owner'::regrole::oid;
    end if;
    select string_agg(format('%s (owned by %s)', what, pg_get_userbyid(objowner)), ', ' order by what) into stray
    from (
      select 'function ' || p.oid::regprocedure::text as what, p.proowner as objowner
        from pg_proc p where p.pronamespace = 'public'::regnamespace
      union all
      select 'relation ' || c.oid::regclass::text, c.relowner from pg_class c where c.relnamespace = 'public'::regnamespace
      union all
      select 'type ' || t.oid::regtype::text, t.typowner from pg_type t where t.typnamespace = 'public'::regnamespace
      union all
      select 'operator ' || o.oid::regoperator::text, o.oprowner
        from pg_operator o where o.oprnamespace = 'public'::regnamespace
    ) as objects
    where not (objowner = any (trusted));
    if stray is not null then
      return next format('the schema public holds objects that belong to neither %s nor a superuser: %s',
                         pg_get_userbyid(owner_oid), stray);
    end if;
  end;

  -- Rights on the three tables, exactly: SELECT and INSERT on each, UPDATE of tokens.revoked_at and
  -- collections.dropped_at, nothing else. These count rights granted to PUBLIC.
  foreach t in array array['collections', 'tokens', 'versions'] loop
    foreach p in array array['SELECT', 'INSERT'] loop
      if not has_table_privilege(login, 'public.' || t, p) then
        return next format('it lacks %s on %s', p, t);
      end if;
    end loop;
    foreach p in array array['UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] loop
      if has_table_privilege(login, 'public.' || t, p) then
        return next format('it holds %s on %s', p, t);
      end if;
    end loop;
    for c in select attname from pg_attribute
             where attrelid = ('public.' || t)::regclass and attnum > 0 and not attisdropped loop
      if (t, c) in (('collections', 'dropped_at'), ('tokens', 'revoked_at')) then
        if not has_column_privilege(login, 'public.' || t, c, 'UPDATE') then
          return next format('it lacks UPDATE on %s.%s', t, c);
        end if;
      elsif has_column_privilege(login, 'public.' || t, c, 'UPDATE') then
        return next format('it can update %s.%s', t, c);
      end if;
    end loop;
  end loop;
end
$$;
