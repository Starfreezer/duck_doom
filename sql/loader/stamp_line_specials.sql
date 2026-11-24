UPDATE linedefs ld
SET cross_activated   = d.cross_activated,
    cross_once        = d.cross_once,
    monster_crossable = d.monster_crossable,
    scrolls           = d.scrolls
FROM line_special_defs d
WHERE d.special = ld.special
  AND (ld.cross_activated   <> d.cross_activated
    OR ld.cross_once        <> d.cross_once
    OR ld.monster_crossable <> d.monster_crossable
    OR ld.scrolls           <> d.scrolls)



