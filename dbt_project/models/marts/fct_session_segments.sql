-- Demo PR: a new mart that splits every session at midnight and flags overnight sessions.
with sessions as (
    select * from {{ ref('stg_sessions') }}
),

segments as (
    select
        s.session_id,
        s.airline,
        s.content_id,
        s.is_imputed,
        gs.day_start::date                                      as activity_date,
        greatest(s.session_start, gs.day_start)                 as segment_start,
        least(s.session_end, gs.day_start + interval '1 day')   as segment_end,
        s.session_start::date <> s.session_end::date            as is_overnight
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
    is_overnight,
    extract(epoch from (segment_end - segment_start)) / 60.0 as minutes_on_day
from segments
where segment_end > segment_start