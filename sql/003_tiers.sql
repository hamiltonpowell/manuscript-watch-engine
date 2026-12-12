-- 003_tiers.sql — priority tiers. Tier 1 = searched by name daily, tier 2 = every
-- 3 days, tier 3 = weekly. (Every catalogue lot is screened for ALL authors
-- regardless of tier; tiers only affect extra name searches.)

begin;

create table if not exists engine.tier1_patterns (pattern text primary key, label text not null);
alter table engine.tier1_patterns enable row level security;

insert into engine.tier1_patterns (pattern, label) values
  ('wyclif', 'Wycliffe'), ('\m(jan|john|johannes) hus\M|\mhuss\M', 'Hus'), ('waldo|valdes|valdo', 'Waldo'),
  ('savonarola', 'Savonarola'), ('erasmus', 'Erasmus'), ('tyndale|tindale', 'Tyndale'),
  ('^martin luther$|martin luther \(|lutherus|^luther, martin', 'Luther'), ('(john|jean) calvin|calvinus', 'Calvin'),
  ('\mbeza\M|de b.ze', 'Beza'), ('melan(c)?hthon', 'Melanchthon'), ('cranmer', 'Cranmer'),
  ('john knox', 'Knox'), ('sibbes', 'Sibbes'), ('jeremiah burroughs', 'Burroughs'), ('^john owen$|john owen \(', 'Owen'),
  ('richard baxter', 'Baxter'), ('thomas watson', 'Watson'), ('william perkins', 'Perkins'),
  ('thomas manton', 'Manton'), ('thomas brooks', 'Brooks'), ('bunyan', 'Bunyan'), ('flavel', 'Flavel'),
  ('samuel rutherford', 'Rutherford'), ('thomas boston', 'Boston'), ('(matthew|philip) henry', 'Henry'),
  ('(increase|cotton) mather', 'Mather'), ('jonathan edwards', 'Edwards'), ('whitefield', 'Whitefield'),
  ('(john|charles) wesley', 'Wesley'), ('john newton', 'Newton'), ('wilberforce', 'Wilberforce'),
  ('doddridge', 'Doddridge'), ('william carey', 'Carey'), ('charles simeon', 'Simeon'),
  ('thomas chalmers', 'Chalmers'), ('m.?cheyne', 'M''Cheyne'), ('spurgeon', 'Spurgeon'),
  ('\mryle\M', 'Ryle'), ('george m(u|ue|ü)ller', 'Muller'), ('(dwight|d\.) ?(l\.)? ?moody|dwight moody', 'Moody'),
  ('spafford', 'Spafford'), ('geerhardus vos', 'Vos'), ('warfield', 'Warfield'), ('machen', 'Machen'),
  ('c\. ?s\. lewis|clive staples lewis', 'Lewis'), ('lloyd.jones', 'Lloyd-Jones'), ('bonhoeffer', 'Bonhoeffer'),
  ('chesterton', 'Chesterton'), ('blaise pascal|^pascal$', 'Pascal'), ('john stott', 'Stott'),
  ('j\. ?i\. packer|james i(nnell)? packer', 'Packer'), ('sproul', 'Sproul'), ('john piper', 'Piper'),
  ('sinclair ferguson', 'Ferguson'), ('tim(othy)? keller', 'Keller'), ('bernard of clairvaux|bernard de clairvaux', 'Bernard'),
  ('kempis', 'Thomas a Kempis'), ('gregory (of )?nazianz|nazianzen', 'Gregory of Nazianzus')
on conflict (pattern) do update set label = excluded.label;

update engine.authors set tier = 2 where tier = 3;  -- default everyone to every-3-days

update engine.authors a set tier = 1
 where exists (select 1 from engine.tier1_patterns p
                where lower(a.name) ~ p.pattern
                   or exists (select 1 from unnest(a.aliases) al where lower(al) ~ p.pattern));

commit;
