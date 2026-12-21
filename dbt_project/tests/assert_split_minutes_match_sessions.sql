-- Midnight split must not lose or invent minutes
with split as (
    select session_id, sum(minutes_on_day) as split_minutes
    from {{ ref('fct_session_days') }}
    group by 1
)
select s.session_id, s.session_minutes, p.split_minutes
from {{ ref('stg_sessions') }} s
join split p using (session_id)
where abs(s.session_minutes - p.split_minutes) > 0.01