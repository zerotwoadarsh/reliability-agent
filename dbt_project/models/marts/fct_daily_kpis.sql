with sessions as (
    select
        airline,
        flight_date,
        count(*)                                     as sessions,
        sum(views)                                   as views,
        sum(unique_viewers)                          as unique_viewers,
        sum(impressions)                             as impressions,
        sum(case when is_imputed then 1 else 0 end)  as imputed_sessions
    from {{ ref('stg_sessions') }}
    group by 1, 2
),

minutes as (
    select
        airline,
        activity_date as flight_date,
        sum(minutes_on_day) as watch_minutes
    from {{ ref('fct_session_days') }}
    group by 1, 2
)

select
    s.airline,
    s.flight_date,
    s.sessions,
    s.views,
    s.unique_viewers,
    s.impressions,
    s.imputed_sessions,
    round(s.imputed_sessions::numeric / nullif(s.sessions, 0), 4) as imputed_share,
    round(s.views::numeric / nullif(s.impressions, 0), 4)         as engagement_rate,
    round(coalesce(m.watch_minutes, 0)::numeric, 2)               as watch_minutes
from sessions s
left join minutes m
    on s.airline = m.airline
   and s.flight_date = m.flight_date