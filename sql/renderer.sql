WITH RECURSIVE render_context AS (
    SELECT $1::int AS map_id,
           $2::int AS player_thing_id,
           -- Doom's 0..4 skill
           $3::int AS skill,
           CASE WHEN $3::int <= 1 THEN 1
                WHEN $3::int = 2 THEN 2
                ELSE 4 END AS skill_bit
), pos AS (
    -- The camera pose is passed in rather than read
    -- from the player Thing, allowing interpolation
    -- between the 35 Hz gameplay tics.
    SELECT $4::float8 AS x,
           $5::float8 AS y,
           $6::float8 AS z,
           $7::float8 AS angle
)
-- @test-cut: inputs

, frame_clock AS (
    -- The gameplay clock, for the effects below that
    -- are pure functions of it.
    SELECT COALESCE(MAX(ps.level_tics), 0)::bigint AS t
    FROM player_state ps
    CROSS JOIN render_context rc
    WHERE ps.map_id = rc.map_id
      AND ps.player_thing_id = rc.player_thing_id
)
-- @test-cut: frame_clock

SELECT *
FROM render_context
CROSS JOIN pos
CROSS JOIN frame_clock;
