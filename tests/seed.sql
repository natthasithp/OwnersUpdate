-- An awkward PostgreSQL server: several databases, roles, extensions, odd names, and most kinds of objects. All of it is invented.
create role app login password 'app-pass' createdb connection limit 20;
create role readers;
create role alice login password 'alice-pass' valid until '2099-01-01';
create role "Odd ""Role" nologin;
grant readers to alice with admin option;
alter role app set search_path = public, stock;
create database shop owner app;
create database "it's odd" template template0 encoding 'UTF8' lc_collate 'C' lc_ctype 'C';
create database empty connection limit 3;
comment on database shop is 'the shop';
alter database shop set timezone = 'Asia/Bangkok';
alter role alice in database shop set work_mem = '7MB';
grant connect on database shop to readers;
alter system set work_mem = '9MB';
create table in_the_first_database (x int);
insert into in_the_first_database values (1), (2);

\c shop
create extension pg_trgm;
create extension hstore;
create extension pgcrypto;
create schema stock authorization app;
create type stock.state as enum ('new', 'sold', 'it''s gone');
create domain stock.price as numeric(12, 2) check (value >= 0);
set role app;
create table orders (id bigint generated always as identity primary key, name text not null, state stock.state default 'new', amount stock.price,
  tags hstore, doc jsonb, raw bytea, at timestamptz default now(), twice numeric generated always as (amount * 2) stored);
insert into orders (name, amount, tags, doc, raw) select 'order ' || i || ' ü ไทย', i / 7.0, hstore('n', i::text), jsonb_build_object('i', i, 'f', i / 3.0),
  decode(md5(i::text), 'hex') from generate_series(1, 20000) i;
create index on orders using gin (name gin_trgm_ops);
create unique index on orders (lower(name));
reset role;
create table stock.lines (order_id bigint references orders on delete cascade, n int, primary key (order_id, n)) partition by hash (order_id);
create table stock.lines_0 partition of stock.lines for values with (modulus 2, remainder 0);
create table stock.lines_1 partition of stock.lines for values with (modulus 2, remainder 1);
insert into stock.lines select i, 1 from generate_series(1, 5000) i;
create unlogged table stock.scratch as select 1 as x;
create sequence stock.tickets start 100 increment 5;
select nextval('stock.tickets'), nextval('stock.tickets');
create view stock.sold as select * from orders where state = 'sold';
create materialized view stock.totals as select state, count(*) from orders group by state;
create view cheap as select o.id, o.name from orders o where o.amount < 10;          -- majors do not write such a view the same way
create materialized view stock.stale as select count(*) from stock.lines;            -- out of date a moment later, which is allowed
delete from stock.lines where order_id = 5000;
create materialized view stock.unfilled as select 1 as x with no data;
create function plain() returns int language sql as 'select 1';
comment on table orders is 'what was sold';
create function stock.touch() returns trigger language plpgsql as $$ begin new.at = now(); return new; end $$;
create trigger touch before update on orders for each row execute function stock.touch();
alter table orders enable row level security;
create policy everybody on orders using (true);
grant select on orders to readers;
grant usage on schema stock to "Odd ""Role";
alter default privileges in schema stock grant select on tables to readers;
create publication everything for table orders;
select lo_from_bytea(4242, 'a large object');

create database bare;
\c bare
drop schema public;
create schema app;
create view app.v as select x.a from (values (1)) x (a) where x.a > 0;

\c "it's odd"
create table "Odd ""Table" ("odd column" text);
insert into "Odd ""Table" values ('x'), (null);
