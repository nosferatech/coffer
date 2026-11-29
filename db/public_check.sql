-- The check that runs before the database's owner runs anything that resolves in the schema public (design.md §7):
-- by migrate.py before the first migration and before the grants, and by db/grants.sql itself.
--
-- It refuses, naming what it found, unless
--   - no other session holds a lock on the schema public: every creation in public (a function, relation, type,
--     operator, or an object moved there) holds one until it commits, so this sees a creation begun before CREATE
--     was revoked that has not committed yet, which the catalog cannot show;
--   - every function (procedures and aggregates included), relation, type and operator in public belongs to the
--     role running it (current_user) or to a superuser, and
--   - no other role can create in public.
-- Otherwise an object another role planted there could be picked by an unqualified name (an overload whose
-- argument types match better than the catalog's) and run with the rights of whoever runs the SQL. Once all three
-- hold, no other role can begin a creation there, so what this saw stays true for whatever runs after it.
--
-- When the role running it is not the database's owner (a superuser, say), the advice is to run it as the owner:
-- revoking the owner's CREATE, or giving the owner's objects to the role running it, would break the set-up.
--
-- The schema public itself belongs to pg_database_owner (Postgres 15 and later), whose one member is the database's
-- owner; it counts as trusted when the database's owner is the role running this or a superuser.
--
-- Nothing below can resolve in public: the search_path is pg_catalog then pg_temp, and functions and operators are
-- never looked up in pg_temp, so every unqualified function and operator here is the catalog's own.

set search_path = pg_catalog, pg_temp;

do $check$
declare
  runner oid := (select oid from pg_roles where rolname = current_user);
  db_owner oid := (select datdba from pg_database where datname = current_database());
  pub oid := (select oid from pg_namespace where nspname = 'public');
  trusted oid[];
  found text;
  advice text;
begin
  if pub is null then
    return;                        -- no schema public: nothing can resolve there
  end if;
  if runner <> db_owner then
    advice := format('run it as the database''s owner, %s', pg_get_userbyid(db_owner));
  end if;

  select string_agg(distinct coalesce(a.usename::text, 'an unknown role'), ', ') into found
  from pg_locks l left join pg_stat_activity a on a.pid = l.pid
  where l.locktype = 'object' and l.database = (select oid from pg_database where datname = current_database())
    and l.classid = 'pg_namespace'::regclass and l.objid = pub and l.pid <> pg_backend_pid();
  if found is not null then
    raise exception 'a transaction of % is creating objects in the schema public: run nothing here until it has '
                    'ended, then run this again', found;
  end if;
  trusted := array(select oid from pg_roles where rolsuper or oid = runner);
  if db_owner = any (trusted) then
    trusted := trusted || 'pg_database_owner'::regrole::oid;
  end if;

  select string_agg(format('%s (owned by %s)', what, pg_get_userbyid(owner)), ', ' order by what) into found
  from (
    select 'function ' || p.oid::regprocedure::text as what, p.proowner as owner
      from pg_proc p where p.pronamespace = pub
    union all
    select 'relation ' || c.oid::regclass::text, c.relowner from pg_class c where c.relnamespace = pub
    union all
    select 'type ' || t.oid::regtype::text, t.typowner from pg_type t where t.typnamespace = pub
    union all
    select 'operator ' || o.oid::regoperator::text, o.oprowner from pg_operator o where o.oprnamespace = pub
  ) as objects
  where not (owner = any (trusted));
  if found is not null then
    raise exception 'the schema public holds objects that belong to neither % nor a superuser: %. %', current_user,
                    found, coalesce(advice || ' instead',
                                    format('Run nothing here until they are dropped or given to %s', current_user));
  end if;

  if exists (select 1 from aclexplode((select nspacl from pg_namespace where oid = pub)) as a
             where a.grantee = 0 and a.privilege_type = 'CREATE') then
    raise exception 'every role (PUBLIC) can create in the schema public: run '
                    '"revoke create on schema public from public" first';
  end if;
  select string_agg(rolname, ', ' order by rolname) into found
  from pg_roles
  where not (oid = any (trusted)) and has_schema_privilege(oid, pub, 'CREATE');
  if found is not null then
    raise exception 'roles other than % and superusers can create in the schema public: %. %', current_user, found,
                    coalesce(advice || ' instead', 'Revoke CREATE on public from them first');
  end if;
end
$check$;
