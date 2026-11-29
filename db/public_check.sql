-- The check that runs before the database's owner runs anything that resolves in the schema public (design.md §7):
-- by migrate.py before the first migration and before the grants, and by db/grants.sql itself.
--
-- It refuses, naming what it found, unless
--   - every function (procedures and aggregates included), relation, type and operator in public belongs to the
--     role running it (current_user) or to a superuser, and
--   - no other role can create in public.
-- Otherwise an object another role planted there could be picked by an unqualified name (an overload whose
-- argument types match better than the catalog's) and run with the rights of whoever runs the SQL. An object
-- committed after this check (by a creation begun before CREATE was revoked) cannot be picked either: the migrations
-- and the grants run with the search_path pg_catalog, pg_temp and write every name in public in full.
--
-- When the role running it is not the database's owner (a superuser, say), the advice is to run it as the owner:
-- revoking the owner's CREATE, or giving the owner's objects to the role running it, would break the set-up. When a
-- role can create in public because it is a member of the owner that inherits the owner's rights, the advice names
-- that membership: hold it without inheriting and SET ROLE to the owner (a revoke of CREATE would not help).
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
  members text;
  advice text;
begin
  if pub is null then
    return;                        -- no schema public: nothing can resolve there
  end if;
  if runner <> db_owner then
    advice := format('run it as the database''s owner, %s', pg_get_userbyid(db_owner));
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
  -- A role that inherits the owner's rights can create in public through that membership, which no revoke of
  -- CREATE takes away: its advice is to hold the membership without inheriting, and to SET ROLE to the owner. A role
  -- that can create in public otherwise (not a member of the owner that inherits, or granted CREATE itself or
  -- through another role it inherits) gets the advice to revoke; a role with both gets both, in one message.
  select string_agg(rolname, ', ' order by rolname)
           filter (where oid = db_owner or not pg_has_role(oid, db_owner, 'USAGE')
                   or exists (select 1 from aclexplode((select nspacl from pg_namespace where oid = pub)) as a
                              where a.privilege_type = 'CREATE' and a.grantee <> 0
                                and a.grantee not in (db_owner, (select nspowner from pg_namespace where oid = pub))
                                and pg_has_role(r.oid, a.grantee, 'USAGE'))),
         string_agg(format('%1$s can create in the schema public through its membership in %2$s, whose rights it '
                           'inherits: grant it the membership without them (grant %2$s to %1$s with inherit false; '
                           'on Postgres 15, alter role %1$s noinherit) and run this after set role %2$s, or run it '
                           'as %2$s itself', rolname, pg_get_userbyid(db_owner)), '; ' order by rolname)
           filter (where oid <> db_owner and pg_has_role(oid, db_owner, 'USAGE'))
    into found, members
  from pg_roles as r
  where not (oid = any (trusted)) and has_schema_privilege(oid, pub, 'CREATE');
  if found is not null or members is not null then
    raise exception '%', concat_ws('. ',
      case when found is not null then
        format('roles other than %s and superusers can create in the schema public: %s. %s', current_user, found,
               coalesce(advice || ' instead', 'Revoke CREATE on public from them first'))
      end,
      members);
  end if;
end
$check$;
