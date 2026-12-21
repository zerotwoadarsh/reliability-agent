-- One row per session per calendar day it touches.
-- A session from 23:30 to 00:40 becomes two rows: 30 min on day 1, 40 min on day 2.
with sessions as (
    select * from {{ ref('stg_sessions') }}
),

segments as (
    select
        s.session_id,
        s.airline,
        s.content_id,
        s.is_imputed,
        gs.day_start::date                                  as activity_date,
        greatest(s.session_start, gs.day_start)             as segment_start,
        least(s.session_end, gs.day_start + interval '1 day') as segment_end
    from sessions s
    cross join lateral generate_series(
        date_trunc('day', s.session_start),
        date_trunc('day', s.session_end),
        interval '1 day'
    ) as gs(day_start)
)

select
    session_id,
    airline,
    content_id,
    is_imputed,
    activity_date,
    segment_start,
    segment_end,
    extract(epoch from (segment_end - segment_start)) / 60.0 as minutes_on_day
from segments
where segment_end > segment_start